"""INT-06B/07A: one pre-provisioned synthetic export slot, actual Ledger.

HTTP admits an immutable request; a separately started trusted fixture worker
executes from the existing Ledger. No automatic retry, arbitrary commands,
source transfer or production activation. Interrupted preparation stays
blocked; uncertain execution retains its reservation.
"""
from contextlib import closing,contextmanager
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel,ConfigDict
from . import accepted_editor,editor_revisions,execution,ingest,pipeline_gateway,registered_editor,staged_executor
from .pathguard import safe_path
from . import autocut_policy
from .review_draft import _read

GATE="ui-registered-export"
CONTROL=".ui-registered-export-v1"
LIMIT=64*1024*1024


class ExportCommand(BaseModel):
    model_config=ConfigDict(strict=True,extra="forbid")
    action: Literal["start","cancel","reconcile"]
    op_id: str
    editor_revision: int
    plan_sha256: str
    clip_uid: str
    job_revision: int | None


class ExportView(BaseModel):
    enabled: bool
    status: Literal["disabled","idle","preparation_unconfirmed","queued","running","cancelling","reconcile","success","empty","failed","cancelled"]
    op_id: str | None
    editor_revision: int | None
    plan_sha256: str | None
    clip_uid: str | None
    job_revision: int | None
    artifact_sha256: str | None
    artifact_ready: bool


class Receipt(BaseModel):
    model_config=ConfigDict(strict=True,extra="forbid",frozen=True)
    command: ExportCommand
    request: execution.Request


def _validate(body):
    if (not re.fullmatch(r"[A-Za-z0-9_-]{1,64}",body.op_id)
            or not re.fullmatch(r"[0-9a-f]{64}",body.plan_sha256)
            or not re.fullmatch(r"[0-9a-f]{64}",body.clip_uid)
            or not 0<=body.editor_revision<=registered_editor.MAX_REVISION
            or (body.action=="start")!=(body.job_revision is None)
            or (body.job_revision is not None and body.job_revision<0)):
        raise ValueError("invalid export identity")


def _workspace(root,config):
    registered_editor._path(root,config)
    w=config.export_workspace
    if (w is None or not w.is_absolute() or not w.is_dir() or w!=w.resolve()
            or w==root or w.is_relative_to(root) or root.is_relative_to(w)):
        raise ValueError("separate trusted export workspace required")
    return w


def _source_valid(w,config):
    try:
        return ingest.verify_fixture_receipt(w,config.binding)
    except (OSError,ValueError):
        return False


def _require_source(w,config):
    if not _source_valid(w,config):
        raise ValueError("export source not provisioned")


def _paths(w,config=None):
    stem=registered_editor.STEM if config is None else registered_editor.stem(config)
    control=w/CONTROL
    db=w/"jobs.sqlite" if config is not None and config.profile=="local-pipeline-v1" else control/"jobs.sqlite"
    receipt=control/"receipt.json"
    plan=w/"reviews"/(stem+".review.json")
    output=w/"reels-out"/stem/"_gate"/GATE/"r01.mp4"
    for p in (control,db,receipt,plan,output,*(db.with_name(db.name+s) for s in ("-journal","-wal","-shm"))):
        if not safe_path(w,p) or (p!=control and p.exists() and not p.is_file()):
            raise ValueError("export paths unavailable")
    return control,db,receipt,plan,output


def provision(root,config):
    """Trusted offline bootstrap of one fresh slot, not a request handler."""
    if config.profile=="local-pipeline-v1":
        raise ValueError("full pipeline uses the existing analysis Ledger")
    w=_workspace(root,config)
    _require_source(w,config)
    control,db,receipt,plan,output=_paths(w,config)
    if any(os.path.lexists(p) for p in (control,plan,output.parent)):
        raise ValueError("export slot already used")
    control.mkdir(mode=0o700)
    (control/"worker").mkdir(mode=0o700)
    ingest.sync_directory(w)
    with closing(sqlite3.connect(db,timeout=5)) as conn:
        execution.Ledger(conn)
    ingest.sync_directory(control)


