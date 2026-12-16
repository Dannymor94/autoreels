"""C1: explicit full-pipeline proposal -> existing editor Store.

Trusted synthetic desktop only. The analysis workspace stays immutable;
the existing registered fixture acceptance and export adapters are reused
in a separate isolated editor workspace. No HTTP, real-media authority,
new planner or automatic candidate approval.
"""
import json
import os
from pathlib import Path
import shutil

from . import (accepted_editor, autocut_editor_bridge, execution, ingest,
               local_intake, local_pipeline, pipeline_gateway, review_draft,
               staged_executor)
from .pathguard import safe_path
from .plan_view import MAX_PLAN_BYTES


def _write(root, path, raw):
    if not safe_path(root, path):
        raise ValueError("editor staging path unavailable")
    with path.open("xb") as handle:
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())
    ingest.sync_directory(path.parent)


def accept(ledger, bound, store, editor_root: Path, *, artifact_sha256: str,
           label: str, inventory, verify, target_id: str = "ci-desktop"):
    """Select exactly one successful proposal; replay preserves current edits.

    Caller provisions a dedicated fresh synthetic workspace and trusted
    decoder validator. Existing fixture caps are unchanged. This is not a
    general imported-media editor/renderer authorization.
    """
    if (not editor_root.is_absolute() or editor_root != editor_root.resolve()
            or not editor_root.is_dir() or editor_root.parent != bound.root.parent
            or editor_root in (bound.root, bound.workspace, bound.control, bound.model_dir)):
        raise ValueError("separate trusted editor workspace required")
    if target_id not in ("ci-desktop", "registered-editor"):
        raise ValueError("unsupported synthetic editor target")
    with staged_executor.fixture_lock(bound.control):
        job = ledger.get(bound.request.job_id)
        if (job.request != bound.request or job.status != "success"
                or job.artifact_sha256 != artifact_sha256):
            raise execution.Conflict("analysis artifact is not current")
        snapshot = local_pipeline.result(ledger, bound)
        selection = review_draft.prepare_selection(bound.workspace, snapshot, (label,))
        receipt, original = local_intake.verified_source(bound.root, True,
            source_id=bound.source_id, source_sha256=bound.source_sha256)
        intent = ingest.SourceIntent(stem=bound.source_id, source_sha256=bound.source_sha256,
            source_size=receipt.binding.intent.source_size, target_id=target_id,
            target_kind="desktop", mode="auto")
        target = ingest.require_target(intent, inventory, target_id)
        if (target.platform != "synthetic" or target.adapter_version != "fixture-v1"
                or intent.source_size > 64 * 1024**2):
            raise ValueError("bounded synthetic editor target required")
        binding = ingest.SourceBinding(intent=intent, adapter_version="fixture-v1")
        approval = editor_root / ".local-proposal-acceptance.json"
        identity = {"schema": 1, "request": bound.request.model_dump(mode="json"),
                    "artifact_sha256": artifact_sha256, "label": label,
                    "selection_sha256": selection.sha256}
        stem = intent.stem
        if os.path.lexists(approval):
            record = json.loads(review_draft._read(editor_root, approval, 8192))
            if (not isinstance(record, dict) or set(record) != set(identity) | {"plan_sha256"}
                    or any(record[k] != v for k, v in identity.items())):
                raise execution.Conflict("editor already bound to another selection")
            if (review_draft.read_draft(editor_root, stem) != snapshot
                    or review_draft._read(editor_root, editor_root / "reviews" /
                        (stem + "_selected.txt"), review_draft.MAX_DRAFT_BYTES) != selection.text.encode("utf-8")):
                raise execution.Conflict("accepted selection changed")
            plan_sha = record["plan_sha256"]
        else:
            # The private HTTP fixture pre-provisions the existing Store
            # before accepting anything. No other workspace content is allowed.
            existing = set(p.name for p in editor_root.iterdir())
            if existing:
                from .registered_editor import DB
                dbs = store.conn.execute("PRAGMA database_list").fetchall()
                db = editor_root / DB
                if (existing != {DB} or not safe_path(editor_root, db) or not db.is_file()
                        or not any(name == "main" and Path(file) == db for _, name, file in dbs)
                        or store.conn.execute("SELECT COUNT(*) FROM editor_projects_v1").fetchone()[0]):
                    raise execution.Conflict("editor workspace not fresh; reconcile incomplete acceptance")
            for folder in ("config", "inputs", "incoming", "manifests", "transcripts", "cache", "reviews"):
                (editor_root / folder).mkdir(mode=0o700)
            source = bound.workspace / "inputs" / binding.source_name
            incoming = editor_root / "incoming" / binding.source_name
            if local_pipeline._file_digest(bound.workspace, source) != intent.source_sha256:
                raise execution.Conflict("analysis source changed")
            with source.open("rb") as src, incoming.open("xb") as dst:
                shutil.copyfileobj(src, dst, length=1024 * 1024)
                dst.flush()
                os.fsync(dst.fileno())
            if pipeline_gateway.register_fixture_source(editor_root, intent=intent,
                    inventory=inventory, workspace_target_id=target_id, verify=verify) != binding:
                raise execution.Conflict("editor source registration changed")
            work = bound.workspace
            files = [*sorted((work / "config").iterdir()),
                     work / "manifests" / (stem + ".json"),
                     work / "transcripts" / (stem + ".speechmap.json"),
                     work / "transcripts" / (stem + ".align.json"),
                     work / "transcripts" / (stem + ".prosody.json"),
                     work / "transcripts" / (stem + ".map.json"),
                     *sorted((work / "cache").glob("*.transcript.json")),
                     work / "reviews" / (stem + "_auto_m56.txt")]
            if len(list((work / "cache").glob("*.transcript.json"))) != 1:
                raise execution.Conflict("analysis transcript ambiguous")
            for path in files:
                limit = review_draft.MAX_DRAFT_BYTES if path.parent.name == "reviews" else review_draft.MAX_INPUT_BYTES
                _write(editor_root, editor_root / path.relative_to(work),
                       review_draft._read(work, path, limit))
            if (local_pipeline.result(ledger, bound) != snapshot
                    or review_draft.read_draft(editor_root, stem) != snapshot
                    or review_draft.prepare_selection(editor_root, snapshot, (label,)) != selection):
                raise execution.Conflict("staged editor selection changed")
            # Existing owner apply, no reranking, render or install.
            plan_sha = autocut_editor_bridge.prepare_selection_plan(editor_root,
                binding=binding, inventory=inventory, selection=selection)
            if local_pipeline.result(ledger, bound) != snapshot:
                raise execution.Conflict("analysis changed during acceptance")
            record = dict(identity, plan_sha256=plan_sha)
            _write(editor_root, approval, json.dumps(record, sort_keys=True,
                separators=(",", ":"), ensure_ascii=True).encode("ascii"))
        for suffix in (".speechmap.json", ".align.json", ".prosody.json"):
            name = stem + suffix
            if (review_draft._read(editor_root, editor_root / "transcripts" / name, review_draft.MAX_INPUT_BYTES)
                    != review_draft._read(bound.workspace, bound.workspace / "transcripts" / name, review_draft.MAX_INPUT_BYTES)):
                raise execution.Conflict("editor acoustic evidence changed")
        # The existing Store owns the only mutable editor revision head.
        # Exact replay imports the same immutable accepted bytes and returns
        # the current revision rather than resetting it.
        plan = editor_root / "reviews" / (stem + ".review.json")
        if review_draft._digest(review_draft._read(editor_root, plan, MAX_PLAN_BYTES)) != plan_sha:
            raise execution.Conflict("accepted plan changed")
        if local_pipeline.result(ledger, bound) != snapshot:
            raise execution.Conflict("analysis artifact changed")
        revision = accepted_editor.import_registered_plan(editor_root, store,
            project_id=autocut_editor_bridge.project_identity(binding, plan_sha),
            source_binding=binding, inventory=inventory, workspace_target_id=target_id,
            accepted_plan_sha256=plan_sha)
        return revision, binding, plan_sha
