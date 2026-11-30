"""Pydantic-схема манифеста — ЕДИНСТВЕННЫЙ контракт между тирами ОБЛАКО/ЛОКАЛЬ.

Любое изменение контракта между тирами — только здесь.

Несущие решения схемы (по указанию владельца проекта):
- **Двухуровневость.** Профиль сетапа (`crop`/`scale`/`frame`) живёт на уровне `Manifest`
  (поле `setup`), а не дублируется в каждом `Reel`. Один сетап = один кроп на все клипы;
  `Reel` наследует прямоугольник из `manifest.setup`, копии не хранит.
- **Word-level субтитры.** `Reel.subtitles` несёт `Word{word,t0,t1}` — сырой word-level,
  переживающий R0→R1→R3. Готовый текст/разбивку на строки схема НЕ хранит: группировку
  2–4 слова делает `local/subtitles.py` на R3, не модель.
- **Two-phase в типах.** `status` (ProjectStatus) и `run_key` (ключ идемпотентности)
  заложены сразу, даже если M0 при auto-approve их почти не двигает.
- **Пустой массив валиден.** `reels`/`subtitles` — обычный list с дефолтом []; никаких
  min_items / валидаторов непустоты («хороших моментов нет» — норма, не ошибка).
"""
from __future__ import annotations

from enum import Enum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator


class ProjectStatus(str, Enum):
    """Статус прогона. Граница Phase 1 / Phase 2 — `awaiting_review` → `approved`.

    Phase 1 (выбор+нарезка) гонит автоматически до `awaiting_review`. Phase 2 (финальный
    рендер+выдача) — только по approve. В MVP-0 переход auto-approve, но граница в типах.
    """

    pending = "pending"
    awaiting_review = "awaiting_review"
    approved = "approved"
    done = "done"
    failed = "failed"


class Crop(BaseModel):
    """Прямоугольник кропа в пикселях исходного кадра (ffmpeg crop=w:h:x:y)."""

    model_config = ConfigDict(extra="forbid")

    x: int = Field(ge=0)
    y: int = Field(ge=0)
    w: int = Field(gt=0)
    h: int = Field(gt=0)


class SetupProfile(BaseModel):
    """Профиль сетапа — калибруется один раз. Уровень манифеста, не клипа.

    `frame` — разрешение исходного кадра, под которое откалиброван кроп (нужно для проверки
    «кроп в границах кадра» в core/config.py). `scale` — целевое вертикальное разрешение.
    """

    model_config = ConfigDict(extra="forbid")

    setup_id: str
    crop: Crop
    scale: list[int]
    frame: list[int]
    # Выравнивание горизонта: поворот кадра на малый угол при наклонённой съёмке (градусы,
    # + = по часовой, как CSS-превью калибратора). Дефолт 0 — старые манифесты без поля валидны.
    # Разумный диапазон ±10° (больше — уже не «выравнивание»); ±45 — жёсткая граница от опечаток.
    # НЕ путать с rotation_applied (метаданные ориентации телефона — их autorotate уже применил).
    # Порядок в рендере: rotate → crop → scale (поворот ДО кропа: кроп берёт заполненную область).
    rotation_deg: float = Field(default=0.0, ge=-45.0, le=45.0)
    # Палитра цветокора для ЭТОГО видео (выбрана в калибраторе). None → палитра по умолчанию из
    # render.yaml. Едет в манифесте вместе с кропом (per-video override), как crop/rotation_deg.
    palette: str | None = None


class Word(BaseModel):
    """Word-level субтитр: слово + его границы во времени. Переживает R0→R1→R3."""

    model_config = ConfigDict(extra="forbid")

    word: str
    t0: float
    t1: float
    emph: bool = False


