"""Prepare an isolated owner candidate context, never authorize execution.

Trusted caller only. No HTTP, fixture receipt, worker, or automatic retry.
An interrupted preparation is retained and cannot be mistaken for success.
"""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3

from . import (editor_revisions, execution, ingest, local_library,
               owner_source_preflight, owner_resource_policy, registered_editor,
               staged_executor)
from .pathguard import safe_path

RECEIPT = ".owner-context-v1.json"
MAX_CONFIG_BYTES = 1024 * 1024


def _configs(template):
    if not template.is_absolute() or template != template.resolve() or not template.is_dir():
        raise ValueError("canonical trusted configuration required")
    files = sorted(template.iterdir())
    if not 2 <= len(files) <= 16 or not {"render.yaml", "r0.yaml"} <= {p.name for p in files}:
        raise ValueError("incomplete configuration")
    result = {}
    for path in files:
        if path.suffix != ".yaml" or not safe_path(template, path) or not path.is_file():
            raise ValueError("invalid configuration entry")
        with path.open("rb") as handle:
            raw = handle.read(MAX_CONFIG_BYTES + 1)
        if not 0 < len(raw) <= MAX_CONFIG_BYTES:
            raise ValueError("invalid configuration size")
        result[path.name] = raw
    return result


def prepare(root: Path, *, source_id: str, source_sha256: str,
            template: Path, enabled: bool = False):
    if enabled is not True:
        raise ValueError("owner context preparation disabled")
    project = local_library.lookup(root, True, source_id=source_id,
                                   source_sha256=source_sha256)
    if template.is_relative_to(project.directory) or project.directory.is_relative_to(template):
        raise ValueError("separate trusted configuration required")
    configs = _configs(template)
    # Lock the existing intake directory without modifying the original.
    with staged_executor.fixture_lock(project.intake):
        checked = owner_source_preflight.inspect_source(root, enabled=True,
            source_id=source_id, source_sha256=source_sha256)
        if (checked.source_id, checked.source_sha256) != (source_id, source_sha256):
            raise execution.Conflict("preflight source mismatch")
        if any(os.path.lexists(p) for p in (project.analysis, project.control, project.editor)):
            raise execution.Conflict("existing or interrupted context retained")
        for path in (project.analysis, project.control, project.editor):
            if not safe_path(project.directory, path):
                raise ValueError("unsafe context path")
            path.mkdir(mode=0o700)
        for workspace in (project.analysis, project.control):
            folder = workspace / "config"
            folder.mkdir(mode=0o700)
            for name, raw in configs.items():
                with (folder / name).open("xb") as handle:
                    handle.write(raw)
                    handle.flush()
                    os.fsync(handle.fileno())
            ingest.sync_directory(folder)
        with closing(sqlite3.connect(project.control / "jobs.sqlite")) as db:
            execution.Ledger(db)
        with closing(sqlite3.connect(project.editor / registered_editor.DB)) as db:
            editor_revisions.Store(db)
        for path in (project.analysis, project.control, project.editor, project.directory):
            ingest.sync_directory(path)
        # A distinct receipt is deliberately not recognized by the synthetic worker.
        record = {"profile": owner_resource_policy.PROFILE,
                  "source_id": source_id, "source_sha256": source_sha256,
                  "fps": checked.fps,
                  "minimum_free_bytes": checked.budget.minimum_free_bytes,
                  "config_sha256": {name: hashlib.sha256(raw).hexdigest()
                                    for name, raw in configs.items()},
                  "execution_enabled": False}
        path = project.control / RECEIPT
        import tempfile
        fd, name = tempfile.mkstemp(prefix=".owner-context-", dir=project.control)
        temp = Path(name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(json.dumps(record, sort_keys=True).encode())
                handle.flush()
                os.fchmod(handle.fileno(), 0o400)
                os.fsync(handle.fileno())
            os.link(temp, path, follow_symlinks=False)
            ingest.sync_directory(project.control)
        finally:
            temp.unlink(missing_ok=True)
        return record
