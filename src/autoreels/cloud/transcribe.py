"""Транскрипция: аудио → word-level Transcript. Кэш по хэшу аудио (идемпотентность).

Один интерфейс (`TranscriptionBackend`), два бэкенда за ним, выбор рантайм по env
`TRANSCRIBE_BACKEND`:
- **groq** (ДЕФОЛТ, dev и prod) — Groq Whisper API, word-level timestamps;
- **faster_whisper** — необязательный CPU-fallback (offline). НЕ дефолт: prod на AMD-GPU
  без CUDA → CTranslate2 идёт только на CPU. Импорт faster_whisper ленивый.

Детерминированный слой — чистые парсеры (`parse_groq_response`, `parse_faster_whisper`):
сырой ответ бэкенда → схема `Transcript`. Они и есть главная цель тестов (без сети/моделей).
"""
from __future__ import annotations

import hashlib
import os
import re
import sys
import time
from pathlib import Path
from typing import Callable, Protocol

from autoreels.core import state
from autoreels.core.models import Transcript, Word

DEFAULT_BACKEND = "groq"
GROQ_TRANSCRIBE_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
GROQ_WHISPER_MODEL = "whisper-large-v3"

# Groq Whisper: жёсткий лимит 25 МБ на запрос. Используем 24 МБ как безопасный порог,
# чтобы успеть дать внятную ошибку до разрыва соединения.
GROQ_MAX_AUDIO_BYTES = 24 * 1024 * 1024   # 24 МБ

# Retry: пробуем на transient-ошибках (disconnect, 5xx) до N раз с backoff.
_RETRY_ATTEMPTS = 3
_RETRY_BACKOFF = [2.0, 6.0]   # пауза между попытками 1→2, 2→3 (сек)


class TranscriptionError(Exception):
    """Проблема транскрипции (неизвестный бэкенд, нет ключа/пакета, ошибка API)."""


# ----------------------------------------------------------- детерминированные парсеры

def parse_groq_response(data: dict) -> Transcript:
    """Groq verbose_json (timestamp_granularities=['word']) → Transcript word-level."""
    words = [
        Word(word=w["word"], t0=float(w["start"]), t1=float(w["end"]))
        for w in data.get("words", [])
    ]
    return Transcript(language=data.get("language", ""), words=words)


def parse_faster_whisper(segments, language: str) -> Transcript:
    """Сегменты faster-whisper (каждый с .words) → Transcript word-level."""
    words: list[Word] = []
    for seg in segments:
        for w in (getattr(seg, "words", None) or []):
            words.append(Word(word=w.word, t0=float(w.start), t1=float(w.end)))
    return Transcript(language=language, words=words)


def parse_whispercpp_json(data: dict) -> Transcript:
    """whisper.cpp `-oj -ml 1 -sow` output → Transcript word-level (M62).

    Each `transcription` item is one word (offsets in ms, text with a leading space). An item without
    the leading space continues the previous word (a split token, punctuation); bracketed non-speech
    tags («[музыка]», «(смех)») and empty items are dropped."""
    words: list[Word] = []
    for it in data.get("transcription") or []:
        text = str(it.get("text") or "")
        off = it.get("offsets") or {}
        try:
            t0, t1 = float(off["from"]) / 1000.0, float(off["to"]) / 1000.0
        except (KeyError, TypeError, ValueError):
            continue
        core = text.strip()
        if not core or (core[0] in "[(" and core[-1] in "])"):
            continue
        if words and not text.startswith(" "):
            last = words[-1]
            words[-1] = last.model_copy(update={"word": last.word + core, "t1": max(last.t1, t1)})
            continue
        words.append(Word(word=core, t0=t0, t1=max(t1, t0)))
    lang = str((data.get("result") or {}).get("language") or (data.get("params") or {}).get("language") or "")
    return Transcript(language=lang, words=words)


# ------------------------------------------------------ prompt-leak filter

def _normalize(text: str) -> str:
    """Fold case, strip punctuation, collapse whitespace for fuzzy sentence match."""
    text = text.lower()
    text = re.sub(r"[^\w\s]", "", text, flags=re.UNICODE)
    return re.sub(r"\s+", " ", text).strip()


