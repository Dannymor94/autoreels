"""Pure correction projection for the supported simple-body manual planner."""
from __future__ import annotations

import hashlib
import json
import math
from typing import Annotated, Sequence

from pydantic import BaseModel, ConfigDict, Field

from autoreels.core.models import Word


class SubtitleEditError(ValueError):
    """The correction set or projection cannot be verified."""


def transcript_digest(words: Sequence[Word]) -> str:
    if any(not (math.isfinite(w.t0) and math.isfinite(w.t1)
                and 0 <= w.t0 <= w.t1) for w in words):
        raise SubtitleEditError("invalid original word timing")
    raw = json.dumps([w.model_dump(mode="json") for w in words],
                     ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                     allow_nan=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class SourceWordCorrection(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")
    index: Annotated[int, Field(ge=0)]
    expected: Annotated[str, Field(min_length=1, max_length=128)]
    replacement: Annotated[str, Field(min_length=1, max_length=128)]


class SubtitleCorrections(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")
    transcript_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    edits: tuple[SourceWordCorrection, ...] = ()


def project_tokens(cues: Sequence[Word], *, source_keys: Sequence[int], words: Sequence[Word],
                   sentences: Sequence[Sequence[Word]], play: tuple[int, ...],
                   corrections: SubtitleCorrections) -> list[Word]:
    """Project onto a trusted freshly reproduced uncorrected simple body.

    source_keys must be the provenance emitted by the trusted planner, not
    reconstructed from displayed cues. Caller binds original evidence to the exact media/project/revision and
    verifies speech order with the manual planner. Removed words retain their
    corrections in the set. Never infer identity from clamped cue timestamps.
    """
    if transcript_digest(words) != corrections.transcript_sha256:
        raise SubtitleEditError("original transcript changed")
    by_time = {}
    for i, word in enumerate(words):
        key = round(word.t0 * 1000)
        if key in by_time:
            raise SubtitleEditError("ambiguous original word anchor")
        by_time[key] = i
    replacements = {}
    for edit in corrections.edits:
        if edit.index in replacements or edit.index >= len(words):
            raise SubtitleEditError("duplicate or unavailable correction anchor")
        if words[edit.index].word != edit.expected:
            raise SubtitleEditError("original token changed")
        if (edit.replacement == edit.expected
                or any(c.isspace() or not c.isprintable() or c in "{}\\"
                       for c in edit.replacement)):
            raise SubtitleEditError("one changed plain token required")
        replacements[edit.index] = edit.replacement
    indices = []
    for n in play:
        if type(n) is not int or not 1 <= n <= len(sentences):
            raise SubtitleEditError("invalid sentence anchor")
        for word in sentences[n - 1]:
            index = by_time.get(round(word.t0 * 1000))
            if index is None or words[index] != word:
                raise SubtitleEditError("sentence anchor changed")
            indices.append(index)
    expected_keys = tuple(round(words[i].t0 * 1000) for i in indices)
    if (len(set(indices)) != len(indices) or len(indices) != len(cues)
            or tuple(source_keys) != expected_keys):
        raise SubtitleEditError("ambiguous subtitle projection")
    if any(cue.word != words[i].word or cue.emph != words[i].emph
           for cue, i in zip(cues, indices)):
        raise SubtitleEditError("subtitle projection changed")
    return [cue.model_copy(update={"word": replacements[i]})
            if i in replacements else cue
            for cue, i in zip(cues, indices)]
