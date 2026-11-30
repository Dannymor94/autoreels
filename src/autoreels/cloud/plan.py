"""Manual-path render plan — docs/REEL_SPEC.md §1–§4 as ONE pure function.

Why this module exists: on the human path a dozen stages (snap, padding, dangling repair, end
repair, filler cuts, seam refinement, tail air, two-shot passes …) each moved clip boundaries by
Whisper times, and each one's fix broke another. The reviewer's line already says exactly which
sentences play, in which order, which one is the hook and which ones get the close shot. This
module turns that into the final plan in one place:

* windows  = runs of consecutive played sentences; cut points come from the speech map
  (audible start/end of the boundary WORDS), never from Whisper times or time-based membership;
* shots    = cold open close; body starts wide; every seam flips; c: sentences close — nothing else;
* ending   = last word audible end + end_air_sec, never into the next speech onset;
* subtitles = exactly the words of the played sentences.

No ffmpeg, no config objects, no manifest I/O — numbers in, numbers out. Callers inject the speech
map (a dict as stored in transcripts/<stem>.speechmap.json) and, optionally, a next-speech-onset
function so render-time checks and the plan agree on what "next speech" is.
"""
from __future__ import annotations

import bisect
from dataclasses import dataclass, field
from typing import Callable, Iterable, Sequence

from autoreels.core.models import Segment, Word, make_segment

_EPS = 1e-3
_SUB_MARGIN = 0.05   # subtitle starts stay this far inside their window (> half a frame at 10+ fps)


@dataclass(frozen=True)
class ManualPlanParams:
    """Numbers from config (r0.yaml / render.yaml). Defaults mirror the shipped config."""

    seam_pad_sec: float = 0.04        # air kept at an internal seam, inside the silence between words
    start_pad_sec: float = 0.0        # M142: air before the clip's FIRST sound (body start, cold open); 0 = seam_pad_sec
    start_preroll_sec: float = 0.0    # M146: a glued first word starts this much earlier, in the tail of the word before
    end_air_sec: float = 0.30         # air after the last word (REEL_SPEC §4)
    hook_min_sec: float = 0.30        # M60: a cold open shorter than this (or reversed) is skipped
    onset_margin_sec: float = 0.06    # never closer than this to the next speech onset
    hook_replay_min_pos: float = 0.5  # hook replays in the body only from this body fraction on
    accent_min_sec: float = 3.0       # a close shot after a seam lasts at least this long …
    accent_max_sec: float = 8.0       # … and at most this long, then the window goes back to wide
    # M42: speech between two consecutive played sentences that is in no sentence of the clip (a
    # short block the block builder dropped, a filtered block between two merged ones) was never
    # shown to the reviewer: from this much of it on, the window is split there (a seam) instead
    # of playing it without subtitles.
    unseen_split_sec: float = 0.3
    # A played sentence whose words share this much of their sound with words that are in no
    # sentence of the clip: Whisper put two texts on one stretch of audio (IMG_6848 «Возможно, вы не
    # понимаете…» with 20 ms word times, aligned over «…который любит себя»). The sentence cannot be
    # played with its own subtitles — the plan reports an error (manual choice is not revised).
    shared_sound_sec: float = 0.3
    # REEL_SPEC §1.4 filler cut (off = previous output): inside a window, the stretch between two
    # played words that holds untranscribed speech («э», «ммм») or a long silence is cut out,
    # leaving a short pause. Cut edges stay in the gap between the words — never inside a word.
    filler_cut: bool = False
    filler_min_sec: float = 0.15      # untranscribed speech in a gap ≥ this = a filler to remove …
    pause_max_sec: float = 0.40       # … or a gap longer than this = a pause to shorten
    keep_word_sec: float = 0.10       # pause kept between two words of one sentence
    keep_sentence_sec: float = 0.25   # pause kept between two sentences
    min_cut_sec: float = 0.30         # shorter removals are not worth a jump cut
    edge_min_sec: float = 0.05        # a cut never starts/ends closer than this to a word
    max_removed_share: float = 0.40   # never remove more than this share of a window
    jump_max: float = 2.0             # a cut whose picture jump exceeds this × typical motion …
    jump_mask: bool = False           # … is masked by switching wide↔close (punch-in) instead of left in
    min_cut_spacing_sec: float = 0.0  # cuts at least this far apart (largest removals win)
    mask_min_gap_sec: float = 0.0     # a masking shot switch at least this far from any other shot change
    mask_filler_only: bool = False    # mask only cuts that remove a sound («мм», «аа»), not a bare pause
    # M72 (owner on m70-tempo: «когда дёргается изредка — норм, когда много раз подряд — сильно заметно»):
    # every cut, masked or not, stays at least this far from any other picture change (a seam, a shot
    # switch, another cut) — no bursts of jumps. 0 = off (the previous cuts).
    change_gap_sec: float = 0.0
    # M126 (owner: «много вводных слов у человека, который говорит»; «2 можно делать не часто, иначе вернётся
    # дёрганье»): standalone filler words (filler_words, a phrase between punctuation or sentence edges — never one
    # that carries the clause) — hidden from the subtitles (subs_hide_fillers; the sound keeps them) and/or cut from
    # the sound (filler_word_cut: a candidate of the filler cut, under its spacing, jump, mask and share rules, so
    # rarely). Both off = the previous output.
    filler_words: tuple = ()
    subs_hide_fillers: bool = False
    filler_word_cut: bool = False
    # M79 (owner on PXL_20260729_copy r07: the interviewer «зависает на несколько секунд между слов» — a thinking
    # pause the profile left in because the face moved during it): a pause at least this long is always shortened —
    # a visible jump is masked by a wide↔close switch, the spacing rules (min_cut_spacing_sec, change_gap_sec,
    # mask_min_gap_sec) and the max_removed_share cap do not hold it back; seconds of dead air are worse than one
    # switch. 0 = off.
    long_pause_sec: float = 0.0
    # M215 (M79 open defect, m126: long pauses skipping the spacing rules gave bursts of cuts in r03/r08/r12): a long
    # pause still skips min_cut_spacing_sec and the share cap, but never comes closer than this to another picture
    # change. 0 = as before M215 (no limit).
    long_pause_gap_sec: float = 0.0
    # M217 (Codex review of M215, confirmed by running the planner): the gaps above are measured in source time, but
    # after the cuts the pieces move together — two long pauses 0.7 s apart left 0.67 s of speech between two jumps.
    # True: a cut is kept only when the piece it would leave beside another change is at least the gap long in PLAYED
    # time; the window's end counts as a change too (a seam with the next piece). False = as before M217.
    gaps_after_cuts: bool = False
    # M50 montage: air kept on each side of a seam between two PIECES (parts of the source far
    # apart), inside the silence around the boundary words — a natural pause instead of a jump.
    # Only used where build_manual_plan gets `breaks`; without them the plan is unchanged.
    break_pad_sec: float = 0.20
    # M53: no shot (wide or close) lasts longer than this inside a window — a switch is added at a
    # keyword (k:, a punch-in on the word), else a sentence boundary, else a word boundary; every
    # shot stays at least min_shot_sec. None = off (the previous plan).
    max_static_sec: float | None = None
    min_shot_sec: float = 3.0
    # M53c (owner: «каждые 6 с наплыв — часто; наплыв нужен на важном или на стыке»): the close
    # shot lands on a keyword (k:) and lasts to the end of its sentence (at least min_shot_sec);
    # no other switches besides the seam accents. False = off.
    emphasis_keys: bool = False
    # M74 (owner: «после крючка сильно резко идёт тело»): silence kept after the cold open and before the body's
    # first word — only real silence (never into the next speech, onset_margin_sec away from it), so the hook and
    # the start of the clip are heard as two things. 0 = off (the previous windows).
    hook_air_sec: float = 0.0
    # M173 (owner on 09h33 m163 r01: hook, 0.7 s of one sentence, then a cut — «нужно отталкиваться от алгоритма, чтобы
    # таких скачков кадра не возникало»): a shot between two picture changes (the clip start, a seam, a cut, a
    # wide↔close switch) shorter than this is reported («short shot»); an automatic clip with one is refused at --apply
    # and its line check drops the sentences of that shot. The cold open and the last shot are not counted. 0 = off.
    short_shot_sec: float = 0.0


@dataclass
class PlannedWindow:
    sentences: list[int]              # 1-based sentence numbers, in play order
    start: float                      # source seconds
    end: float
    shot: str                         # base shot of the window: "wide" | "close"
    close_intervals: list[list[float]] = field(default_factory=list)  # window-relative
    cold_open: bool = False
    cuts: list[list[float]] = field(default_factory=list)  # source-time stretches removed (§1.4)
    cuts_skipped: int = 0             # candidate cuts left in: the face would visibly jump
    cuts_spaced: int = 0              # M72: candidate cuts left in: too close to another picture change
    cuts_long: int = 0                # M79: long pauses cut whatever the spacing / jump rules said
    cuts_long_spaced: int = 0         # M215: long pauses left in: closer than long_pause_gap_sec to another change
    cuts_overlap: int = 0             # M217: left in — would overlap a cut already taken (M136)
    cuts_budget: int = 0              # M217: left in — over max_removed_share of the window
    cuts_crowded: int = 0             # M217: left in — closer than min_cut_spacing_sec to another cut
    cuts_relaxed: int = 0             # M217: taken, then moved or dropped by the short-shot fix (M174)
    cut_flips: list[list[float]] = field(default_factory=list)  # cuts masked by a shot switch
    word_cuts: set = field(default_factory=set)   # M126: keys of filler words whose sound a cut removed
    prerolled: bool = False                        # M146: start was pushed into the previous word's tail
    min_span_sec: float = 0.0                      # M173: no wide/close span inside a piece shorter than this (0 = off)

    @property
    def last_shot(self) -> str:
        if self.shot == "close":
            return "close"
        if self.close_intervals and self.close_intervals[-1][1] >= (self.end - self.start) - _EPS:
            return "close"
        return "wide"

    def segment(self) -> Segment:
        shot, ci = self.shot, [list(c) for c in self.close_intervals]
        if self.min_span_sec > 0 and shot == "wide" and ci:
            shot, ci = _shot_of(_tidy_spans(ci, self.end - self.start, self.min_span_sec), self.end - self.start)
        return make_segment(self.start, self.end).model_copy(update={
            "shot": shot, "close_intervals": ci, "prerolled": self.prerolled})

    def pieces(self) -> list[tuple[float, float]]:
        """Played stretches of the window (source time): the window minus its cuts. M217 (Codex review): a piece whose
        end is not after its start is dropped — two cuts overlapping within _EPS, or a cut reaching the window's edge,
        used to give a reversed piece and `--apply` failed on the whole draft (M136)."""
        out, a = [], self.start
        for c0, c1 in sorted(self.cuts):
            if c0 - a > _EPS:
                out.append((a, c0))
            a = max(a, c1)
        if self.end - a > _EPS:
            out.append((a, self.end))
        return out

    def segments(self) -> list[Segment]:
        """One segment per played piece; the window's close shot spans are carried over, re-based
        to each piece (a piece fully inside a close span becomes a close piece)."""
        if not self.cuts:
            return [self.segment()]
        out = []
        flipped = False
        flips = {(round(c0, 3), round(c1, 3)) for c0, c1 in self.cut_flips}
        cuts = sorted(self.cuts)
        for k, (a, b) in enumerate(self.pieces()):
            if k > 0 and (round(cuts[k - 1][0], 3), round(cuts[k - 1][1], 3)) in flips:
                flipped = not flipped          # punch-in: the jump is masked by the shot switch
            if self.shot == "close":
                spans = [[0.0, b - a]]
            else:
                spans = []
                for c0, c1 in self.close_intervals:
                    s0, s1 = max(c0 + self.start, a), min(c1 + self.start, b)
                    if s1 - s0 > _EPS:
                        spans.append([round(s0 - a, 6), round(s1 - a, 6)])
            if flipped:
                spans = _complement(spans, b - a)
            if self.min_span_sec > 0:
                spans = _tidy_spans(spans, b - a, self.min_span_sec)
            shot, ci = "wide", spans
            if not spans:
                ci = []
            elif len(spans) == 1 and spans[0][0] < _EPS and spans[0][1] > (b - a) - _EPS:
                shot, ci = "close", []
            out.append(make_segment(a, b).model_copy(update={"shot": shot, "close_intervals": ci,
                                                             "window_cut": bool(out),
                                                             "prerolled": self.prerolled if k == 0 else False}))
        return out

    @property
    def played(self) -> float:
        return self.end - self.start - sum(c1 - c0 for c0, c1 in self.cuts)


