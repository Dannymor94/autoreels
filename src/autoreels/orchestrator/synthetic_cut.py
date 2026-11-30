"""Fixed synthetic cut preview using the existing audio-aware planner.

No owner project files or media reads. Only the isolated demo revision
store may be written. The map is generated evidence, not transcription.
"""
import hashlib
import re
from itertools import permutations, product
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict

from autoreels.cloud.plan import ManualPlanParams, build_manual_plan
from autoreels.core.models import Crop, Manifest, Reel, SetupProfile, Word
from autoreels.core.playback_timing import build_window_timing

from . import sentence_edit, editor_revisions as revisions
from .subtitle_edits import project_tokens, SubtitleEditError, SubtitleCorrections, SourceWordCorrection, transcript_digest
from autoreels.core.models import SubtitleStyle, CustomSubtitleStyle
from .synthetic_editor import _path, _MAX_REVISION
from .synthetic_soundtrack import TRACKS, soundtrack
from .synthetic_asset_catalog import VISUAL_ASSETS
from .longform_review import LongformReview, build_review, synthetic_review
from .broll_proposals import InsertSuggestion, review_inserts

_PROJECT = "synthetic-cut-v1"


class CutSentence(BaseModel):
    number: int
    text: str
    start: float
    end: float


class CutWindow(BaseModel):
    source_start: float
    source_end: float
    output_start: float
    output_end: float


class CutPreview(BaseModel):
    removed: list[int]
    order: list[int]
    duration: float
    windows: list[CutWindow]
    plan_sha256: str
    trim: list[int] | None = None
    rates: list[int] | None = None
    crop: list[int] | None = None
    music: list[int] | None = None
    dip_ms: int | None = None
    graphic: list[int] | None = None
    subtitle_tokens: list[str] | None = None
    subtitle_style: SubtitleStyle | None = None


class CutSelectionEvent(BaseModel):
    revision: int
    removed: list[int]
    order: list[int] | None = None
    trim: list[int] | None = None
    rates: list[int] | None = None
    crop: list[int] | None = None
    music: list[int] | None = None
    dip_ms: int | None = None
    graphic: list[int] | None = None
    candidate_plan_sha256: str
    navigation: Literal["undo", "redo"] | None = None
    subtitle_tokens: list[str] | None = None
    subtitle_style: SubtitleStyle | None = None


class CutSoundtrackAsset(BaseModel):
    number: int
    label: str
    sha256: str
    format: str
    rights: str
    rights_note: str


def _soundtrack_catalog() -> list[CutSoundtrackAsset]:
    return [CutSoundtrackAsset(number=i, **asset.model_dump())
            for i, asset in enumerate(TRACKS, 1)]


def _visual_catalog() -> list[CutSoundtrackAsset]:
    return [CutSoundtrackAsset(number=number,label=asset.label,sha256=asset.sha256,
             format=asset.format,rights=asset.rights,rights_note=asset.rights_note)
            for number,asset in VISUAL_ASSETS]


class CutInsertOption(BaseModel):
    sentence: int
    asset_number: int
    start_ms: int
    end_ms: int
    graphic: list[int]


class CutDemoView(BaseModel):
    enabled: bool
    source_duration: float
    sentences: list[CutSentence]
    plans: list[CutPreview]
    revision: int
    plan_sha256: str
    clip_uid: str
    current_removed: list[int]
    history: list[CutSelectionEvent]
    soundtracks: list[CutSoundtrackAsset]
    visual_assets: list[CutSoundtrackAsset]
    insert_options: list[CutInsertOption]
    longform_review: LongformReview | None
    initial_plan_sha256: str | None = None


