"""INT-05A: internal editor admission from an explicitly accepted registered plan.

Trusted isolated synthetic workspace only; caller owns a dedicated editor
Store. No HTTP, migration of live data, media transfer, render or publish.
The existing Store is the sole editor revision history. The accepted CLI
review file is an immutable starting snapshot, not an editable second head.
"""
from dataclasses import dataclass
import os
import tempfile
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


@dataclass(frozen=True)
class PreparedEditorExport:
    project_id: str
    revision: int
    plan_sha256: str
    clip_uid: str
    bound: staged_executor.BoundStaged


def prepare_registered_export(
    editor_root: Path, workspace: Path, store: editor_revisions.Store, *,
    project_id: str, source_binding: ingest.SourceBinding,
    inventory: render_targets.RenderInventory, workspace_target_id: str,
    initial_plan_sha256: str, expected_revision: int, expected_plan_sha256: str,
    clip_uid: str, job_id: str, gate: str,
) -> PreparedEditorExport:
    """Freeze an explicitly selected current revision into a separate fixture.

    Both workspaces must already hold the same registered synthetic source.
    No media transfer, automatic import of a new editor project, asset copy,
    job submission or launch. New edits after the snapshot do not replace the
    frozen bytes. The executor binds the entire exact plan and selected clip.
    The revision number is provenance; byte-identical revisions can have the
    same plan digest. The trusted caller assigns a distinct export job ID.
    """
    for root in (editor_root, workspace):
        if not root.is_absolute() or not root.is_dir() or root != root.resolve():
            raise ValueError("canonical isolated workspace required")
    if (workspace == editor_root or workspace.is_relative_to(editor_root)
            or editor_root.is_relative_to(workspace)):
        raise ValueError("separate isolated export workspace required")
    if not store.has_project(project_id):
        raise editor_revisions.Conflict("unknown editor project")
    # Exact replay of admission validates the original immutable plan, source
    # and receipt without replacing the existing editor head.
    rev = import_registered_plan(editor_root, store, project_id=project_id,
        source_binding=source_binding, inventory=inventory,
        workspace_target_id=workspace_target_id,
        accepted_plan_sha256=initial_plan_sha256)
    if rev.number != expected_revision or rev.plan_sha256 != expected_plan_sha256:
        raise editor_revisions.Conflict("stale export revision")
    aliases = [alias for alias, uid in rev.clip_uids if uid == clip_uid]
    if len(aliases) != 1:
        raise editor_revisions.Conflict("unknown or ambiguous clip UID")
    clip = aliases[0]
    binding = ingest.SourceBinding.model_validate_json(source_binding.model_dump_json())
    manifest = rev.manifest()
    if (manifest.source != binding.source_name or manifest.source_path
            or manifest.source_hash_scheme != "full"
            or manifest.source_sha256 != binding.intent.source_sha256
            or sum(r.id == clip for r in manifest.reels) != 1):
        raise ValueError("editor export source or clip mismatch")
    from .pathguard import safe_path
    from .review_draft import _read, _digest
    from .execution import Request
    # Validate public-facing selector syntax before any stage publication.
    if not re.fullmatch(r"ui-[a-z0-9-]{1,60}", gate):
        raise ValueError("invalid export gate")
    Request(job_id=job_id, target_id=binding.intent.target_id, target_kind="desktop",
            plan_sha256=rev.plan_sha256, config_sha256="0"*64, output_key="0"*64)
    with staged_executor.fixture_lock(workspace):
        if not ingest.verify_fixture_receipt(workspace, binding):
            raise ValueError("export source binding unavailable")
        source_sha, signature = pipeline_gateway._staged_file_identity(
            workspace, workspace / "inputs" / binding.source_name)
        if source_sha != binding.intent.source_sha256 or signature[2] != binding.intent.source_size:
            raise ValueError("export source bytes changed")
        plan = workspace / "reviews" / (binding.intent.stem + ".review.json")
        if (not safe_path(workspace, plan) or not plan.parent.is_dir()
                or len(rev.plan_bytes) > MAX_PLAN_BYTES):
            raise ValueError("export plan unavailable")
        if _digest(rev.plan_bytes) != rev.plan_sha256:
            raise editor_revisions.Conflict("editor revision bytes changed")
        if os.path.lexists(plan):
            if _read(workspace, plan, MAX_PLAN_BYTES) != rev.plan_bytes:
                raise editor_revisions.Conflict("export workspace already bound to another plan")
        else:
            # Never overwrite a stage or the original accepted file. A failed
            # bind retains the stage for explicit reconciliation.
            fd, name = tempfile.mkstemp(prefix=".editor-export-", suffix=".tmp", dir=plan.parent)
            temp = Path(name)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(rev.plan_bytes)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.link(temp, plan, follow_symlinks=False)
            finally:
                temp.unlink(missing_ok=True)
        ingest.sync_directory(plan.parent)
        bound = staged_executor.bind_registered_fixture(workspace,
            source_binding=binding, inventory=inventory,
            workspace_target_id=workspace_target_id,
            accepted_plan_sha256=rev.plan_sha256, job_id=job_id, clip=clip, gate=gate)
        return PreparedEditorExport(project_id, rev.number, rev.plan_sha256, clip_uid, bound)


