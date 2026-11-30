"""Internal source admission contract; no HTTP, writes or worker discovery.

yt-dlp link ingest remains outside MVP. A source must already be staged on
the selected executor; this contract does not move bytes or authorize media.
"""
from typing import Annotated, Literal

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