class CutCommand(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    op_id: str
    base_revision: int
    base_plan_sha256: str
    clip_uid: str
    candidate_plan_sha256: str
    removed: list[int]
    order: list[int] | None = None
    trim: list[int] | None = None
    rates: list[int] | None = None
    crop: list[int] | None = None
    music: list[int] | None = None
    dip_ms: int | None = None
    graphic: list[int] | None = None
    navigation: Literal["undo", "redo"] | None = None
    subtitle_tokens: list[str] | None = None
    subtitle_style: SubtitleStyle | None = None


def _key(removed, order, trim=None, rates=None, crop=None, music=None, dip_ms=None, graphic=None):
    removed, order = tuple(removed), tuple(order)
    key = removed if order == tuple(sorted(order)) else (*removed, 0, *order)
    if trim is not None:
        key = (*key, -1, *trim)
    if rates is not None:
        key = (*key, -2, *rates)
    if crop is not None:
        key = (*key, -3, *crop)
    if music is not None:
        key = (*key, -4, *music)
    if dip_ms is not None:
        key = (*key, -5, dip_ms)
    return key if graphic is None else (*key, -6, *graphic)


def _projection(segments, removed, order, raw, trim=None, rates=None):
    windows = []
    offset = 0.0
    if rates is None:
        # Keep the existing projection unchanged for historical choices.
        for seg in segments:
            end = offset + seg.end - seg.start
            windows.append(CutWindow(source_start=seg.start, source_end=seg.end,
                                     output_start=offset, output_end=end))
            offset = end
    else:
        for w in build_window_timing(segments, [n / 100 for n in rates]):
            windows.append(CutWindow(source_start=w.source_start, source_end=w.source_end,
                                     output_start=w.output_start, output_end=w.output_end))
            offset = w.output_end
    return CutPreview(removed=list(removed), order=list(order), duration=offset,
                      windows=windows, plan_sha256=hashlib.sha256(raw).hexdigest(),
                      trim=list(trim) if trim is not None else None,
                      rates=list(rates) if rates is not None else None)


def _fixture_speech():
    words = [Word(word=text, t0=float(i), t1=i+0.9)
             for i, text in enumerate(("Начало.", "Лишнее.", "Продолжение."))]
    sentences = [[w] for w in words]
    smap = {"words":[{"idx":i,"t0":w.t0,"t1":w.t1,"audible_start":i+0.2,
                      "audible_end":i+0.8} for i,w in enumerate(words)], "boundaries":[]}
    return words,sentences,smap


def _insert_options(head,active):
    """Fixed demo suggestions, not semantic model output; independent alternatives."""
    words,sentences,smap=_fixture_speech()
    catalog=dict(VISUAL_ASSETS)
    review=build_review(sentences,3000)
    manifest=head.manifest()
    options=[]
    for number,sentence in ((3,1),(4,3)):
        result=review_inserts(manifest,clip_id="r01",plan_sha256=head.plan_sha256,
            review_sha256=review.review_sha256,sentences=sentences,words=words,smap=smap,
            source_duration_ms=3000,catalog=list(catalog.values()),
            suggestions=[InsertSuggestion(sentence=sentence,asset_sha256=catalog[number].sha256)])
        for proposal in result.accepted:
            layer=proposal.layer
            code=[*active.graphic] if active.graphic else []
            code.extend([layer.x_pct,layer.y_pct,layer.width_pct,layer.height_pct,
                         layer.start_ms,layer.end_ms,number])
            if code[0]==1000:
                code.extend([100,100])
            elif code[0]==1001:
                code.extend([100,100,0])
            elif code[0]==1002:
                code.extend([100,100,0,100])
            # Proposals use the existing exact candidate command, never apply here.
            revisions.graphic_fields(tuple(code))
            options.append(CutInsertOption(sentence=sentence,asset_number=number,
                start_ms=layer.start_ms,end_ms=layer.end_ms,graphic=code))
    return options


def _fixture():
    duration = 3.0
    words,sentences,smap=_fixture_speech()
    params = ManualPlanParams()
    order = (1,2,3)
    args = dict(sentences=sentences, words=words, smap=smap,
                params=params, source_duration=duration)
    baseline = build_manual_plan(**args, play=order)
    if baseline.errors:
        raise HTTPException(503, "synthetic cut fixture unavailable")
    base = Reel(id="r01",start=baseline.start,end=baseline.end,score=80,hook="",
                title="fixture",description="fixture",planned=True,
                segments=[s for w in baseline.body for s in w.segments()],
                subtitles=baseline.subtitles, tail_last_word_end=baseline.last_audible_end,
                tail_next_word_start=baseline.next_onset)
    manifest = Manifest(source="SYNTHETIC_CUT.mp4",source_sha256="b"*64,
        duration_preset="shorts",run_key=_PROJECT,
        setup=SetupProfile(setup_id="cut-demo",crop=Crop(x=0,y=0,w=96,h=160),
                           frame=[96,160],scale=[96,160]),reels=[base])
    initial = manifest.model_dump_json().encode("utf-8")
    choices = {():initial}
    plans = [_projection(base.effective_segments(), (), order, initial)]
    for first in order:
        for last in range(first, len(order)+1):
            selected = tuple(range(first,last+1))
            if selected == order:
                continue
            try:
                proposal = sentence_edit.remove_sentences(base, play=order, selected=selected, **args)
            except sentence_edit.Unavailable:
                continue
            cut = proposal.plan
            reel = base.model_copy(update={"start":cut.start,"end":cut.end,
                "segments":[s for w in cut.body for s in w.segments()],
                "subtitles":cut.subtitles,"tail_last_word_end":cut.last_audible_end,
                "tail_next_word_start":cut.next_onset})
            reel.check_segments()
            raw = manifest.model_copy(update={"reels":[reel]}).model_dump_json().encode("utf-8")
            Manifest.model_validate_json(raw)
            choices[selected] = raw
            plans.append(_projection(reel.effective_segments(), selected, proposal.kept_sentences, raw))
    # Natural-order choices retain their exact historical Manifest bytes.
    # The finite demo adds only validated permutations of each kept body.
    for natural in list(plans):
        play = tuple(natural.order)
        raw = choices[tuple(natural.removed)]
        source = Manifest.model_validate_json(raw)
        for perm in permutations(play):
            if perm == play:
                continue
            try:
                reel = sentence_edit.reorder_sentences(source.reels[0], play=play, order=perm, **args)
            except sentence_edit.Unavailable:
                continue
            raw = source.model_copy(update={"reels": [reel]}).model_dump_json().encode("utf-8")
            Manifest.model_validate_json(raw)
            choices[_key(natural.removed, perm)] = raw
            plans.append(_projection(reel.effective_segments(), natural.removed, perm, raw))
    # Keep every original candidate byte-for-byte unchanged. Offer a bounded
    # list of one-edge trim variants on each existing cut/permutation.
    # Absolute integer milliseconds make keys deterministic and collision-free.
    for original in list(plans):
        source = Manifest.model_validate_json(choices[_key(original.removed, original.order)])
        base_reel = source.reels[0]
        for index, seg in enumerate(base_reel.effective_segments()):
            for edge in (1, 2):
                for delta in (50, 100, 150, 200):
                    ms = round((seg.start if edge == 1 else seg.end) * 1000) + (delta if edge == 1 else -delta)
                    start, end = (ms / 1000, seg.end) if edge == 1 else (seg.start, ms / 1000)
                    try:
                        reel = sentence_edit.trim_silence(
                            base_reel, play=tuple(original.order), segment_index=index,
                            start=start, end=end, **args)
                    except (sentence_edit.Unavailable, ValueError):
                        continue
                    trim = (index, edge, ms)
                    raw = source.model_copy(update={"reels": [reel]}).model_dump_json().encode("utf-8")
                    Manifest.model_validate_json(raw)
                    key = _key(original.removed, original.order, trim)
                    if key in choices:
                        raise ValueError("duplicate trim candidate")
                    choices[key] = raw
                    plans.append(_projection(reel.effective_segments(), original.removed,
                                             original.order, raw, trim))
    # Finite three-sentence fixture only; no exponential catalog for real projects.
    # Every vector is indexed by the current playback windows and bound to its
    # exact cut/trim candidate. Unchanged vectors keep their historical bytes.
    for original in list(plans):
        source = Manifest.model_validate_json(choices[_key(original.removed, original.order, original.trim)])
        base_reel = source.reels[0]
        segments = base_reel.effective_segments()
        if len(segments) > 3:
            raise ValueError("synthetic rate fixture exceeds window bound")
        for rates in product((50, 100, 200), repeat=len(segments)):
            if all(n == 100 for n in rates):
                continue
            reel = base_reel.model_copy(update={"window_rates": [n / 100 for n in rates]})
            try:
                reel.check_segments()
            except ValueError:
                continue
            raw = source.model_copy(update={"reels": [reel]}).model_dump_json().encode("utf-8")
            Manifest.model_validate_json(raw)
            key = _key(original.removed, original.order, original.trim, rates)
            if key in choices:
                raise ValueError("duplicate rate candidate")
            choices[key] = raw
            plans.append(_projection(segments, original.removed, original.order,
                                     raw, original.trim, rates))
    return duration, [CutSentence(number=i+1,text=w.word,start=i+0.2,end=i+0.8)
                      for i,w in enumerate(words)], plans, choices


def _framed(fixture, base, crop):
    """Materialize only the requested crop, using the existing Manifest setup."""
    if crop is None:
        return base
    crop = tuple(crop)
    if crop not in revisions.FIXTURE_CROPS or base.crop is not None:
        raise revisions.Conflict("invalid fixture crop")
    _, _, plans, choices = fixture
    key = _key(base.removed, base.order, base.trim, base.rates, crop)
    if key in choices:
        digest = hashlib.sha256(choices[key]).hexdigest()
        return next(p for p in plans if p.plan_sha256 == digest)
    source = Manifest.model_validate_json(
        choices[_key(base.removed, base.order, base.trim, base.rates)])
    setup = source.setup.model_copy(update={"crop": Crop(**dict(zip(("x", "y", "w", "h"), crop)))})
    raw = source.model_copy(update={"setup":setup}).model_dump_json().encode("utf-8")
    Manifest.model_validate_json(raw)
    choices[key] = raw
    p = base.model_copy(update={"crop":list(crop),"plan_sha256":hashlib.sha256(raw).hexdigest()})
    plans.append(p)
    return p


def _scored(fixture, base, music):
    if music is None:
        return base
    music = tuple(music)
    track = soundtrack(music)
    if base.music is not None:
        raise revisions.Conflict("duplicate soundtrack layer")
    _, _, plans, choices = fixture
    parent = _key(base.removed, base.order, base.trim, base.rates, base.crop)
    key = (*parent, -4, *music)
    if key in choices:
        digest = hashlib.sha256(choices[key]).hexdigest()
        return next(p for p in plans if p.plan_sha256 == digest)
    source = Manifest.model_validate_json(choices[parent])
    reel = source.reels[0].model_copy(update={"background_track":track})
    raw = source.model_copy(update={"reels":[reel]}).model_dump_json().encode("utf-8")
    Manifest.model_validate_json(raw)
    choices[key] = raw
    p = base.model_copy(update={"music":list(music),"plan_sha256":hashlib.sha256(raw).hexdigest()})
    plans.append(p)
    return p


def _dipped(fixture, base, dip_ms):
    if dip_ms is None:
        return base
    if base.dip_ms is not None or dip_ms not in (100, 200, 300):
        raise revisions.Conflict("invalid fixture transition")
    _, _, plans, choices = fixture
    parent = _key(base.removed, base.order, base.trim, base.rates, base.crop, base.music)
    key = (*parent, -5, dip_ms)
    if key in choices:
        digest = hashlib.sha256(choices[key]).hexdigest()
        return next(p for p in plans if p.plan_sha256 == digest)
    source = Manifest.model_validate_json(choices[parent])
    reel = source.reels[0].model_copy(update={"seam_dip_ms":dip_ms})
    try:
        reel.check_segments()
    except ValueError as exc:
        raise revisions.Conflict("transition incompatible with windows") from exc
    raw = source.model_copy(update={"reels":[reel]}).model_dump_json().encode("utf-8")
    Manifest.model_validate_json(raw)
    choices[key] = raw
    p = base.model_copy(update={"dip_ms":dip_ms,"plan_sha256":hashlib.sha256(raw).hexdigest()})
    plans.append(p)
    return p


def _graphic(fixture, base, code):
    if code is None:
        return base
    if base.graphic is not None:
        raise revisions.Conflict("duplicate graphic layer")
    fields = revisions.graphic_fields(code)
    _, _, plans, choices = fixture
    parent = _key(base.removed, base.order, base.trim, base.rates,
                  base.crop, base.music, base.dip_ms)
    key = (*parent, -6, *code)
    if key in choices:
        digest = hashlib.sha256(choices[key]).hexdigest()
        return next(p for p in plans if p.plan_sha256 == digest)
    source = Manifest.model_validate_json(choices[parent])
    reel = source.reels[0].model_copy(update=fields)
    try:
        reel.check_segments()
    except ValueError as exc:
        raise revisions.Conflict("graphic incompatible with montage duration") from exc
    raw = source.model_copy(update={"reels":[reel]}).model_dump_json().encode("utf-8")
    Manifest.model_validate_json(raw)
    choices[key] = raw
    p = base.model_copy(update={"graphic":list(code),"plan_sha256":hashlib.sha256(raw).hexdigest()})
    plans.append(p)
    return p


def _selection(fixture, op):
    _, _, plans, choices = fixture
    # Match the temporal selection without inventing a crop/plan combination.
    order = op.order or tuple(n for n in (1, 2, 3) if n not in op.removed)
    base_key = _key(op.removed, order, op.trim, op.rates)
    raw = choices.get(base_key)
    if raw is None:
        raise revisions.Conflict("fixture temporal selection unavailable")
    digest = hashlib.sha256(raw).hexdigest()
    base = next(p for p in plans if p.plan_sha256 == digest and p.crop is None)
    parent = _dipped(fixture, _scored(fixture, _framed(fixture, base, op.crop), op.music), op.dip_ms)
    return _graphic(fixture, parent, op.graphic)


def _tokens(corrections):
    words, _, _ = _fixture_speech()
    values = [w.word for w in words]
    if corrections is None:
        return None
    for edit in corrections.edits:
        values[edit.index] = edit.replacement
    return values


def _corrections(tokens):
    if tokens is None:
        return None
    words, _, _ = _fixture_speech()
    if len(tokens)!=len(words) or any(type(t) is not str or not 1<=len(t)<=80 or len(t.encode("utf-16-le"))>160 for t in tokens):
        raise revisions.Conflict("invalid fixture subtitle tokens")
    edits=tuple(SourceWordCorrection(index=i,expected=w.word,replacement=t)
                for i,(w,t) in enumerate(zip(words,tokens)) if t!=w.word)
    return SubtitleCorrections(transcript_sha256=transcript_digest(words),edits=edits) if edits else None


def _op_for_preview(preview, template, corrections):
    order=tuple(preview.order)
    return template.model_copy(update=dict(corrections=corrections,removed=tuple(preview.removed),
        order=order if order!=tuple(sorted(order)) else None,
        trim=tuple(preview.trim) if preview.trim is not None else None,
        rates=tuple(preview.rates) if preview.rates is not None else None,
        crop=tuple(preview.crop) if preview.crop is not None else None,
        music=tuple(preview.music) if preview.music is not None else None,
        dip_ms=preview.dip_ms,graphic=tuple(preview.graphic) if preview.graphic is not None else None))


def _materialize_revision(fixture, op, provenance=None):
    """Trusted internal candidate adapter; no new API command yet.

    A correction set is part of the selection identity, even when its word
    is absent from the current clip. Materialize only the requested set, not
    the Cartesian product of edits and montage settings.
    """
    base_op = op.model_copy(update={"corrections":None,"subtitle_style":None})
    preview = _selection(fixture, base_op)
    choices = fixture[3]
    raw = choices[base_op.selection_key]
    if op.corrections is None and op.subtitle_style is None:
        return raw
    manifest = Manifest.model_validate_json(raw)
    reel = manifest.reels[0]
    if op.subtitle_style is not None:
        reel=reel.model_copy(update={"subtitle_style":op.subtitle_style})
    if op.corrections is None:
        styled=manifest.model_copy(update={"reels":[reel]})
        raw=styled.model_dump_json().encode("utf-8")
        Manifest.model_validate_json(raw).reels[0].check_segments()
        choices[op.selection_key]=raw
        return raw
    words, sentences, smap = _fixture_speech()
    order = tuple(preview.order)
    # The fixture's original temporal candidates are generated only by the
    # trusted simple-body planner and its bounded trim/rate transformations.
    # Get source provenance from that same planner, not displayed cue times.
    if provenance is None:
        provenance = {}
    if order not in provenance:
        provenance[order] = build_manual_plan(words=words, sentences=sentences, smap=smap,
                             play=order, params=ManualPlanParams(), source_duration=fixture[0])
    plan=provenance[order]
    if plan.errors:
        raise revisions.Conflict("fixture subtitle provenance unavailable")
    try:
        cues = project_tokens(reel.subtitles, source_keys=plan._subtitle_source_keys,
                              words=words, sentences=sentences, play=order,
                              corrections=op.corrections)
    except SubtitleEditError as exc:
        raise revisions.Conflict(str(exc)) from exc
    corrected = manifest.model_copy(update={"reels":[reel.model_copy(update={"subtitles":cues})]})
    raw = corrected.model_dump_json().encode("utf-8")
    Manifest.model_validate_json(raw).reels[0].check_segments()
    choices[op.selection_key] = raw
    return raw


def select_revision_internal(store, op):
    """Commit trusted mixed synthetic history, without exposing it in the UI.

    Rebuild the previous and requested exact choices on every call; never
    trust client-supplied bytes or keep a second mutable correction head.
    """
    if op.project_id != _PROJECT:
        raise revisions.Conflict("unsupported fixture project")
    fixture = _fixture()
    _initial(store, fixture[3])
    history = store.selection_history(_PROJECT)
    if history:
        _materialize_revision(fixture, history[-1])
    _materialize_revision(fixture, op)
    return store.select_fixture(op, choices=fixture[3], max_revision=_MAX_REVISION)


def _initial(store, choices):
    raw = choices[()]
    return store.import_initial(_PROJECT,raw,expected_sha256=hashlib.sha256(raw).hexdigest())


def _view(store, fixture):
    duration,sentences,plans,choices = fixture
    # Normalize transient command candidates so GET and PUT project the same catalog.
    plans[:] = [p for p in plans if p.crop is None and p.music is None and p.dip_ms is None and p.graphic is None]
    for key in list(choices):
        if -3 in key or -4 in key or -5 in key or -6 in key or -7 in key or -8 in key:
            del choices[key]
    with store.conn:
        store.conn.execute("BEGIN")
        head = store.current(_PROJECT)
        history = store.selection_history(_PROJECT)
        # Keep base catalog and current framing choices only; avoid a Cartesian
        # product of all historical crop presets and temporal selections.
        last=history[-1] if history else None
        corrections=last.corrections if last else None
        style=last.subtitle_style if last else None
        active=_selection(fixture,last.model_copy(update={"corrections":None,"subtitle_style":None})) if last else plans[0]
        raw=_materialize_revision(fixture,last) if last else choices[()]
        key=last.selection_key if last else ()
        if (head.plan_bytes!=raw or len(history)!=head.number or head.number>_MAX_REVISION
                or (last and last.candidate_plan_sha256!=head.plan_sha256)):
            raise revisions.Conflict("incompatible synthetic cut revision")
        undo, _ = store.fixture_stacks(history, hashlib.sha256(choices[()]).hexdigest())
        if undo[-1] != (key,head.plan_sha256):
            raise revisions.Conflict("incompatible fixture navigation")
        base = next(p for p in plans if p.crop is None and p.music is None and p.dip_ms is None and p.graphic is None and
                    _key(p.removed,p.order,p.trim,p.rates) == _key(active.removed,active.order,active.trim,active.rates))
        if active.crop is not None:
            for p in [p for p in plans if p.crop is None and p.music is None and p.dip_ms is None and p.graphic is None]:
                _framed(fixture,p,active.crop)
        for crop in revisions.FIXTURE_CROPS:
            _framed(fixture,base,crop)
        # Preserve current soundtrack across currently exposed temporal/crop edits.
        # Enumerate settings only on the active temporal/crop plan, not a full product.
        if active.music is not None:
            for p in [p for p in plans if p.music is None and p.dip_ms is None and p.graphic is None]:
                _scored(fixture,p,active.music)
        parent = _framed(fixture,base,active.crop)
        for music in product(range(1, len(TRACKS)+1),(10,20,30),(0,1),(0,1)):
            _scored(fixture,parent,music)
        if active.dip_ms is not None:
            for p in [p for p in plans if p.dip_ms is None and p.graphic is None]:
                try:
                    _dipped(fixture,p,active.dip_ms)
                except revisions.Conflict:
                    # Do not silently drop a transition if a temporal edit makes
                    # it invalid; the editor exposes only compatible choices.
                    continue
        parent = _scored(fixture,parent,active.music)
        for dip_ms in (100,200,300):
            try:
                _dipped(fixture,parent,dip_ms)
            except revisions.Conflict:
                continue
        # Preserve the exact saved visual stack for one non-temporal setting
        # change at a time. Never multiply every crop/music/dip/layer choice.
        # Temporal edits require separate explicit layer-anchor semantics.
        if active.graphic is not None:
            code=tuple(active.graphic)
            for p in list(plans):
                if p.graphic is not None or _key(p.removed,p.order,p.trim,p.rates)!=_key(active.removed,active.order,active.trim,active.rates):
                    continue
                changes=sum(a!=b for a,b in ((p.crop,active.crop),(p.music,active.music),(p.dip_ms,active.dip_ms)))
                if changes!=1:
                    continue
                try:
                    _graphic(fixture,p,code)
                except revisions.Conflict:
                    continue
        # Materialize alternative graphic choices only for the active montage.
        parent = _dipped(fixture,parent,active.dip_ms)
        for code in revisions.FIXTURE_GRAPHICS:
            try:
                _graphic(fixture,parent,code)
            except revisions.Conflict:
                continue
        if corrections is not None or style is not None:
            projected=[]
            provenance={}
            tokens=_tokens(corrections)
            for p in plans:
                op=_op_for_preview(p,last,corrections)
                raw=_materialize_revision(fixture,op,provenance)
                projected.append(p.model_copy(update={"plan_sha256":hashlib.sha256(raw).hexdigest(),"subtitle_tokens":tokens,"subtitle_style":style}))
            plans=projected
            if tokens is not None:
                sentences=[s.model_copy(update={"text":tokens[s.number-1]}) for s in sentences]
        return CutDemoView(enabled=True,source_duration=duration,sentences=sentences,
            initial_plan_sha256=hashlib.sha256(choices[()]).hexdigest(),
            plans=plans,revision=head.number,plan_sha256=head.plan_sha256,
            clip_uid=dict(head.clip_uids)["r01"],current_removed=active.removed,
            soundtracks=_soundtrack_catalog(),visual_assets=_visual_catalog(),insert_options=_insert_options(head,active),longform_review=synthetic_review(),
            history=[CutSelectionEvent(revision=i,removed=list(op.removed),
                                       order=list(op.order) if op.order is not None else None,
                                       trim=list(op.trim) if op.trim is not None else None,
                                       rates=list(op.rates) if op.rates is not None else None,
                                       crop=list(op.crop) if op.crop is not None else None,
                                       music=list(op.music) if op.music is not None else None,
                                       dip_ms=op.dip_ms,
                                       graphic=list(op.graphic) if op.graphic is not None else None,
                                       candidate_plan_sha256=op.candidate_plan_sha256,
                                       navigation=op.navigation,subtitle_tokens=_tokens(op.corrections),subtitle_style=op.subtitle_style)
                     for i,op in reversed(list(enumerate(history,1)))])


def view(root: Path, enabled: bool) -> CutDemoView:
    if not enabled:
        return CutDemoView(enabled=False,source_duration=0,sentences=[],plans=[],
            revision=0,plan_sha256="",clip_uid="",current_removed=[],history=[],soundtracks=[],visual_assets=[],insert_options=[],longform_review=None)
    try:
        fixture = _fixture()
        path = _path(root)
        if path.exists():
            with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=5)) as conn:
                store = revisions.Store(conn,initialize=False)
                if store.has_project(_PROJECT):
                    return _view(store,fixture)
        with closing(sqlite3.connect(":memory:")) as conn:
            store = revisions.Store(conn)
            _initial(store,fixture[3])
            return _view(store,fixture)
    except (sqlite3.Error,OSError,ValueError,revisions.Conflict):
        raise HTTPException(503,"synthetic cut storage unavailable") from None


