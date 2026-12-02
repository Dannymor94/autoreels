"""INT-04A: read-only selection of an existing CLI autocut draft.

No new planner, process, provider, approval store, or HTTP route. The trusted
caller owns the isolated workspace and must keep the existing workspace lock
through any future write/apply. Selection is a candidate payload, not a render
authorization. Current file digests bind the snapshot, not historical proof
that a legacy draft was generated from those bytes.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from .pathguard import safe_path

MAX_DRAFT_BYTES = 2 * 1024 * 1024
MAX_INPUT_BYTES = 8 * 1024 * 1024
MAX_CANDIDATES = 1000


@dataclass(frozen=True)
class Candidate:
    label: str
    score: int
    title: str | None
    pieces: tuple[str, ...]
    line: str


@dataclass(frozen=True)
class DraftSnapshot:
    stem: str
    recorded_source_id: str
    base_sha256: str
    map_sha256: str
    config_sha256: str
    draft_sha256: str
    candidates: tuple[Candidate, ...]


@dataclass(frozen=True)
class DraftSelection:
    snapshot: DraftSnapshot
    labels: tuple[str, ...]
    text: str
    sha256: str


def _read(root: Path, path: Path, limit: int) -> bytes:
    def sig(st):
        return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns
    if not safe_path(root, path) or not path.is_file():
        raise ValueError("draft input unavailable")
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags), "rb") as handle:
            before = os.fstat(handle.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_size > limit:
                raise ValueError("draft input too large or not regular")
            raw = handle.read(limit + 1)
            if (len(raw) > limit or len(raw) != before.st_size
                    or sig(before) != sig(os.fstat(handle.fileno()))
                    or not safe_path(root, path) or sig(before) != sig(path.stat())):
                raise ValueError("draft input changed")
            return raw
    except OSError as exc:
        raise ValueError("draft input unavailable") from exc


def _digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _load(root: Path, stem: str):
    from autoreels.core.models import Manifest
    from autoreels.cloud.montage import is_montage_line, parse_montage

    root = Path(root)
    if not root.is_absolute() or not root.is_dir() or root != root.resolve():
        raise ValueError("canonical workspace required")
    if not isinstance(stem, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", stem):
        raise ValueError("invalid draft stem")
    base = _read(root, root / "manifests" / (stem + ".json"), MAX_INPUT_BYTES)
    manifest = Manifest.model_validate_json(base)
    if (manifest.source != stem + ".mp4"
            or manifest.source_hash_scheme not in ("full", "partial-p1")
            or not re.fullmatch(r"[a-f0-9]{64}", manifest.source_sha256)):
        raise ValueError("draft source identity unavailable")
    map_raw = _read(root, root / "transcripts" / (stem + ".map.json"), MAX_INPUT_BYTES)
    thoughtmap = json.loads(map_raw)
    if not isinstance(thoughtmap, dict) or thoughtmap.get("source_sha256") != manifest.source_sha256:
        raise ValueError("draft map source mismatch")
    config = _read(root, root / "config" / "r0.yaml", MAX_INPUT_BYTES)
    raw = _read(root, root / "reviews" / (stem + "_auto_m56.txt"), MAX_DRAFT_BYTES)
    text = raw.decode("utf-8")
    lines = text.splitlines()
    # Existing CLI header is a relative source reference. Never resolve a
    # caller-selected path or permit a second contradictory source header.
    if ([line for line in lines if line.startswith("# source:")] !=
            [f"# source: manifests/{stem}.json"]):
        raise ValueError("draft source header mismatch")
    if [line for line in lines if line.startswith("# format:")] != ["# format: compact"]:
        raise ValueError("draft format mismatch")
    active = [line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")]
    if len(active) > MAX_CANDIDATES or any(not is_montage_line(line) for line in active):
        raise ValueError("unsupported draft lines")
    entries, errors = parse_montage(text)
    if errors or len(entries) != len(active):
        raise ValueError("malformed draft candidates")
    candidates = tuple(Candidate(e.label, e.score, e.title,
                                 tuple(str(p) for p in e.pieces), e.raw)
                       for e in entries)
    snapshot = DraftSnapshot(stem, f"{manifest.source_hash_scheme}:{manifest.source_sha256}",
        _digest(base), _digest(map_raw), _digest(config), _digest(raw), candidates)
    return snapshot, text, entries


def read_draft(root: Path, stem: str) -> DraftSnapshot:
    """Read the exact existing CLI draft; do not generate or approve anything."""
    return _load(root, stem)[0]


def prepare_selection(root: Path, expected: DraftSnapshot,
                      labels: tuple[str, ...]) -> DraftSelection:
    """Create an explicit subset payload for the EXISTING blocks --apply parser.

    Keep original candidate order and bytes of each selected logical line;
    never uncomment rejected proposals. No writes or automatic application.
    """
    if type(expected) is not DraftSnapshot or type(labels) is not tuple or not labels:
        raise ValueError("explicit draft selection required")
    if any(type(label) is not str for label in labels) or len(set(labels)) != len(labels):
        raise ValueError("duplicate or invalid selection")
    current, text, entries = _load(root, expected.stem)
    if current != expected:
        raise ValueError("draft snapshot changed")
    available = {e.label for e in entries}
    if not set(labels) <= available:
        raise ValueError("unknown draft candidate")
    selected = set(labels)
    by_line = {e.lineno: e.label for e in entries}
    # Preserve the existing source/fingerprint/format header and comment
    # diagnostics. Nonselected active lines are omitted, not re-scored.
    result = "".join(line for i, line in enumerate(text.splitlines(keepends=True), 1)
                     if i not in by_line or by_line[i] in selected)
    ordered = tuple(e.label for e in entries if e.label in selected)
    return DraftSelection(current, ordered, result, _digest(result.encode("utf-8")))