@dataclass
class ManualPlan:
    windows: list[PlannedWindow]      # output order; the cold open (if any) first
    subtitles: list[Word]
    last_word: Word
    last_audible_end: float
    next_onset: float | None
    hook: int | None
    hook_replayed: bool | None
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)   # the clip must not be built (M42)
    hook_air: tuple[float, float] | None = None       # M74: seconds of silence added after the hook, before the body

    @property
    def cold_open(self) -> PlannedWindow | None:
        return self.windows[0] if self.windows and self.windows[0].cold_open else None

    @property
    def body(self) -> list[PlannedWindow]:
        return [w for w in self.windows if not w.cold_open]

    @property
    def end(self) -> float:
        return self.body[-1].end

    @property
    def start(self) -> float:
        return self.body[0].start

    def shot_sequence(self) -> list[tuple[str, list[int]]]:
        """Shots in output order as (shot, sentences) — the format of the golden plan files."""
        out: list[tuple[str, list[int]]] = []
        for w in self.windows:
            out.extend(_window_shot_runs(w, self._sent_bounds.get(id(w), {})))
        return out

    # filled by build_manual_plan: per window {sentence: (rel_start, rel_end)}
    _sent_bounds: dict = field(default_factory=dict, repr=False)
    _times: "SpeechTimes | None" = field(default=None, repr=False)
    # Original transcript millisecond keys in emitted subtitle order; not serialized into Manifest.
    _subtitle_source_keys: tuple[int, ...] = field(default=(), repr=False, compare=False)

    def describe(self, sentences: Sequence[Sequence[Word]]) -> list[str]:
        """Human-readable plan (printed at --apply so the plan is checked BEFORE any render)."""
        lines = []
        for w in self.windows:
            first = sentences[w.sentences[0] - 1]
            last = sentences[w.sentences[-1] - 1]
            tag = "cold open" if w.cold_open else "window"
            lines.append(
                f"{tag:9} s{_fmt_nums(w.sentences)}  {w.start:.3f}–{w.end:.3f}  "
                f"«{_txt(first)[:48]}» … «{_txt(last)[-48:]}»"
            )
        lines.append("shots     " + " → ".join(f"{s}[{_fmt_nums(n)}]" for s, n in self.shot_sequence()))
        air = self.end - self.last_audible_end
        lines.append(f"end       {self.end:.3f}  last word «{self.last_word.word}» audible end "
                     f"{self.last_audible_end:.3f}  air {air:.3f}s"
                     + (f"  next speech {self.next_onset:.3f}" if self.next_onset is not None else ""))
        if self.hook is not None:
            lines.append(f"hook      s{self.hook} replayed in body: {'yes' if self.hook_replayed else 'no'}")
        if self.hook_air is not None:
            lines.append(f"hook air  +{self.hook_air[0]:.2f}s after the hook, +{self.hook_air[1]:.2f}s before the body "
                         f"(silence only)")
        cuts = [c for w in self.windows for c in w.cuts]
        skipped = sum(w.cuts_skipped for w in self.windows)
        spaced = sum(w.cuts_spaced for w in self.windows)
        longp = sum(w.cuts_long for w in self.windows)
        longsp = sum(w.cuts_long_spaced for w in self.windows)
        other = {"перекрытие": sum(w.cuts_overlap for w in self.windows),      # M217: every refusal is visible
                 "доля выреза": sum(w.cuts_budget for w in self.windows),
                 "интервал между резами": sum(w.cuts_crowded for w in self.windows)}
        relaxed = sum(w.cuts_relaxed for w in self.windows)
        masked = sum(len(w.cut_flips) for w in self.windows)
        if cuts or skipped or spaced or longsp or any(other.values()) or relaxed:
            removed = sum(c1 - c0 for c0, c1 in cuts)
            total = sum(w.end - w.start for w in self.windows)
            lines.append(f"cuts      {len(cuts)} fillers/pauses removed, {removed:.1f}s "
                         f"(clip {total:.1f}s → {total - removed:.1f}s)"
                         + (f"; {masked} masked by a shot switch" if masked else "")
                         + (f"; {skipped} left in (visible jump)" if skipped else "")
                         + (f"; {spaced} left in (too close to another change)" if spaced else "")
                         + (f"; {longp} long pause(s) always cut" if longp else "")
                         + (f"; {longsp} long pause(s) left in (too close to another change)" if longsp else "")
                         + ("".join(f"; {n} left in ({why})" for why, n in other.items() if n))
                         + (f"; {relaxed} moved or dropped by the short-shot fix" if relaxed else ""))
        return lines


def _tidy_spans(spans: list[list[float]], dur: float, m: float) -> list[list[float]]:
    """M173 (owner on disko_beach_p3 m172 r01: one frame «стреляет» by scale): close spans of one piece with no wide
    or close stretch under `m` — a gap under m between two spans is closed, an edge under m from the piece edge goes
    to the edge, a span still under m is dropped. Seconds of a piece are never moved, only where the switch falls."""
    out: list[list[float]] = []
    for a, b in sorted([max(0.0, a), min(dur, b)] for a, b in spans):
        if b - a <= _EPS:
            continue
        if a < m:
            a = 0.0
        if dur - b < m:
            b = dur
        if out and a - out[-1][1] < m:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [[round(a, 6), round(b, 6)] for a, b in out if b - a >= m - _EPS or (a == 0.0 and b == dur)]


def _shot_of(spans: list[list[float]], dur: float) -> tuple[str, list[list[float]]]:
    if len(spans) == 1 and spans[0][0] < _EPS and spans[0][1] > dur - _EPS:
        return "close", []
    return "wide", spans


def _complement(spans: list[list[float]], dur: float) -> list[list[float]]:
    """[0, dur] minus the (sorted, disjoint) spans."""
    out, t0 = [], 0.0
    for a, b in sorted(spans):
        if a - t0 > _EPS:
            out.append([round(t0, 6), round(a, 6)])
        t0 = max(t0, b)
    if dur - t0 > _EPS:
        out.append([round(t0, 6), round(dur, 6)])
    return out


def _fmt_nums(nums: Sequence[int]) -> str:
    nums = list(nums)
    if not nums:
        return ""
    if len(nums) > 1 and nums == list(range(nums[0], nums[-1] + 1)):
        return f"{nums[0]}-{nums[-1]}"
    return ",".join(str(n) for n in nums)


def _txt(words: Sequence[Word]) -> str:
    return " ".join(w.word for w in words)


def _window_shot_runs(w: PlannedWindow, bounds: dict) -> list[tuple[str, list[int]]]:
    """Split a window's sentences into runs of equal shot (for shot_sequence). A sentence that a
    shot change splits (≥ 1 s or 30 % on each side) is listed in both runs, in time order."""
    runs: list[tuple[str, list[int]]] = []

    def put(shot, n):
        if runs and runs[-1][0] == shot:
            if runs[-1][1][-1] != n:
                runs[-1][1].append(n)
        else:
            runs.append((shot, [n]))

    for n in w.sentences:
        if w.shot == "close" or not bounds:
            put(w.shot, n)
            continue
        rs, re_ = bounds[n]
        ln = max(re_ - rs, 1e-6)
        cov = [(max(a, rs), min(b, re_)) for a, b in w.close_intervals if min(b, re_) > max(a, rs)]
        c_len = sum(b - a for a, b in cov)
        thr = min(1.0, 0.3 * ln)
        if c_len >= thr and ln - c_len >= thr:
            first_close = cov[0][0] <= rs + _EPS
            for shot in (("close", "wide") if first_close else ("wide", "close")):
                put(shot, n)
        else:
            put("close" if c_len > ln / 2 else "wide", n)
    return runs


_STOPS = set("тдкгпбцч")


def _ends_with_stop(word: str) -> bool:
    letters = [c for c in word.lower() if c.isalpha() and c not in "ьъ"]
    return bool(letters) and letters[-1] in _STOPS


ALIGN_MIN_SCORE = 0.05     # below this the aligner guessed (09h33 «Первый»: 0.004)
_ALIGN_ORDER_EPS = 0.02
# M195 (m191 disko_beach_p1 1018–1019 s: «И в моменте сталкивания» — the aligner put «И», «в» at 1019.29/1019.35 with
# score 0.94/0.89 but 20 ms each, inside «сталкивания» and 1.3 s after their Whisper time; the cold open started there and
# cut the word): a confident out-of-order word is still a guess when it is a stub (≤ _ALIGN_STUB_SEC) placed more than
# _ALIGN_DISPLACED_SEC from its Whisper time while its neighbour sits at its own
_ALIGN_STUB_SEC = 0.045
_ALIGN_DISPLACED_SEC = 0.5


def _align_guess(e: dict) -> bool:
    """M195: a stub of the aligner far from the word's Whisper time."""
    return (e["end"] - e["start"] <= _ALIGN_STUB_SEC
            and abs(float(e["start"]) - float(e.get("t0", e["start"]))) > _ALIGN_DISPLACED_SEC)