def preview_graphic(root: Path, enabled: bool, base_revision: int,
                    base_plan_sha256: str, clip_uid: str, graphic: str) -> CutPreview:
    """Read-only, exact current-montage candidate; no persisted draft or asset input."""
    if not enabled:
        raise HTTPException(409,"synthetic editor disabled")
    if not re.fullmatch(r"(?:[0-9]{1,5}(?:,[0-9]{1,5}){6}(?:(?:,[0-9]{1,5}){7}){0,3}|1000(?:,[0-9]{1,5}){9}(?:(?:,[0-9]{1,5}){9}){0,3}|1001(?:,[0-9]{1,5}){10}(?:(?:,[0-9]{1,5}){10}){0,3}|1002(?:,[0-9]{1,5}){11}(?:(?:,[0-9]{1,5}){11}){0,3})",graphic):
        raise HTTPException(422,"invalid graphic parameters")
    state = view(root,enabled)
    if (state.revision != base_revision or state.plan_sha256 != base_plan_sha256
            or state.clip_uid != clip_uid):
        raise HTTPException(409,"synthetic cut revision conflict")
    active = next(p for p in state.plans if p.plan_sha256==state.plan_sha256)
    order = tuple(active.order)
    try:
        op = revisions.FixtureSelection(action="select-fixture",op_id="preview",
             project_id=_PROJECT,clip_uid=clip_uid,base_revision=base_revision,
             base_plan_sha256=base_plan_sha256,candidate_plan_sha256=base_plan_sha256,
             removed=tuple(active.removed),order=order if order!=tuple(sorted(order)) else None,
             trim=tuple(active.trim) if active.trim is not None else None,
             rates=tuple(active.rates) if active.rates is not None else None,
             crop=tuple(active.crop) if active.crop is not None else None,
             music=tuple(active.music) if active.music is not None else None,
             dip_ms=active.dip_ms,graphic=tuple(map(int,graphic.split(","))),corrections=_corrections(active.subtitle_tokens),subtitle_style=active.subtitle_style)
        return _preview_revision(op)
    except (ValueError,revisions.Conflict):
        raise HTTPException(409,"graphic incompatible with montage") from None