def _prompt_sentences(prompt: str) -> list[str]:
    """Split prompt on sentence-ending punctuation; return non-empty normalized sentences."""
    parts = re.split(r"(?<=[.!?])\s+", prompt.strip())
    return [n for p in parts if (n := _normalize(p))]


def filter_prompt_leak(transcript: Transcript, prompt: str) -> tuple[Transcript, int]:
    """Remove prompt sentences that leaked into the start of the transcript.

    Whisper sometimes continues the initial_prompt as if it were speech. This shows
    up as the first N words of the transcript matching a prompt sentence verbatim (or
    with case/punctuation folded). Only the leading prefix of the transcript is scanned;
    a match that starts mid-transcript is NOT removed (the speaker may have said it).

    Returns (filtered_transcript, n_words_removed).
    """
    if not prompt or not transcript.words:
        return transcript, 0

    sentences = _prompt_sentences(prompt)
    if not sentences:
        return transcript, 0

    words = list(transcript.words)
    total_removed = 0

    for sent_norm in sentences:
        sent_tokens = sent_norm.split()
        n = len(sent_tokens)
        if len(words) < n:
            continue
        candidate = " ".join(_normalize(w.word) for w in words[:n])
        if candidate == sent_norm:
            t0 = words[0].t0
            t1 = words[n - 1].t1
            print(
                f"[leak-filter] removed {n} words at {t0:.2f}s–{t1:.2f}s: "
                f"{' '.join(w.word for w in words[:n])!r}",
                file=sys.stderr,
                flush=True,
            )
            words = words[n:]
            total_removed += n

    return transcript.model_copy(update={"words": words}), total_removed


# ------------------------------------------------------------------------- бэкенды

class TranscriptionBackend(Protocol):
    def transcribe(self, audio_path: Path, *, language: str | None = None) -> Transcript: ...
    def describe(self) -> dict: ...


def params_key(meta: dict) -> str:
    """Короткий отпечаток параметров транскрипции для ключа кэша (12 hex).

    Пустой meta → "" (старое имя кэша, обратная совместимость с backend'ами без describe).
    Иначе — sha256 по стабильной сериализации provider/model/prompt_hash: смена любого из
    них даёт другое имя файла → кэш промахивается → свежая транскрипция (закрывает баг,
    когда смена initial_prompt не инвалидировала кэш).
    """
    if not meta:
        return ""
    raw = "|".join(f"{k}={meta[k]}" for k in sorted(meta))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def _backend_meta(backend) -> dict:
    """Метаданные бэкенда для ключа/артефакта. Backend без describe() → {} (тестовые спаи)."""
    describe = getattr(backend, "describe", None)
    return describe() if callable(describe) else {}


def transcript_identity(tr) -> str:
    """params_key УЖЕ загруженного транскрипта — из его stamped-мета (model/provider/prompt_hash).

    "" для «сироты» без штампа (кэши до фичи штампования). Совпадает с pkey в имени файла,
    которым транскрипт был сохранён (тот же набор ключей, что _backend_meta → params_key)."""
    provider = getattr(tr, "provider", "") or ""
    model = getattr(tr, "model", "") or ""
    prompt_hash = getattr(tr, "prompt_hash", "") or ""
    if not (provider or model or prompt_hash):
        return ""
    return params_key({"provider": provider, "model": model, "prompt_hash": prompt_hash})


