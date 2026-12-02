"""Internal source admission contract; no HTTP, writes or worker discovery.

yt-dlp link ingest remains outside MVP. A source must already be staged on
the selected executor; this contract does not move bytes or authorize media.
"""
from typing import Annotated, Literal
import os
import tempfile
from pathlib import Path

from .pathguard import safe_path

from pydantic import BaseModel, ConfigDict, Field

from .execution import Digest, OpaqueId
from .render_targets import RenderInventory, RenderTarget


class SourceIntent(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")
    stem: OpaqueId
    source_sha256: Digest
    source_size: Annotated[int, Field(gt=0, le=2**63-1)]
    target_id: OpaqueId
    target_kind: Literal["desktop", "remote", "mobile"]
    mode: Literal["auto", "manual", "clean"]


class SourceBinding(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")
    intent: SourceIntent
    adapter_version: str

    @property
    def source_name(self) -> str:
        return self.intent.stem + ".mp4"


def require_target(intent: SourceIntent, inventory: RenderInventory,
                   workspace_target_id: str) -> RenderTarget:
    """Trusted inventory and workspace identity only, no client-provided trust."""
    if (inventory.schema_version != 1 or not inventory.execution_enabled
            or workspace_target_id != intent.target_id):
        raise ValueError("execution unavailable or workspace mismatch")
    matches = [t for t in inventory.targets if t.target_id == intent.target_id]
    if len(matches) != 1:
        raise ValueError("target not uniquely registered")
    target = matches[0]
    if (target.kind != intent.target_kind or not target.authorized
            or target.availability != "ready" or "render" not in target.capabilities
            or not target.adapter_version.strip()):
        raise ValueError("selected target unavailable")
    return target


# Immutable identity, not a second job/status store. Caller holds fixture lock.
_RECEIPTS = ".ui-source-bindings-v1"


def sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def fixture_receipt_path(root: Path, binding: SourceBinding) -> Path:
    directory = root / _RECEIPTS
    path = directory / (binding.intent.stem + ".json")
    if not safe_path(root, directory) or not safe_path(root, path):
        raise ValueError("fixture binding path unavailable")
    if os.path.lexists(directory) and not directory.is_dir():
        raise ValueError("fixture binding directory unavailable")
    return path


def verify_fixture_receipt(root: Path, binding: SourceBinding) -> bool:
    """Check exact immutable binding under the caller's fixture lock."""
    path = fixture_receipt_path(root, binding)
    if not os.path.lexists(path):
        return False
    if not path.is_file():
        raise ValueError("fixture binding unavailable")
    try:
        import stat
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags), "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise ValueError("fixture binding unavailable")
            raw = handle.read(4097)
        if len(raw) > 4096 or SourceBinding.model_validate_json(raw) != binding:
            raise ValueError("fixture binding conflict")
    except (OSError, ValueError) as exc:
        raise ValueError("fixture binding conflict or unreadable") from exc
    return True


def persist_fixture_receipt(root: Path, binding: SourceBinding) -> None:
    """Publish and fsync intent BEFORE source publication; never overwrite.

    Receipt + matching source means admitted, receipt without source means
    incomplete. Only exact retry is allowed. Crash leftovers are retained.
    """
    path = fixture_receipt_path(root, binding)
    if verify_fixture_receipt(root, binding):
        sync_directory(path.parent)
        sync_directory(root)
        return
    path.parent.mkdir(mode=0o700, exist_ok=True)
    if not safe_path(root, path):
        raise ValueError("fixture binding path unavailable")
    sync_directory(root)
    raw = binding.model_dump_json().encode("utf-8")
    if len(raw) > 4096:
        raise ValueError("fixture binding too large")
    fd, name = tempfile.mkstemp(prefix=".binding-", suffix=".tmp", dir=path.parent)
    temp = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(temp, path, follow_symlinks=False)
        sync_directory(path.parent)
    finally:
        temp.unlink(missing_ok=True)
