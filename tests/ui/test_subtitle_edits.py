"""Corrections survive bounded simple-body editing proposals."""
import pytest
from autoreels.cloud.plan import ManualPlanParams, build_manual_plan
from autoreels.core.models import Reel, Word
from autoreels.orchestr import sentence_edit as edit
from autoreels.orchestr.subtitle_edits import (
    SourceWordCorrection, SubtitleCorrections, SubtitleEditError,
    project_tokens, transcript_digest,
)


def fixture():
    words = [Word(word=text, t0=float(i), t1=i + .9)
             for i, text in enumerate(("Превет.", "Лишнее.", "Превет."))]
    args = dict(words=words, sentences=[[w] for w in words],
                smap={"words": [{"idx": i, "t0": w.t0, "t1": w.t1,
                                 "audible_start": i + .2, "audible_end": i + .8}
                                for i, w in enumerate(words)], "boundaries": []},
                params=ManualPlanParams(seam_pad_sec=.15), source_duration=3.0)
    def reel(play):
        plan = build_manual_plan(**args, play=play)
        assert not plan.errors
        return Reel(id="r01", start=plan.start, end=plan.end, score=80, hook="",
                    title="fixture", description="fixture", planned=True,
                    segments=[s for w in plan.body for s in w.segments()],
                    subtitles=plan.subtitles, tail_last_word_end=plan.last_audible_end,
                    tail_next_word_start=plan.next_onset,
                    reordered=tuple(sorted(play)) != play)
    return args, reel


def test_correction_survives_cut_reorder_and_trim():
    args, reel = fixture()
    original = reel((1, 2, 3))
    fixes = SubtitleCorrections(transcript_sha256=transcript_digest(args["words"]),
                               edits=(SourceWordCorrection(index=2, expected="Превет.",
                                                           replacement="Привет."),))
    def corrected(r, play):
        plan = build_manual_plan(**args, play=play)
        assert r.subtitles == plan.subtitles
        return r.model_copy(update={"subtitles": project_tokens(
            r.subtitles, source_keys=plan._subtitle_source_keys,
            **{k: args[k] for k in ("words", "sentences")},
            play=play, corrections=fixes)})
    base = corrected(original, (1, 2, 3))
    assert [w.word for w in base.subtitles] == ["Превет.", "Лишнее.", "Привет."]
    proposal = edit.remove_sentences(base, play=(1, 2, 3), selected=(2,),
                                     corrections=fixes, **args)
    assert [w.word for w in proposal.plan.subtitles] == ["Превет.", "Привет."]
    cut = corrected(reel((1, 3)), (1, 3))
    assert cut.subtitles == proposal.plan.subtitles
    reordered = edit.reorder_sentences(cut, play=(1, 3), order=(3, 1),
                                       corrections=fixes, **args)
    assert [w.word for w in reordered.subtitles] == ["Привет.", "Превет."]
    old = reordered.effective_segments()[0]
    trimmed = edit.trim_silence(reordered, play=(3, 1), segment_index=0,
                                start=max(old.start, 2.125), end=min(old.end, 2.875),
                                corrections=fixes, **args)
    assert [w.word for w in trimmed.subtitles] == ["Привет.", "Превет."]
    assert trimmed.subtitles[0].t0 != reordered.subtitles[0].t0
    assert corrected(reel((1,)), (1,)).subtitles[0].word == "Превет."
    assert corrected(reel((1, 2, 3)), (1, 2, 3)) == base
    assert original == reel((1, 2, 3))
    with pytest.raises(edit.Unavailable, match="cannot be reproduced"):
        edit.remove_sentences(base, play=(1, 2, 3), selected=(2,), **args)


@pytest.mark.parametrize("replacement", ["Превет.", "два слова", "{\\pos(0,0)}", "\\N"])
def test_unsafe_or_unchanged_token_is_rejected(replacement):
    args, reel = fixture()
    fixes = SubtitleCorrections(transcript_sha256=transcript_digest(args["words"]),
        edits=(SourceWordCorrection(index=2, expected="Превет.", replacement=replacement),))
    with pytest.raises(SubtitleEditError):
        project_tokens(reel((1, 2, 3)).subtitles,
                       source_keys=build_manual_plan(**args, play=(1, 2, 3))._subtitle_source_keys,
                       words=args["words"],
                       sentences=args["sentences"], play=(1, 2, 3), corrections=fixes)