@contextmanager
def _ledger(db,writable=False):
    if not db.is_file():
        raise ValueError("export ledger not provisioned")
    with closing(sqlite3.connect(db.as_uri()+"?mode="+("rw" if writable else "ro"),
                                uri=True,timeout=5)) as conn:
        yield execution.Ledger(conn,initialize=False)


def _receipt(w,path):
    if not path.exists():
        return None
    r=Receipt.model_validate_json(_read(w,path,4096))
    _validate(r.command)
    if (r.command.action!="start" or r.request.job_id!=r.command.op_id
            or r.request.plan_sha256!=r.command.plan_sha256
            or r.request.target_id!=registered_editor.TARGET or r.request.target_kind!="desktop"):
        raise ValueError("export receipt mismatch")
    return r


def _job(ledger,r):
    if r is None:
        return None
    try:
        job=ledger.get(r.request.job_id)
    except execution.Conflict:
        return None
    if job.request!=r.request:
        raise execution.Conflict("export request mismatch")
    return job


def _view(w,ledger,receipt_path,plan,output,config):
    r=_receipt(w,receipt_path)
    job=_job(ledger,r)
    status=job.status if job else ("preparation_unconfirmed" if r or plan.exists() or output.parent.exists() else "idle")
    source_valid=_source_valid(w,config)
    if not source_valid and job is None:
        status="preparation_unconfirmed"
    ready=False
    if source_valid and job and job.status=="success":
        try:
            ready=pipeline_gateway._staged_file_identity(w,output)[0]==job.artifact_sha256
        except (OSError,ValueError):
            pass
    return ExportView(enabled=True,status=status,op_id=r.command.op_id if r else None,
        editor_revision=r.command.editor_revision if r else None,
        plan_sha256=r.command.plan_sha256 if r else None,clip_uid=r.command.clip_uid if r else None,
        job_revision=job.revision if job else None,artifact_sha256=job.artifact_sha256 if job else None,
        artifact_ready=ready)


def _export_disabled(root,config):
    if config is None or config.export_workspace is None or config.batch_mode:
        return True
    try:
        return registered_editor.awaiting_acceptance(root,config)
    except (OSError,ValueError,sqlite3.Error,editor_revisions.Conflict,KeyError):
        raise HTTPException(503,"registered export unavailable") from None


def view(root,config):
    if _export_disabled(root,config):
        return ExportView(enabled=False,status="disabled",op_id=None,editor_revision=None,
            plan_sha256=None,clip_uid=None,job_revision=None,artifact_sha256=None,artifact_ready=False)
    try:
        w=_workspace(root,config)
        _,db,receipt,plan,output=_paths(w,config)
        with _ledger(db) as ledger:
            return _view(w,ledger,receipt,plan,output,config)
    except (OSError,ValueError,sqlite3.Error,execution.Conflict):
        raise HTTPException(503,"registered export unavailable") from None


