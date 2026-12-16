"""Trusted owner-profile source preflight, without provisioning or execution."""
from dataclasses import dataclass
from fractions import Fraction
import json
from pathlib import Path
import re
import shutil
import subprocess

from autoreels.core.media_input import restricted_input
from . import local_library, local_intake, owner_resource_policy as policy


@dataclass(frozen=True)
class CheckedSource:
    source_id: str
    source_sha256: str
    fps: float
    budget: policy.Budget


def _rate(value):
    if type(value) is not str or not re.fullmatch(r"[0-9]{1,10}/[0-9]{1,10}", value):
        raise ValueError("invalid frame rate")
    try:
        rate = Fraction(value)
    except ZeroDivisionError:
        raise ValueError("unknown frame rate") from None
    if not 0 < rate <= policy.MAX_FPS:
        raise ValueError("unsupported frame rate")
    return rate


def inspect_metadata(raw, receipt, free_bytes):
    if len(raw) > 32768:
        raise ValueError("oversized probe metadata")
    data = json.loads(raw)
    streams = data["streams"]
    if len(streams) != 2 or {s.get("codec_type") for s in streams} != {"video", "audio"}:
        raise ValueError("one video and one audio stream required")
    video = next(s for s in streams if s["codec_type"] == "video")
    audio = next(s for s in streams if s["codec_type"] == "audio")
    if audio.get("codec_name") != "aac" or video.get("disposition", {}).get("attached_pic") != 0:
        raise ValueError("unsupported audio or attached picture")
    fmt = data["format"]
    if "mov" not in fmt["format_name"].split(","):
        raise ValueError("unsupported container")
    duration = float(fmt["duration"])
    if (video["width"], video["height"], video["codec_name"]) != (
            receipt.width, receipt.height, receipt.codec) or abs(duration - receipt.duration_s) > 0.1:
        raise ValueError("source metadata changed")
    fps = float(max(_rate(video["avg_frame_rate"]), _rate(video["r_frame_rate"])))
    return fps, policy.budget(source_bytes=receipt.binding.intent.source_size,
        duration_seconds=duration, width=video["width"], height=video["height"],
        fps=fps, codec=video["codec_name"], container="mov", free_bytes=free_bytes)


def inspect_source(root: Path, *, source_id: str, source_sha256: str,
                   enabled: bool = False) -> CheckedSource:
    if enabled is not True:
        raise ValueError("owner preflight disabled")
    project, source = local_library.verified_source(root, True,
        source_id=source_id, source_sha256=source_sha256)
    receipt = project.receipt
    if Path(receipt.filename).suffix.lower() != ".mp4" or local_intake._format(source) != "mov":
        raise ValueError("owner profile requires MP4")
    if receipt.binding.intent.source_size > policy.MAX_SOURCE_BYTES:
        raise ValueError("source too large")
    probe, _ = local_intake._tools()
    # Fixed restricted input; no browser supplied path, flags or executable.
    result = subprocess.run([probe, "-v", "error", *restricted_input(source, "mov"),
        "-show_entries", "stream=codec_type,codec_name,width,height,avg_frame_rate,r_frame_rate:stream_disposition=attached_pic:format=format_name,duration",
        "-of", "json"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, timeout=30, check=True)
    fps, budget = inspect_metadata(result.stdout, receipt, shutil.disk_usage(project.directory).free)
    current, _ = local_library.verified_source(root, True,
        source_id=source_id, source_sha256=source_sha256)
    if current != project:
        raise ValueError("source changed during probe")
    return CheckedSource(source_id, source_sha256, fps, budget)