def clean_alignment(entries: Sequence[dict]) -> tuple[list[dict], list[float]]:
    """Aligned words usable as times, in transcript order, and the Whisper t0 of those dropped.

    The aligner works in overlapping chunks; at a chunk seam it sometimes places a word it barely
    recognised far from its place, before the words that precede it (09h33 533.8 s: «Первый»,
    score 0.004, put 1.5 s early inside «Понятно,» — the plan started the clip there and cut the
    previous word). A word that lands before the end of the previous aligned word (out of order)
    AND has an almost-zero score is dropped — its time then comes from the speech map. An
    out-of-order pair where both are confident is kept as before (Whisper's own text order can
    disagree with time; the filler-cut guards handle it) — M195: unless one of them is a stub of the aligner far from
    its Whisper time (_align_guess) and the other is not; the stub is dropped."""
    kept: list[dict] = []
    rejected: list[float] = []
    for e in entries:
        if e.get("start") is None or e.get("end") is None or not e["end"] > e["start"]:
            continue
        cur: dict | None = e
        while cur is not None and kept and cur["start"] < kept[-1]["end"] - _ALIGN_ORDER_EPS:
            prev = kept[-1]
            sc_cur, sc_prev = float(cur.get("score", 1.0)), float(prev.get("score", 1.0))
            if sc_cur < ALIGN_MIN_SCORE and sc_cur <= sc_prev:
                rejected.append(float(cur["t0"]))
                cur = None
            elif sc_prev < ALIGN_MIN_SCORE:
                rejected.append(float(kept.pop()["t0"]))
            elif _align_guess(prev) and not _align_guess(cur):
                rejected.append(float(kept.pop()["t0"]))      # M195: the stub before goes, the word keeps its time
            elif _align_guess(cur) and not _align_guess(prev):
                rejected.append(float(cur["t0"]))
                cur = None
            else:
                break
        if cur is not None:
            kept.append(cur)
    return kept, rejected


class SpeechTimes:
    """Audible word times from the speech map, keyed like the rest of the code (round(t0*1000)).

    Falls back to Whisper t0/t1 when a word is missing from the map or its audible span is empty.
    Neighbours come from the full (credit-stripped) transcript word list, by position.

    Adjacent words whose map spans OVERLAP (Whisper stretched one word over the next) are resolved
    by the energy track (smap["intervals"]): the map snaps one of the two edges to an energy edge,
    and the silence touching that edge is the real gap between the words (see `pair`).
    """

    _NEAR = 0.10     # an energy silence at most this far from the overlap zone resolves it
    _TAIL_TOUCH = 0.01   # energy interval may start this close after the aligned word end
    _TAIL_MAX = 0.30     # a word's sound running on at most this long past its aligned end is its tail
    _CLOSURE_MAX = 0.12  # silence before a final stop's release burst …
    _BURST_MAX = 0.15    # … and the burst itself
    _ONSET_BACK = 0.04   # untranscribed speech glued to a word onset gives this much back to the word

    def __init__(self, words: Sequence[Word], smap: dict | None, align: dict | None = None):
        self._words = list(words)
        self._pos = {round(w.t0 * 1000): i for i, w in enumerate(self._words)}
        self._smap = {}
        self._gaps: list[tuple[float, float]] = []
        if smap:
            for e in smap.get("words", []):
                self._smap[round(e["t0"] * 1000)] = e
            iv = sorted(smap.get("intervals") or [])
            self._gaps = [(iv[i][1], iv[i + 1][0]) for i in range(len(iv) - 1) if iv[i + 1][0] > iv[i][1]]
        self._gap_starts = [g[0] for g in self._gaps]
        self._iv = (smap or {}).get("intervals") or []
        # Forced alignment (local/align.py, transcripts/<stem>.align.json): word times from the
        # AUDIO plus untranscribed speech (fillers, «ммм», «ну») — preferred over the map when present.
        self._al: dict[int, tuple[float, float]] = {}
        self._untr: list[tuple[float, float]] = []
        self.rejected_alignment: list[float] = []      # Whisper t0 of aligned words not used
        if align:
            kept, self.rejected_alignment = clean_alignment(align.get("words", []))
            for e in kept:
                self._al[round(e["t0"] * 1000)] = (float(e["start"]), float(e["end"]))
            self._untr = sorted((float(a), float(b)) for a, b in align.get("untranscribed", []) if b > a)
            self._absorb_word_tails()
            self._trim_untranscribed_before_onsets()
        self._untr_starts = [u[0] for u in self._untr]

    @property
    def aligned(self) -> bool:
        return bool(self._al)

    def _absorb_word_tails(self) -> None:
        """CTC alignment closes a word a little early (its last frames go to "blank"): the word
        really lasts until its sound stops. The aligned end is extended
          1. to the end of the energy interval it falls in, and then
          2. over one short sound after a short silence (a final stop's release burst, the
             «-ое» of «главное» after a dip),
        as long as the whole tail stays within _TAIL_MAX of the aligned end and before the next
        aligned word. Untranscribed speech the extension covers is dropped."""
        iv = sorted(tuple(x) for x in self._iv)
        starts = [a for a, _ in iv]
        keys = [round(w.t0 * 1000) for w in self._words]
        for n, k in enumerate(keys):
            if k not in self._al:
                continue
            s0, e0 = self._al[k]
            nxt = next((self._al[kk][0] for kk in keys[n + 1:n + 4] if kk in self._al), None)
            cap = e0 + self._TAIL_MAX if nxt is None else min(e0 + self._TAIL_MAX, nxt)
            j = bisect.bisect_right(starts, e0 + self._TAIL_TOUCH) - 1
            new_end, nj = e0, j + 1
            if j >= 0 and iv[j][1] > e0:                 # the aligned end lies inside a sound
                if iv[j][1] - e0 > self._TAIL_MAX:         # it runs on into the next speech
                    continue
                new_end = iv[j][1] if nxt is None else min(iv[j][1], nxt)
            if 0 <= nj < len(iv):                          # one short sound after a short silence
                ga, gb = iv[nj]
                if ga - new_end <= self._CLOSURE_MAX and gb - ga <= self._BURST_MAX and gb <= cap:
                    new_end = gb
            if new_end > e0:
                self._al[k] = (s0, new_end)
                self._untr = [(ua, ub) for ua, ub in self._untr if not (ua >= e0 - 1e-6 and ub <= new_end + 1e-6)]
                self._untr = [((new_end if ua < new_end <= ub and ua >= e0 - 1e-6 else ua), ub)
                              for ua, ub in self._untr]

    def _trim_untranscribed_before_onsets(self) -> None:
        """CTC places a word onset a frame or two late; untranscribed speech glued to an onset
        gives those frames back to the word, so a window start keeps the word's first sound."""
        if not self._untr:
            return
        onsets = sorted(a for a, _ in self._al.values())
        out = []
        for a, b in self._untr:
            i = bisect.bisect_left(onsets, b - 0.01)
            if i < len(onsets) and abs(onsets[i] - b) <= 0.01:
                b = b - self._ONSET_BACK
            if b - a >= 0.05:
                out.append((a, b))
        self._untr = out

    def audible(self, w: Word) -> tuple[float, float]:
        k = round(w.t0 * 1000)
        if k in self._al:
            return self._al[k]
        e = self._smap.get(k)
        if e is not None:
            a, b = e.get("audible_start", w.t0), e.get("audible_end", w.t1)
            if b > a:
                return a, b
        return w.t0, max(w.t1, w.t0)

    def untranscribed_between(self, t0: float, t1: float) -> list[tuple[float, float]]:
        """Untranscribed speech spans overlapping (t0, t1)."""
        if not self._untr or t1 <= t0:
            return []
        i = bisect.bisect_left(self._untr_starts, t0) - 1
        out = []
        for a, b in self._untr[max(0, i):]:
            if a >= t1:
                break
            if b > t0:
                out.append((a, b))
        return out

    def prev(self, w: Word) -> Word | None:
        i = self._pos.get(round(w.t0 * 1000))
        return self._words[i - 1] if i is not None and i > 0 else None

    def is_aligned(self, w: Word) -> bool:
        """The word has a forced-alignment span (not rejected by clean_alignment)."""
        return round(w.t0 * 1000) in self._al

    def map_onset(self, w: Word) -> float | None:
        """The speech map's audible start of the word (None when the map does not have it)."""
        e = self._smap.get(round(w.t0 * 1000))
        return None if e is None else e.get("audible_start")

    def next(self, w: Word) -> Word | None:
        i = self._pos.get(round(w.t0 * 1000))
        return self._words[i + 1] if i is not None and i + 1 < len(self._words) else None

    def pair(self, left: Word, right: Word) -> tuple[float, float]:
        """(audible end of `left`, audible start of `right`) for two ADJACENT words.

        Map spans that do not overlap are returned as they are. Overlapping spans (Whisper stretched
        one word over the other) are resolved by the energy track: the silence inside the two-word
        span that lies closest to the overlap zone [right onset, left end], at most _NEAR away, is
        the real gap between the words. With no such silence the speech is continuous and the
        overlap stays (callers then cut at the right word's onset — the only place left).
        """
        as_l, ae_l = self.audible(left)
        as_r, ae_r = self.audible(right)
        if as_r >= ae_l or not self._gaps:
            return ae_l, as_r
        if round(left.t0 * 1000) in self._al and round(right.t0 * 1000) in self._al:
            return ae_l, as_r                     # aligned to the audio: no guessing from energy
        lo = bisect.bisect_right(self._gap_starts, as_l)
        best, best_d = None, None
        for gs, ge in self._gaps[lo:]:
            if gs >= ae_r:
                break
            if ge >= ae_r:
                continue
            # distance from the silence to the overlap zone (0 = touches or lies inside it)
            d = max(0.0, as_r - ge, gs - ae_l)
            if d <= self._NEAR and (best_d is None or d < best_d):
                best, best_d = (gs, ge), d
        return best if best is not None else (ae_l, as_r)

    def span(self, w: Word) -> tuple[float, float]:
        """Audible span of `w` with both neighbour overlaps resolved by `pair`."""
        a, b = self.audible(w)
        p, n = self.prev(w), self.next(w)
        if p is not None:
            a = self.pair(p, w)[1]
        if n is not None:
            b = self.pair(w, n)[0]
        return a, b

    def heard_between(self, a: float, b: float, tol: float = _EPS) -> Word | None:
        """A word of the transcript whose audible span reaches into (a, b), or None.

        All words, not only a window's: a word can sit in a "gap" between two neighbours when the
        alignment put it out of order, or when it is not in the sentence lists at all (a Whisper
        duplicate dropped from the text, a hallucinated line) while its sound is real (M35)."""
        if not hasattr(self, "_all_spans"):
            self._all_spans = sorted((self.span(w) + (w,) for w in self._words), key=lambda x: x[0])
            self._all_starts = [x[0] for x in self._all_spans]
            self._max_len = max((y1 - y0 for y0, y1, _ in self._all_spans), default=0.0)
        lo = bisect.bisect_left(self._all_starts, a - self._max_len)
        for y0, y1, w in self._all_spans[lo:]:
            if y0 >= b:
                break
            if min(b, y1) - max(a, y0) > tol:
                return w
        return None

    def word_cut_by(self, t: float, tol: float = _EPS) -> Word | None:
        """The word a cut at source time `t` would split, or None.

        A cut is fine in the zone between two adjacent words (their silence, or — in continuous
        speech with no silence — anywhere in their overlap). Anything else strictly inside a word's
        audible span splits that word.
        """
        for w in self._words:
            if w.t0 > t + 2.0:
                break
            if w.t1 < t - 2.0:
                continue
            a, b = self.span(w)
            if not (a + tol < t < b - tol):
                continue
            p, n = self.prev(w), self.next(w)
            zones = []
            if p is not None:
                zones.append(sorted(self.pair(p, w)))
            if n is not None:
                zones.append(sorted(self.pair(w, n)))
            if any(z0 - tol <= t <= z1 + tol for z0, z1 in zones):
                continue
            return w
        return None


