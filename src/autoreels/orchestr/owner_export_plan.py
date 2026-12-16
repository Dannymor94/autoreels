"""Owner candidate export snapshot. No execution or job admission."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile

from . import (accepted_editor, autocut_policy, editor_revisions, execution,
               ingest, local_library, owner_context, owner_export_source,
               owner_resource_policy as policy, pipeline_gateway,
               registered_editor, review_draft, staged_executor)
from .pathguard import safe_path
from .plan_view import MAX_PLAN_BYTES

RECEIPT = ".owner-export-plan-v1.json"


def _publish(folder, path, raw):
    fd, name = tempfile.mkstemp(prefix=".owner-plan-", dir=folder)
    temp = Path(name)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(raw)
            out.flush()
            os.fchmod(out.fileno(), 0o400)
            os.fsync(out.fileno())
        os.link(temp, path, follow_symlinks=False)
        ingest.sync_directory(folder)
    finally:
        temp.unlink(missing_ok=True)


def freeze(root: Path, *, source_id: str, source_sha256: str,
           expected_revision: int, expected_plan_sha256: str,
           clip_uid: str, enabled: bool = False):
    if enabled is not True:
        raise ValueError("owner export plan disabled")
    project, _ = local_library.verified_source(root, True,
        source_id=source_id, source_sha256=source_sha256)
    control, editor = project.control, project.editor
    if any(not safe_path(project.directory, p) or not p.is_dir()
           for p in (control, editor)):
        raise ValueError("prepared owner context required")
    with staged_executor.fixture_lock(control), staged_executor.fixture_lock(editor):
        intent = project.receipt.binding.intent
        expected = dict(profile=policy.PROFILE, source_id=source_id,
            source_sha256=source_sha256, size_bytes=intent.source_size,
            execution_enabled=False)
        binding = json.loads(review_draft._read(control, control/owner_export_source.RECEIPT,8192))
        if (binding != expected or binding.get("execution_enabled") is not False
                or type(binding.get("size_bytes")) is not int
                or os.path.lexists(control/".local-control-v1.json")
                or os.path.lexists(control/".ui-source-bindings-v1")):
            raise execution.Conflict("owner export source receipt mismatch")
        context = json.loads(review_draft._read(control, control/owner_context.RECEIPT,8192))
        if (context.get("profile") != policy.PROFILE
                or context.get("source_id") != source_id
                or context.get("source_sha256") != source_sha256
                or context.get("execution_enabled") is not False):
            raise execution.Conflict("owner context mismatch")
        hashes = {name: hashlib.sha256(raw).hexdigest()
                  for name,raw in owner_context._configs(control/"config").items()}
        if hashes != context.get("config_sha256"):
            raise execution.Conflict("owner export configuration changed")
        source = control/"inputs"/(source_id+".mp4")
        identity = pipeline_gateway._staged_file_identity(control,source)
        if identity[0] != source_sha256 or identity[1][2] != intent.source_size:
            raise execution.Conflict("owner export source changed")
        db = editor/registered_editor.DB
        if not db.is_file() or any(not safe_path(editor,p) or
                (p.exists() and not p.is_file()) for p in
                (db, *(db.with_name(db.name+s) for s in ("-journal","-wal","-shm")))):
            raise ValueError("owner editor Store unavailable")
        with closing(sqlite3.connect(db.as_uri()+"?mode=ro",uri=True,timeout=5)) as conn:
            store = editor_revisions.Store(conn,initialize=False)
            # One source-scoped project per Store, never a browser-selected ID.
            rows = conn.execute("SELECT project_id FROM editor_projects_v1 LIMIT 2").fetchall()
            if len(rows) != 1:
                raise execution.Conflict("exactly one editor project required")
            project_id = rows[0][0]
            projection = accepted_editor.project_current(store,project_id=project_id,
                clip_uid=clip_uid,expected_revision=expected_revision,
                expected_plan_sha256=expected_plan_sha256)
            rev = store.current(project_id)
            manifest = rev.manifest()
            if (rev.number != expected_revision or rev.plan_sha256 != expected_plan_sha256
                    or manifest.source != source_id+".mp4" or manifest.source_path
                    or manifest.source_hash_scheme != "full"
                    or manifest.source_sha256 != source_sha256
                    or len(manifest.reels) != 1 or manifest.reels[0].id != "r01"
                    or not 0 < projection.plan.planned_duration_s <= autocut_policy.MAX_CLIP_SECONDS
                    or len(rev.plan_bytes)>MAX_PLAN_BYTES
                    or hashlib.sha256(rev.plan_bytes).hexdigest()!=expected_plan_sha256):
                raise execution.Conflict("unsupported or stale owner export plan")
            folder=control/"reviews"
            path=folder/(source_id+".review.json")
            receipt=control/RECEIPT
            if (not safe_path(control,path) or not safe_path(control,receipt)
                    or os.path.lexists(folder) or os.path.lexists(receipt)):
                raise execution.Conflict("existing or interrupted export plan retained")
            if pipeline_gateway._staged_file_identity(control,source)!=identity:
                raise execution.Conflict("owner export source changed")
            folder.mkdir(mode=0o700)
            ingest.sync_directory(control)
            _publish(folder,path,rev.plan_bytes)
            record=dict(profile=policy.PROFILE,source_id=source_id,
                source_sha256=source_sha256,project_id=project_id,
                revision=rev.number,plan_sha256=rev.plan_sha256,clip_uid=clip_uid,
                config_sha256=hashes,execution_enabled=False)
            _publish(control,receipt,json.dumps(record,sort_keys=True).encode())
            return record