def test_stale_digest_and_duplicate_anchor_fail_closed():
    args, reel = fixture()
    op = SourceWordCorrection(index=2, expected="Превет.", replacement="Привет.")
    digest = transcript_digest(args["words"])
    for fixes in (SubtitleCorrections(transcript_sha256="f"*64, edits=(op,)),
                  SubtitleCorrections(transcript_sha256=digest, edits=(op, op))):
        with pytest.raises(SubtitleEditError):
            project_tokens(reel((1, 2, 3)).subtitles,
                       source_keys=build_manual_plan(**args, play=(1, 2, 3))._subtitle_source_keys,
                       words=args["words"],
                           sentences=args["sentences"], play=(1, 2, 3), corrections=fixes)


def test_equal_tokens_cannot_hide_swapped_source_anchors():
    args, reel = fixture()
    plan = build_manual_plan(**args, play=(1, 2, 3))
    assert plan._subtitle_source_keys == (0, 1000, 2000)
    assert build_manual_plan(**args, play=(3, 1))._subtitle_source_keys == (2000, 0)
    fixes = SubtitleCorrections(transcript_sha256=transcript_digest(args["words"]),
        edits=(SourceWordCorrection(index=2, expected="Превет.", replacement="Привет."),))
    with pytest.raises(SubtitleEditError, match="ambiguous subtitle projection"):
        project_tokens(plan.subtitles, source_keys=(2000, 1000, 0),
                       words=args["words"], sentences=args["sentences"],
                       play=(1, 2, 3), corrections=fixes)



def test_mixed_fixture_history_survives_reopen(tmp_path):
    import hashlib
    import sqlite3
    from contextlib import closing
    from autoreels.orchestr import synthetic_cut as cut, editor_revisions as revisions

    fixture = cut._fixture()
    words, _, _ = cut._fixture_speech()
    fixes = SubtitleCorrections(transcript_sha256=transcript_digest(words), edits=(
        SourceWordCorrection(index=2, expected="Продолжение.", replacement="Финал."),))
    db = tmp_path / "mixed.sqlite"
    def operation(base, name, removed=(), corrections=None, navigation=None, order=None):
        op = revisions.FixtureSelection(action="select-fixture", op_id=name,
            project_id=base.project_id, clip_uid=dict(base.clip_uids)["r01"],
            base_revision=base.number, base_plan_sha256=base.plan_sha256,
            candidate_plan_sha256="0"*64, removed=removed, order=order,
            corrections=corrections, navigation=navigation)
        raw = cut._materialize_revision(fixture, op)
        return op.model_copy(update={"candidate_plan_sha256":hashlib.sha256(raw).hexdigest()})
    def tokens(rev):
        return [w.word for w in rev.manifest().reels[0].subtitles]
    with closing(sqlite3.connect(db)) as conn:
        store = revisions.Store(conn)
        initial = cut._initial(store, fixture[3])
        edit_op = operation(initial, "edit", corrections=fixes)
        changed = cut.select_revision_internal(store, edit_op)
        assert tokens(changed) == ["Начало.", "Лишнее.", "Финал."]
        assert changed.clip_uids == initial.clip_uids
        before = initial.manifest()
        expected = before.reels[0].model_copy(update={"subtitles":[
            *before.reels[0].subtitles[:2],
            before.reels[0].subtitles[2].model_copy(update={"word":"Финал."})]})
        assert changed.manifest() == before.model_copy(update={"reels":[expected]})
        with pytest.raises(revisions.Conflict, match="cannot change"):
            cut.select_revision_internal(store, operation(changed, "drop", removed=(3,)))
        assert store.current(cut._PROJECT) == changed
        removed_op = operation(changed, "remove", removed=(3,), corrections=fixes)
        removed = cut.select_revision_internal(store, removed_op)
        assert tokens(removed) == ["Начало.", "Лишнее."]
        assert store.selection_history(cut._PROJECT)[-1].corrections == fixes
        assert cut.select_revision_internal(store, edit_op) == changed
        assert store.current(cut._PROJECT) == removed
    with closing(sqlite3.connect(db)) as conn:
        store = revisions.Store(conn)
        assert store.current(cut._PROJECT) == removed
        undo = cut.select_revision_internal(store, operation(removed, "undo-cut",
                        corrections=fixes, navigation="undo"))
        assert undo.plan_bytes == changed.plan_bytes
        redo = cut.select_revision_internal(store, operation(undo, "redo-cut",
                        removed=(3,), corrections=fixes, navigation="redo"))
        assert redo.plan_bytes == removed.plan_bytes
        restored = cut.select_revision_internal(store, operation(redo, "restore", corrections=fixes))
        assert restored.plan_bytes == changed.plan_bytes
        reordered = cut.select_revision_internal(store, operation(restored, "reorder",
                            corrections=fixes, order=(3,1,2)))
        assert tokens(reordered) == ["Финал.", "Начало.", "Лишнее."]
        assert store.fixture_stacks(store.selection_history(cut._PROJECT), initial.plan_sha256)[0][-1][1] == reordered.plan_sha256
        with pytest.raises(revisions.Conflict, match="stale"):
            cut.select_revision_internal(store, operation(restored, "stale", corrections=fixes))
        assert store.current(cut._PROJECT) == reordered



