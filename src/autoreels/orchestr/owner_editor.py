"""Owner candidate analysis-to-editor bridge; offline generated-media testing only."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3

from autoreels.core.media_input import restrict_bound_source
from autoreels.core.models import Manifest
from . import (autocut_policy, editor_revisions, execution, ingest, local_library,
               local_pipeline, owner_analysis, owner_export_plan, registered_editor,
               review_draft, staged_executor)
from .pathguard import safe_path
from .plan_view import MAX_PLAN_BYTES, project_plan


def analyze_generated(root: Path, *, source_id, source_sha256, model_dir,
                      enabled=False, stop=None):
    if enabled is not True:
        raise ValueError("owner analysis candidate disabled")
    bound = owner_analysis.bind_candidate(root, source_id=source_id,
        source_sha256=source_sha256, model_dir=model_dir, enabled=True)
    db = bound.control/"jobs.sqlite"
    if not safe_path(bound.control,db) or not db.is_file():
        raise ValueError("prepared Ledger required")
    with closing(sqlite3.connect(db.as_uri()+"?mode=rw",uri=True,timeout=5)) as conn:
        ledger=execution.Ledger(conn,initialize=False)
        local_pipeline.submit(ledger,bound)
        return bound,local_pipeline.worker_once(ledger,bound,stop=stop)


def accept_generated(root: Path, bound, *, label, artifact_sha256, enabled=False):
    if enabled is not True:
        raise ValueError("owner editor candidate disabled")
    project,_=local_library.verified_source(root,True,source_id=bound.source_id,
        source_sha256=bound.source_sha256)
    if (bound.root,bound.workspace,bound.control)!=(project.intake,project.analysis,project.control):
        raise execution.Conflict("cross-project analysis")
    editor=project.editor
    db=editor/registered_editor.DB
    ledger_path=project.control/"jobs.sqlite"
    if any(not safe_path(base,path) or not path.is_file() for base,path in
           ((editor,db),(project.control,ledger_path))):
        raise ValueError("prepared stores required")
    with staged_executor.fixture_lock(project.control):
        with closing(sqlite3.connect(ledger_path.as_uri()+"?mode=ro",uri=True)) as conn:
            ledger=execution.Ledger(conn,initialize=False)
            job=ledger.get(bound.request.job_id)
            if job.request!=bound.request or job.status!="success" or job.artifact_sha256!=artifact_sha256:
                raise execution.Conflict("analysis artifact not current")
            snapshot=local_pipeline.result(ledger,bound)
            selection=review_draft.prepare_selection(bound.workspace,snapshot,(label,))
            with staged_executor.fixture_lock(editor):
                # Dedicated editor workspace; do not modify analysis output.
                if set(p.name for p in editor.iterdir())!={registered_editor.DB,".ui-staged-executor.lock"}:
                    raise execution.Conflict("existing or interrupted editor preparation retained")
                work=bound.workspace
                stem=bound.source_id
                for folder in ("config","inputs","manifests","transcripts","cache","reviews"):
                    (editor/folder).mkdir(mode=0o700)
                # Same filesystem, immutable staged analysis source; no extra full copy.
                source=work/"inputs"/(stem+".mp4")
                if local_pipeline._file_digest(work,source)!=bound.source_sha256 or source.stat().st_mode & 0o222:
                    raise execution.Conflict("immutable analysis source required")
                os.link(source,editor/"inputs"/source.name,follow_symlinks=False)
                ingest.sync_directory(editor/"inputs")
                files=[*sorted((work/"config").iterdir()),work/"manifests"/(stem+".json"),
                    *[work/"transcripts"/(stem+s) for s in (".speechmap.json",".align.json",".prosody.json",".map.json")],
                    *sorted((work/"cache").glob("*.transcript.json")),
                    work/"reviews"/(stem+"_auto_m56.txt")]
                for path in files:
                    limit=review_draft.MAX_DRAFT_BYTES if path.parent.name=="reviews" else review_draft.MAX_INPUT_BYTES
                    raw=review_draft._read(work,path,limit)
                    owner_export_plan._publish(editor/path.parent.name,editor/path.relative_to(work),raw)
                chosen=editor/"reviews"/(stem+"_selected.txt")
                owner_export_plan._publish(chosen.parent,chosen,selection.text.encode("utf-8"))
                if review_draft.prepare_selection(editor,snapshot,(label,))!=selection:
                    raise execution.Conflict("editor selection changed")
                from autoreels import __main__ as cli
                with restrict_bound_source(editor/"inputs"/source.name):
                    if cli._blocks_do_apply(str(chosen),root=editor,cache_dir=str(editor/"cache"),
                            labeler="owner",install=False,render=False)!=0:
                        raise ValueError("candidate apply failed")
                raw=review_draft._read(editor,editor/"reviews"/(stem+".review.json"),MAX_PLAN_BYTES)
                manifest=Manifest.model_validate_json(raw)
                if (manifest.source!=source.name or manifest.source_path or manifest.source_hash_scheme!="full"
                        or manifest.source_sha256!=bound.source_sha256 or len(manifest.reels)!=1
                        or manifest.reels[0].id!="r01" or not manifest.reels[0].planned
                        or not 0<project_plan(raw,stem,"r01")[0].planned_duration_s<=autocut_policy.MAX_CLIP_SECONDS
                        or local_pipeline.result(ledger,bound)!=snapshot):
                    raise execution.Conflict("accepted candidate mismatch")
                digest=hashlib.sha256(raw).hexdigest()
                with closing(sqlite3.connect(db.as_uri()+"?mode=rw",uri=True)) as edb:
                    store=editor_revisions.Store(edb,initialize=False)
                    rev=store.import_initial(stem,raw,expected_sha256=digest)
                receipt=dict(source_id=stem,source_sha256=bound.source_sha256,
                    artifact_sha256=artifact_sha256,label=label,plan_sha256=digest,execution_enabled=False)
                owner_export_plan._publish(editor,editor/".owner-editor-v1.json",json.dumps(receipt,sort_keys=True).encode())
                return rev
