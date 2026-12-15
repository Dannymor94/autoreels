"""D4-C1: proposed owner-local resource policy; not execution authority.

Pure admission calculations only. No existing fixture limits, routes, or
worker behavior are changed. Limits require physical Mac qualification.
"""
from dataclasses import dataclass

PROFILE = "owner-local-candidate-v1"
GIB = 1024**3
MAX_SOURCE_BYTES = GIB
MAX_DURATION_SECONDS = 30 * 60
MAX_EDGE = 1920
MAX_PIXELS = 1920 * 1080
MAX_FPS = 60
MAX_OUTPUT_BYTES = 256 * 1024**2
FREE_FLOOR = 2 * GIB
ANALYSIS_BUDGET = 2 * GIB
ANALYSIS_TIMEOUT_SECONDS = 3600
RENDER_TIMEOUT_SECONDS = 600
CODECS = frozenset(("h264", "hevc"))


@dataclass(frozen=True)
class Budget:
    additional_bytes: int
    minimum_free_bytes: int


def budget(*, source_bytes: int, duration_seconds: float, width: int,
           height: int, fps: float, codec: str, container: str,
           free_bytes: int) -> Budget:
    """Check trusted probe metadata after intake, before provisioning.

    Original is already stored. Budget two additional source copies,
    conservative analysis scratch, and one output. This is a preflight
    estimate, not a reservation or enforcement of actual child resources.
    """
    if any(type(x) is not int for x in (source_bytes, width, height, free_bytes)):
        raise ValueError("invalid integer resource metadata")
    if any(type(x) not in (int, float) for x in (duration_seconds, fps)):
        raise ValueError("invalid numeric resource metadata")
    if not 0 < source_bytes <= MAX_SOURCE_BYTES:
        raise ValueError("source size exceeds candidate profile")
    if not 0 < duration_seconds <= MAX_DURATION_SECONDS:
        raise ValueError("source duration exceeds candidate profile")
    if not 0 < width <= MAX_EDGE or not 0 < height <= MAX_EDGE or width * height > MAX_PIXELS:
        raise ValueError("source dimensions exceed candidate profile")
    if not 0 < fps <= MAX_FPS:
        raise ValueError("source frame rate exceeds candidate profile")
    if type(codec) is not str or codec not in CODECS or container != "mov":
        raise ValueError("unsupported candidate media format")
    additional = 2 * source_bytes + ANALYSIS_BUDGET + MAX_OUTPUT_BYTES
    required = additional + FREE_FLOOR
    if free_bytes < required:
        raise ValueError("insufficient free storage for candidate processing")
    return Budget(additional, required)