def _boundary(times: SpeechTimes, left: Word, right: Word) -> float:
    """Cut point between two ADJACENT words: middle of the silence; if they overlap with no
    silence, the right word's onset (never inside the right word)."""
    ae_l, as_r = times.pair(left, right)
    return (ae_l + as_r) / 2 if as_r > ae_l else as_r


def _cut_between(left_end: float, right_start: float) -> float:
    return (left_end + right_start) / 2 if right_start > left_end else right_start


def _speech_before(times: SpeechTimes, first: Word) -> tuple[float | None, float]:
    """(end of the speech heard right before `first`, onset of `first`). Speech = the previous
    word or any untranscribed speech (fillers) between them."""
    prev = times.prev(first)
    if prev is not None:
        left, as_f = times.pair(prev, first)
    else:
        left, as_f = None, times.audible(first)[0]
    lo = left if left is not None else as_f - 5.0
    for a, b in times.untranscribed_between(lo, as_f):
        left = min(b, as_f) if left is None else max(left, min(b, as_f))
    return left, as_f


def heard_pause(times: SpeechTimes, last: Word, first: Word) -> float | None:
    """M134: the silence heard between `last` and `first` when `first` is the very next transcript word
    (untranscribed speech between them counts as speech); None when another word stands between them."""
    prev = times.prev(first)
    if prev is None or round(prev.t0 * 1000) != round(last.t0 * 1000):
        return None
    left, onset = _speech_before(times, first)
    return max(0.0, onset - left) if left is not None else None


def _speech_after(times: SpeechTimes, last: Word) -> tuple[float, float | None]:
    """(end of `last`, onset of the next speech: next word or untranscribed speech)."""
    nxt = times.next(last)
    if nxt is not None:
        ae_l, right = times.pair(last, nxt)
    else:
        ae_l, right = times.audible(last)[1], None
    hi = right if right is not None else ae_l + 5.0
    for a, b in times.untranscribed_between(ae_l, hi):
        a = max(a, ae_l)
        right = a if right is None else min(right, a)
    return ae_l, right


def _window_start(times: SpeechTimes, first: Word, pad: float) -> float:
    left, as_f = _speech_before(times, first)
    start = as_f - pad
    if left is not None:
        start = max(start, _cut_between(left, as_f))
    return min(start, as_f)


def _clip_start(times: SpeechTimes, first: Word, pad: float, params: "ManualPlanParams") -> "tuple[float, bool]":
    """The start of a clip's FIRST sound (the body's first window, a cold open). Returns (start, prerolled).
    M142: start_pad_sec of air (never into the speech before). M146 (owner: «давай» — exception to invariant 10):
    a first word GLUED to the word before it starts start_preroll_sec earlier, in that word's tail; prerolled=True
    tells _check_seam_inside_word to skip the start (intentional overlap)."""
    start = _window_start(times, first, max(pad, params.start_pad_sec))
    if params.start_preroll_sec:
        left, as_f = _speech_before(times, first)
        if left is not None and as_f - left < params.start_preroll_sec:
            start = min(start, as_f - params.start_preroll_sec)
            return start, True
    return start, False


def _window_end(times: SpeechTimes, last: Word, pad: float) -> float:
    ae_l, right = _speech_after(times, last)
    end = ae_l + pad
    if right is not None:
        end = min(end, _cut_between(ae_l, right))
    return max(end, ae_l)


def _merge_intervals(iv: list[list[float]]) -> list[list[float]]:
    out: list[list[float]] = []
    for a, b in sorted(iv):
        if out and a <= out[-1][1] + _EPS:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def _accent_end(times: SpeechTimes, sentences, w: "PlannedWindow", bounds: dict,
                params: "ManualPlanParams") -> float:
    """Window-relative end of the seam accent (close shot): the end of the first sentence(s) once
    at least accent_min_sec has played; a first sentence longer than accent_max_sec is cut at a
    word boundary inside it (after a comma when there is one)."""
    lo, hi = params.accent_min_sec, params.accent_max_sec
    for n in w.sentences:
        end_n = bounds[n][1]
        if end_n < lo:
            continue
        if end_n <= hi:
            return end_n
        s_words = sentences[n - 1]
        cands = []
        for a, b in zip(s_words, s_words[1:]):
            t = _boundary(times, a, b) - w.start
            if lo <= t <= hi:
                cands.append((a.word.rstrip().endswith((",", ";", ":", "—")), t))
        if cands:
            commas = [t for c, t in cands if c]
            return commas[-1] if commas else cands[-1][1]
        return hi
    return min(hi, w.end - w.start)


def _norm_kw(text: str) -> str:
    return text.lower().replace("ё", "е").strip(".,!?;:—–-\"'«»()[]…")


def _is_key(word: Word, kws: Sequence[str]) -> bool:
    n = _norm_kw(word.word)
    return any(n.startswith(k[:-1]) if k.endswith("*") else n == k for k in kws)


def _emphasis_close(times: SpeechTimes, sentences, w: "PlannedWindow", ci: list[list[float]], bounds: dict,
                    params: "ManualPlanParams", keys: dict[int, Sequence[str]]) -> list[list[float]]:
    """M53c: a close shot from the boundary before the first keyword of a sentence (k:) to the end of
    that sentence — the picture comes closer on the word that matters. Every shot stays at least
    min_shot_sec: a close span that would start or end closer than that to the window edge is
    stretched to it, and a wide gap shorter than that between two close spans is closed."""
    m = params.min_shot_sec
    dur = w.end - w.start
    out = [list(c) for c in ci]
    for n in w.sentences:
        kws = keys.get(n)
        if not kws:
            continue
        sent = sentences[n - 1]
        k = next((i for i, x in enumerate(sent) if _is_key(x, kws)), None)
        if k is None:
            continue
        a = bounds[n][0] if k == 0 else _boundary(times, sent[k - 1], sent[k]) - w.start
        b = bounds[n][1]
        if b - a < m:
            b = min(dur, a + m)
        if a < m:
            a = 0.0                                 # no wide flash at the window start
        if dur - b < m:
            b = dur                                 # … nor at its end
        if b - a < m - _EPS:
            continue
        out.append([round(a, 6), round(b, 6)])
    merged = _merge_intervals(out)
    # a wide gap shorter than min_shot between two close spans would flash: join them
    joined: list[list[float]] = []
    for c in merged:
        if joined and c[0] - joined[-1][1] < m:
            joined[-1][1] = max(joined[-1][1], c[1])
        else:
            joined.append(list(c))
    return joined


def _limit_static(times: SpeechTimes, sentences, w: "PlannedWindow", ci: list[list[float]],
                  params: "ManualPlanParams", keys: dict[int, Sequence[str]]) -> list[list[float]]:
    """M53: split every shot of the window longer than max_static_sec by switching wide↔close.

    Window-relative close intervals in, close intervals out. A switch goes, in this order of
    preference, before a keyword of the sentence (k: — the close shot lands on the word), at a
    sentence boundary, at a word boundary; the latest such point that leaves both shots at least
    min_shot_sec. A stretch with no such point stays as it is."""
    L, m = params.max_static_sec, params.min_shot_sec
    dur = w.end - w.start
    if not L or dur <= L:
        return ci
    words = [(n, x) for n in w.sentences for x in sentences[n - 1]]
    cands: list[tuple[float, int]] = []
    for (n0, a), (n1, b) in zip(words, words[1:]):
        t = _boundary(times, a, b) - w.start
        pri = 0 if _is_key(b, keys.get(n1, ())) else (1 if n1 != n0 else 2)
        cands.append((t, pri))
    edges = sorted({0.0, dur, *[x for c in ci for x in c]})
    new: list[float] = []
    for a, b in zip(edges, edges[1:]):
        cur = a
        while b - cur > L + _EPS:
            ok = [(t, pr) for t, pr in cands if cur + m <= t <= cur + L and b - t >= m]
            if not ok:
                break
            best = min(pr for _, pr in ok)
            cur = max(t for t, pr in ok if pr == best)
            new.append(cur)
    if not new:
        return ci

    def close_at(t: float) -> bool:
        return w.shot == "close" if not ci else any(c0 - _EPS <= t < c1 - _EPS for c0, c1 in ci)

    pts = sorted(set(edges) | set(new))
    out: list[list[float]] = []
    flipped = False
    for a, b in zip(pts, pts[1:]):
        if a in edges:
            flipped = False                    # a change of the plan's own resets the toggling
        if a in new:
            flipped = not flipped
        if close_at((a + b) / 2) != flipped:
            if out and abs(out[-1][1] - a) < _EPS:
                out[-1][1] = round(b, 6)
            else:
                out.append([round(a, 6), round(b, 6)])
    return out


_PUNCT_END = (",", ".", "!", "?", ";", ":", "…", "—", "–")


def _fold(word: str) -> str:
    return "".join(c for c in word.lower().replace("ё", "е") if c.isalnum() or c == "-")


def standalone_fillers(sentence: Sequence[Word], filler_words) -> list[tuple[int, int]]:
    """M126: (first, last) word indexes of the standalone filler phrases of a sentence — a phrase of filler_words that
    starts the sentence or follows a punctuation mark, and ends the sentence or carries one («Ну, …», «…, вот, …»,
    «…, как бы, …»). «Вот этот дом», «как бы ни было» are not standalone and stay."""
    phrases = sorted({tuple(_fold(x) for x in str(p).split()) for p in filler_words if str(p).strip()},
                     key=len, reverse=True)
    words = list(sentence)
    folded = [_fold(w.word) for w in words]
    out, i = [], 0
    while i < len(words):
        hit = None
        for ph in phrases:
            j = i + len(ph) - 1
            if j < len(words) and tuple(folded[i:j + 1]) == ph \
                    and (i == 0 or words[i - 1].word.rstrip().endswith(_PUNCT_END)) \
                    and (j == len(words) - 1 or words[j].word.rstrip().endswith(_PUNCT_END)):
                hit = (i, j)
                break
        if hit and hit != (0, len(words) - 1):       # a sentence that is only a filler stays (it is the sentence)
            out.append(hit)
            i = hit[1] + 1
        else:
            i += 1
    return out