class Transcript(BaseModel):
    """Word-level транскрипт аудио (выход cloud/transcribe.py).

    Внутренний контракт облачного тира (transcribe → compress → select), кэшируется по
    хэшу аудио. Слова — та же форма `Word{word,t0,t1}`, что переживает до субтитров R3.
    Пустой `words` валиден (тишина — не ошибка).
    """

    model_config = ConfigDict(extra="forbid")

    language: str
    words: list[Word] = Field(default_factory=list)
    # Параметры, которыми получен транскрипт (для воспроизводимости и инвалидации кэша).
    # Пустые в старых кэшах, снятых до фичи — читаются без ошибки (дефолты).
    model: str = ""
    provider: str = ""
    prompt_hash: str = ""
    # Count of words removed by the prompt-leak filter across all chunks.
    prompt_leak_removed: int = 0
    # source_sha256 of the video the audio was extracted from.  "" in old transcripts
    # (created before this field was added); used to resolve transcript → manifest without
    # scanning mp3 content hashes.
    source_sha256: str = ""


class Segment(BaseModel):
    """One contiguous source window of a reel. A reel plays its segments concatenated in order.

    A single-span reel carries no segments (empty list) and is read as the one window [start, end]
    — old manifests keep working. Multi-segment reels (sentence bounds, filler removal, cold open)
    list two or more windows; `reel.start`/`reel.end` stay the overall span for range-only tools.
    """

    model_config = ConfigDict(extra="forbid")

    start: float
    end: float
    # M1.7 step 1: shot plan for this window. "wide" = calibrated crop (default, backward-compat).
    # "close" = tighter crop by close_shot_scale. Written at --apply; defaults keep old manifests valid.
    shot: str = "wide"
    # Sub-segment intervals (relative to segment start) for a within-window close shot. Each entry
    # is [t_start, t_end] in seconds from this segment's own t=0 (post-PTS-reset). Empty = no
    # within-window switch (shot field governs the whole window).
    close_intervals: list[list[float]] = Field(default_factory=list)
    # REEL_SPEC §1.4: True = this window continues the previous one after a filler cut (same
    # planned window, same source run). Render decodes such a run once and drops the cut stretches
    # (one input per run, not per piece — 30 inputs of a 1080p source exhaust memory).
    window_cut: bool = False
    # M146: the start of this window was pre-rolled into the tail of the previous word (owner's
    # exception to invariant 10); seam-inside-word check skips its start intentionally.
    prerolled: bool = False


class AudioAsset(BaseModel):
    """Local content-addressed asset reference; metadata is an owner declaration, not legal verification."""
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    label: str = Field(min_length=1, max_length=120, pattern=r"\S")
    format: Literal["wav"] = "wav"
    rights: Literal["synthetic", "owned", "licensed", "public_domain"]
    rights_note: str = Field(min_length=1, max_length=500, pattern=r"\S")


class ImageAsset(BaseModel):
    """Explicit local PNG reference; rights are declarations, not license verification."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    label: str = Field(min_length=1, max_length=120, pattern=r"\S")
    format: Literal["png"] = "png"
    width: int = Field(ge=1, le=4096)
    height: int = Field(ge=1, le=4096)
    rights: Literal["synthetic", "owned", "licensed", "public_domain"]
    rights_note: str = Field(min_length=1, max_length=500, pattern=r"\S")


class VideoAsset(BaseModel):
    """Bounded synthetic video-only H.264 MP4 insert, at native playback speed."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    label: str = Field(min_length=1, max_length=120, pattern=r"\S")
    format: Literal["mp4"] = "mp4"
    width: int = Field(ge=2, le=1920)
    height: int = Field(ge=2, le=1920)
    duration_ms: int = Field(ge=100, le=30000)
    fps: Literal[30] = 30
    rights: Literal["synthetic"]
    rights_note: str = Field(min_length=1, max_length=500, pattern=r"\S")

    @model_validator(mode="after")
    def _frame_grid(self):
        if self.width % 2 or self.height % 2 or self.duration_ms * self.fps % 1000:
            raise ValueError("synthetic B-roll requires even dimensions and complete frames")
        return self


class BackgroundTrack(BaseModel):
    """One optional, full-output-duration looping background audio layer."""
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    asset: AudioAsset
    volume: float = Field(default=0.13, ge=0.0, le=0.5, allow_inf_nan=False)
    fade_seconds: float = Field(default=0.5, ge=0.0, le=5.0, allow_inf_nan=False)
    ducking: bool = True
    final_normalize: bool = True


