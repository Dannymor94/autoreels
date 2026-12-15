"""Shared restricted FFmpeg input options for explicit local-media adapters.

The limited demuxer and disabled MOV external data references are defense
in depth, not an OS sandbox or a decoder memory/CPU quota. Legacy CLI
callers retain their original input semantics unless explicitly opted in.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

_BOUND_SOURCE: ContextVar[Path | None] = ContextVar("restricted_bound_mp4", default=None)


def restricted_input(path: Path | str, container: str) -> list[str]:
    if container not in ("mov", "matroska"):
        raise ValueError("unsupported restricted media container")
    source = Path(path)
    if not source.is_absolute() or source != source.resolve() or not source.is_file():
        raise ValueError("canonical local media source required")
    options = ["-protocol_whitelist", "file", "-max_alloc", "67108864",
               "-probesize", "8388608", "-analyzeduration", "5000000",
               "-f", container]
    if container == "mov":
        options += ["-enable_drefs", "0", "-use_absolute_path", "0"]
    return options + ["-i", str(source)]


@contextmanager
def restrict_bound_source(path: Path):
    """Scope only the exact, pre-verified MP4 in a synchronous trusted call.

    No ambient environment flag or process-wide subprocess monkeypatch.
    The caller must enforce source identity and its own lifecycle/limits.
    A scope is not a general filesystem or network sandbox.
    """
    source = Path(path)
    restricted_input(source, "mov")
    if _BOUND_SOURCE.get() is not None:
        raise ValueError("nested restricted source scope")
    token = _BOUND_SOURCE.set(source)
    try:
        yield
    finally:
        _BOUND_SOURCE.reset(token)


def _restricted(path: Path | str, explicit: bool) -> bool:
    source = _BOUND_SOURCE.get()
    if explicit or source is None:
        return explicit
    candidate = Path(path)
    # A relative or symlink alias resolving to the bound source must not
    # downgrade to legacy semantics; restricted_input will reject it.
    return candidate.resolve() == source


def require_bound_source(path: Path | str) -> None:
    source = _BOUND_SOURCE.get()
    if source is not None and Path(path) != source:
        raise ValueError("render/selection resolved a different source")


def input_args(path: Path | str, *, restricted_mp4: bool = False) -> list[str]:
    return restricted_input(path, "mov") if _restricted(path, restricted_mp4) else ["-i", str(path)]


def probe_input_args(path: Path | str, *, restricted_mp4: bool = False) -> list[str]:
    # ffprobe accepts an explicit -i; retain positional legacy argv.
    return restricted_input(path, "mov") if _restricted(path, restricted_mp4) else [str(path)]