def hide_fillers(sentence: Sequence[Word], filler_words) -> list[Word]:
    """M126: the sentence's words for the subtitles without its standalone fillers — a sentence-ending mark moves to
    the word before, the word after a hidden sentence start gets a capital («Ну, я думаю.» → «Я думаю.»)."""
    words = list(sentence)
    spans = standalone_fillers(words, filler_words)
    if not spans:
        return words
    drop = {k for a, b in spans for k in range(a, b + 1)}
    out: list[Word] = []
    cap_next = False
    for k, w in enumerate(words):
        if k in drop:
            end = w.word.rstrip()
            if k == len(words) - 1 and out and end.endswith((".", "!", "?", "…")):
                prev = out[-1]
                out[-1] = prev.model_copy(update={"word": prev.word.rstrip().rstrip(",;:—–") + end[-1]})
            if k == 0 or (k > 0 and (k - 1) not in drop and words[k - 1].word.rstrip().endswith((".", "!", "?"))):
                cap_next = cap_next or (w.word[:1].isupper())
            continue
        if cap_next and w.word[:1].islower():
            w = w.model_copy(update={"word": w.word[:1].upper() + w.word[1:]})
        cap_next = False
        out.append(w)
    return out


def _filler_cuts(times: SpeechTimes, sentences, w: "PlannedWindow", params: "ManualPlanParams",
                 jump: Callable[[float, float], float] | None = None) -> list[list[float]]:
    """Cuts of the window (sorted); masked ones are also recorded in w.cut_flips."""
    """REEL_SPEC §1.4: stretches to remove inside a window — fillers and over-long pauses.

    Between every two consecutive played words of the window: the gap (aligned end of the left
    word … aligned start of the right one) is cut when it holds untranscribed speech of at least
    filler_min_sec («э», «ммм», a false start Whisper skipped) or is longer than pause_max_sec.
    A short pause is kept — keep_word_sec inside a sentence, keep_sentence_sec between sentences —
    taken from the real silence next to each word, never from the filler; a cut edge stays at
    least edge_min_sec off a word. Removals shorter than min_cut_sec are skipped; the total is
    capped at max_removed_share of the window (largest gaps first). With `jump` (local/motion.py),
    a cut whose picture jump exceeds jump_max × typical motion is left in (the face would visibly
    jump) — or, with jump_mask, kept and masked by switching wide↔close at it (punch-in). Cuts are
    at least min_cut_spacing_sec apart (centre to centre; the larger removal wins)."""
    ws: list[tuple[Word, bool]] = []
    for n in w.sentences:
        s = sentences[n - 1]
        ws.extend((x, i == len(s) - 1) for i, x in enumerate(s))
    cands: list[tuple[float, float, bool, float]] = []     # (a, b, visible jump, filler sound length)
    # Forced alignment can place a word out of order (IMG_6848 1870 s: «эта» aligned after «будет»),
    # and a word may be missing from the sentence lists while its sound is real (10h59 373 s, 514 s):
    # the "gap" between two neighbours then holds other words. A stretch where any word of the
    # transcript is heard is never cut (M35: seams inside «будет», «Смотрите,», «Даже»).
    for (w1, end_of_sentence), (w2, _) in zip(ws, ws[1:]):
        ae, as_ = times.pair(w1, w2)
        gap = as_ - ae
        if gap <= 0:
            continue
        untr = [(max(a, ae), min(b, as_)) for a, b in times.untranscribed_between(ae, as_)]
        untr = [(a, b) for a, b in untr if b - a > _EPS]
        u_len = sum(b - a for a, b in untr)
        if u_len < params.filler_min_sec and gap <= params.pause_max_sec:
            continue
        half = (params.keep_sentence_sec if end_of_sentence else params.keep_word_sec) / 2
        sil_l = untr[0][0] - ae if untr else gap
        sil_r = as_ - untr[-1][1] if untr else gap
        a = ae + max(params.edge_min_sec, min(half, sil_l))
        b = as_ - max(params.edge_min_sec, min(half, sil_r))
        if b - a < params.min_cut_sec:
            continue
        if times.heard_between(a, b) is not None:
            continue
        cands.append((a, b, jump is not None and jump(a, b) > params.jump_max, u_len))
    # M126: standalone filler words — the stretch from the word before to the word after goes (their sound only)
    word_cand: dict[tuple[float, float], set[int]] = {}
    if params.filler_word_cut and params.filler_words:
        for n in w.sentences:
            s = sentences[n - 1]
            for i, j in standalone_fillers(s, params.filler_words):
                prev_w = s[i - 1] if i > 0 else (sentences[n - 2][-1] if n - 2 >= 0 and (n - 1) in w.sentences
                                                 else None)
                next_w = s[j + 1] if j + 1 < len(s) else (sentences[n][0] if n < len(sentences) and (n + 1) in
                                                          w.sentences else None)
                if prev_w is None or next_w is None:
                    continue              # never at a window edge: the window's start and end stay where they are
                ae = times.pair(prev_w, s[i])[0]
                as_ = times.pair(s[j], next_w)[1]
                f0, f1 = times.span(s[i])[0], times.span(s[j])[1]
                end_of_sentence = s[j].word.rstrip().endswith((".", "!", "?", "…"))
                half = (params.keep_sentence_sec if end_of_sentence else params.keep_word_sec) / 2
                a = ae + max(params.edge_min_sec, min(half, max(0.0, f0 - ae)))
                b = as_ - max(params.edge_min_sec, min(half, max(0.0, as_ - f1)))
                if b - a < params.min_cut_sec or a > f0 + _EPS or b < f1 - _EPS:
                    continue
                if times.heard_between(a, f0) is not None or times.heard_between(f1, b) is not None:
                    continue              # another word's sound is in the stretch: the filler stays
                key = (round(a, 3), round(b, 3))
                word_cand[key] = {round(x.t0 * 1000) for x in s[i:j + 1]}
                cands.append((a, b, jump is not None and jump(a, b) > params.jump_max, f1 - f0))
    # shot changes already in the window (its start is a seam; close spans switch in and out)
    changes = [w.start] + [w.start + x for ci in w.close_intervals for x in ci]
    if params.gaps_after_cuts:
        changes.append(w.end)             # M217: the window's end is a seam with the next piece, as its start is
    budget = params.max_removed_share * (w.end - w.start)
    keep: list[list[float]] = []
    flips: list[list[float]] = []
    for a, b, visible, u_len in sorted(cands, key=lambda c: c[1] - c[0], reverse=True):
        mid = (a + b) / 2
        if any(a < k1 - _EPS and b > k0 + _EPS for k0, k1 in keep):
            # M136: a filler-word cut (M126) and the pause next to the filler cover the same silence; a long pause
            # skips the spacing rules (M79), so both were kept and the piece between them came out reversed
            w.cuts_overlap += 1       # M217: every refusal is counted — M79 lived a month because none of these were
            continue
        long_pause = bool(params.long_pause_sec) and b - a >= params.long_pause_sec
        if b - a > budget and not long_pause:
            w.cuts_budget += 1        # M217
            continue
        if long_pause and params.long_pause_gap_sec and _too_close(a, b, changes, keep, params):
            w.cuts_long_spaced += 1       # M215: a long pause too close to another change — the pause stays
            continue
        if long_pause:
            # M79: seconds of dead air go whatever the spacing rules and the share cap say; a jump is masked by
            # a shot switch (longest first, so a long pause is placed before the cuts that would crowd it out)
            w.cuts_long += 1
            if visible:
                flips.append([round(a, 3), round(b, 3)])
            changes.append(mid)
            keep.append([round(a, 3), round(b, 3)])
            budget -= b - a
            continue
        if any(abs(mid - (k0 + k1) / 2) < params.min_cut_spacing_sec for k0, k1 in keep):
            w.cuts_crowded += 1       # M217
            continue
        if params.change_gap_sec and any(abs(mid - ch) < params.change_gap_sec for ch in changes):
            w.cuts_spaced += 1            # M72: no burst of jumps — the pause stays
            continue
        if visible:
            ok = (params.jump_mask
                  and (not params.mask_filler_only or u_len >= params.filler_min_sec)
                  and all(abs(mid - ch) >= params.mask_min_gap_sec for ch in changes))
            if not ok:
                w.cuts_skipped += 1
                continue
            flips.append([round(a, 3), round(b, 3)])
            changes.append(mid)
        elif params.change_gap_sec:
            changes.append(mid)           # M72: a plain cut is a picture change too
        keep.append([round(a, 3), round(b, 3)])
        budget -= b - a
    keep.sort()
    if params.short_shot_sec > 0:
        before = [list(c) for c in keep]
        keep, flips = _lengthen_short_shots(times, sentences, w, keep, flips, params, set(word_cand))
        # M217: M174 may move or drop a cut already decided (a long pause among them) — the counters above said it was
        # taken, so the summary claimed a cut that is not there
        w.cuts_relaxed = sum(1 for c in before if list(c) not in [list(k) for k in keep])
    w.cut_flips = sorted(flips)
    w.word_cuts = {k for c in keep for k in word_cand.get((c[0], c[1]), set())}
    return keep


def _played_gap(x: float, y: float, cuts: list) -> float:
    """M217: the seconds actually heard between two moments — the stretch minus the cuts already taken."""
    a, b = (x, y) if x <= y else (y, x)
    out = b - a
    for c0, c1 in cuts:
        out -= max(0.0, min(b, c1) - max(a, c0))
    return max(0.0, out)


def _too_close(a: float, b: float, changes: list, keep: list, params: "ManualPlanParams") -> bool:
    """M217: would this cut sit closer than long_pause_gap_sec to another picture change? Before M217 (and with
    gaps_after_cuts off) the distance is from the cut's middle in source time; with it on — the speech really left
    between the cut's edge and the change, which is what the viewer sees."""
    gap = params.long_pause_gap_sec
    if not params.gaps_after_cuts:
        mid = (a + b) / 2
        return any(abs(mid - ch) < gap for ch in changes)
    taken = [c for c in keep] + [[a, b]]
    for ch in changes:
        if ch <= a + _EPS and _played_gap(ch, a, taken) < gap - _EPS:
            return True
        if ch >= b - _EPS and _played_gap(b, ch, taken) < gap - _EPS:
            return True
    return False