class GroqBackend:
    """Groq Whisper API. Ключ из GROQ_API_KEY (нужен только при вызове, не при создании).

    `request_fn` — точка внедрения для тестов: (audio_path, language) -> сырой dict ответа.
    По умолчанию идёт реальный multipart-POST к Groq.
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str = GROQ_WHISPER_MODEL,
        initial_prompt: str = "",
        request_fn: Callable[[Path, str | None], dict] | None = None,
    ):
        self._api_key = api_key
        self._model = model
        self._initial_prompt = initial_prompt
        self._request_fn = request_fn

    def transcribe(self, audio_path: Path, *, language: str | None = None) -> Transcript:
        request = self._request_fn or self._default_request
        return parse_groq_response(request(Path(audio_path), language))

    def describe(self) -> dict:
        """Параметры, влияющие на текст: provider, model, хэш initial_prompt (или "")."""
        prompt_hash = (
            hashlib.sha256(self._initial_prompt.encode("utf-8")).hexdigest()[:12]
            if self._initial_prompt else ""
        )
        return {"provider": "groq", "model": self._model, "prompt_hash": prompt_hash}

    def _default_request(self, audio_path: Path, language: str | None) -> dict:
        import httpx  # ленивый импорт: модуль грузится без сетевого стека

        api_key = (self._api_key or os.environ.get("GROQ_API_KEY", "")).strip()
        if not api_key:
            raise TranscriptionError(
                "нет GROQ_API_KEY — задайте ключ Groq в окружении для транскрипции"
            )

        # Pre-flight: проверяем РЕАЛЬНЫЙ РАЗМЕР файла ДО отправки — Groq рвёт по байтам.
        size = audio_path.stat().st_size
        if size > GROQ_MAX_AUDIO_BYTES:
            raise TranscriptionError(
                f"аудио {size // (1024 * 1024)} МБ превышает лимит Groq Whisper (25 МБ/запрос). "
                f"Нужен чанкинг (M1) — см. PLAN.md."
            )

        data = {
            "model": self._model,
            "response_format": "verbose_json",
            "timestamp_granularities[]": "word",
        }
        if language:
            data["language"] = language
        # Priming-текст: применяется к КАЖДОМУ чанку (backend переиспользуется в
        # transcribe_chunks), иначе прайм ловил бы только начало записи.
        if self._initial_prompt:
            data["prompt"] = self._initial_prompt

        last_exc: Exception | None = None
        for attempt in range(_RETRY_ATTEMPTS):
            try:
                with audio_path.open("rb") as f:
                    resp = httpx.post(
                        GROQ_TRANSCRIBE_URL,
                        headers={"Authorization": f"Bearer {api_key}"},
                        data=data,
                        files={"file": (audio_path.name, f, "application/octet-stream")},
                        timeout=600,
                    )
                # 401/403 — ошибка ключа, ретраить бесполезно
                if resp.status_code in (401, 403):
                    raise TranscriptionError(
                        f"Groq отклонил ключ (HTTP {resp.status_code}): "
                        f"проверь GROQ_API_KEY в .env — невалиден, истёк или превышен лимит аккаунта"
                    )
                # 429 / 5xx — transient, ретраим
                if resp.status_code == 429 or resp.status_code >= 500:
                    last_exc = TranscriptionError(
                        f"Groq Whisper API: HTTP {resp.status_code} (попытка {attempt + 1})"
                    )
                    if attempt < _RETRY_ATTEMPTS - 1:
                        time.sleep(_RETRY_BACKOFF[attempt])
                    continue
                resp.raise_for_status()
                return resp.json()
            except (httpx.RemoteProtocolError, httpx.ConnectError) as e:
                # Разрыв соединения — transient, ретраим
                last_exc = e
                if attempt < _RETRY_ATTEMPTS - 1:
                    time.sleep(_RETRY_BACKOFF[attempt])
            except TranscriptionError:
                raise
            except httpx.HTTPStatusError as e:
                raise TranscriptionError(f"Groq Whisper API ошибка {e.response.status_code}: {e}") from e
            except httpx.HTTPError as e:
                raise TranscriptionError(f"Groq Whisper API ошибка: {e}") from e

        raise TranscriptionError(
            f"Groq Whisper не ответил после {_RETRY_ATTEMPTS} попыток: {last_exc}"
        ) from last_exc


class FasterWhisperBackend:
    """Необязательный CPU-fallback (offline). Импорт faster_whisper — ленивый."""

    def __init__(self, *, model_size: str = "large-v3", device: str = "cpu",
                 compute_type: str = "int8", local_files_only: bool = False):
        self._model_size = model_size
        self._device = device
        self._compute_type = compute_type
        self._local_files_only = local_files_only

    def transcribe(self, audio_path: Path, *, language: str | None = None) -> Transcript:
        try:
            from faster_whisper import WhisperModel
        except ImportError as e:
            raise TranscriptionError(
                "faster-whisper не установлен; поставьте extra: "
                "pip install -e '.[faster-whisper]' (или используйте дефолтный бэкенд groq)"
            ) from e
        kwargs = {}
        if self._local_files_only:
            directory = Path(self._model_size)
            # A local tokenizer is required: otherwise faster-whisper may
            # fetch a tokenizer even when the acoustic model is local.
            if (not directory.is_absolute() or directory != directory.resolve()
                    or not directory.is_dir()
                    or any(not (directory / name).is_file()
                           for name in ("model.bin", "config.json", "tokenizer.json"))):
                raise TranscriptionError("локальная модель Whisper не установлена полностью")
            kwargs["local_files_only"] = True
        model = WhisperModel(self._model_size, device=self._device, compute_type=self._compute_type, **kwargs)
        segments, info = model.transcribe(str(audio_path), language=language, word_timestamps=True)
        return parse_faster_whisper(segments, info.language)

    def describe(self) -> dict:
        return {"provider": "faster_whisper", "model": self._model_size, "prompt_hash": ""}


class WhisperCppBackend:
    """M62: whisper.cpp (`whisper-cli`) on a GPU box over ssh (gamebox) or on this machine.

    The audio is converted to 16 kHz mono WAV here, copied over (scp), transcribed there with word
    times (`-ml 1 -sow -oj`), no prompting from the previous text (`-mc 0` — Whisper's repeats) and,
    when set, VAD (Whisper hears only speech — no inventions in pauses); the JSON comes back and the
    remote files are removed. No initial_prompt (the Groq prompt leaked into the text: «Каждый из них
    влияет на результат по-своему» in five places of IMG_6848). One file, no chunking.

    `run` — injection point for tests: (argv) -> None, raises on failure.
    """

    no_chunking = True

    def __init__(self, cfg, *, ffmpeg: str = "ffmpeg", run: Callable[[list[str]], None] | None = None,
                 lock=None):
        self._cfg = cfg
        self._ffmpeg = ffmpeg
        self._run = run or self._default_run
        self.lock = lock          # M108: the shared gamebox lock (core/heavy_lock.HeavyLock) or None

    @staticmethod
    def _default_run(argv: list[str]) -> None:
        import subprocess
        r = subprocess.run(argv, capture_output=True, text=True)
        if r.returncode != 0:
            raise TranscriptionError(f"{argv[0]} rc={r.returncode}: {(r.stderr or r.stdout)[-400:]}")

    def _mc(self) -> int:
        """-mc: whisper.cpp keeps the initial prompt as text context, cut to max_context tokens — with
        -mc 0 the prompt is dropped (M64: the «p1» prompt changed nothing). A prompt with max_context 0
        runs with prompt_context instead."""
        c = self._cfg
        if c.prompt and int(c.max_context) == 0:
            return int(c.prompt_context)
        return int(c.max_context)

    def commands(self, audio_path: Path, wav: Path, out_json: Path) -> list[list[str]]:
        """The argv steps (pure): convert, [mkdir + copy], transcribe, [copy back + clean up]."""
        import shlex
        c = self._cfg
        name = Path(audio_path).stem
        rdir = c.remote_dir.rstrip("/")
        remote_wav, remote_out = f"{rdir}/{name}.wav", f"{rdir}/{name}"
        cli = (f"{c.cli} -m {c.model} -f {{wav}} -l {c.language} -t {int(c.threads)} -ml 1 -sow -oj "
               f"-mc {self._mc()}" + (f" --vad -vm {c.vad_model}" if c.vad_model else "")
               + (f" --prompt {shlex.quote(c.prompt)}" if c.prompt else "")
               + (f" {c.extra_args}" if c.extra_args else "") + " -of {out}")
        cli = cli.replace("{", "{{").replace("}", "}}").replace("{{wav}}", "{wav}").replace("{{out}}", "{out}")
        env = f"source {c.env} >/dev/null 2>&1; " if c.env else ""
        steps = [[self._ffmpeg, "-v", "error", "-y", "-i", str(audio_path), "-ar", "16000", "-ac", "1",
                  "-c:a", "pcm_s16le", str(wav)]]
        if c.host:
            steps += [
                ["ssh", c.host, f"mkdir -p {rdir}"],
                ["scp", "-q", str(wav), f"{c.host}:{remote_wav}"],
                ["ssh", c.host, env + cli.format(wav=remote_wav, out=remote_out)],
                ["scp", "-q", f"{c.host}:{remote_out}.json", str(out_json)],
                ["ssh", c.host, f"rm -f {remote_wav} {remote_out}.json"],
            ]
        else:
            local = cli.format(wav=shlex.quote(str(wav)), out=shlex.quote(str(out_json.with_suffix(""))))
            steps.append(["bash", "-c", env + local])
        return steps

    def transcribe(self, audio_path: Path, *, language: str | None = None) -> Transcript:
        import json
        import tempfile
        import contextlib
        held = (self.lock.hold(llama=False) if self.lock is not None and self._cfg.host
                else contextlib.nullcontext())
        with tempfile.TemporaryDirectory(prefix="whispercpp_") as td, held:
            wav, out_json = Path(td) / f"{Path(audio_path).stem}.wav", Path(td) / f"{Path(audio_path).stem}.json"
            for argv in self.commands(Path(audio_path), wav, out_json):
                self._run(argv)
            if not out_json.is_file():
                raise TranscriptionError(f"whisper.cpp не вернул {out_json.name}")
            return parse_whispercpp_json(json.loads(out_json.read_text(encoding="utf-8")))

    def describe(self) -> dict:
        c = self._cfg
        model = Path(str(c.model)).name + ("+vad" if c.vad_model else "") + f"+mc{self._mc()}"
        ph = hashlib.sha256(c.prompt.encode("utf-8")).hexdigest()[:12] if c.prompt else ""
        return {"provider": "whispercpp", "model": model, "prompt_hash": ph}


class GroqDualBackend:
    """M124 (M116/M118: with initial_prompt Groq lost words — IMG_6848 66% of whisper.cpp's, Pxl 112938952 78% — and
    wrote the prompt into the text; without it 89–93% of the words, no leaks, but a third of the sentence ends):
    each piece of audio goes to Groq twice — without the prompt (the words and their times) and with it (only its
    sentence ends, moved onto the same words by txcheck.transfer_punctuation; a stretch Groq invented with the prompt
    matches nothing and moves nothing). Words, times and everything else come from the pass without the prompt.
    `describe()` names the mode, so its transcripts are cached apart (invariant 4)."""

    def __init__(self, *, model: str = GROQ_WHISPER_MODEL, initial_prompt: str = "", request_fn=None, api_key=None):
        self._words = GroqBackend(api_key=api_key, model=model, initial_prompt="", request_fn=request_fn)
        self._ends = GroqBackend(api_key=api_key, model=model, initial_prompt=initial_prompt, request_fn=request_fn)
        self._model = model
        self._prompt = initial_prompt
        self._initial_prompt = ""        # the words carry no prompt: nothing for the leak filter to strip
        self.last_marks = 0

    def transcribe(self, audio_path: Path, *, language: str | None = None) -> Transcript:
        from autoreels.cloud.txcheck import transfer_punctuation
        words = self._words.transcribe(audio_path, language=language)
        if not self._prompt:
            return words
        ends = self._ends.transcribe(audio_path, language=language)
        new, self.last_marks = transfer_punctuation(words.words, ends.words)
        return words.model_copy(update={"words": new})

    def describe(self) -> dict:
        prompt_hash = hashlib.sha256(self._prompt.encode("utf-8")).hexdigest()[:12] if self._prompt else ""
        return {"provider": "groq-dual", "model": self._model, "prompt_hash": prompt_hash}


def get_backend(config=None) -> TranscriptionBackend:
    """Бэкенд транскрипции. Источник выбора: config (transcribe.yaml), env перебивает.

    Порядок: env `TRANSCRIBE_BACKEND` (ad-hoc override) → `config.backend` → дефолт groq.
    Параметры бэкендов (модель Groq, faster-whisper) берутся из `config`, если он передан.
    """
    name = os.environ.get("TRANSCRIBE_BACKEND") or (
        config.backend if config is not None else DEFAULT_BACKEND
    )
    if name == "groq":
        model = config.groq.model if config is not None else GROQ_WHISPER_MODEL
        initial_prompt = config.groq.initial_prompt if config is not None else ""
        if config is not None and getattr(config.groq, "dual", False):
            return GroqDualBackend(model=model, initial_prompt=initial_prompt)   # M124
        return GroqBackend(model=model, initial_prompt=initial_prompt)
    if name == "faster_whisper":
        if config is not None:
            fw = config.faster_whisper
            return FasterWhisperBackend(
                model_size=fw.model_size, device=fw.device, compute_type=fw.compute_type
            )
        return FasterWhisperBackend()
    if name == "whispercpp":
        if config is None:
            raise TranscriptionError("backend whispercpp требует config/transcribe.yaml (раздел whispercpp)")
        return WhisperCppBackend(config.whispercpp)
    raise TranscriptionError(
        f"неизвестный backend транскрипции: {name!r}; допустимо: groq | faster_whisper | whispercpp"
    )


# ------------------------------------------------------------------- верхний уровень

def transcribe(
    audio_path: str | Path,
    cache_dir: str | Path,
    *,
    backend: TranscriptionBackend | None = None,
    language: str | None = "ru",
    force: bool = False,
    chunking_cfg=None,
    audio_cfg=None,
    ffmpeg: str = "ffmpeg",
) -> Transcript:
    """Транскрибировать аудио с кэшем по хэшу аудио (идемпотентность, R0_SPEC §9).

    Если `chunking_cfg` передан и аудио превышает порог (>15мин или >20МБ) →
    автоматический Whisper-чанкинг через chunk_transcribe.transcribe_chunked.
    Без `chunking_cfg` → одиночный запрос (обратная совместимость с короткими видео).

    Кэш-хит → возвращаем без вызова бэкенда. После транскрипции кэшируем результат
    (и для одиночного запроса, и для склеенного чанкинга) по тому же ключу.
    """
    from autoreels.cloud.chunk_transcribe import (
        _probe_duration,
        should_chunk,
        transcribe_chunked,
    )

    audio_path = Path(audio_path)
    if not audio_path.is_file():
        raise TranscriptionError(f"аудиофайл не найден: {audio_path}")
    if audio_path.stat().st_size == 0:
        raise TranscriptionError(f"пустой аудиофайл: {audio_path}")

    backend = backend or get_backend()
    meta = _backend_meta(backend)
    pkey = params_key(meta)

    # Ключ кэша включает params_key: смена model/initial_prompt → другое имя → промах.
    cache_path = state.transcript_cache_path(cache_dir, audio_path, pkey)
    if cache_path.exists() and not force:
        return Transcript.model_validate_json(cache_path.read_text(encoding="utf-8"))

    # initial_prompt from backend (for leak filter); empty string if backend doesn't expose it
    prompt = getattr(backend, "_initial_prompt", "")

    def _stamp(tr: Transcript) -> Transcript:
        """Записать в артефакт параметры, которыми он получен (воспроизводимость)."""
        # audio_path.stem = source_sha256 (mp3 is always named {source_sha256}.{format})
        return tr.model_copy(update={
            "model": meta.get("model", ""),
            "provider": meta.get("provider", ""),
            "prompt_hash": meta.get("prompt_hash", ""),
            "source_sha256": audio_path.stem,
        })

    # Чанкинг: если конфиг передан и аудио превышает порог
    if chunking_cfg is not None and chunking_cfg.enabled and not getattr(backend, "no_chunking", False):
        size     = audio_path.stat().st_size
        duration = _probe_duration(audio_path, ffmpeg)
        if should_chunk(size, duration, chunking_cfg):
            tr, _warns = transcribe_chunked(
                audio_path, chunking_cfg, audio_cfg, Path(cache_dir),
                backend, ffmpeg=ffmpeg, language=language or "ru",
                params_key=pkey, force=force, initial_prompt=prompt,
            )
            tr = _stamp(tr)
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(tr.model_dump_json(), encoding="utf-8")
            return tr

    # Одиночный запрос (короткое аудио или chunking_cfg не передан)
    tr = backend.transcribe(audio_path, language=language)
    if prompt:
        tr, n_removed = filter_prompt_leak(tr, prompt)
        if n_removed:
            tr = tr.model_copy(update={"prompt_leak_removed": n_removed})
    tr = _stamp(tr)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(tr.model_dump_json(), encoding="utf-8")
    return tr