def _preview_revision(op):
    fixture=_fixture()
    p=_selection(fixture,op.model_copy(update={"corrections":None,"subtitle_style":None}))
    raw=_materialize_revision(fixture,op)
    return p.model_copy(update={"plan_sha256":hashlib.sha256(raw).hexdigest(),"subtitle_tokens":_tokens(op.corrections),"subtitle_style":op.subtitle_style})


def preview_subtitle(root: Path, enabled: bool, base_revision: int,
                     base_plan_sha256: str, clip_uid: str, number: int,
                     replacement: str) -> CutPreview:
    state=view(root,enabled)
    if (not state.enabled or state.revision!=base_revision or
            state.plan_sha256!=base_plan_sha256 or state.clip_uid!=clip_uid):
        raise HTTPException(409,"synthetic cut revision conflict")
    active=next(p for p in state.plans if p.plan_sha256==state.plan_sha256)
    if number not in active.order or not 1<=len(replacement)<=80:
        raise HTTPException(422,"invalid subtitle anchor or token")
    tokens=[s.text for s in state.sentences]
    if tokens[number-1]==replacement:
        raise HTTPException(409,"subtitle unchanged")
    tokens[number-1]=replacement
    try:
        template=revisions.FixtureSelection(action="select-fixture",op_id="preview",
            project_id=_PROJECT,clip_uid=clip_uid,base_revision=base_revision,
            base_plan_sha256=base_plan_sha256,candidate_plan_sha256=base_plan_sha256,removed=(),subtitle_style=active.subtitle_style)
        return _preview_revision(_op_for_preview(active,template,_corrections(tokens)))
    except (ValueError,revisions.Conflict):
        raise HTTPException(422,"invalid subtitle correction") from None


