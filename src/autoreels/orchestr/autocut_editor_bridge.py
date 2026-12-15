"""WORK-02: trusted offline acceptance of one generated Autocut candidate.

No HTTP, new planner, job store, real media, source transfer or provider.
Caller owns a fresh isolated synthetic workspace and a dedicated editor Store.
An interrupted apply leaves its files for inspection; never overwrite/retry.
This does not enable the fixed short registered HTTP renderer.
"""
import hashlib
from contextlib import nullcontext
import re
import json
from dataclasses import asdict
import os
from pathlib import Path

from autoreels.core.models import Manifest
from . import accepted_editor, editor_revisions, ingest, pipeline_gateway, review_draft, staged_executor
from .pathguard import safe_path
from .plan_view import MAX_PLAN_BYTES, project_plan

# Admission bounds for this first offline synthetic bridge, NOT production
# renderer limits or permission to enlarge the existing HTTP test contour.
from .autocut_policy import MAX_SOURCE_BYTES, MAX_CLIP_SECONDS


def project_identity(binding, plan_sha):
    identity = hashlib.sha256(b"autocut-editor-v1\0" +
        binding.model_dump_json().encode("utf-8") + b"\0" + plan_sha.encode("ascii")).hexdigest()
    return "autocut-" + identity[:56]


def prepare_selection_plan(root: Path, *, binding: ingest.SourceBinding, inventory,
                           selection: review_draft.DraftSelection) -> str:
    """Prepare exact candidate bytes offline; do not create an editor revision."""
    if not root.is_absolute() or not root.is_dir() or root != root.resolve():
        raise ValueError("canonical isolated workspace required")
    binding = ingest.SourceBinding.model_validate_json(binding.model_dump_json())
    intent = binding.intent
    target = ingest.require_target(intent, inventory, intent.target_id)
    if (target.kind != "desktop" or target.platform != "synthetic"
            or target.adapter_version != binding.adapter_version
            or intent.mode != "auto" or intent.source_size > MAX_SOURCE_BYTES):
        raise ValueError("bounded synthetic Autocut source required")
    if (type(selection) is not review_draft.DraftSelection
            or len(selection.labels) != 1
            or selection.snapshot.stem != intent.stem
            or selection.snapshot.recorded_source_id != "full:" + intent.source_sha256):
        raise ValueError("explicit source-bound single candidate required")

    source = root / "inputs" / binding.source_name
    chosen = root / "reviews" / (intent.stem + "_selected.txt")
    plan = root / "reviews" / (intent.stem + ".review.json")
    cache = root / "cache"
    with staged_executor.fixture_lock(root):
        if not ingest.verify_fixture_receipt(root, binding):
            raise ValueError("registered source binding unavailable")
        source_sha, signature = pipeline_gateway._staged_file_identity(root, source)
        if source_sha != intent.source_sha256 or signature[2] != intent.source_size:
            raise ValueError("registered source bytes changed")
        if (not safe_path(root, chosen) or not safe_path(root, plan)
                or not safe_path(root, cache) or not cache.is_dir()
                or os.path.lexists(chosen) or os.path.lexists(plan)):
            raise ValueError("acceptance workspace unavailable or already used")
        if review_draft.prepare_selection(root, selection.snapshot, selection.labels) != selection:
            raise ValueError("selection changed")
        # No overwrite; retain any failed or interrupted application for
        # explicit reconciliation. Existing CLI consumes the selected text.
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(chosen, flags, 0o600), "wb") as out:
            out.write(selection.text.encode("utf-8"))
            out.flush()
            os.fsync(out.fileno())
        ingest.sync_directory(chosen.parent)
        from autoreels import __main__ as cli
        from autoreels.core.media_input import restrict_bound_source
        scope = restrict_bound_source(source) if re.fullmatch(r"local-[0-9a-f]{32}", intent.stem) else nullcontext()
        with scope:
            if cli._blocks_do_apply(str(chosen), root=root, cache_dir=str(cache),
                                    labeler="owner", install=False, render=False) != 0:
                raise ValueError("Autocut selection application failed")
        if (review_draft.prepare_selection(root, selection.snapshot, selection.labels) != selection
                or review_draft._digest(review_draft._read(root, chosen, review_draft.MAX_DRAFT_BYTES)) != selection.sha256
                or pipeline_gateway._staged_file_identity(root, source) != (source_sha, signature)):
            raise ValueError("accepted source or draft changed")
        raw = review_draft._read(root, plan, MAX_PLAN_BYTES)
        manifest = Manifest.model_validate_json(raw)
        if (manifest.source != binding.source_name or manifest.source_path
                or manifest.source_hash_scheme != "full" or manifest.source_sha256 != source_sha
                or len(manifest.reels) != 1 or manifest.reels[0].id != "r01"
                or not manifest.reels[0].planned):
            raise ValueError("unsupported accepted Autocut plan")
        projected, _ = project_plan(raw, intent.stem, "r01")
        if not 0 < projected.planned_duration_s <= MAX_CLIP_SECONDS:
            raise ValueError("accepted synthetic clip exceeds admission bounds")
        plan_sha = hashlib.sha256(raw).hexdigest()
        return plan_sha


def proposal_identity(selection, plan_sha):
    raw = json.dumps({"selection": asdict(selection), "plan_sha256": plan_sha},
                     sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    return hashlib.sha256(raw).hexdigest()


def accept_selection(root: Path, store: editor_revisions.Store, *,
                     binding: ingest.SourceBinding, inventory,
                     selection: review_draft.DraftSelection) -> editor_revisions.Revision:
    """Trusted offline acceptance used by the existing non-HTTP integration."""
    plan_sha = prepare_selection_plan(root, binding=binding, inventory=inventory, selection=selection)
    return accepted_editor.import_registered_plan(root, store, project_id=project_identity(binding, plan_sha),
        source_binding=binding, inventory=inventory, workspace_target_id=binding.intent.target_id,
        accepted_plan_sha256=plan_sha)
