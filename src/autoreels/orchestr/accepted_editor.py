"""INT-05A: internal editor admission from an explicitly accepted registered plan.

Trusted isolated synthetic workspace only; caller owns a dedicated editor
Store. No HTTP, migration of live data, media transfer, render or publish.
The existing Store is the sole editor revision history. The accepted CLI
review file is an immutable starting snapshot, not an editable second head.
"""
from dataclasses import dataclass
from pathlib import Path
import re

from autoreels.core.models import Manifest
from . import editor_revisions, ingest, pipeline_gateway, render_targets, staged_executor
from .plan_view import MAX_PLAN_BYTES, ClipPlanView, project_plan


def import_registered_plan(
    root: Path, store: editor_revisions.Store, *, project_id: str,
    source_binding: ingest.SourceBinding, inventory: render_targets.RenderInventory,
    workspace_target_id: str, accepted_plan_sha256: str,
) -> editor_revisions.Revision:
    """Import exact accepted bytes once; exact replay returns current revision.

    Do not copy a base Manifest over a review, regenerate the plan, or
    materialize later editor changes into the CLI review file. A later
    export adapter must bind the current editor revision explicitly.
    """
    if not root.is_absolute() or not root.is_dir() or root != root.resolve():
        raise ValueError("canonical isolated workspace required")
    if not isinstance(accepted_plan_sha256, str) or not re.fullmatch(
            r"[0-9a-f]{64}", accepted_plan_sha256):
        raise ValueError("explicit accepted plan digest required")
    binding = ingest.SourceBinding.model_validate_json(source_binding.model_dump_json())
    target = ingest.require_target(binding.intent, inventory, workspace_target_id)
    if (target.kind != "desktop" or target.platform != "synthetic"
            or target.adapter_version != binding.adapter_version):
        raise ValueError("registered synthetic desktop unavailable")
    with staged_executor.fixture_lock(root):
        if not ingest.verify_fixture_receipt(root, binding):
            raise ValueError("registered source binding unavailable")
        source = root / "inputs" / binding.source_name
        source_sha, signature = pipeline_gateway._staged_file_identity(root, source)
        if source_sha != binding.intent.source_sha256 or signature[2] != binding.intent.source_size:
            raise ValueError("registered source bytes changed")
        plan = root / "reviews" / (binding.intent.stem + ".review.json")
        # Existing bounded reader checks safe path, regular file and stable
        # identity before/after reading. Reuse it rather than add a reader.
        from .review_draft import _read, _digest
        raw = _read(root, plan, MAX_PLAN_BYTES)
        if _digest(raw) != accepted_plan_sha256:
            raise ValueError("accepted plan changed")
        manifest = Manifest.model_validate_json(raw)
        if (manifest.source != binding.source_name or manifest.source_path
                or manifest.source_hash_scheme != "full"
                or manifest.source_sha256 != binding.intent.source_sha256
                or not manifest.reels):
            raise ValueError("accepted plan source mismatch or no clips")
        if pipeline_gateway._staged_file_identity(root, source) != (source_sha, signature):
            raise ValueError("registered source bytes changed")
        if not ingest.verify_fixture_receipt(root, binding):
            raise ValueError("registered source binding unavailable")
        if _read(root, plan, MAX_PLAN_BYTES) != raw:
            raise ValueError("accepted plan changed")
        return store.import_initial(project_id, raw, expected_sha256=accepted_plan_sha256)


@dataclass(frozen=True)
class EditorProjection:
    project_id: str
    revision: int
    plan_sha256: str
    clip_uid: str
    plan: ClipPlanView
    word_indices: tuple[int, ...]


def project_current(store: editor_revisions.Store, *, project_id: str,
                    clip_uid: str, expected_revision: int,
                    expected_plan_sha256: str) -> EditorProjection:
    """Read the exact current editor revision, not the original CLI file.

    Repeated playback occurrences share the same underlying subtitle index.
    The existing correction CAS remains authoritative for any later write.
    """
    rev = store.current(project_id)
    if rev.number != expected_revision or rev.plan_sha256 != expected_plan_sha256:
        raise editor_revisions.Conflict("stale editor projection")
    aliases = [alias for alias, uid in rev.clip_uids if uid == clip_uid]
    if len(aliases) != 1:
        raise editor_revisions.Conflict("unknown or ambiguous clip UID")
    manifest = rev.manifest()
    stem = Path(manifest.source).stem
    if (manifest.source_hash_scheme != "full" or manifest.source_path
            or manifest.source != stem + ".mp4"
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", stem)):
        raise ValueError("unsupported registered editor source")
    plan, indices = project_plan(rev.plan_bytes, stem, aliases[0])
    if plan.revision_sha256 != rev.plan_sha256 or len(plan.words) != len(indices):
        raise editor_revisions.Conflict("editor projection identity mismatch")
    return EditorProjection(project_id, rev.number, rev.plan_sha256, clip_uid, plan, indices)
