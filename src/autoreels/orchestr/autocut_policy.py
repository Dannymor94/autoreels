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
