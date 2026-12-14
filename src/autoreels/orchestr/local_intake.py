"""Opt-in local-only one-source intake; no analysis, provider or render admission.

The selected original is copied unchanged. A short H.264 preview is a separate
artifact. The existing SourceBinding describes content identity, not permission
to execute or an assertion that the legacy fixture adapter supports this file.
Trusted local OS/root assumption matches pathguard; no client-supplied path.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import time
from uuid import UUID, uuid4

from anyio import CancelScope
from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from . import ingest, reviews
from .pathguard import safe_path

INTAKE_PATH = "/api/local-intake"
MAX_SOURCE_BYTES = 4 * 1024**3
FREE_FLOOR = 1024**3
STAGING_BUDGET = 64 * 1024**2
MAX_PREVIEW_BYTES = 32 * 1024**2
MAX_DURATION = 12 * 60 * 60
MAX_PIXELS = 8192 * 4096
PREVIEW_SECONDS = 12
UPLOAD_SECONDS = 1800
IDLE_SECONDS = 30
FILES = ("source.bin", "preview.mp4", "receipt.json")


class LocalIntakeView(BaseModel):
    enabled: bool
    max_bytes: int
    source_id: str | None
    filename: str | None
    size_bytes: int | None
    source_sha256: str | None
    duration_s: float | None
    width: int | None
    height: int | None
    codec: str | None
    preview_sha256: str | None
    preview_duration_s: float | None


class Receipt(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")
    request_id: str
    filename: str
    binding: ingest.SourceBinding
    duration_s: float
    width: int
    height: int
    codec: str
    preview_sha256: str
    preview_duration_s: float
    source_signature: tuple[int, int, int, int, int]


def _error(status, detail):
    return HTTPException(status, detail)


def _folder(root: Path) -> Path:
    path = root / ".local-intake-v1"
    if root != root.resolve() or not root.is_dir() or not safe_path(root, path):
        raise _error(503, "local intake storage unavailable")
    if os.path.lexists(path) and not path.is_dir():
        raise _error(503, "local intake storage unavailable")
    return path


def _regular(root, path):
    return safe_path(root, path) and path.is_file() and stat.S_ISREG(path.stat().st_mode)


def _signature(path):
    st = path.stat()
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _valid_name(name):
    return (0 < len(name) <= 240 and not re.search(r"[\\/\x00-\x1f\x7f]", name)
            and bool(re.search(r"\.(mp4|mov|webm)$", name, re.I)))


def _request_id(value):
    try:
        return str(UUID(value)) == value
    except (ValueError, AttributeError):
        return False


def _tools():
    probe, ffmpeg = shutil.which("ffprobe"), shutil.which("ffmpeg")
    if not probe or not ffmpeg:
        raise _error(503, "local media tools unavailable")
    return str(Path(probe).resolve()), str(Path(ffmpeg).resolve())


def _empty(enabled):
    return LocalIntakeView(enabled=enabled, max_bytes=MAX_SOURCE_BYTES,
        source_id=None, filename=None, size_bytes=None, source_sha256=None,
        duration_s=None, width=None, height=None, codec=None,
        preview_sha256=None, preview_duration_s=None)


def _view(receipt):
    i = receipt.binding.intent
    return LocalIntakeView(enabled=True, max_bytes=MAX_SOURCE_BYTES,
        source_id=i.stem, filename=receipt.filename, size_bytes=i.source_size,
        source_sha256=i.source_sha256, duration_s=receipt.duration_s,
        width=receipt.width, height=receipt.height, codec=receipt.codec,
        preview_sha256=receipt.preview_sha256, preview_duration_s=receipt.preview_duration_s)


def _read_receipt(root, folder):
    accepted = folder / "accepted"
    if not os.path.lexists(accepted):
        return None
    try:
        if not safe_path(root, accepted) or not accepted.is_dir():
            raise ValueError("invalid accepted directory")
        path, source, preview = (accepted / n for n in ("receipt.json", "source.bin", "preview.mp4"))
        if not all(_regular(root, p) for p in (path, source, preview)):
            raise ValueError("missing receipt artifacts")
        with path.open("rb") as f:
            raw = f.read(8193)
        if len(raw) > 8192:
            raise ValueError("receipt too large")
        rec = Receipt.model_validate_json(raw)
        i = rec.binding.intent
        if (not _request_id(rec.request_id) or not _valid_name(rec.filename)
                or rec.binding.adapter_version != "local-intake-v1"
                or i.target_id != "local-desktop" or i.target_kind != "desktop" or i.mode != "auto"
                or not re.fullmatch(r"local-[0-9a-f]{32}", i.stem)
                or not 0 < i.source_size <= MAX_SOURCE_BYTES or source.stat().st_size != i.source_size
                or _signature(source) != rec.source_signature
                or not 0 < preview.stat().st_size <= MAX_PREVIEW_BYTES
                or not re.fullmatch(r"[a-f0-9]{64}", rec.preview_sha256)
                or not 0 < rec.duration_s <= MAX_DURATION
                or not 0 < rec.width <= 8192 or not 0 < rec.height <= 8192
                or rec.width * rec.height > MAX_PIXELS
                or not 0 < rec.preview_duration_s <= PREVIEW_SECONDS + 0.5
                or not re.fullmatch(r"[a-zA-Z0-9_]{1,40}", rec.codec)):
            raise ValueError("invalid receipt")
        return rec
    except (OSError, ValueError):
        raise _error(503, "local intake receipt unavailable") from None


def view(root, enabled):
    if not enabled:
        return _empty(False)
    folder = _folder(root)
    rec = _read_receipt(root, folder)
    if rec:
        return _view(rec)
    _tools()
    return _empty(True)


@contextmanager
def _lock(root, folder):
    import fcntl
    folder.mkdir(mode=0o700, exist_ok=True)
    if not safe_path(root, folder):
        raise _error(503, "local intake storage unavailable")
    ingest.sync_directory(root)
    path = folder / "lock"
    if not safe_path(root, path):
        raise _error(503, "local intake lock unavailable")
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise _error(503, "local intake lock unavailable")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise _error(409, "another import is active") from None
        yield
    finally:
        os.close(fd)


def _clear_stage(root, stage):
    if not os.path.lexists(stage):
        return
    if not safe_path(root, stage) or not stage.is_dir():
        raise _error(503, "incomplete import requires inspection")
    children = list(stage.iterdir())
    if any(p.name not in FILES or not _regular(root, p) for p in children):
        raise _error(503, "incomplete import requires inspection")
    for p in children:
        p.unlink()
    stage.rmdir()
    ingest.sync_directory(stage.parent)


def _space(path, remaining):
    if shutil.disk_usage(path).free < remaining + FREE_FLOOR + STAGING_BUDGET:
        raise _error(507, "insufficient local disk space")


def _format(path):
    with path.open("rb") as f:
        header = f.read(16)
    if header.startswith(b"\x1a\x45\xdf\xa3"):
        return "matroska"
    if len(header) >= 8 and header[4:8] in (b"ftyp", b"moov", b"mdat", b"wide", b"free", b"skip"):
        return "mov"
    raise _error(422, "unsupported video container")


def _input(path, fmt):
    # Force the limited demuxer; do not allow playlists/concat/network URLs.
    options = ["-protocol_whitelist", "file", "-max_alloc", "67108864",
               "-probesize", "8388608", "-analyzeduration", "5000000",
               "-f", fmt]
    if fmt == "mov":
        options += ["-enable_drefs", "0", "-use_absolute_path", "0"]
    return options + ["-i", str(path)]


def _probe(probe, path, fmt):
    try:
        run = subprocess.run([probe, "-v", "error", *_input(path, fmt),
            "-select_streams", "v:0", "-show_entries", "stream=codec_name,width,height:format=duration",
            "-of", "json"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=30, check=True)
        if len(run.stdout) > 8192:
            raise ValueError("probe output too large")
        data = json.loads(run.stdout)
        stream, = data["streams"]
        duration = float(data["format"]["duration"])
        w, h, codec = stream["width"], stream["height"], stream["codec_name"]
        if (not math.isfinite(duration) or not 0 < duration <= MAX_DURATION
                or type(w) is not int or type(h) is not int or not 0 < w <= 8192
                or not 0 < h <= 8192 or w*h > MAX_PIXELS
                or not re.fullmatch(r"[a-zA-Z0-9_]{1,40}", codec)):
            raise ValueError("invalid video metadata")
        return duration, w, h, codec
    except subprocess.TimeoutExpired:
        raise _error(422, "video metadata check timed out") from None
    except (subprocess.CalledProcessError, KeyError, TypeError, ValueError):
        raise _error(422, "video metadata unavailable or unsupported") from None


def _make_preview(probe, ffmpeg, source, preview, fmt):
    # Fixed local command, bounded sample/size/time, never user argv or output path.
    try:
        subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-n", "-threads", "2",
            "-filter_threads", "2", *_input(source, fmt), "-map", "0:v:0", "-map", "0:a:0?",
            "-t", str(PREVIEW_SECONDS), "-vf",
            "scale=640:640:force_original_aspect_ratio=decrease:force_divisible_by=2,fps=24",
            "-c:v", "libx264", "-threads", "2", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-ac", "2", "-ar", "48000", "-b:a", "96k",
            "-map_metadata", "-1", "-map_chapters", "-1", "-fs", str(MAX_PREVIEW_BYTES),
            "-movflags", "+faststart", "-f", "mp4", str(preview)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=90, check=True)
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError):
        raise _error(422, "compatible preview could not be created") from None
    if not 0 < preview.stat().st_size <= MAX_PREVIEW_BYTES:
        raise _error(422, "compatible preview exceeds limit")
    duration, w, h, codec = _probe(probe, preview, "mov")
    if codec != "h264" or duration > PREVIEW_SECONDS + 0.5 or max(w,h)>640:
        raise _error(422, "compatible preview invalid")
    return duration


def _sync_readonly(path):
    with path.open("rb") as f:
        os.fchmod(f.fileno(), 0o400)
        os.fsync(f.fileno())


def _finish(root, stage, name, request_id, count, digest, probe, ffmpeg):
    source, preview, receipt_path = (stage / n for n in FILES)
    _space(stage, 0)
    if source.stat().st_size != count:
        raise _error(409, "source copy changed")
    _sync_readonly(source)
    signature = _signature(source)
    fmt = _format(source)
    duration, width, height, codec = _probe(probe, source, fmt)
    preview_duration = _make_preview(probe, ffmpeg, source, preview, fmt)
    if _signature(source) != signature:
        raise _error(409, "source copy changed during preview")
    preview_sha = reviews.artifact_hash(preview)
    binding = ingest.SourceBinding(intent=ingest.SourceIntent(
        stem="local-"+uuid4().hex, source_sha256=digest, source_size=count,
        target_id="local-desktop", target_kind="desktop", mode="auto"),
        adapter_version="local-intake-v1")
    rec = Receipt(request_id=request_id, filename=name, binding=binding,
        duration_s=duration, width=width, height=height, codec=codec,
        preview_sha256=preview_sha, preview_duration_s=preview_duration, source_signature=signature)
    with receipt_path.open("xb") as f:
        f.write(rec.model_dump_json().encode("utf-8"))
        f.flush()
        os.fsync(f.fileno())
    for path in (preview, receipt_path):
        _sync_readonly(path)
    ingest.sync_directory(stage)
    accepted = stage.parent / "accepted"
    if os.path.lexists(accepted):
        raise _error(409, "source already saved")
    os.rename(stage, accepted)
    ingest.sync_directory(accepted.parent)
    return _view(rec)


async def _owned_call(func, *args):
    """The stage lock outlives even cancelled awaiters of disk/tool work.

    Shield level cancellation and wait for an owned thread if the asyncio
    request task is explicitly cancelled. Never clean staging under a live
    writer or ffmpeg process. A completed publication is kept for GET recovery.
    """
    task = asyncio.create_task(run_in_threadpool(func, *args))
    cancelled = False
    with CancelScope(shield=True):
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
            except Exception:
                break
        if cancelled:
            try:
                task.result()
            except (Exception, asyncio.CancelledError):
                pass
            raise asyncio.CancelledError
        return task.result()


async def admit(root, enabled, name, request_id, request: Request):
    if not enabled:
        raise _error(404, "local intake disabled")
    if not _valid_name(name) or not _request_id(request_id):
        raise _error(422, "invalid file name or request identity")
    # Boundary already checked exact unencoded content length; recheck here.
    raw = request.headers.get("content-length", "")
    if not raw.isdigit() or len(raw)>10 or not 0 < int(raw) <= MAX_SOURCE_BYTES:
        raise _error(413, "invalid file length")
    length = int(raw)
    folder = _folder(root)
    probe, ffmpeg = _tools()
    stage = folder / "incoming"
    try:
        with _lock(root, folder):
            if _read_receipt(root, folder):
                # Never consume or trust a second upload as an exact replay.
                # GET receipt is the authoritative lost-response recovery.
                raise _error(409, "source already saved; refresh state")
            _clear_stage(root, stage)
            _space(folder, length)
            stage.mkdir(mode=0o700)
            try:
                digest, count, deadline = hashlib.sha256(), 0, time.monotonic()+UPLOAD_SECONDS
                stream = request.stream().__aiter__()
                with (stage / "source.bin").open("xb") as f:
                    while True:
                        remaining = deadline-time.monotonic()
                        if remaining <= 0:
                            raise _error(408, "local import timed out")
                        try:
                            chunk = await asyncio.wait_for(anext(stream), min(IDLE_SECONDS, remaining))
                        except StopAsyncIteration:
                            break
                        except asyncio.TimeoutError:
                            raise _error(408, "local import timed out") from None
                        if count + len(chunk) > length:
                            raise _error(413, "file length exceeded")
                        if chunk:
                            _space(folder, length-count)
                            if await _owned_call(f.write, chunk) != len(chunk):
                                raise _error(503, "incomplete local disk write")
                            digest.update(chunk)
                            count += len(chunk)
                    if count != length:
                        raise _error(422, "incomplete local file")
                    await _owned_call(f.flush)
                    await _owned_call(os.fsync, f.fileno())
                return await _owned_call(_finish, root, stage, name, request_id,
                                               count, digest.hexdigest(), probe, ffmpeg)
            finally:
                _clear_stage(root, stage)
    except ClientDisconnect:
        raise _error(400, "local import disconnected") from None
    except OSError:
        raise _error(503, "local import storage or tools unavailable") from None


def verified_source(root: Path, enabled: bool, *, source_id: str,
                    source_sha256: str) -> tuple[Receipt, Path]:
    """Trusted worker preflight, not execution authority or an HTTP endpoint.

    Rehash all accepted original bytes before any analysis handoff. The
    caller must also bind/verify the bytes it stages or consumes; a returned
    local path is not a lease against a trusted local process modifying it.
    Neither supplied identity is ever used to construct a filesystem path.
    """
    if not enabled:
        raise _error(404, "local intake disabled")
    folder = _folder(root)
    rec = _read_receipt(root, folder)
    if not rec:
        raise _error(404, "local source unavailable")
    intent = rec.binding.intent
    if source_id != intent.stem or source_sha256 != intent.source_sha256:
        raise _error(409, "local source identity changed")
    source = folder / "accepted" / "source.bin"
    try:
        if (not _regular(root, source) or _signature(source) != rec.source_signature
                or reviews.artifact_hash(source) != intent.source_sha256
                or _signature(source) != rec.source_signature
                or _read_receipt(root, folder) != rec):
            raise _error(409, "local source bytes changed")
    except OSError:
        raise _error(409, "local source unavailable or changed") from None
    return rec, source


def preview(root, enabled, sha256, request):
    if not enabled:
        raise _error(404, "local intake disabled")
    folder = _folder(root)
    rec = _read_receipt(root, folder)
    if not rec:
        raise _error(404, "local preview unavailable")
    if sha256 != rec.preview_sha256:
        raise _error(409, "local preview changed")
    return reviews.versioned_media(folder/"accepted"/"preview.mp4", sha256, request)