class LayerMotion(BaseModel):
    """Second position/scale keyframe, reached at the exclusive layer end time."""
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    end_x_pct: int = Field(ge=0, lt=100)
    end_y_pct: int = Field(ge=0, lt=100)
    easing: Literal["linear", "smoothstep"] = "linear"
    end_scale_pct: int = Field(default=100, ge=50, le=200)

    @model_serializer(mode="wrap")
    def _serialize_easing(self, handler):
        data = handler(self)
        if self.easing == "linear":
            data.pop("easing", None)
        if self.end_scale_pct == 100:
            data.pop("end_scale_pct", None)
        return data


class GraphicLayer(BaseModel):
    """One solid rectangle, still or video in final-frame percentages and output milliseconds."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    x_pct: int = Field(ge=0, lt=100)
    y_pct: int = Field(ge=0, lt=100)
    width_pct: int = Field(gt=0, le=100)
    height_pct: int = Field(gt=0, le=100)
    start_ms: int = Field(ge=0)
    end_ms: int = Field(gt=0)
    color: Literal["white", "black", "red", "blue"] | None = None
    image: ImageAsset | None = None
    video: VideoAsset | None = None
    motion: LayerMotion | None = None

    @model_serializer(mode="wrap")
    def _serialize_image(self, handler):
        data = handler(self)
        if self.image is None:
            data.pop("image", None)
        if self.video is None:
            data.pop("video", None)
        if self.motion is None:
            data.pop("motion", None)
        return data

    @model_validator(mode="after")
    def _bounds(self):
        if sum(x is not None for x in (self.color,self.image,self.video)) != 1:
            raise ValueError("choose exactly one graphic color, image or video")
        if self.video is not None and self.end_ms-self.start_ms > self.video.duration_ms:
            raise ValueError("B-roll interval exceeds asset duration")
        if (self.x_pct + self.width_pct > 100 or self.y_pct + self.height_pct > 100
                or self.end_ms <= self.start_ms):
            raise ValueError("invalid graphic rectangle or interval")
        if self.motion is not None and (self.color is not None
                or self.motion.end_x_pct*100+self.width_pct*self.motion.end_scale_pct>10000
                or self.motion.end_y_pct*100+self.height_pct*self.motion.end_scale_pct>10000):
            raise ValueError("motion requires media and an in-frame endpoint")
        return self


class CustomSubtitleStyle(BaseModel):
    # ASS reference canvas (1080x1920); bounded, canonical user settings.
    model_config = ConfigDict(extra="forbid", frozen=True)

    background: bool = Field(strict=True)
    font_size: int = Field(strict=True, ge=72, le=180)
    position_v: int = Field(strict=True, ge=96, le=960)
    text_color: str = Field(strict=True, pattern=r"^[0-9A-F]{6}$")


SubtitleStyle = Literal["classic", "accent", "minimal"] | CustomSubtitleStyle


class Reel(BaseModel):
    """Один кандидат-клип. Без crop/scale — наследует их из `manifest.setup`."""

    model_config = ConfigDict(extra="forbid")

    id: str
    start: float
    end: float
    # Ordered source windows of the clip BODY, played back-to-back. Empty = one contiguous window
    # [start, end] (legacy / automatic path). Non-empty = an edited body (cut filler, sentence
    # bounds); `start`/`end` remain the body span and the segment invariant (check_segments) holds.
    segments: list[Segment] = Field(default_factory=list)
    # Cold open (Part 5): a hook sentence replayed BEFORE the body, then the body plays from its
    # start (the sentence stays in place, so it is heard again in context). Kept OUT of `segments`
    # because it is intentionally non-monotonic in source time — the body invariant stays strict.
    cold_open: Segment | None = None
    # Title plate text (Part 4): overlaid at the top for the first seconds. Set only from the review
    # `t:` field — empty on the automatic path, so no plate renders there.
    title_overlay: str = ""
    score: int = Field(ge=0, le=100)
    hook: str
    title: str
    description: str
    reason: str = ""
    topic: str = ""
    # Границы от LLM ДО snap/padding — сохраняются в run сразу после выбора. Позволяют
    # `resnap` пересчитать границы (snap→padding→trim) без повторного R0. None — старые
    # манифесты без этих полей (снятые до фичи): resnap просит один полный run.
    r0_start: float | None = None
    r0_end: float | None = None
    # Чек-флаги (too_long/too_short/no_hook/cut_midword) ставит детерминированный код.
    flags: list[str] = Field(default_factory=list)
    # Самодостаточное начало: модель судит, понятна ли первая фраза без предыдущего контекста
    # (нет висячего "поэтому"/"он"/"это" без антецедента внутри клипа). False → клип снимается
    # в select (не чиним в коде). None — старые манифесты без поля (обратная совместимость).
    self_contained_start: bool | None = None
    start_justification: str = ""
    # Ранг по score среди отобранных (1 = сильнейший). None — до ранжирования / старые манифесты.
    rank: int | None = None
    # Сырой word-level. Группировку в строки делает R3 (local/subtitles.py), не схема.
    subtitles: list[Word] = Field(default_factory=list)
    # Метрики snap: насколько end сдвинулся от r0_end и по какой причине.
    end_drift_sec: float | None = None
    end_snap_reason: str | None = None  # "sentence" | "pause" | "cap" | None
    # Метрики start-trim: насколько start сдвинулся вперёд при too_long trim.
    start_drift_sec: float | None = None
    start_snap_reason: str | None = None  # "sentence" | "pause" | "hard_cut" | "repaired_to_sentence" | None
    start_repair_sec: float | None = None  # seconds trimmed from front during dangling-start repair
    ends_on_host_turn: bool = False  # diagnostic: would have ended inside a host question without interview snap
    open_thought: bool = False      # True when the clip ends on an incomplete sentence with no complete sentence found in search window
    has_explicit_e: bool = False    # True when the review line has an explicit e: end marker
    subtitle_gate: float | None = None  # pre-padding t1 of last word of final labelled sentence; gates _stage_subtitles and the content check
    # Playback speed applied at render time (1.0 = normal, >1 = faster). Set by --apply.
    speed: float = 1.0
    # Source-time end of the last INTENDED word, stashed by _apply_tail_air after all bound edits.
    # reel.end sits tail_pad_sec of air past it; a next-phrase word can be pulled into that air.
    # None = legacy manifest (render falls back to the configured audio_tail_fade_sec tail fade).
    tail_last_word_end: float | None = None
    head_first_word_start: float | None = None  # M166: planned reels — the plan's audible start of the first word
    # Source-time start of the next transcript word that falls inside the trailing air (the intruder
    # pulled into the tail), or None when the tail is clean. Recorded at apply time from the FULL
    # transcript — the intruder is trimmed out of `subtitles`, so render cannot rediscover it there.
    # Render fades the tail to silence from tail_last_word_end to here so the intruder plays muted.
    tail_next_word_start: float | None = None
    # Human-review warnings: what a bypassed deciding stage would have flagged (dangling start,
    # long internal pause, short clip, overlap). Warn-only — nothing is dropped on the human's
    # behalf. Empty for the automatic path (those stages actually run there).
    warnings: list[str] = Field(default_factory=list)
    # M1.7 step 2: emphasis words from review `k:`. Lowercase; matched case-insensitively against
    # subtitle words at render time. Empty → no Emph style rendered (byte-identical to pre-M1.7).
    subtitle_emph_words: list[str] = Field(default_factory=list)
    # M1.7 step 1c: beat gap in seconds. When set, segments are beats in beat order (non-monotonic
    # source time allowed). beat_gap_sec is the silence padding appended after each sentence's last
    # word when building beat segments at --apply time.
    beat_gap_sec: float | None = None
    # z:N zoom placement: source-time start of sentence N (resolved at --apply from block sentences).
    # None = hook scheme (zoom at clip start). Stored as source timestamp so render can remap it.
    zoom_source_t0: float | None = None
    # c: annotation source-time ranges [[start, end], ...] persisted so render can identify
    # c:-sourced close intervals (needed for [WARNING] vs [ERROR] in Pass 4 short-span check).
    # Empty on auto path and old manifests.
    c_close_ranges: list[list[float]] = Field(default_factory=list)
    # docs/REEL_SPEC.md: True when windows/shots/ending/subtitles come from cloud/plan.py. The
    # renderer then executes them as-is (no start fix, no tail re-placement, no shot passes).
    planned: bool = False
    # M50: the montage line this clip was built from (M …: pieces of different blocks), else None.
    montage: str | None = None
    # M53: places the review sheet points at — [{"t": source seconds, "kind": "seam", "text": …,
    # "warn": [...]}]; the sheet maps t onto the clip's own time. Not part of the rendered picture.
    marks: list[dict] = Field(default_factory=list)
    # M55: attention effects of the rendered clip (local/fx.py) — {"push": bool, "push_pct": %,
    # "push_min_sec": s, "karaoke": bool, "progress": bool, "whoosh": bool, "whoosh_volume": 0..1,
    # "callouts": [{"t": source seconds, "text": …}], "callout_sec": s}. Empty → prior output.
    fx: dict = Field(default_factory=dict)
    # M59: the body plays pieces out of source order (a montage line written so) — segments are in
    # play order; start/end are the first played start and the last played end (end may be < start).
    reordered: bool = False
    # Opt-in, indexed by playback window occurrence; absent on legacy manifests.
    window_rates: list[Annotated[float, Field(strict=True, ge=0.5, le=2.0)]] | None = None

    background_track: BackgroundTrack | None = None
    # Visual-only dip at internal hard cuts, milliseconds on each side.
    seam_dip_ms: Literal[100, 200, 300] | None = None
    graphic_layer: GraphicLayer | None = None
    graphic_layers: list[GraphicLayer] | None = None
    # Explicit V1 caption preset; absent preserves legacy config and bytes.
    subtitle_style: SubtitleStyle | None = None

    @model_serializer(mode="wrap")
    def _serialize_rates(self, handler):
        data = handler(self)
        if self.window_rates is None:
            data.pop("window_rates", None)
        if self.background_track is None:
            data.pop("background_track", None)
        if self.seam_dip_ms is None:
            data.pop("seam_dip_ms", None)
        if self.graphic_layer is None:
            data.pop("graphic_layer", None)
        if self.graphic_layers is None:
            data.pop("graphic_layers", None)
        if self.subtitle_style is None:
            data.pop("subtitle_style", None)
        return data

    @model_validator(mode="after")
    def _validate_rates(self):
        self.check_window_rates()
        self.check_seam_dip()
        self.check_graphic_layer()
        return self

    def check_window_rates(self) -> None:
        if self.window_rates is None:
            return
        from autoreels.core.playback_timing import build_window_timing
        if (self.speed != 1.0 or not self.planned or self.cold_open is not None
                or self.beat_gap_sec is not None or self.montage or self.fx
                or self.zoom_source_t0 is not None or self.c_close_ranges
                or self.title_overlay or self.open_thought
                or any(s.window_cut or s.close_intervals or s.prerolled
                       for s in self.playback_windows())):
            raise ValueError("per-window rates require a simple planned hard-cut body")
        build_window_timing(self.playback_windows(), self.window_rates)

    def check_seam_dip(self) -> None:
        if self.seam_dip_ms is None:
            return
        from autoreels.core.playback_timing import build_window_timing
        windows = self.playback_windows()
        if (type(self.seam_dip_ms) is not int or self.seam_dip_ms not in (100, 200, 300)
                or len(windows) < 2 or self.speed != 1.0 or not self.planned
                or self.cold_open is not None or self.beat_gap_sec is not None
                or self.montage or self.fx or self.zoom_source_t0 is not None
                or self.c_close_ranges or self.title_overlay or self.open_thought
                or any(s.window_cut or s.close_intervals or s.prerolled for s in windows)):
            raise ValueError("seam dip requires a simple planned hard-cut body")
        timing = build_window_timing(windows, self.window_rates or [1.0] * len(windows))
        for w in timing:
            if w.output_end - w.output_start <= 2 * self.seam_dip_ms / 1000:
                raise ValueError("window too short for seam dip")

    def check_graphic_layer(self) -> None:
        if self.graphic_layer is None and self.graphic_layers is None:
            return
        if self.graphic_layers is not None:
            if self.graphic_layer is not None or not 1<=len(self.graphic_layers)<=4:
                raise ValueError("use one legacy layer or a bounded ordered layer stack")
            if (sum(layer.image is not None for layer in self.graphic_layers)>1
                    or sum(layer.video is not None for layer in self.graphic_layers)>1):
                raise ValueError("layer stack supports at most one image and one video")
        from autoreels.core.playback_timing import build_window_timing
        layers = [GraphicLayer.model_validate_json(layer.model_dump_json())
                  for layer in self.graphic_layers or [self.graphic_layer]]
        windows = self.playback_windows()
        if (not self.planned or self.speed != 1.0 or self.cold_open is not None
                or self.beat_gap_sec is not None or self.montage or self.fx
                or self.zoom_source_t0 is not None or self.c_close_ranges
                or self.title_overlay or self.open_thought
                or any(s.window_cut or s.close_intervals or s.prerolled for s in windows)):
            raise ValueError("graphic layer requires a simple planned hard-cut body")
        timing = build_window_timing(windows, self.window_rates or [1.0] * len(windows))
        if any(layer.end_ms / 1000 > timing[-1].output_end + 1e-9 for layer in layers):
            raise ValueError("graphic layer extends beyond montage duration")

    def visual_layers(self) -> list[GraphicLayer]:
        """Ordered back-to-front visual layers, including legacy single-layer plans."""
        if self.graphic_layers is not None:
            return list(self.graphic_layers)
        return [self.graphic_layer] if self.graphic_layer is not None else []

    def effective_segments(self) -> list["Segment"]:
        """Playback windows: the explicit `segments`, or the single span [start, end] if none.

        The one place code turns a possibly-segmented reel into a concrete list of windows —
        render, subtitle remap and duration all read through here so legacy single-span reels
        and edited multi-segment reels take one path.
        """
        return list(self.segments) if self.segments else [Segment(start=self.start, end=self.end)]

    def playback_windows(self) -> list["Segment"]:
        """The full ordered playback: the cold-open hook (if any) then the body windows.

        This is what render concatenates and what subtitles remap onto — a hook sentence that also
        lives in the body appears in both windows (heard in the cold open, then again in context).
        """
        body = self.effective_segments()
        return ([self.cold_open] if self.cold_open else []) + body

    def playback_duration(self) -> float:
        """Total played length = sum of every playback window (cold open + body, gaps removed).

        Equals `end - start` for a single-span reel with no cold open.
        """
        return sum(s.end - s.start for s in self.playback_windows())

    def check_segments(self, *, eps: float = 1e-3) -> None:
        """Assert the segment list is consistent with [start, end]; raise ValueError otherwise.

        The one enforced invariant so a bound moved after segmentation (dangling repair, interview
        snap, sentence bounds, padding) can never render silently: the first segment must start at
        reel.start, the last must end at reel.end, and segments must be ordered, non-overlapping and
        inside [start, end]. A single-span reel (no explicit segments) is always valid.

        Beat reels (beat_gap_sec is not None) store sentences in beat order which may be
        non-chronological in source time — monotonicity and bounds checks are skipped; only the
        empty/reversed invariant per segment is enforced.
        """
        self.check_window_rates()
        self.check_seam_dip()
        self.check_graphic_layer()
        if self.cold_open is not None and self.cold_open.end <= self.cold_open.start:
            raise ValueError(f"reel {self.id}: cold_open is empty/reversed "
                             f"[{self.cold_open.start:.3f}, {self.cold_open.end:.3f}]")
        segs = self.segments
        if not segs:
            return
        is_beat = self.beat_gap_sec is not None or self.reordered
        if not is_beat:
            if abs(segs[0].start - self.start) > eps:
                raise ValueError(f"reel {self.id}: segments[0].start {segs[0].start:.3f} != "
                                 f"reel.start {self.start:.3f} (a bound moved after segmentation?)")
            if abs(segs[-1].end - self.end) > eps:
                raise ValueError(f"reel {self.id}: segments[-1].end {segs[-1].end:.3f} != "
                                 f"reel.end {self.end:.3f}")
        prev = self.start
        for i, s in enumerate(segs):
            if s.end <= s.start:
                raise ValueError(f"reel {self.id}: segment {i} empty/reversed [{s.start:.3f}, {s.end:.3f}]")
            if not is_beat:
                if s.start < prev - eps:
                    raise ValueError(f"reel {self.id}: segment {i} starts {s.start:.3f} before the previous "
                                     f"segment ends {prev:.3f} (unordered or overlapping)")
                if s.start < self.start - eps or s.end > self.end + eps:
                    raise ValueError(f"reel {self.id}: segment {i} [{s.start:.3f}, {s.end:.3f}] outside "
                                     f"reel [start, end] [{self.start:.3f}, {self.end:.3f}]")
            prev = s.end


class Manifest(BaseModel):
    """Лёгкий JSON-план — единственный мост ОБЛАКО→ЛОКАЛЬ. Видео сюда не попадает."""

    model_config = ConfigDict(extra="forbid")

    # `source` — провенанс с машины облака (Mac-путь/имя): подсказка и человекочитаемая
    # метка, НЕ путь для доступа к файлу на машине рендера (он там невалиден).
    source: str
    # Абсолютный путь, откуда исходник был прочитан на машине анализа (in-place — реальное
    # место файла; inputs-поток — путь в inputs/, устаревает после архивации). Подсказка для
    # быстрого resolve: render сперва пробует его, затем ищет по хэшу в inputs/ и архиве.
    # "" = легаси-манифест без поля. Идентичность всё равно по sha256, путь — только подсказка.
    source_path: str = ""
    # Идентичность исходника = sha256 содержимого. Локальный тир ищет файл в inputs/
    # по этому хэшу, а не по `source`. Тот же хэш — основа ключа идемпотентности (state.py).
    source_sha256: str
    # Схема хэширования source_sha256:
    #   "partial-p1" — sha256(head‖mid‖tail‖size), быстро для многогигабайтных видео;
    #   "full"       — полный sha256 содержимого (дефолт для обратной совместимости).
    # Дефолт "full" означает: старые манифесты без поля читаются корректно.
    # _assemble_manifest (run) явно ставит "partial-p1" для новых манифестов.
    source_hash_scheme: str = "full"
    source_kind: str = ""          # "interview" | "lecture" | "" (absent in old manifests)
    duration_preset: str
    setup: SetupProfile
    # Ключ идемпотентности = хэш(source + preset + версия рубрики). Ставит state.py.
    run_key: str
    # params_key транскрипта (отпечаток model|provider|prompt_hash), на котором СОБРАН манифест.
    # Позволяет diagnose-cuts/resnap найти ТОТ ЖЕ транскрипт, а не устаревшего «сироту» без
    # params_key (другая пунктуация → фантомные мид-слово обрывы при чтении и порча границ при
    # resnap-записи). "" = легаси-манифест, снятый до этого поля: resnap для него отказан (нельзя
    # проверить совпадение), нужен один полный run. Ставит cmd_run из stamped-мета транскрипта.
    transcript_params_key: str = ""
    selection_source: str = ""  # "human" = manual review path; "" = automatic (LLM)
    status: ProjectStatus = ProjectStatus.pending
    # Пустой список валиден: «хороших моментов нет» — ожидаемый исход, не ошибка.
    reels: list[Reel] = Field(default_factory=list)


def make_cold_open_segment(start: float, end: float) -> Segment:
    """Factory for the cold-open hook replay segment."""
    return Segment(start=start, end=end, shot="close")


def make_segment(start: float, end: float) -> Segment:
    """Factory for a plain body segment (beats, x: excludes, etc.)."""
    return Segment(start=start, end=end)
