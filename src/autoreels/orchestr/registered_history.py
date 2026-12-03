"""Shared registered text/cut history in the existing immutable revision table.

No migration, extra table, new planner or client-supplied Manifest. Only simple
planned hard-cut body windows may be removed; all source subtitle anchors
remain in the stored plan. Undo/redo restore exact historical bytes.
"""
from typing import Literal
from pydantic import BaseModel,ConfigDict
from . import editor_revisions as revisions
from .plan_view import project_plan,MAX_PLAN_BYTES
from autoreels.core.models import Manifest


class TimelineCommand(BaseModel):
    model_config=ConfigDict(frozen=True,strict=True,extra="forbid")
    action: Literal["remove-window","undo","redo"]
    op_id: str
    base_revision: int
    base_plan_sha256: str
    clip_uid: str
    window_index: int | None


class TimelineOperation(TimelineCommand):
    project_id: revisions.OpaqueId
    op_id: revisions.OpaqueId
    base_plan_sha256: revisions.Digest
    clip_uid: revisions.Digest


def history(store,project_id):
    events=[]
    for raw in store._history_payloads(project_id):
        # The two operation schemas are disjoint; malformed payloads fail closed.
        try:
            op=revisions.Correction.model_validate_json(raw)
        except ValueError:
            try:
                op=TimelineOperation.model_validate_json(raw)
            except ValueError as exc:
                raise revisions.Conflict("incompatible registered history") from exc
        if op.project_id!=project_id:
            raise revisions.Conflict("registered history project mismatch")
        events.append(op)
    return events


def stacks(events):
    # The active path starts at the exact imported revision; stack entries
    # refer to the revision that first committed an edit, not an undo copy.
    undo=[0]
    redo=[]
    for n,op in enumerate(events,1):
        if op.base_revision!=n-1:
            raise revisions.Conflict("invalid registered history sequence")
        if op.action in ("edit","remove-window"):
            undo.append(n)
            redo.clear()
        elif op.action=="undo":
            if len(undo)<2:
                raise revisions.Conflict("invalid registered undo")
            redo.append(undo.pop())
        elif op.action=="redo":
            if not redo:
                raise revisions.Conflict("invalid registered redo")
            undo.append(redo.pop())
        else:
            raise revisions.Conflict("unknown registered history action")
    return undo,redo


def _reel(base,uid):
    aliases=[alias for alias,key in base.clip_uids if key==uid]
    manifest=base.manifest()
    matches=[(i,r) for i,r in enumerate(manifest.reels) if r.id in aliases]
    if len(aliases)!=1 or len(matches)!=1:
        raise revisions.Conflict("unknown registered clip")
    return manifest,*matches[0]


def _simple_body(r):
    # Same narrow contract for edits and their render-only word projection.
    if (not r.planned or r.speed!=1.0 or r.cold_open is not None
            or r.reordered or r.window_rates is not None or r.beat_gap_sec is not None
            or r.montage or r.fx or r.title_overlay or r.open_thought or r.marks
            or r.zoom_source_t0 is not None or r.c_close_ranges or r.background_track is not None
            or r.seam_dip_ms is not None or r.visual_layers()
            or any(x is not None for x in (r.r0_start,r.r0_end,r.subtitle_gate,
                r.tail_last_word_end,r.head_first_word_start,r.tail_next_word_start))
            or not r.segments or any(s.window_cut or s.close_intervals or s.prerolled for s in r.segments)):
        return False
    r.check_segments()
    return not any(w.t0<t<w.t1 for s in r.segments for t in (s.start,s.end) for w in r.subtitles)


def render_projection(manifest: Manifest) -> Manifest:
    """Transient render projection of the retained simple body windows.

    Preserve the editor's immutable source anchors; legacy render checks see
    only the words intended for playback. Never truncate a word or move a
    boundary. Complex reels retain ordinary renderer semantics.
    """
    reels=[]
    for r in manifest.reels:
        if _simple_body(r):
            active=[w for w in r.subtitles
                    if any(s.start<=w.t0<s.end and w.t1<=s.end for s in r.segments)]
            r=r.model_copy(update={"subtitles":active})
        reels.append(r)
    return manifest.model_copy(update={"reels":reels})