def _whole_sentences_only(times: SpeechTimes, sentences, w: "PlannedWindow", a: float, b: float) -> bool:
    """The played stretch [a, b] of window w holds at least one whole sentence and no part of another (M173: such a
    short shot is the automatic line check's to fix — it drops those sentences)."""
    whole = part = False
    for n in w.sentences:
        heard = [times.audible(x) for x in sentences[n - 1] if any(c.isalnum() for c in x.word)]
        inside = [a - _EPS <= h0 and h1 <= b + 0.05 for h0, h1 in heard]
        touch = [min(h1, b) - max(h0, a) > _EPS for h0, h1 in heard]
        if heard and all(inside):
            whole = True
        elif any(touch):
            part = True
    return whole and not part


def _lengthen_short_shots(times: SpeechTimes, sentences, w: "PlannedWindow", keep: list[list[float]],
                          flips: list[list[float]], params: "ManualPlanParams", word_keys: set):
    """M174 (m173: 53 short shots «inside a sentence» — a cut a second after a seam or another cut): a played piece of
    the window shorter than short_shot_sec between two picture changes (the window edges are seams, every cut is a
    change) is lengthened with the silence of the cut next to it — the cut keeps more of the pause on that side
    (only silence: no word, no untranscribed sound), while the cut stays at least min_cut_sec. When the silence is not
    enough, the shorter neighbouring cut is dropped (the pause is played). A piece holding whole sentences only is left
    to the automatic line check (it drops them; the owner's clip keeps the warning). A filler-word cut (M126) is
    never moved — only dropped, so its word comes back to the screen with its sound."""
    m, mc = params.short_shot_sec, params.min_cut_sec
    keep = [list(c) for c in keep]
    flip_set = {(round(a, 3), round(b, 3)) for a, b in flips}

    def silent(a: float, b: float) -> bool:
        return b - a <= _EPS or (times.heard_between(a, b) is None and not times.untranscribed_between(a, b))

    for _ in range(2 * len(keep) + 2):
        pieces, prev = [], w.start
        for c0, c1 in keep:
            pieces.append((prev, c0))
            prev = c1
        pieces.append((prev, w.end))
        bad = next((i for i, (pa, pb) in enumerate(pieces) if pb - pa < m - _EPS and keep
                    and not _whole_sentences_only(times, sentences, w, pa, pb)), None)
        if bad is None:
            break
        pa, pb = pieces[bad]
        need = m - (pb - pa)
        done = False
        for side in ("right", "left"):
            ci = bad if side == "right" else bad - 1
            if not 0 <= ci < len(keep):
                continue
            a, b = keep[ci]
            if (round(a, 3), round(b, 3)) in word_keys:
                continue
            na, nb = (a + need, b) if side == "right" else (a, b - need)
            if nb - na >= mc - _EPS and silent(min(a, na), max(a, na)) and silent(min(b, nb), max(b, nb)):
                old = (round(a, 3), round(b, 3))
                keep[ci] = [round(na, 3), round(nb, 3)]
                if old in flip_set:
                    flip_set.discard(old)
                    flip_set.add((keep[ci][0], keep[ci][1]))
                done = True
                break
        if done:
            continue
        near = [ci for ci in (bad - 1, bad) if 0 <= ci < len(keep)]
        ci = min(near, key=lambda i: keep[i][1] - keep[i][0])
        flip_set.discard((round(keep[ci][0], 3), round(keep[ci][1], 3)))
        del keep[ci]
    return keep, [list(f) for f in sorted(flip_set)]


class ForeignSound:
    """Sound a sentence shares with words outside a given set of sentences (M42, M46).

    Whisper sometimes writes a sentence with 20 ms word times that forced alignment then lays over
    another stretch of speech (IMG_6848 «Возможно, вы не понимаете…» over «…который любит себя»):
    the sentence has no sound of its own. `shared(sentence, seen_keys)` → (seconds of the sentence's
    word spans that overlap spans of words NOT in seen_keys, those words in time order). The plan
    refuses to play such a sentence; the labeller cuts it from a draft line (x:) before the plan
    sees it. One definition for both: word spans are SpeechTimes.span, words without a letter or
    digit are ignored, keys are round(t0 * 1000) like everywhere else.

    Who owns a contested stretch: the overlap is symmetric — the real «…который любит себя» shares
    exactly as much sound with the phantom as the phantom with it. A word is DISPLACED when Whisper
    gave it no time (shorter than _NO_TIME — the 20 ms signature) or its Whisper interval (± _NEAR)
    does not touch its audible span; a sentence is displaced when at least half its words are. A
    sentence that is NOT displaced keeps its sound against displaced words: only the impostor loses
    it. Two placed texts on one stretch (a Whisper duplicate) still share it both ways."""

    _NO_TIME = 0.05   # a Whisper word shorter than this got no time of its own
    _NEAR = 0.3       # Whisper and the audio may disagree by this much and still mean the same place

    def __init__(self, times: "SpeechTimes", words: Sequence[Word], min_sec: float = 0.3):
        self.times = times
        self.min_sec = min_sec            # from this much shared sound on, the sentence is not its own
        self._spans = sorted(((times.span(w), round(w.t0 * 1000), w) for w in words
                              if any(c.isalnum() for c in w.word)), key=lambda x: x[0])
        self._starts = [sp[0] for sp, _, _ in self._spans]
        self._max = max((sp[1] - sp[0] for sp, _, _ in self._spans), default=0.0)
        self._displaced = {key for sp, key, w in self._spans if self._is_displaced(w, sp)}

    @classmethod
    def _is_displaced(cls, w: Word, span: tuple[float, float]) -> bool:
        if w.t1 - w.t0 < cls._NO_TIME:
            return True
        return w.t1 + cls._NEAR <= span[0] or w.t0 - cls._NEAR >= span[1]

    def displaced(self, sentence: Sequence[Word]) -> bool:
        keys = [round(w.t0 * 1000) for w in sentence if any(c.isalnum() for c in w.word)]
        return bool(keys) and 2 * sum(k in self._displaced for k in keys) >= len(keys)

    def shared(self, sentence: Sequence[Word], seen_keys: set[int]) -> tuple[float, list[Word]]:
        total, others = 0.0, []
        placed = not self.displaced(sentence)
        for word in sentence:
            if not any(c.isalnum() for c in word.word):
                continue
            a, b = self.times.span(word)
            i = bisect.bisect_left(self._starts, a - self._max)
            for (ua, ub), key, u in self._spans[i:]:
                if ua >= b:
                    break
                if key in seen_keys or (placed and key in self._displaced):
                    continue
                ov = min(b, ub) - max(a, ua)
                if ov > _EPS:
                    total += ov
                    if u not in others:
                        others.append(u)
        others.sort(key=lambda u: self.times.span(u)[0])
        return total, others


def _group_windows(play: Sequence[int], breaks: frozenset = frozenset()) -> list[list[int]]:
    """Runs of consecutive sentence numbers; a sentence in `breaks` always starts a new run."""
    wins: list[list[int]] = []
    for n in play:
        if wins and n == wins[-1][-1] + 1 and n not in breaks:
            wins[-1].append(n)
        else:
            wins.append([n])
    return wins


