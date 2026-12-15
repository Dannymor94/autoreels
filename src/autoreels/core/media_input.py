"""Shared restricted FFmpeg input options for explicit local-media adapters.

The limited demuxer and disabled MOV external data references are defense
in depth, not an OS sandbox or a decoder memory/CPU quota. Legacy CLI
callers retain their original input semantics unless explicitly opted in.
"""
from pathlib import Path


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


def input_args(path: Path | str, *, restricted_mp4: bool = False) -> list[str]:
    return restricted_input(path, "mov") if restricted_mp4 else ["-i", str(path)]