def removable_windows(base,uid):
    _,_,r=_reel(base,uid)
    if not _simple_body(r) or len(r.segments)<2:
        return []
    total=r.playback_duration()
    return [i for i,s in enumerate(r.segments) if total-(s.end-s.start)>=0.5]


def _remove(base,op):
    if op.window_index not in removable_windows(base,op.clip_uid):
        raise revisions.Conflict("unsupported or last montage window")
    manifest,i,r=_reel(base,op.clip_uid)
    kept=[s for k,s in enumerate(r.segments) if k!=op.window_index]
    changed=r.model_copy(update={"segments":kept,"start":kept[0].start,"end":kept[-1].end})
    changed.check_segments()
    reels=list(manifest.reels)
    reels[i]=changed
    raw=manifest.model_copy(update={"reels":reels}).model_dump_json().encode()
    validated=Manifest.model_validate_json(raw)
    validated.reels[i].check_segments()
    project_plan(raw,manifest.source.removesuffix(".mp4"),r.id)
    return raw


def apply(store,op,*,max_revision):
    """Reuse the Store transaction, global operation ID and existing CAS."""
    if isinstance(op,TimelineOperation):
        if op.base_revision<0 or (op.action=="remove-window")!=(op.window_index is not None) or (
                op.window_index is not None and op.window_index<0):
            raise ValueError("invalid timeline selection")
    elif not isinstance(op,revisions.Correction):
        raise ValueError("invalid registered operation")
    payload=op.model_dump_json()
    with store._tx():
        prior=store.conn.execute("SELECT project_id,revision,op_payload FROM editor_revisions_v1 WHERE op_id=?",(op.op_id,)).fetchone()
        if prior:
            if prior[0]!=op.project_id or prior[2]!=payload:
                raise revisions.Conflict("operation ID already bound")
            return store._read(prior[0],prior[1])
        base=store.current(op.project_id)
        if (base.number,base.plan_sha256)!=(op.base_revision,op.base_plan_sha256):
            raise revisions.Conflict("stale registered revision")
        events=history(store,op.project_id)
        if len(events)!=base.number or base.number>=max_revision:
            raise revisions.Conflict("registered history unavailable or full")
        undo,redo=stacks(events)
        _reel(base,op.clip_uid)
        if op.action=="edit":
            raw=revisions.corrected_bytes(base,op)
        elif op.action=="remove-window":
            raw=_remove(base,op)
        else:
            if op.action=="undo":
                if len(undo)<2:
                    raise revisions.Conflict("no undo")
                target=undo[-1]
                target_revision=undo[-2]
            else:
                if not redo:
                    raise revisions.Conflict("no redo")
                target=target_revision=redo[-1]
            original=events[target-1]
            if original.clip_uid!=op.clip_uid:
                raise revisions.Conflict("history clip changed")
            raw=store._read(op.project_id,target_revision).plan_bytes
            if isinstance(op,revisions.Correction):
                if not isinstance(original,revisions.Correction):
                    raise revisions.Conflict("history action target changed")
                before,after=((original.replacement,original.expected_text) if op.action=="undo" else
                              (original.expected_text,original.replacement))
                if (op.word_index,op.expected_text,op.replacement)!=(original.word_index,before,after):
                    raise revisions.Conflict("history action target changed")
                if Manifest.model_validate_json(revisions.corrected_bytes(base,op))!=Manifest.model_validate_json(raw):
                    raise revisions.Conflict("history target bytes inconsistent")
        if len(raw)>MAX_PLAN_BYTES or raw==base.plan_bytes:
            raise revisions.Conflict("unchanged or oversized registered revision")
        number=base.number+1
        store.conn.execute("INSERT INTO editor_revisions_v1 VALUES(?,?,?,?,?,?)",
            (op.project_id,number,revisions._sha(raw),raw,op.op_id,payload))
        return store._read(op.project_id,number)


def label(op):
    if op.action=="remove-window":
        return f"Удалён фрагмент {op.window_index+1}"
    if op.action=="undo":
        return "Отмена"
    if op.action=="redo":
        return "Повтор"
    return f"{op.expected_text} → {op.replacement}"
