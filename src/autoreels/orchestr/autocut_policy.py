"""Bounded v1 policy for the explicit generated single-clip Autocut pilot only."""
import hashlib
import json

STEM = "v"  # fixed generated fixture; not a user-selected path or live identity
MAX_SOURCE_BYTES = 128 * 1024 * 1024
MAX_CLIP_SECONDS = 60
MAX_ARTIFACT_BYTES = 64 * 1024 * 1024
MAX_RENDER_SECONDS = 60


def fingerprint():
    raw = json.dumps({"policy": "autocut-v1", "stem": STEM, "clips": 1,
        "max_source_bytes": MAX_SOURCE_BYTES, "max_clip_seconds": MAX_CLIP_SECONDS,
        "max_artifact_bytes": MAX_ARTIFACT_BYTES, "max_render_seconds": MAX_RENDER_SECONDS,
        "size": [360, 640], "codecs": ["h264", "aac"]},
        sort_keys=True, separators=(",", ":")).encode("ascii")
    return hashlib.sha256(raw).hexdigest()


def require_render_plan(root):
    return _require_plan(root, STEM, MAX_SOURCE_BYTES)


def require_local_render_plan(root, stem):
    import re
    if not re.fullmatch(r"local-[0-9a-f]{32}", stem):
        raise ValueError("invalid generated local source ID")
    return _require_plan(root, stem, 64*1024**2)


def local_fingerprint(stem):
    return hashlib.sha256(("local-pipeline-v1:"+stem+":"+fingerprint()+":64MiB:restricted-input-v1").encode("ascii")).hexdigest()


def _require_plan(root, stem, source_limit):
    """Check the narrow generated export route before the CLI projects words.

    No client path/argv or general render authorization: the worker already
    owns a supervised, exact frozen Ledger request for this isolated root.
    """
    from . import ingest, pipeline_gateway, review_draft
    from .plan_view import MAX_PLAN_BYTES, project_plan
    from autoreels.core.models import Manifest

    if not root.is_absolute() or not root.is_dir() or root!=root.resolve():
        raise ValueError("canonical generated export required")
    receipt = root / ".ui-source-bindings-v1" / (stem + ".json")
    binding = ingest.SourceBinding.model_validate_json(review_draft._read(root,receipt,4096))
    intent = binding.intent
    if (intent.stem!=stem or intent.target_id!="registered-editor"
            or intent.target_kind!="desktop" or intent.mode!="auto"
            or binding.adapter_version!="fixture-v1" or intent.source_size>source_limit
            or not ingest.verify_fixture_receipt(root,binding)):
        raise ValueError("invalid generated Autocut receipt")
    source_sha, signature = pipeline_gateway._staged_file_identity(root,root/"inputs"/binding.source_name)
    if source_sha!=intent.source_sha256 or signature[2]!=intent.source_size:
        raise ValueError("generated Autocut source changed")
    raw=review_draft._read(root,root/"reviews"/(stem+".review.json"),MAX_PLAN_BYTES)
    manifest=Manifest.model_validate_json(raw)
    if (manifest.source!=binding.source_name or manifest.source_path
            or manifest.source_hash_scheme!="full" or manifest.source_sha256!=source_sha
            or len(manifest.reels)!=1 or manifest.reels[0].id!="r01"
            or not manifest.reels[0].planned):
        raise ValueError("invalid generated Autocut plan")
    projected,_=project_plan(raw,stem,"r01")
    if not 0<projected.planned_duration_s<=MAX_CLIP_SECONDS:
        raise ValueError("generated Autocut duration out of bounds")