def preview_style(root: Path, enabled: bool, base_revision: int,
                  base_plan_sha256: str, clip_uid: str, style: str) -> CutPreview:
    state=view(root,enabled)
    if (not state.enabled or state.revision!=base_revision or
            state.plan_sha256!=base_plan_sha256 or state.clip_uid!=clip_uid):
        raise HTTPException(409,"synthetic cut revision conflict")
    active=next(p for p in state.plans if p.plan_sha256==state.plan_sha256)
    if style in ("default","classic","accent","minimal"):
        chosen = None if style == "default" else style
    else:
        try:
            if len(style) > 160:
                raise ValueError("style too long")
            chosen = CustomSubtitleStyle.model_validate_json(style)
        except ValueError:
            raise HTTPException(422,"invalid subtitle style") from None
    if chosen==active.subtitle_style:
        raise HTTPException(409,"subtitle style unchanged")
    try:
        template=revisions.FixtureSelection(action="select-fixture",op_id="preview",
            project_id=_PROJECT,clip_uid=clip_uid,base_revision=base_revision,
            base_plan_sha256=base_plan_sha256,candidate_plan_sha256=base_plan_sha256,
            removed=(),subtitle_style=chosen)
        return _preview_revision(_op_for_preview(active,template,_corrections(active.subtitle_tokens)))
    except (ValueError,revisions.Conflict):
        raise HTTPException(422,"invalid subtitle style") from None