def build_manual_plan(
    sentences: Sequence[Sequence[Word]],
    play: Iterable[int],
    *,
    words: Sequence[Word],
    smap: dict | None,
    params: ManualPlanParams = ManualPlanParams(),
    hook: int | None = None,
    hook_mode: str | None = None,          # None | "!" (always replay) | "-" (never replay)
    hook_words: tuple[int, int] | None = None,   # M182: the cold open is words i..j (1-based) of the hook sentence
    close: Iterable[int] = (),
    next_onset: Callable[[Word], float | None] | None = None,
    source_duration: float | None = None,
    align: dict | None = None,
    tone: Callable[[Word], tuple[str, str] | None] | None = None,
    jump: Callable[[float, float], float] | None = None,
    weak_start_words: Iterable[str] = (),
    breaks: Iterable[int] = (),
    keys: Iterable[tuple[int, Sequence[str]]] = (),
) -> ManualPlan:
    """Plan one manual clip. `sentences` is the review numbering (merge_group_sentences output);
    `play` the body sentence numbers in play order (s:..e: minus x:, or the beat order).
    `tone`: word → ("final" | "open" | "unsure", description) from local/prosody.py; when given,
    an ending whose voice does not finish is reported (the reviewer's e: is never moved).
    `breaks` (M50 montage): sentences that start a new PIECE — a window always starts there, even
    after the sentence before it in the numbering, and both sides of that seam keep
    params.break_pad_sec of air instead of seam_pad_sec.
    """
    n_sent = len(sentences)
    play = [int(n) for n in play]
    warnings: list[str] = []
    for n in play + ([hook] if hook else []) + list(close):
        if not 1 <= n <= n_sent:
            raise ValueError(f"sentence {n} out of range 1-{n_sent}")
    if not play:
        raise ValueError("nothing to play")
    times = SpeechTimes(words, smap, align)
    pad = params.seam_pad_sec
    brk = {int(n) for n in breaks}
    seen_keys = {round(w.t0 * 1000) for s in sentences for w in s}
    by_t0 = sorted(words, key=lambda w: w.t0)
    t0s = [w.t0 for w in by_t0]
    unseen_notes: dict[tuple[int, int], str] = {}

    def unseen_between(i: int) -> tuple[float, list[Word]]:
        """Seconds of speech between sentence i and i+1 that belongs to no sentence of the clip."""
        last, first = sentences[i - 1][-1], sentences[i][0]
        a, b = times.audible(last)[1], times.audible(first)[0]
        if b - a <= params.unseen_split_sec:
            return 0.0, []
        lo = bisect.bisect_left(t0s, min(last.t0, a) - 5.0)
        hi = bisect.bisect_right(t0s, max(first.t0, b) + 5.0)
        tot, found = 0.0, []
        for w in by_t0[lo:hi]:
            if round(w.t0 * 1000) in seen_keys or not any(c.isalnum() for c in w.word):
                continue
            ws, we = times.audible(w)
            ov = min(b, we) - max(a, ws)
            if ov > _EPS:
                tot += ov
                found.append(w)
        return tot, found

    def split_unseen(runs: list[list[int]]) -> list[list[int]]:
        out: list[list[int]] = []
        for run in runs:
            cur = [run[0]]
            for n in run[1:]:
                sec, ws = unseen_between(n - 1)
                if sec >= params.unseen_split_sec:
                    out.append(cur)
                    cur = [n]
                    unseen_notes[(n - 1, n)] = (f"{sec:.1f}s of speech between s{n - 1} and s{n} is not in the "
                                                f"review text («{' '.join(w.word for w in ws)[:60]}») — "
                                                f"cut at a seam instead of playing it without subtitles")
                else:
                    cur.append(n)
            out.append(cur)
        return out

    def body_windows(order: list[int], note: bool = False) -> list[PlannedWindow]:
        out: list[PlannedWindow] = []
        runs = split_unseen(_group_windows(order, frozenset(brk)))
        for k, run in enumerate(runs):
            first = sentences[run[0] - 1][0]
            last = sentences[run[-1] - 1][-1]
            pad_a = params.break_pad_sec if run[0] in brk else pad
            pad_b = params.break_pad_sec if k + 1 < len(runs) and runs[k + 1][0] in brk else pad
            # M142/M146: the clip's first sound — more air, and a glued first word pre-rolled (_clip_start)
            if k == 0:
                w_start, _pr = _clip_start(times, first, pad_a, params)
            else:
                w_start, _pr = _window_start(times, first, pad_a), False
            w = PlannedWindow(sentences=list(run), start=w_start,
                              end=_window_end(times, last, pad_b), shot="wide", prerolled=_pr)
            prev = out[-1] if out else None
            # A forward seam whose next window starts before the previous one ends has no silence
            # to cut in: the skipped sentence is a Whisper duplicate overlapping its neighbours.
            # Cutting there would replay audio — the speech is continuous, so play it through.
            if prev is not None and run[0] > prev.sentences[-1] and w.start < prev.end:
                if note:
                    skipped = list(range(prev.sentences[-1] + 1, run[0]))
                    warnings.append(
                        f"x:{_fmt_nums(skipped)} overlaps its neighbours in time (Whisper duplicate) — "
                        f"no silence to cut, played through")
                prev.sentences.extend(run)
                prev.end = max(prev.end, w.end)
                continue
            out.append(w)
        return out

    # A hook sentence whose sound runs backwards (alignment puts its first word after its last —
    # IMG_6848 h:22.1: [1065.925, 1065.700]) or is shorter than a fraction of a second cannot be a
    # cold open: it would be an empty window (check_segments refuses the whole apply). Skipped with
    # a warning, as a hook over hook_max_sec is refused (the body is not touched).
    # M182 (owner: «раньше хуки были лучше, сейчас пустые» — 1 cold open in 12 clips of prew_isaev_anna: a whole sentence
    # of ≤ hook_max_sec is rare in an interview): the cold open may be a clause of the hook sentence (words i..j, cut in
    # the pauses around it); the whole sentence is then always replayed in the body, never removed from it.
    hook_part = None
    if hook is not None and hook_words is not None:
        _i, _j = int(hook_words[0]), int(hook_words[1])
        _sw = sentences[hook - 1]
        if 1 <= _i <= _j <= len(_sw) and (_i, _j) != (1, len(_sw)):
            hook_part = list(_sw[_i - 1:_j])
        elif not (1 <= _i <= _j <= len(_sw)):
            warnings.append(f"h:{hook}@{_i}-{_j}: the sentence has words 1-{len(_sw)} — cold open skipped")
            hook = None
    if hook is not None:
        _hs = hook_part or sentences[hook - 1]
        _ha, _ = _clip_start(times, _hs[0], pad, params)
        _hb = _window_end(times, _hs[-1], pad)
        if _hb - _ha < params.hook_min_sec:
            warnings.append(f"h:{hook} «{_txt(_hs)[:40]}» has no sound of its own ({_ha:.3f}–{_hb:.3f}: "
                            f"the alignment runs backwards or the sentence is too short) — cold open skipped")
            hook = None

    # §2 hook replay by position (in the body as it would play with the hook kept).
    hook_replayed: bool | None = None
    if hook is not None:
        if hook not in play:
            hook_replayed = False
        elif hook_mode == "!" or hook_part is not None:
            hook_replayed = True
        elif hook_mode == "-":
            hook_replayed = False
        else:
            wins = body_windows(play)
            total = sum(w.end - w.start for w in wins)
            acc = 0.0
            pos = 0.0
            for w in wins:
                if hook in w.sentences:
                    hs = times.audible(sentences[hook - 1][0])[0]
                    pos = acc + max(0.0, hs - w.start)
                    break
                acc += w.end - w.start
            hook_replayed = total > 0 and pos / total >= params.hook_replay_min_pos
        if not hook_replayed and hook in play:
            if hook in brk and hook + 1 in play:
                brk.add(hook + 1)          # the piece now starts at the sentence after the hook
            play = [n for n in play if n != hook]
            if not play:
                raise ValueError("hook removal leaves nothing to play")

    body = body_windows(play, note=True)
    warnings.extend(unseen_notes.values())

    # A played sentence must own its sound: words of no sentence of the clip on the same audio mean
    # the subtitles would show one text over another's speech (invariant 10: screen = sound).
    foreign = ForeignSound(times, words)
    errors: list[str] = []
    for n in sorted(set(play) | ({hook} if hook is not None else set())):
        shared, others = foreign.shared(sentences[n - 1], seen_keys)
        if shared >= params.shared_sound_sec:
            errors.append(f"s{n} «{_txt(sentences[n - 1])[:40]}» shares {shared:.1f}s of its sound with speech "
                          f"that is not in the review text («{' '.join(u.word for u in others)[:60]}»): "
                          f"Whisper put two texts on one stretch of audio — the sentence cannot be played "
                          f"with its own subtitles; label the clip without it (a draft line of arl label: "
                          f"`arl label <stem> --check` cuts such a sentence by itself, M46)")

    # §4 ending: last word audible end + air, never into the next speech.
    last_word = sentences[play[-1] - 1][-1]
    ae_last, onset = _speech_after(times, last_word)
    if next_onset is not None:            # e.g. untranscribed speech the transcript does not have
        o2 = next_onset(last_word)
        # M49: the map's onset may be the NEXT WORD at its Whisper place, while forced alignment
        # puts that word later. Whisper stretches a short word over the pause before it (10h59 r03:
        # «И» 591.205–591.985, aligned at 591.91; Pxl 1129 r10: «И» 1398.753–1399.593, aligned at
        # 1399.54), and the map gives it the first sound after its Whisper start — the tail of the
        # last word. Then the next speech "began" inside the last word: the plan ended on the word
        # with no air and render flagged speech after the last subtitle. Time comes from the sound
        # (invariant 9): an aligned next word is where alignment says. Untranscribed speech the map
        # reports still counts.
        nxt_w = times.next(last_word)
        if (o2 is not None and nxt_w is not None and times.is_aligned(nxt_w)
                and times.map_onset(nxt_w) is not None and abs(o2 - times.map_onset(nxt_w)) < _EPS
                and times.audible(nxt_w)[0] > o2 + 0.05):
            o2 = None
        if o2 is not None:
            onset = o2 if onset is None else min(onset, o2)
    end = ae_last + params.end_air_sec
    if onset is not None:
        end = min(end, onset - params.onset_margin_sec)
    if end < ae_last:
        warnings.append(f"no room after last word «{last_word.word}» (next speech at {onset:.3f}) — "
                        f"clip ends at its audible end")
        end = ae_last
    if source_duration is not None:
        end = min(end, source_duration)
    body[-1].end = max(end, body[-1].start + _EPS)
    if tone is not None:
        warnings.extend(_ending_tone_warnings(sentences, play[-1], tone))
        warnings.extend(_start_warnings(times, sentences, play[0], tone, frozenset(weak_start_words)))

    windows: list[PlannedWindow] = []
    hook_air: tuple[float, float] | None = None
    if hook is not None:
        hs = hook_part or sentences[hook - 1]
        co_end = _window_end(times, hs[-1], pad)
        if params.hook_air_sec > 0:
            # M74: air between the hook and the body — the silence after the hook sentence and before the
            # body's first word, never into speech (the next word, or untranscribed speech).
            ae_h, right_h = _speech_after(times, hs[-1])
            air_end = ae_h + params.hook_air_sec
            if right_h is not None:
                air_end = min(air_end, right_h - params.onset_margin_sec)
            if source_duration is not None:
                air_end = min(air_end, source_duration)
            left_b, as_b = _speech_before(times, sentences[body[0].sentences[0] - 1][0])
            air_start = as_b - params.hook_air_sec
            if left_b is not None:
                air_start = max(air_start, left_b + params.onset_margin_sec)
            air_start = max(0.0, air_start)
            co_start, _ = _clip_start(times, hs[0], pad, params)
            if co_start < air_start < air_end:
                # M77 (owner: «где-то повторение — кадр двоится»): the body starts right after the hook in the
                # source — both airs are the SAME silence, played twice. The silence is shared once, cut in its
                # middle as before (no air can be added where the hook runs straight into the body).
                air_end = air_start = max(co_end, min(body[0].start, _cut_between(ae_h, as_b)))
            add_a = max(0.0, air_end - co_end)
            add_b = max(0.0, body[0].start - air_start)
            co_end += add_a
            body[0].start -= add_b
            hook_air = (round(add_a, 3), round(add_b, 3))
        _co_s, _co_pr = _clip_start(times, hs[0], pad, params)
        windows.append(PlannedWindow(sentences=[hook], start=_co_s,
                                     end=co_end, shot="close", cold_open=True, prerolled=_co_pr))
    windows.extend(body)

    # §3 shots: cold open close; body starts wide; every seam flips; c: close; nothing else.
    close_set = set(close)
    key_map: dict[int, list[str]] = {}
    for n, kws in keys:
        key_map.setdefault(int(n), []).extend(_norm_kw(k) if not k.endswith("*") else _norm_kw(k[:-1]) + "*"
                                              for k in kws)
    sent_bounds: dict = {}
    prev_shot: str | None = "close" if hook is not None else None
    for w in windows:
        bounds = {}
        dur = w.end - w.start
        for i, n in enumerate(w.sentences):
            s_words = sentences[n - 1]
            rs = 0.0 if i == 0 else _boundary(times, sentences[w.sentences[i - 1] - 1][-1], s_words[0]) - w.start
            re_ = dur if i == len(w.sentences) - 1 else _boundary(times, s_words[-1], sentences[w.sentences[i + 1] - 1][0]) - w.start
            bounds[n] = (max(0.0, rs), min(dur, re_))
        sent_bounds[id(w)] = bounds
        if not w.cold_open:
            flip = "wide" if prev_shot in (None, "close") else "close"
            ci: list[list[float]] = [list(bounds[n]) for n in w.sentences if n in close_set]
            if flip == "close":
                # Seam accent: the close shot masks the seam, then the window goes back to wide.
                t = dur if dur <= params.accent_max_sec else _accent_end(times, sentences, w, bounds, params)
                ci.append([0.0, t])
            if params.emphasis_keys and key_map:
                ci = _emphasis_close(times, sentences, w, ci, bounds, params, key_map)
            ci = _merge_intervals(ci)
            if params.max_static_sec:
                w.shot = "wide"
                ci = _limit_static(times, sentences, w, ci, params, key_map)
            if len(ci) == 1 and ci[0][0] < _EPS and ci[0][1] > dur - _EPS:
                w.shot, w.close_intervals = "close", []
            else:
                w.shot, w.close_intervals = "wide", ci
        prev_shot = w.last_shot

    # §1.4 filler cut: after the shots (accents are measured on the window as spoken).
    if params.filler_cut:
        for w in windows:
            if not w.cold_open:           # the hook is one short sentence played as one piece
                w.cuts = _filler_cuts(times, sentences, w, params, jump)

    # §1/§6 subtitles: exactly the words of the played sentences, times kept inside their window
    # (with cuts: inside the played piece that holds the word's audible start).
    # Whisper stitches chunks with overlapping times: a word can start before the word it follows
    # (10h59 r03 «…зарабатывали денег, как бы…» shown as «зарабатывали как денег, бы»). Within a
    # window the subtitle keeps the TEXT order: a start never goes back before the previous word's.
    subs: dict[int, Word] = {}
    for w in windows:
        pieces = w.pieces()
        prev_t0 = None
        for n in w.sentences:
            shown = hook_part if (w.cold_open and hook_part is not None) else sentences[n - 1]   # M182: the clause only
            if params.subs_hide_fillers and params.filler_words:    # M126: the screen without the fillers
                shown = hide_fillers(shown, params.filler_words)
            for word in shown:
                key = round(word.t0 * 1000)
                if key in subs or key in w.word_cuts:              # M126: a filler whose sound is cut is not shown
                    continue
                if prev_t0 is not None and word.t0 < prev_t0:
                    word = word.model_copy(update={"t0": prev_t0, "t1": max(word.t1, prev_t0)})
                prev_t0 = word.t0
                pa, pb = w.start, w.end
                if w.cuts:
                    w_on = times.audible(word)[0]
                    pa, pb = next(((a, b) for a, b in pieces if a - _EPS <= w_on < b), pieces[-1])
                # Keep every word start at least _SUB_MARGIN inside its window: render snaps window
                # edges to the frame grid (up to half a frame) and drops words that start outside.
                m = min(_SUB_MARGIN, (pb - pa) / 2)
                t0 = min(max(word.t0, pa + m), pb - m)
                t1 = min(max(word.t1, t0), pb)
                subs[key] = word if (t0 == word.t0 and t1 == word.t1) else \
                    word.model_copy(update={"t0": t0, "t1": t1})
    ordered_subs = sorted(subs.items(), key=lambda kv: kv[1].t0)
    body_starts = [w.start for w in windows if not w.cold_open]
    _bw = [w for w in windows if not w.cold_open]
    # M194 (m191: a montage hook from another block, h:37.2 after the body — its words sorted after the body's, the
    # last subtitle was the hook's «силу.» and --apply refused «last subtitle != planned last word»): a cold open
    # outside the body's span plays first, so its words go first too — the play-order branch below
    _co_out = bool(_bw) and any(w.cold_open and (w.end <= min(b.start for b in _bw) + _EPS
                                                 or w.start >= max(b.end for b in _bw) - _EPS) for w in windows)
    if any(b < a for a, b in zip(body_starts, body_starts[1:])) or _co_out:
        # M59: pieces out of source order — the subtitles go in PLAY order (window by window), so
        # the last subtitle is the last word heard; in source order they are sorted by time as before
        order: dict[int, int] = {}
        for i, w in sorted(enumerate(windows), key=lambda iw: iw[1].cold_open):   # body first, then the hook
            for n in w.sentences:
                for word in sentences[n - 1]:
                    order.setdefault(round(word.t0 * 1000), -1 if w.cold_open else i)
        ordered_subs = sorted(subs.items(), key=lambda kv: (order.get(kv[0], 0), kv[1].t0))
    subtitles = [v for _, v in ordered_subs]

    for n in close_set:
        if not any(n in w.sentences for w in windows):
            warnings.append(f"c:{n} is not played — ignored")

    plan = ManualPlan(windows=windows, subtitles=subtitles, last_word=last_word,
                      last_audible_end=ae_last, next_onset=onset, hook=hook,
                      hook_replayed=hook_replayed, warnings=warnings, errors=errors, hook_air=hook_air)
    plan._sent_bounds = sent_bounds
    plan._times = times
    plan._subtitle_source_keys = tuple(key for key, _ in ordered_subs)
    if params.short_shot_sec > 0:
        for w in windows:
            w.min_span_sec = params.short_shot_sec
        warnings.extend(short_shot_warnings(plan, sentences, params.short_shot_sec))
    return plan