def test_style_revision_preserves_text_and_timing(tmp_path):
    import hashlib
    import sqlite3
    from contextlib import closing
    from autoreels.core.models import Manifest
    from autoreels.orchestr import synthetic_cut as cut, editor_revisions as revisions

    fixture=cut._fixture()
    with closing(sqlite3.connect(tmp_path/"style.sqlite")) as db:
        store=revisions.Store(db)
        initial=cut._initial(store,fixture[3])
        assert b'"subtitle_style"' not in initial.plan_bytes
        assert Manifest.model_validate_json(initial.plan_bytes).model_dump_json().encode()==initial.plan_bytes
        def op(base,name,style=None,removed=(),navigation=None):
            value=revisions.FixtureSelection(action="select-fixture",op_id=name,
                project_id=base.project_id,clip_uid=dict(base.clip_uids)["r01"],
                base_revision=base.number,base_plan_sha256=base.plan_sha256,
                candidate_plan_sha256="0"*64,removed=removed,subtitle_style=style,navigation=navigation)
            raw=cut._materialize_revision(fixture,value)
            return value.model_copy(update={"candidate_plan_sha256":hashlib.sha256(raw).hexdigest()})
        style_op=op(initial,"accent","accent")
        styled=cut.select_revision_internal(store,style_op)
        assert styled.clip_uids==initial.clip_uids and styled.plan_sha256!=initial.plan_sha256
        original=initial.manifest()
        assert styled.manifest()==original.model_copy(update={"reels":[original.reels[0].model_copy(update={"subtitle_style":"accent"})]})
        assert cut.select_revision_internal(store,style_op)==styled
        with pytest.raises(revisions.Conflict,match="style cannot change"):
            cut.select_revision_internal(store,op(styled,"invalid",None,(2,)))
        removed=cut.select_revision_internal(store,op(styled,"cut","accent",(2,)))
        assert removed.manifest().reels[0].subtitle_style=="accent"
        restored=cut.select_revision_internal(store,op(removed,"undo-cut","accent",navigation="undo"))
        assert restored.plan_bytes==styled.plan_bytes
        undo=cut.select_revision_internal(store,op(restored,"undo-style",navigation="undo"))
        assert undo.plan_bytes==initial.plan_bytes
        redo=cut.select_revision_internal(store,op(undo,"redo-style","accent",navigation="redo"))
        assert redo.plan_bytes==styled.plan_bytes


def test_caption_presets_preserve_legacy_config_and_ass():
    from pathlib import Path
    import yaml
    from autoreels.core.config import SubtitlesConfig
    from autoreels.local.subtitles import build_ass, caption_preset
    cfg=SubtitlesConfig.model_validate(yaml.safe_load((Path(__file__).resolve().parents[2]/"config/subtitles.yaml").read_text()))
    old=cfg.model_dump()
    words=[Word(word="Привет.",t0=.2,t1=.8)]
    assert caption_preset(cfg,None) is cfg
    baseline=build_ass(words,cfg=cfg,clip_start=0)
    assert baseline==build_ass(words,cfg=caption_preset(cfg,None),clip_start=0)
    styles=[caption_preset(cfg,s) for s in ("classic","accent","minimal")]
    assert [(s.font_size,s.position_v,s.text_color,s.fill_enabled) for s in styles]==[
        (120,156,"FFFFFF",True),(144,336,"FFE000",True),(96,240,"FFFFFF",False)]
    ass=[build_ass(words,cfg=s,clip_start=0) for s in styles]
    assert len(set(ass))==3
    assert len(set(tuple(l for l in text.splitlines() if l.startswith("Dialogue:")) for text in ass))==1
    assert cfg.model_dump()==old