def _publish(w,path,receipt):
    raw=receipt.model_dump_json().encode()
    fd,name=tempfile.mkstemp(prefix=".receipt-",suffix=".tmp",dir=path.parent)
    temp=Path(name)
    try:
        with os.fdopen(fd,"wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(temp,path,follow_symlinks=False)
        ingest.sync_directory(path.parent)
    finally:
        temp.unlink(missing_ok=True)


def _duration_limit(config):
    return autocut_policy.MAX_CLIP_SECONDS if config.profile in ("autocut-v1","local-pipeline-v1") else 10


def _validate_artifact(output,expected_duration,ffmpeg,ffprobe,*,max_duration=10):
    if not 0<output.stat().st_size<=LIMIT:
        raise ValueError("artifact size out of bounds")
    info=json.loads(subprocess.run([ffprobe,"-v","error","-show_streams","-of","json",str(output)],
        check=True,capture_output=True,timeout=15).stdout)
    streams=info["streams"]
    v,=[s for s in streams if s["codec_type"]=="video"]
    a,=[s for s in streams if s["codec_type"]=="audio"]
    vd,ad=float(v["duration"]),float(a["duration"])
    if (len(streams)!=2 or (v["codec_name"],a["codec_name"])!=("h264","aac")
            or (v["width"],v["height"])!=(360,640)
            or not 0<vd<=max_duration or not 0<ad<=max_duration or abs(vd-ad)>0.1
            or abs(vd-expected_duration)>0.15):
        raise ValueError("artifact validation failed")
    subprocess.run([ffmpeg,"-v","error","-xerror","-nostdin","-i",str(output),
        "-map","0:v:0","-map","0:a:0","-f","null","-"],check=True,capture_output=True,timeout=20)


def command(root,config,body):
    if _export_disabled(root,config):
        raise HTTPException(409,"registered export disabled")
    try:
        _validate(body)
        w=_workspace(root,config)
        control,db,receipt_path,plan,output=_paths(w,config)
        with _ledger(db,writable=True) as ledger:
            if body.action=="start":
                # Separate admission lock; never nest the render workspace lock.
                with staged_executor.fixture_lock(control):
                    r=_receipt(w,receipt_path)
                    if r is not None:
                        if r.command!=body:
                            raise execution.Conflict("export slot already reserved")
                        return _view(w,ledger,receipt_path,plan,output,config)
                    _require_source(w,config)
                    if plan.exists() or output.parent.exists():
                        raise execution.Conflict("export preparation unconfirmed")
                    with registered_editor._store(root,config,writable=True) as store:
                        # Bounded generated fixture only; no arbitrary plan,
                        # assets, target, file path, or CLI parameters from HTTP.
                        snap=registered_editor._snapshot(store,project=registered_editor.project_id(config))
                        if (snap.revision!=body.editor_revision or snap.plan_sha256!=body.plan_sha256
                                or snap.clip_uid!=body.clip_uid or snap.plan is None
                                or not 0<snap.plan.planned_duration_s<=_duration_limit(config)):
                            raise editor_revisions.Conflict("stale or unsupported export revision")
                        prepared=accepted_editor.prepare_registered_export(root,w,store,
                            project_id=registered_editor.project_id(config),source_binding=config.binding,
                            inventory=registered_editor.inventory(),workspace_target_id=registered_editor.TARGET,
                            initial_plan_sha256=config.initial_plan_sha256,expected_revision=body.editor_revision,
                            expected_plan_sha256=body.plan_sha256,clip_uid=body.clip_uid,
                            job_id=body.op_id,gate=GATE)
                    r=Receipt(command=body,request=prepared.bound.request)
                    _publish(w,receipt_path,r)
                    admitted=ledger.submit(r.request)
                    # Return the committed admission snapshot, not a race
                    # with the independently polling worker's next claim.
                    return ExportView(enabled=True,status=admitted.status,
                        op_id=body.op_id,editor_revision=body.editor_revision,
                        plan_sha256=body.plan_sha256,clip_uid=body.clip_uid,
                        job_revision=admitted.revision,artifact_sha256=None,artifact_ready=False)
            r=_receipt(w,receipt_path)
            job=_job(ledger,r)
            if (r is None or job is None or r.command.op_id!=body.op_id
                    or r.command.editor_revision!=body.editor_revision
                    or r.command.plan_sha256!=body.plan_sha256 or r.command.clip_uid!=body.clip_uid
                    or job.revision!=body.job_revision):
                raise execution.Conflict("stale export job")
            if body.action=="cancel":
                ledger.apply(job.request.job_id,job.revision,execution.cancel)
            else:
                # A free workspace lock only permits quarantine, not
                # accepting an artifact, claiming again, or signaling a PID.
                with staged_executor.fixture_lock(w):
                    ledger.apply(job.request.job_id,job.revision,execution.abandon)
            return _view(w,ledger,receipt_path,plan,output,config)
    except (execution.Conflict,editor_revisions.Conflict):
        raise HTTPException(409,"registered export conflict") from None
    except ValueError:
        raise HTTPException(422,"invalid or unavailable export") from None
    except (OSError,sqlite3.Error):
        raise HTTPException(503,"registered export unavailable") from None



def worker_once(root,config,stop=None):
    """Trusted worker tick, not an HTTP handler. True means stop polling.

    Only persisted, never-claimed queued work may start after restart.
    Interrupted running work is quarantined without signaling stored PIDs.
    A nonblocking worker lock prevents concurrent coordinators per slot.
    """
    from .registered_runtime import snapshot
    from .plan_view import project_plan,MAX_PLAN_BYTES
    w=_workspace(root,config)
    control,db,receipt_path,plan,output=_paths(w,config)
    worker_lock=control/"worker"
    if not safe_path(w,worker_lock) or not worker_lock.is_dir():
        raise ValueError("worker lock not provisioned")
    with staged_executor.fixture_lock(worker_lock),_ledger(db,writable=True) as ledger:
        r=_receipt(w,receipt_path)
        job=_job(ledger,r)
        if job is None:
            return False
        if job.status in ("running","cancelling"):
            with staged_executor.fixture_lock(w):
                current=ledger.get(job.request.job_id)
                if current.status in ("running","cancelling"):
                    ledger.apply(current.request.job_id,current.revision,execution.abandon)
            return True
        if job.status!="queued":
            return True
        if stop is not None and stop.is_set() and job.fence==0:
            ledger.apply(job.request.job_id,job.revision,execution.cancel)
            return True
        bound=None
        try:
            _require_source(w,config)
            if job.fence!=0:
                raise execution.Conflict("previous attempt must not restart")
            raw=_read(w,plan,MAX_PLAN_BYTES)
            projected,_=project_plan(raw,registered_editor.stem(config),"r01")
            if projected.revision_sha256!=r.request.plan_sha256 or not 0<projected.planned_duration_s<=_duration_limit(config):
                raise execution.Conflict("frozen plan changed")
            bound=staged_executor.bind_registered_fixture(w,source_binding=config.binding,
                inventory=registered_editor.inventory(),workspace_target_id=registered_editor.TARGET,
                accepted_plan_sha256=r.request.plan_sha256,job_id=r.request.job_id,clip="r01",gate=GATE)
            if bound.request!=r.request:
                raise execution.Conflict("frozen render configuration changed")
            _,ffmpeg,ffprobe=snapshot(w)
            if stop is not None and stop.is_set() and job.fence==0:
                current=ledger.get(job.request.job_id)
                if current.status=="queued" and current.fence==0:
                    ledger.apply(current.request.job_id,current.revision,execution.cancel)
                return True
            argv=(sys.executable,"-m","autoreels.orchestr.registered_render_child",str(w))
            if config.profile=="autocut-v1":
                argv=(*argv,"--autocut-v1")
            elif config.profile=="local-pipeline-v1":
                argv=(*argv,"--local-pipeline-v1",registered_editor.stem(config))
            staged_executor.run_supervised_bound(ledger,bound,worker_id="registered-worker",
                clock_ms=lambda:time.monotonic_ns()//1_000_000,
                fixture_argv=argv,
                verify=lambda path:_validate_artifact(path,projected.planned_duration_s,ffmpeg,ffprobe,max_duration=_duration_limit(config)),
                timeout_sec=autocut_policy.MAX_RENDER_SECONDS if config.profile=="autocut-v1" else 60,
                shutdown_requested=stop.is_set if stop is not None else None)
        except Exception:
            # No retry. Distinguish invalid queued preparation from an
            # interrupted claimed attempt. Never infer that a child exited.
            with staged_executor.fixture_lock(w):
                current=ledger.get(job.request.job_id)
                if current.status=="queued":
                    ledger.apply(current.request.job_id,current.revision,execution.quarantine_queued)
                elif current.status in ("running","cancelling"):
                    ledger.apply(current.request.job_id,current.revision,execution.abandon)
        return True


def worker_loop(root,config,stop):
    """Started only by the explicit trusted synthetic bootstrap."""
    if config is None or config.export_workspace is None or config.batch_mode:
        return
    while True:
        if worker_once(root,config,stop):
            return
        if stop.wait(0.25):
            worker_once(root,config,stop)
            return


def artifact(root,config,expected,request):
    state=view(root,config)
    if not state.artifact_ready or expected!=state.artifact_sha256:
        raise HTTPException(409,"validated artifact unavailable")
    w=_workspace(root,config)
    _,_,_,_,output=_paths(w,config)
    if not _source_valid(w,config):
        raise HTTPException(409,"registered source unavailable")
    from .reviews import versioned_media
    return versioned_media(output,expected,request)