def picture_shots(windows: Sequence["PlannedWindow"]) -> list[tuple[float, float, list[tuple[float, float, float]]]]:
    """M173: the shots of a clip in output time, in play order: (out_start, out_end, [(out_a, out_b, src_a)…]).

    A new shot begins at every played piece (a seam between windows, a cut inside one) and at every wide↔close
    switch inside a piece. The third item maps the shot back to source time (src = src_a + out − out_a)."""
    bounds: list[float] = [0.0]
    spans: list[tuple[float, float, float]] = []
    t = 0.0
    for w in windows:
        for seg in w.segments():
            dur = seg.end - seg.start
            if dur <= _EPS:
                continue
            if t > _EPS:
                bounds.append(t)
            for c0, c1 in (seg.close_intervals or []):
                for e in (c0, c1):
                    if _EPS < e < dur - _EPS:
                        bounds.append(t + e)
            spans.append((t, t + dur, seg.start))
            t += dur
    bounds = sorted(set(round(b, 6) for b in bounds)) + [t]
    out = []
    for a, b in zip(bounds, bounds[1:]):
        if b - a <= _EPS:
            continue
        m = [(max(a, sa), min(b, sb), src + (max(a, sa) - sa)) for sa, sb, src in spans if min(b, sb) - max(a, sa) > _EPS]
        out.append((a, b, m))
    return out


def short_shot_warnings(plan: "ManualPlan", sentences: Sequence[Sequence[Word]], min_sec: float) -> list[str]:
    """M173: «short shot» for every shot under `min_sec` between two picture changes. Not counted: shots inside the
    cold open (the hook is its own unit, hook_min_sec) and the last shot (nothing cuts after it). The sentences heard
    whole inside the shot are named by their first word's Whisper start (`s<n>@<t0>`), so the automatic line check can
    drop exactly them; a shot inside a sentence is «inside a sentence» (no sentence to drop)."""
    times = plan._times
    co = plan.cold_open
    co_len = (co.end - co.start - sum(c1 - c0 for c0, c1 in co.cuts)) if co is not None else 0.0
    shots = picture_shots(plan.windows)
    body_sents = [n for w in plan.body for n in w.sentences]
    out: list[str] = []
    for i, (a, b, m) in enumerate(shots):
        if i == len(shots) - 1 or b - a >= min_sec - _EPS or b <= co_len + _EPS:
            continue
        src = [(sa, sa + (ob - oa)) for oa, ob, sa in m]
        whole, partial = [], False
        for n in body_sents:
            ws = [w for w in sentences[n - 1] if any(c.isalnum() for c in w.word)]
            heard = [times.audible(w) for w in ws] if times is not None else [(w.t0, w.t1) for w in ws]
            inside = [any(x0 - _EPS <= h0 and h1 <= x1 + 0.05 for x0, x1 in src) for h0, h1 in heard]
            touch = [any(min(h1, x1) - max(h0, x0) > _EPS for x0, x1 in src) for h0, h1 in heard]
            if ws and all(inside):
                whole.append((n, ws[0].t0))
            elif any(touch):
                partial = True
        what = ("whole sentences " + ", ".join(f"s{n}@{t0:.3f}" for n, t0 in whole)
                if whole and not partial else "inside a sentence")
        out.append(f"short shot {b - a:.2f}s between two picture changes (out {a:.2f}–{b:.2f}s, "
                   f"src {src[0][0]:.2f}–{src[-1][1]:.2f}): {what}")
    return out


def _ending_tone_warnings(sentences: Sequence[Sequence[Word]], last: int,
                          tone: Callable[[Word], tuple[str, str] | None]) -> list[str]:
    """REEL_SPEC §4.3: the clip should end where the VOICE ends, not only the text. An open or
    unclear final tone is reported with the nearest sentences (same numbering) that end finished."""
    r = tone(sentences[last - 1][-1])
    if r is None or r[0] == "final":
        return []
    kind, desc = r
    fin = [n for n in range(1, len(sentences) + 1)
           if n != last and (tone(sentences[n - 1][-1]) or ("",))[0] == "final"]
    near = sorted(fin, key=lambda n: (abs(n - last), n))[:3]
    alt = ", ".join(f"s{n} «{sentences[n - 1][-1].word}»" for n in sorted(near)) or "none in this block"
    what = "sounds unfinished — the speaker goes on" if kind == "open" else "intonation unclear"
    return [f"ending intonation {desc}: «{sentences[last - 1][-1].word}» {what}; "
            f"finished sentence ends nearby: {alt}"]


def _clean_word(w: str) -> str:
    return w.strip(".,!?;:—–-«»\"'()…").lower()


def _start_warnings(times: SpeechTimes, sentences: Sequence[Sequence[Word]], first: int,
                    tone: Callable[[Word], tuple[str, str] | None], weak: frozenset) -> list[str]:
    """REEL_SPEC §1.7: the clip should start where a thought starts. A start is weak when the voice
    of the sentence before it stays up (↗): the speaker is mid-thought and the clip joins in the
    middle. Reported with the nearest strong starts of the block — after a finished sentence, not
    on a connector, at least 4 words. (A connector alone is not reported here: the owner accepted
    «А я и не работаю.», «Но взрослый что он делает?», «То есть, когда тебя накрыло…» as starts;
    the plain dangling-start note stays in collect_human_warnings.)"""
    def before(n: int):
        p = times.prev(sentences[n - 1][0])
        return None if p is None else tone(p)

    def on_connector(n: int) -> bool:
        w0 = sentences[n - 1][0].word.strip()
        return bool(w0) and (w0[0].islower() or _clean_word(w0) in weak)

    t_prev = before(first)
    if t_prev is None or t_prev[0] != "open":
        return []
    strong = [n for n in range(1, len(sentences) + 1)
              if n != first and len(sentences[n - 1]) >= 4 and not on_connector(n)
              and (before(n) or ("",))[0] == "final"]
    near = sorted(sorted(strong, key=lambda n: (abs(n - first), n))[:3])
    alt = ", ".join(f"s{n} «{' '.join(w.word for w in sentences[n - 1][:4])}…»" for n in near) or "none in this block"
    return [f"weak start s{first}: the sentence before it ends with the voice up ({t_prev[1]}) — the clip "
            f"joins mid-thought; strong starts nearby: {alt}"]


def load_alignment(path, source_sha256: str | None = None) -> dict | None:
    """transcripts/<stem>.align.json (local/align.py) or None when missing / for another source."""
    import json
    from pathlib import Path
    p = Path(path)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if data.get("version") != 1:
        return None
    if source_sha256 and data.get("source_sha256") and data["source_sha256"] != source_sha256:
        return None
    return data
