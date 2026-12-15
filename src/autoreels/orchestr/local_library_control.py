"""D3C-B: durable trusted per-source controls for the synthetic library.

Only an explicit offline bootstrap may seal a previously provisioned
synthetic pipeline. Import/list/preview cannot authorize work. No HTTP,
new scheduler, DB, model download, or general owner-media adapter here.
The existing per-project Ledger and Store remain authoritative.
"""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import tempfile
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict

from . import (execution, ingest, local_analysis, local_analysis_http,
               local_library, local_pipeline, pipeline_gateway,
               registered_editor, registered_render, review_draft,
               staged_executor)
from .pathguard import safe_path

RECEIPT = ".local-control-v1.json"
MAX_RECEIPT_BYTES = 8192
MAX_SOURCE_BYTES = 64 * 1024**2


class ControlReceipt(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")
    profile: Literal["synthetic-library-control-v1"]
    intake_receipt_sha256: execution.Digest
    model_dir: str
    language: Literal["ru", "en"]
    request: execution.Request


def _identity(project, model_dir, language, request):
    intent = project.receipt.binding.intent
    if (language not in ("ru", "en") or intent.source_size > MAX_SOURCE_BYTES
            or Path(project.receipt.filename).suffix.lower() != ".mp4"
            or not model_dir.is_absolute() or model_dir != model_dir.resolve()
            or not model_dir.is_dir()
            or model_dir.is_relative_to(project.directory.parent)
            or any(not safe_path(project.directory, p) or not p.is_dir()
                   for p in (project.intake, project.analysis, project.control, project.editor))):
        raise ValueError("isolated bounded synthetic project required")
    if (request.job_id != "pipeline-" + intent.stem
            or request.target_id != "local-desktop" or request.target_kind != "desktop"
            or request.plan_sha256 != local_analysis._digest([
                local_pipeline.PROFILE, project.receipt.binding.model_dump_json(), str(project.analysis)])
            or request.output_key != local_analysis._digest([
                local_pipeline.PROFILE, intent.stem, str(project.analysis)])):
        raise execution.Conflict("project pipeline request mismatch")
    return ControlReceipt(profile="synthetic-library-control-v1",
        intake_receipt_sha256=local_analysis._digest(project.receipt.model_dump(mode="json")),
        model_dir=str(model_dir), language=language, request=request)


def _control(project, model_dir, record):
    intent = project.receipt.binding.intent
    bound = local_pipeline.BoundPipeline(project.intake, project.analysis,
        project.control, model_dir, intent.stem, intent.source_sha256,
        record.language, record.request)
    control = local_analysis_http.FullControl(bound,
        project.control / "jobs.sqlite", project.editor)
    local_analysis_http.require(project.intake, True, control)
    return control


def _prepared(project, control, *, fresh=False):
    """Metadata preflight only; the worker/admission checks full bytes."""
    intent = project.receipt.binding.intent
    binding = ingest.SourceBinding(intent=ingest.SourceIntent(
        stem=intent.stem, source_sha256=intent.source_sha256,
        source_size=intent.source_size, target_id=registered_editor.TARGET,
        target_kind="desktop", mode="auto"), adapter_version="fixture-v1")
    if not ingest.verify_fixture_receipt(project.control, binding):
        raise ValueError("synthetic export source not provisioned")
    staged = project.control / "inputs" / binding.source_name
    worker = project.control / registered_render.CONTROL / "worker"
    if (not safe_path(project.control, staged) or not staged.is_file()
            or staged.stat().st_size != intent.source_size
            or not safe_path(project.control, worker) or not worker.is_dir()):
        raise ValueError("synthetic export workspace incomplete")
    db_path = project.editor / registered_editor.DB
    if (not db_path.is_file()
            or any(not safe_path(project.editor, p) or (p.exists() and not p.is_file())
                   for p in (db_path, *(db_path.with_name(db_path.name+s)
                                        for s in ("-journal", "-wal", "-shm"))))):
        raise ValueError("editor store unavailable")
    with closing(sqlite3.connect(db_path.as_uri()+"?mode=ro", uri=True, timeout=5)) as db:
        count = db.execute("SELECT COUNT(*) FROM editor_projects_v1").fetchone()[0]
        db.execute("SELECT revision FROM editor_revisions_v1 LIMIT 1").fetchone()
        if count > 1 or (fresh and count):
            raise execution.Conflict("unexpected editor project inventory")
    with local_analysis_http._ledger(control) as ledger:
        local_analysis_http._job(ledger, control)
        if fresh and ledger.conn.execute("SELECT COUNT(*) FROM execution_jobs_v1").fetchone()[0]:
            raise execution.Conflict("fresh synthetic control requires empty Ledger")
    return binding, staged


def _load(project, model_dir):
    path = project.control / RECEIPT
    if not os.path.lexists(path):
        raise HTTPException(404, "local project processing not provisioned")
    record = ControlReceipt.model_validate_json(
        review_draft._read(project.control, path, MAX_RECEIPT_BYTES))
    if record != _identity(project, model_dir, record.language, record.request):
        raise execution.Conflict("local control receipt identity changed")
    control = _control(project, model_dir, record)
    _prepared(project, control)
    return control


def recover(root: Path, enabled: bool, *, source_id: str, source_sha256: str,
            model_dir: Path):
    """Resolve exact source-scoped prepared control after restart.

    model_dir is trusted bootstrap configuration, never a request parameter.
    No process launch, model/large media hashing, or storage creation.
    """
    project = local_library.lookup(root, enabled, source_id=source_id,
                                   source_sha256=source_sha256)
    try:
        return _load(project, model_dir)
    except (OSError, ValueError, sqlite3.Error, execution.Conflict):
        raise HTTPException(409, "local project control unavailable or changed") from None


def seal(root: Path, enabled: bool, *, bound: local_pipeline.BoundPipeline):
    """Trusted synthetic bootstrap only: validate and publish exactly once.

    All project workspaces, model files, existing Ledger, editor Store and
    registered synthetic export source must already be prepared. No worker
    or HTTP request may call this to grant arbitrary upload execution.
    """
    if type(bound) is not local_pipeline.BoundPipeline:
        raise ValueError("trusted bound pipeline required")
    project = local_library.lookup(root, enabled, source_id=bound.source_id,
                                   source_sha256=bound.source_sha256)
    if (bound.root, bound.workspace, bound.control) != (
            project.intake, project.analysis, project.control):
        raise execution.Conflict("cross-project control binding")
    record = _identity(project, bound.model_dir, bound.language, bound.request)
    control = _control(project, bound.model_dir, record)
    if control.bound != bound:
        raise execution.Conflict("local pipeline binding changed")
    path = project.control / RECEIPT
    with staged_executor.fixture_lock(project.control):
        local_pipeline._verify(bound)
        if os.path.lexists(path):
            if _load(project, bound.model_dir) != control:
                raise execution.Conflict("local control already sealed differently")
            return control
        binding, staged = _prepared(project, control, fresh=True)
        local_pipeline._fresh(bound)
        digest, signature = pipeline_gateway._staged_file_identity(project.control, staged)
        if digest != binding.intent.source_sha256 or signature[2] != binding.intent.source_size:
            raise execution.Conflict("synthetic export source changed")
        raw = record.model_dump_json().encode("utf-8")
        if len(raw) > MAX_RECEIPT_BYTES or not safe_path(project.control, path):
            raise ValueError("control receipt unavailable")
        fd, name = tempfile.mkstemp(prefix=".control-", suffix=".tmp", dir=project.control)
        temp = Path(name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(raw)
                handle.flush()
                os.fchmod(handle.fileno(), 0o400)
                os.fsync(handle.fileno())
            os.link(temp, path, follow_symlinks=False)
            ingest.sync_directory(project.control)
        finally:
            temp.unlink(missing_ok=True)
        return _load(project, bound.model_dir)
