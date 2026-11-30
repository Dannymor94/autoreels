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