def command(root: Path, enabled: bool, body: CutCommand) -> CutDemoView:
    if not enabled:
        raise HTTPException(409,"synthetic editor disabled")
    try:
        op = revisions.FixtureSelection(action="select-fixture",project_id=_PROJECT,
              **{**body.model_dump(exclude={"subtitle_tokens"}),"corrections":_corrections(body.subtitle_tokens),"removed":tuple(body.removed),
                 "order":tuple(body.order) if body.order is not None else None,
                 "trim":tuple(body.trim) if body.trim is not None else None,
                 "rates":tuple(body.rates) if body.rates is not None else None,
                 "crop":tuple(body.crop) if body.crop is not None else None,
                 "music":tuple(body.music) if body.music is not None else None,
                 "graphic":tuple(body.graphic) if body.graphic is not None else None})
    except (ValueError,revisions.Conflict):
        raise HTTPException(422,"invalid synthetic cut selection") from None
    try:
        fixture = _fixture()
        choices = fixture[3]
        key = op.selection_key
        _materialize_revision(fixture,op)
        raw = choices.get(key)
        if raw is None or hashlib.sha256(raw).hexdigest()!=op.candidate_plan_sha256:
            raise revisions.Conflict("fixture candidate unavailable")
        path = _path(root)
        with closing(sqlite3.connect(path,timeout=5)) as conn:
            store = revisions.Store(conn)
            _initial(store,choices)
            history = store.selection_history(_PROJECT)
            if history:
                _materialize_revision(fixture,history[-1])
            store.select_fixture(op,choices=choices,max_revision=_MAX_REVISION)
            return _view(store,fixture)
    except revisions.Conflict:
        raise HTTPException(409,"synthetic cut revision conflict") from None
    except ValueError:
        raise HTTPException(422,"invalid synthetic cut selection") from None
    except (sqlite3.Error,OSError):
        raise HTTPException(503,"synthetic cut storage unavailable") from None
