"""D4-C3a: validate prepared owner context and bind existing offline analysis.

No execution permission follows from binding. No HTTP, submit or worker
entrypoint, synthetic export receipt, or changes to legacy adapters.
"""
from pathlib import Path
import hashlib
import json
import math
import os

from . import (execution, local_library, local_pipeline, owner_context,
               owner_resource_policy as policy, owner_source_preflight,
               review_draft)
from .pathguard import safe_path


def bind_candidate(root: Path, *, source_id: str, source_sha256: str,
                   model_dir: Path, language: str = "ru", enabled: bool = False):
    if enabled is not True:
        raise ValueError("owner analysis candidate disabled")
    project = local_library.lookup(root, True, source_id=source_id,
                                   source_sha256=source_sha256)
    if any(not safe_path(project.directory, p) or not p.is_dir()
           for p in (project.analysis, project.control, project.editor)):
        raise ValueError("prepared owner context required")
    if os.path.lexists(project.control / ".local-control-v1.json"):
        raise ValueError("synthetic execution receipt not allowed")
    path = project.control / owner_context.RECEIPT
    record = json.loads(review_draft._read(project.control, path, 8192))
    fields = {"profile", "source_id", "source_sha256", "fps",
              "minimum_free_bytes", "config_sha256", "execution_enabled"}
    if (not isinstance(record, dict) or set(record) != fields
            or record["profile"] != policy.PROFILE
            or record["source_id"] != source_id
            or record["source_sha256"] != source_sha256
            or record["execution_enabled"] is not False):
        raise execution.Conflict("owner context receipt mismatch")
    if model_dir.is_relative_to(root) or root.is_relative_to(model_dir):
        raise ValueError("separate trusted installed model directory required")
    for workspace in (project.analysis, project.control):
        hashes = {name: hashlib.sha256(raw).hexdigest()
                  for name, raw in owner_context._configs(workspace / "config").items()}
        if hashes != record["config_sha256"]:
            raise execution.Conflict("owner configuration changed")
    checked = owner_source_preflight.inspect_source(root, enabled=True,
        source_id=source_id, source_sha256=source_sha256)
    if ((checked.source_id, checked.source_sha256) != (source_id, source_sha256)
            or type(record["fps"]) not in (int, float)
            or not math.isfinite(record["fps"])
            or checked.fps != record["fps"]
            or type(record["minimum_free_bytes"]) is not int
            or checked.budget.minimum_free_bytes != record["minimum_free_bytes"]):
        raise execution.Conflict("owner source resource identity changed")
    bound = local_pipeline.bind(project.intake, project.analysis, project.control,
        enabled=True, source_id=source_id, source_sha256=source_sha256,
        model_dir=model_dir, language=language)
    local_pipeline._fresh(bound)
    return bound
