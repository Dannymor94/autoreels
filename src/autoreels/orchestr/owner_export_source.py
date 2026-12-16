"""D4-C3b: stage a verified owner source for a future export adapter.

No job submission, render, HTTP or synthetic receipt. Trusted caller only.
An incomplete stage is retained; no implicit retry or deletion.
"""
import hashlib
import json
import os
from pathlib import Path
import tempfile

from . import (execution, ingest, local_library, owner_context,
               owner_resource_policy as policy, owner_source_preflight,
               pipeline_gateway, review_draft, staged_executor)
from .pathguard import safe_path

RECEIPT = ".owner-export-source-v1.json"


def stage(root: Path, *, source_id: str, source_sha256: str,
          enabled: bool = False):
    if enabled is not True:
        raise ValueError("owner export staging disabled")
    project = local_library.lookup(root, True, source_id=source_id,
                                   source_sha256=source_sha256)
    if not safe_path(project.directory, project.control) or not project.control.is_dir():
        raise ValueError("prepared owner control required")
    with staged_executor.fixture_lock(project.control):
        record = json.loads(review_draft._read(project.control,
            project.control / owner_context.RECEIPT, 8192))
        if (record.get("profile") != policy.PROFILE
                or record.get("source_id") != source_id
                or record.get("source_sha256") != source_sha256
                or record.get("execution_enabled") is not False
                or os.path.lexists(project.control / ".local-control-v1.json")
                or os.path.lexists(project.control / ".ui-source-bindings-v1")):
            raise execution.Conflict("owner context mismatch")
        checked = owner_source_preflight.inspect_source(root, enabled=True,
            source_id=source_id, source_sha256=source_sha256)
        if ((checked.source_id, checked.source_sha256) != (source_id, source_sha256)
                or checked.fps != record.get("fps")
                or checked.budget.minimum_free_bytes != record.get("minimum_free_bytes")):
            raise execution.Conflict("owner preflight mismatch")
        current, original = local_library.verified_source(root, True,
            source_id=source_id, source_sha256=source_sha256)
        if current != project:
            raise execution.Conflict("owner source changed")
        intent = project.receipt.binding.intent
        if intent.stem != source_id or intent.source_sha256 != source_sha256:
            raise execution.Conflict("owner source identity mismatch")
        folder = project.control / "inputs"
        destination = folder / (intent.stem + ".mp4")
        receipt = project.control / RECEIPT
        if (not safe_path(project.control, destination)
                or not safe_path(project.control, receipt)
                or os.path.lexists(folder) or os.path.lexists(receipt)):
            raise execution.Conflict("existing or interrupted export staging retained")
        folder.mkdir(mode=0o700)
        ingest.sync_directory(project.control)
        fd, name = tempfile.mkstemp(prefix=".owner-source-", dir=folder)
        temp = Path(name)
        try:
            digest = hashlib.sha256()
            count = 0
            with os.fdopen(fd, "wb") as out, original.open("rb") as src:
                for block in iter(lambda: src.read(1024 * 1024), b""):
                    count += len(block)
                    if count > intent.source_size:
                        raise ValueError("source size changed")
                    digest.update(block)
                    out.write(block)
                if count != intent.source_size or digest.hexdigest() != source_sha256:
                    raise ValueError("source bytes changed")
                out.flush()
                os.fchmod(out.fileno(), 0o400)
                os.fsync(out.fileno())
            if local_library.verified_source(root, True, source_id=source_id,
                    source_sha256=source_sha256)[0] != project:
                raise execution.Conflict("source changed during staging")
            os.link(temp, destination, follow_symlinks=False)
            ingest.sync_directory(folder)
            actual, signature = pipeline_gateway._staged_file_identity(project.control, destination)
            if actual != source_sha256 or signature[2] != count:
                raise execution.Conflict("staged source mismatch")
        finally:
            temp.unlink(missing_ok=True)
        binding = {"profile": policy.PROFILE, "source_id": source_id,
                   "source_sha256": source_sha256, "size_bytes": count,
                   "execution_enabled": False}
        fd, name = tempfile.mkstemp(prefix=".owner-export-", dir=project.control)
        temp = Path(name)
        try:
            with os.fdopen(fd, "wb") as out:
                out.write(json.dumps(binding, sort_keys=True).encode())
                out.flush()
                os.fchmod(out.fileno(), 0o400)
                os.fsync(out.fileno())
            os.link(temp, receipt, follow_symlinks=False)
            ingest.sync_directory(project.control)
        finally:
            temp.unlink(missing_ok=True)
        return binding
