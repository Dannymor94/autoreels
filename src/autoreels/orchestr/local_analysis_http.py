"""B2B: private start/status for a trusted prepared synthetic source only.

HTTP reserves the existing Ledger; only the separately started trusted
coordinator executes it. No path, argv, provider, or workspace from HTTP.
Default unavailable without explicit test bootstrap and private intake.
"""
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
import json
import os
import sqlite3
import subprocess

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict

from . import (execution, local_analysis, local_intake, local_pipeline, local_pipeline_editor,
               registered_editor, registered_render, editor_revisions, ingest, review_draft)
from .pathguard import safe_path


class LocalAnalysisStart(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    source_id: str
    source_sha256: str


class LocalAnalysisView(BaseModel):
    source_id: str
    source_sha256: str
    status: str
    titles: list[str]
    full_pipeline: bool
    labels: list[str]
    artifact_sha256: str | None
    accepted_label: str | None


@dataclass(frozen=True)
class Control:
    bound: local_analysis.BoundAnalysis
    ledger_path: Path


@dataclass(frozen=True)
class FullControl:
    bound: local_pipeline.BoundPipeline
    ledger_path: Path
    editor_root: Path


def _adapter(control):
    return local_pipeline if type(control) is FullControl else local_analysis


def require(root, enabled, control):
    if (enabled is not True or type(control) not in (Control, FullControl)
            or control.bound.root != root):
        raise HTTPException(404, "local analysis disabled")
    if type(control) is FullControl:
        if (control.ledger_path != control.bound.control/"jobs.sqlite"
                or not control.editor_root.is_absolute()
                or control.editor_root!=control.editor_root.resolve()
                or control.editor_root.parent!=root.parent
                or control.editor_root in (root,control.bound.workspace,control.bound.control,control.bound.model_dir)):
            raise HTTPException(409,"invalid full pipeline control")
    return control


@contextmanager
def _ledger(control, *, writable=False):
    path = control.ledger_path
    # Fixed trusted sibling workspace; no HTTP-supplied path. Existing DB
    # only; a read cannot create storage or initialize a job.
    parent = path.parent
    if (not parent.is_absolute() or parent != parent.resolve()
            or parent.parent != control.bound.root.parent or parent == control.bound.root
            or path.name != "jobs.sqlite" or not path.is_file()
            or any(not safe_path(parent, p) or (p.exists() and not p.is_file())
                   for p in (path, *(path.with_name(path.name+s) for s in ("-journal", "-wal", "-shm"))))):
        raise ValueError("analysis ledger unavailable")
    mode = "rw" if writable else "ro"
    with closing(sqlite3.connect(path.as_uri()+"?mode="+mode, uri=True, timeout=5)) as db:
        yield execution.Ledger(db, initialize=False)


def _job(ledger, control):
    request = control.bound.request
    # Distinguish an absent record from a corrupt or conflicting payload.
    row = ledger.conn.execute("SELECT payload FROM execution_jobs_v1 WHERE job_id=?",
                              (request.job_id,)).fetchone()
    if row is None:
        return None
    job = execution.Job.model_validate_json(row[0])
    if job.request != request:
        raise execution.Conflict("analysis job identity changed")
    return job


def _current_source(control):
    bound = control.bound
    state = local_intake.view(bound.root, True)
    if (state.source_id, state.source_sha256) != (bound.source_id, bound.source_sha256):
        raise execution.Conflict("local source changed")


def _view(control, ledger):
    bound = control.bound
    _current_source(control)
    job = _job(ledger, control)
    full = type(control) is FullControl
    titles, labels = [], []
    selected = None
    if job is not None and job.status == "success":
        # Status reads inspect the validated artifact, not gigabytes of
        # model weights and original bytes. accept_full still calls result.
        draft = (local_pipeline.result_for_view(ledger, bound) if full
                 else local_analysis.result(ledger, bound))
        titles = [candidate.title or candidate.label for candidate in draft.candidates]
        labels = [candidate.label for candidate in draft.candidates] if full else []
        if full:
            config = _editor_config(control, ledger)
            selected = config.proposal_label if config is not None else None
    return LocalAnalysisView(source_id=bound.source_id, source_sha256=bound.source_sha256,
                             status=job.status if job else "ready", titles=titles,
                             full_pipeline=full, labels=labels,
                             artifact_sha256=job.artifact_sha256 if full and job and job.status=="success" else None,
                             accepted_label=selected)


def view(control):
    try:
        with _ledger(control) as ledger:
            return _view(control, ledger)
    except (OSError, ValueError, sqlite3.Error, execution.Conflict):
        raise HTTPException(409, "analysis state unavailable or changed") from None


def start(control, body):
    bound = control.bound
    if (body.source_id, body.source_sha256) != (bound.source_id, bound.source_sha256):
        raise HTTPException(409, "stale local source")
    try:
        with _ledger(control, writable=True) as ledger:
            _current_source(control)
            existing = _job(ledger, control)
            if existing is None:
                # The adapter verifies inputs and atomically reserves before
                # returning. An exact replay only reads existing state.
                _adapter(control).submit(ledger, bound)
            return _view(control, ledger)
    except (OSError, ValueError, sqlite3.Error, execution.Conflict):
        raise HTTPException(409, "analysis start unavailable or changed") from None


def worker_loop(control, stop):
    """Trusted bootstrap only. GET/PUT never start a child or a thread."""
    while not stop.is_set():
        with _ledger(control, writable=True) as ledger:
            if _job(ledger, control) is not None:
                _adapter(control).worker_once(ledger, control.bound, stop=stop)
                return
        stop.wait(0.25)
    # A committed but not claimed request at shutdown is cancelled, not
    # silently restarted; the adapter owns the actual state transition.
    with _ledger(control, writable=True) as ledger:
        if _job(ledger, control) is not None:
            _adapter(control).worker_once(ledger, control.bound, stop=stop)


def _editor_config(control, ledger):
    """Read the explicit acceptance receipt; never provision or import here."""
    if type(control) is not FullControl:
        return None
    root, bound = control.editor_root, control.bound
    path = root/".local-proposal-acceptance.json"
    if not os.path.lexists(path):
        return None
    _current_source(control)
    job = _job(ledger, control)
    record = json.loads(review_draft._read(root,path,8192))
    if (job is None or job.status!="success" or not isinstance(record,dict)
            or set(record)!={"schema","request","artifact_sha256","label","selection_sha256","plan_sha256"}
            or record["schema"]!=1 or record["request"]!=bound.request.model_dump(mode="json")
            or record["artifact_sha256"]!=job.artifact_sha256):
        raise execution.Conflict("local acceptance identity changed")
    receipt_path=root/".ui-source-bindings-v1"/(bound.source_id+".json")
    binding=ingest.SourceBinding.model_validate_json(review_draft._read(root,receipt_path,4096))
    if (binding.intent.stem!=bound.source_id or binding.intent.source_sha256!=bound.source_sha256):
        raise execution.Conflict("local editor source changed")
    config=registered_editor.RegisteredEditorConfig(binding=binding,
        initial_plan_sha256=record["plan_sha256"],export_workspace=bound.control,
        profile="local-pipeline-v1",proposal_label=record["label"],proposal_sha256=job.artifact_sha256)
    with registered_editor._store(root,config):
        pass
    if not ingest.verify_fixture_receipt(bound.control,binding):
        raise ValueError("local export source not provisioned")
    c,db,_,_,_=registered_render._paths(bound.control,config)
    if (db!=control.ledger_path or not safe_path(bound.control,c/"worker")
            or not (c/"worker").is_dir()):
        raise ValueError("local export control not provisioned")
    return config


def editor_context(control):
    try:
        with _ledger(control) as ledger:
            return control.editor_root, _editor_config(control,ledger)
    except (OSError,ValueError,sqlite3.Error,execution.Conflict,editor_revisions.Conflict,KeyError):
        raise HTTPException(409,"local editor acceptance unavailable") from None


def accept_full(control, body):
    """Explicit selection of one label from the successful full artifact."""
    if type(control) is not FullControl:
        raise HTTPException(404,"full pipeline disabled")
    try:
        with _ledger(control,writable=True) as ledger:
            _current_source(control)
            job=_job(ledger,control)
            if job is None or job.status!="success" or job.artifact_sha256!=body.proposal_sha256:
                raise execution.Conflict("stale local proposal")
            snapshot=local_pipeline.result(ledger,control.bound)
            if body.label not in {c.label for c in snapshot.candidates}:
                raise execution.Conflict("unknown local proposal")
            root=control.editor_root
            path=root/registered_editor.DB
            if (not path.is_file() or any(not safe_path(root,p) or (p.exists() and not p.is_file())
                    for p in (path,*(path.with_name(path.name+s) for s in ("-journal","-wal","-shm"))))):
                raise ValueError("local editor Store not provisioned")
            _,ffmpeg=local_intake._tools()
            from autoreels.core.media_input import restricted_input
            def verify(source):
                subprocess.run([ffmpeg,"-v","error","-xerror","-nostdin",*restricted_input(source,"mov"),
                    "-map","0:v:0","-map","0:a:0","-f","null","-"],
                    check=True,capture_output=True,timeout=60)
            with closing(sqlite3.connect(path.as_uri()+"?mode=rw",uri=True,timeout=5)) as db:
                store=editor_revisions.Store(db,initialize=False)
                local_pipeline_editor.accept(ledger,control.bound,store,root,
                    artifact_sha256=body.proposal_sha256,label=body.label,
                    inventory=registered_editor.inventory(),verify=verify,target_id=registered_editor.TARGET)
            config=_editor_config(control,ledger)
            if config is None:
                raise ValueError("local editor acceptance missing")
            return registered_editor.view(root,config)
    except (OSError,ValueError,sqlite3.Error,subprocess.SubprocessError,execution.Conflict,editor_revisions.Conflict,KeyError):
        raise HTTPException(409,"local proposal acceptance unavailable or changed") from None


def full_worker_loop(control,stop):
    """One trusted coordinator: analysis, then wait for explicit export."""
    worker_loop(control,stop)
    while not stop.is_set():
        try:
            root,config=editor_context(control)
        except HTTPException:
            # Acceptance may still be committing. Fail closed, never start
            # work until the receipt, Store and source agree.
            config=None
        if config is not None:
            registered_render.worker_loop(root,config,stop)
            return
        stop.wait(0.25)