@dataclass(frozen=True)
class PreparedEditorBatch:
    project_id: str
    revision: int
    plan_sha256: str
    items: tuple[PreparedEditorExport, ...]

    @property
    def bounds(self) -> tuple[staged_executor.BoundStaged, ...]:
        return tuple(item.bound for item in self.items)


def prepare_registered_batch(
    editor_root: Path, workspace: Path, store: editor_revisions.Store, *,
    project_id: str, source_binding: ingest.SourceBinding,
    inventory: render_targets.RenderInventory, workspace_target_id: str,
    initial_plan_sha256: str, expected_revision: int, expected_plan_sha256: str,
    selections: tuple[tuple[str, str, str], ...],
) -> PreparedEditorBatch:
    """Trusted internal batch snapshot; selections are (clip UID, job ID, gate).

    The coordinator, not the browser, chooses job IDs and output gates.
    Validate every selection before freezing; never submit a partial batch.
    The existing atomic Ledger admission is the only reservation commit.
    Failed preparation may retain immutable staging bytes for reconciliation.
    Later editor changes cannot replace the frozen batch snapshot.
    """
    from .execution import Request
    if (type(selections) is not tuple or not 2 <= len(selections) <= 16
            or any(type(s) is not tuple or len(s)!=3
                   or any(type(x) is not str for x in s) for s in selections)):
        raise ValueError("batch requires 2–16 typed selections")
    uids, jobs, gates = zip(*selections)
    if any(len(set(values))!=len(selections) for values in (uids,jobs,gates)):
        raise ValueError("duplicate batch identity")
    head=store.current(project_id)
    if head.number!=expected_revision or head.plan_sha256!=expected_plan_sha256:
        raise editor_revisions.Conflict("stale batch revision")
    known={uid:alias for alias,uid in head.clip_uids}
    if any(uid not in known for uid in uids):
        raise editor_revisions.Conflict("unknown batch clip UID")
    for uid,job,gate in selections:
        if not re.fullmatch(r"ui-[a-z0-9-]{1,60}",gate):
            raise ValueError("invalid batch gate")
        Request(job_id=job,target_id=workspace_target_id,target_kind="desktop",
            plan_sha256=expected_plan_sha256,config_sha256="0"*64,output_key="0"*64)
        view=project_plan(head.plan_bytes,source_binding.intent.stem,known[uid])[0]
        if view.revision_sha256!=expected_plan_sha256 or view.planned_duration_s<=0:
            raise ValueError("invalid batch clip")
    # Freeze using the existing single-clip admission path exactly once.
    # This repeats the current-revision check after all preliminary reads.
    first=prepare_registered_export(editor_root,workspace,store,project_id=project_id,
        source_binding=source_binding,inventory=inventory,workspace_target_id=workspace_target_id,
        initial_plan_sha256=initial_plan_sha256,expected_revision=expected_revision,
        expected_plan_sha256=expected_plan_sha256,clip_uid=uids[0],job_id=jobs[0],gate=gates[0])
    items=[first]
    with staged_executor.fixture_lock(workspace):
        for uid,job,gate in selections[1:]:
            bound=staged_executor.bind_registered_fixture(workspace,source_binding=source_binding,
                inventory=inventory,workspace_target_id=workspace_target_id,
                accepted_plan_sha256=expected_plan_sha256,job_id=job,clip=known[uid],gate=gate)
            items.append(PreparedEditorExport(project_id,expected_revision,expected_plan_sha256,uid,bound))
    return PreparedEditorBatch(project_id,expected_revision,expected_plan_sha256,tuple(items))
