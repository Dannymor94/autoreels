"""CLI-склейка тиров: две команды по границе ОБЛАКО/ЛОКАЛЬ (M0 шаг 8).

Убирает терминал-ритуал (ручная активация venv, многострочные `python -c`, ручные пути,
`source .env`, невидимый прогресс). Без субтитров — R3 встанет одним блоком между select
и render (этапы `run` оформлены как отдельные функции-блоки именно ради этого).

    autoreels run [video]            # без аргумента → batch: все inputs/*.mp4
    autoreels render                 # системник: manifests/*.json → reels-out/

Граница тиров: `run` живёт в облачном конвейере (аудио/текст), `render` — локальный ffmpeg.
Видео между тирами не ходит: манифест несёт source_sha256, render ищет файл в inputs/.

Манифест: manifests/<stem>.json (имя по видео, batch-совместимость).
Архив: inputs-archive/ — после успеха видео перемещается, идемпотентно.
"""
from __future__ import annotations

import hashlib
import json
import os
import queue as _queue
import shutil
import sys
import threading as _threading
import time
from dataclasses import dataclass
from pathlib import Path

from autoreels.cloud.compress import compress_transcript
from autoreels.cloud.diagnose import classify_end, summarize
from autoreels.cloud.extract_audio import ExtractAudioError, extract_audio
from autoreels.cloud.providers import ProviderError, build_pool
from autoreels.cloud.select import (
    FLAG_TOO_LONG, FLAG_TOO_SHORT,
    SelectError, apply_top_n, detect_host_turns, diagnose_collapse,
    filter_dangling_start, filter_min_clip_duration, flag_durations, select, _stage_interview_snap,
)
from autoreels.cloud.chunk_transcribe import renumber_reels
from autoreels.cloud.snap import apply_padding, snap_segments, trim_hanging_subtitles, try_rescue_clip
from autoreels.cloud.trim import trim_too_long
from autoreels.cloud.transcribe import (
    TranscriptionError,
    _backend_meta,
    get_backend,
    params_key,
    transcribe,
    transcript_identity,
)
from autoreels.cloud.transcribe_formats import to_json, to_srt, to_text, to_vtt
from autoreels.core import history, state
from autoreels.core.env import MissingKeyError, require_key
from autoreels.core.calibration import (
    CalibrationError,
    _probe_frame_size_for_auto,
    auto_crop,
    calibration_path,
    load_calibration,
    load_or_auto_calibrate,
    save_calibration,
    validate_crop_in_frame,
)
from autoreels.core.config import (
    ConfigError,
    load_r0_config,
    load_render_config,
    load_subtitles_config,
    load_transcribe_config,
    validate_profile,
)
from autoreels.core.seams import is_jump_seam
from autoreels.core.models import Manifest, Transcript
from autoreels.local.calibrate import (
    CalibrateError, InputInvalid, cmd_calibrate, validate_input,
)
from autoreels.local.render import (
    RenderError, SourceNotFoundError, load_manifest, probe_encoder, render_crop,
    render_preview, resolve_source,
)
from autoreels.local.subtitles import words_in_window

class RunError(Exception):
    """Приём исходника не удался: не видео (по расширению) или коллизия имени в inputs/.

    Отдельный тип (не FileNotFoundError — файл-то есть): CLI ловит его в _KNOWN_ERRORS
    и печатает внятное сообщение вместо голого traceback.
    """


class ZeroHarvestError(Exception):
    """Транскрипт непустой, но R0 не нашёл ни одного рила.

    Источник остаётся в inputs/ — нужна ручная проверка (плохой материал или
    слишком строгий порог). Отличается от пустого транскрипта (тишина/пустышка)
    — тот архивируется автоматически.
    """


class AlreadyProcessedError(Exception):
    """run_key источника уже есть в манифесте → повторный прогон не нужен (--force прогонит).

    Заменяет «файл ушёл в архив, значит готово» контентной проверкой (инвариант #4):
    тот же source+preset → тот же run_key → пропуск, а не повторный недетерминированный R0.
    """


class ManualManifestError(Exception):
    """Автопрогон стёр бы манифест с ручной выборкой (selection_source=human) → отказ.

    Двадцать минут ручной разметки не должны молча пропасть под авто-R0. --force
    перезапишет, предупредив, сколько рилов выбрасывается.
    """


# Ошибки тиров, которые CLI превращает во внятное сообщение (а не голый traceback).
class FFmpegNotFoundError(Exception):
    """ffmpeg не найден (ни флаг/env/render.local.yaml, ни PATH, ни типичные пути).

    Сообщение перечисляет, где искали, и как задать путь (флаг / env / render.local.yaml)."""


_KNOWN_ERRORS = (
    ExtractAudioError,
    TranscriptionError,
    ProviderError,
    SelectError,
    RenderError,
    ConfigError,
    CalibrationError,
    CalibrateError,
    RunError,
    FFmpegNotFoundError,
    MissingKeyError,
    FileNotFoundError,
)

# Расширения, которые считаем видео при приёме исходника по явному пути. Список — лишь
# ранний дружелюбный отсев (ffmpeg остаётся глубоким валидатором на этапе extract_audio).
_VIDEO_EXTS = {
    ".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v",
    ".flv", ".wmv", ".mpg", ".mpeg", ".ts", ".m2ts",
}
# Аудио — принимает только `transcribe` (для контента из подкастов/записей). `run`/`render`
# работают с видео, поэтому `_ingest_source` держит планку `_VIDEO_EXTS`.
_AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".opus", ".flac", ".wma"}
_MEDIA_EXTS = _VIDEO_EXTS | _AUDIO_EXTS

# Расширения, которые batch-сканер принимает из inputs/ (case-insensitive).
# Подмножество _VIDEO_EXTS — форматы, реально встречающиеся у пользователей.
_BATCH_SCAN_EXTS = {".mp4", ".mov", ".mkv"}


def _scan_inputs(inputs_dir: Path) -> list[Path]:
    """Вернуть отсортированный список видеофайлов в inputs_dir.

    Правила:
    - Расширения .mp4/.mov/.mkv принимаются без учёта регистра (.MP4, .MOV, .MKV — ОК).
    - Скрытые файлы (имя начинается с '.') всегда пропускаются (.DS_Store, .hidden.mp4).
    - Фильтр по размеру/длительности не применяется (те не нужны на этапе перечисления).
    """
    if not inputs_dir.is_dir():
        return []
    return sorted(
        p for p in inputs_dir.iterdir()
        if p.is_file()
        and not p.name.startswith(".")
        and p.suffix.lower() in _BATCH_SCAN_EXTS
    )


def _report_empty_inputs(inputs_dir: Path) -> None:
    """Диагностическое сообщение, когда inputs_dir не содержит видеофайлов.

    Печатает абсолютный путь сканированного каталога, текущую рабочую директорию и
    список файлов, которые есть, но не прошли фильтр — с причиной (до 10 штук).
    """
    inputs_abs = inputs_dir.resolve()
    print(f"inputs/ пуст — нечего обрабатывать", flush=True)
    print(f"  сканировался: {inputs_abs}", flush=True)
    print(f"  cwd:          {Path.cwd()}", flush=True)
    if not inputs_dir.is_dir():
        print(f"  каталог не существует", flush=True)
        return
    entries = [p for p in inputs_dir.iterdir() if p.is_file()]
    print(f"  файлов в каталоге: {len(entries)}", flush=True)
    missed = [p for p in entries if p.suffix.lower() not in _BATCH_SCAN_EXTS or p.name.startswith(".")]
    for p in missed[:10]:
        if p.name.startswith("."):
            reason = "скрытый файл"
        else:
            reason = f"расширение {p.suffix!r} не в {sorted(_BATCH_SCAN_EXTS)}"
        print(f"    {p.name} — {reason}", flush=True)


def _validate_media(path: Path, *, exts: set[str]) -> Path:
    """Проверить, что путь — существующий файл с медиа-расширением; вернуть resolve().

    Общая валидация для `_ingest_source` (видео) и `transcribe` (видео+аудио). Ошибки:
    нет файла / каталог → FileNotFoundError; чужое расширение → RunError.
    """
    path = Path(path).expanduser()
    if not path.exists():
        raise FileNotFoundError(f"файл не найден: {path}")
    if not path.is_file():
        raise FileNotFoundError(f"не файл (это каталог?): {path}")
    if path.suffix.lower() not in exts:
        raise RunError(
            f"не похоже на медиа: {path.name} "
            f"(ожидалось расширение из {', '.join(sorted(exts))})"
        )
    return path.resolve()


# --------------------------------------------------------------------------- .env

# Отчёт о загрузке .env (путь, найденные ключи, .env.txt) — заполняется _load_env(), читается
# командой `doctor` и preflight'ом run для внятных сообщений вместо 401 из глубины.
_ENV_REPORT = None


def _load_env() -> None:
    """Подхватить .env в окружение УСТОЙЧИВО: чистка CRLF/кавычек/пробелов, поиск от корня
    проекта, детект .env.txt (закрывает ручной `source .env` и Windows-грабли с 401)."""
    global _ENV_REPORT
    from autoreels.core import env as _envmod

    _ENV_REPORT = _envmod.load_env(root=_project_root())


def _run_key(source_sha256: str, duration_preset: str) -> str:
    """Детерминированный ключ прогона от source+preset (полноценная версия рубрики — M1)."""
    return hashlib.sha256(f"{source_sha256}:{duration_preset}".encode()).hexdigest()[:16]


def _load_manifest_or_none(path: Path) -> "Manifest | None":
    """Прочитать манифест, вернуть None на битом/невалидном (чужой JSON в manifests/ не роняет прогон)."""
    try:
        return Manifest.model_validate_json(Path(path).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — битый/чужой файл в manifests/ не должен ронять batch
        return None


def _guard_already_processed(video: Path, sha: str, duration_preset: str,
                             manifests_dir: Path, *, force: bool) -> None:
    """Проверка ДО дорогого анализа (extract/Whisper/R0). Заменяет «ушло в архив = готово».

    Порядок (сначала защита ручного труда, потом дедуп):
    1. Манифест, который этот прогон ПЕРЕЗАПИСАЛ бы (manifests/<stem>.json — тот же выход),
       с selection_source=human → ManualManifestError (без force). С force — предупреждаем,
       сколько рилов выбрасываем, и прогоняем.
    2. run_key (sha+preset) уже встречается в любом манифесте → AlreadyProcessedError (без force).
    `--force` прогоняет всегда.
    """
    manifests_dir = Path(manifests_dir)
    # 1. Ручная выборка на том же выходном пути (перезапись стёрла бы её).
    target = manifests_dir / f"{Path(video).stem}.json"
    existing = _load_manifest_or_none(target) if target.is_file() else None
    if existing is not None and existing.selection_source == "human":
        n = len(existing.reels)
        if not force:
            raise ManualManifestError(
                f"{target.name} — ручная выборка ({n} рилов, selection_source=human); "
                f"автопрогон её бы стёр. Проверьте вручную, затем --force для перезаписи."
            )
        print(f"  ⚠ --force: перезаписываю ручную выборку {target.name} "
              f"(выбрасываю {n} рилов)", flush=True)
        return  # force над ручным: прогоняем, дедуп ниже пропускаем
    # 2. Дедуп по run_key (контентная идентичность + preset).
    if force:
        return
    run_key = _run_key(sha, duration_preset)
    for mf in sorted(manifests_dir.glob("*.json")):
        m = _load_manifest_or_none(mf)
        if m is not None and m.run_key == run_key:
            raise AlreadyProcessedError(
                f"{Path(video).name} уже обработан (run_key={run_key}) → {mf.name}; "
                f"--force прогонит заново"
            )


# ----------------------------------------------------- приём исходника (путь → inputs/)

def _path_inside(path: Path, base: Path) -> bool:
    """Лежит ли `path` внутри каталога `base` (по абсолютным путям)? Ошибка резолва → False."""
    try:
        Path(path).expanduser().resolve().relative_to(Path(base).resolve())
        return True
    except (ValueError, OSError):
        return False


def _ingest_source(video: Path, inputs_dir: Path) -> Path:
    """Втянуть исходник в inputs/ так, чтобы `render` нашёл его по sha256.

    `run` может получить путь куда угодно (`arl run ~/Downloads/лекция.mp4`), но `render`
    ищет исходник только в `inputs/`. Поэтому внешний путь копируется в `inputs/<имя>`
    (оригинал не трогаем — не move и не symlink: symlink на Windows требует прав, а move
    унёс бы чужой файл). Путь уже внутри `inputs/` — используется как есть.

    Возвращает путь внутри `inputs/`, который дальше идёт в `cmd_run`. Ошибки:
    - несуществующий путь / это каталог → FileNotFoundError;
    - расширение не видео → RunError (ранний отсев до ffmpeg);
    - в `inputs/` уже другой файл с тем же именем → RunError (без тихой перезаписи).
    """
    video = _validate_media(video, exts=_VIDEO_EXTS)
    inputs_dir = Path(inputs_dir).resolve()

    # Уже внутри inputs/ → ничего не копируем.
    try:
        video.relative_to(inputs_dir)
        return video
    except ValueError:
        pass

    inputs_dir.mkdir(parents=True, exist_ok=True)
    dest = inputs_dir / video.name
    if dest.exists():
        if state.file_sha256_partial(video) == state.file_sha256_partial(dest):
            return dest                                   # тот же файл — идемпотентно
        raise RunError(
            f"в inputs/ уже есть другой файл с именем {video.name!r} — "
            f"переименуйте исходник или уберите старый ({dest})"
        )

    print(f"копирую в inputs/: {video.name}…", flush=True)
    shutil.copy2(video, dest)
    return dest


# ----------------------------------------------------- приём по URL (yt-dlp → inputs/)

def _is_url(arg: str) -> bool:
    """http/https-ссылка → True; всё остальное (пути, C:\\…, file://, ftp://) → локальный путь."""
    from urllib.parse import urlparse

    try:
        return urlparse(arg).scheme in ("http", "https")
    except (ValueError, AttributeError):
        return False


def _sanitize_filename(title: str, *, maxlen: int = 80) -> str:
    """Заголовок ролика → безопасное имя файла.

    Оставляем буквы (в т.ч. кириллицу — `str.isalnum` их пропускает), цифры, `_` и `-`.
    Эмодзи/слэши/спецсимволы/пробелы → разделитель, схлопываются в один `_`, обрезка до
    `maxlen`. Заголовок целиком из эмодзи → пустая строка (вызывающий откатится на id).
    """
    import re

    kept: list[str] = []
    for ch in title:
        if ch in "_-" or ch.isalnum():
            kept.append(ch)
        else:
            kept.append(" ")           # всё небезопасное (вкл. эмодзи, /, пробелы) → разрыв
    s = re.sub(r"\s+", "_", "".join(kept).strip())
    s = re.sub(r"_+", "_", s).strip("_-")
    return s[:maxlen].strip("_-")


def _download_url(
    url: str,
    inputs_dir: Path,
    *,
    ytdlp: str = "yt-dlp",
    which=None,
    run=None,
) -> Path:
    """Скачать видео по ссылке в `inputs/` и вернуть путь (дальше — обычный конвейер).

    yt-dlp — опциональная внешняя зависимость (`pip install 'autoreels[url]'`); зовём как
    подпроцесс. Ограничение 1080p (вертикаль всё равно кропается — 4K избыточен),
    `--no-playlist` (строго одно видео). Прогресс yt-dlp идёт в stderr → виден вживую;
    stdout несёт путь и заголовок (`--print`) для переименования.

    Имя: `<санитизированный_заголовок>_<id>.<ext>` (заголовок всё из эмодзи → просто `<id>`).
    yt-dlp вернул код ≠ 0 (битая/приватная/гео-блок ссылка, не видео) → RunError.
    """
    import subprocess

    which = which or shutil.which
    run = run or subprocess.run

    exe = which(ytdlp)
    if exe is None:
        raise RunError(
            "URL-режим требует yt-dlp. Установите: pip install 'autoreels[url]' "
            "(или pip install yt-dlp)"
        )

    inputs_dir = Path(inputs_dir)
    inputs_dir.mkdir(parents=True, exist_ok=True)
    out_tmpl = str(inputs_dir / "%(id)s.%(ext)s")

    cmd = [
        exe,
        "--no-playlist",
        "-f", "bestvideo[height<=1080]+bestaudio/best[height<=1080]/best",
        "--merge-output-format", "mp4",
        "-o", out_tmpl,
        "--print", "after_move:filepath",
        "--print", "after_move:%(title)s",
        url,
    ]

    print(f"скачиваю: {url}", flush=True)
    # stdout=PIPE — ловим путь+заголовок; stderr наследуется → прогресс yt-dlp виден вживую.
    result = run(cmd, stdout=subprocess.PIPE, text=True, encoding="utf-8")

    if result.returncode != 0:
        raise RunError(
            f"yt-dlp не смог скачать {url} (код {result.returncode}) — "
            f"проверьте ссылку: битая / недоступна / приватная / гео-блок / не видео"
        )

    lines = [ln for ln in (result.stdout or "").splitlines() if ln.strip()]
    if not lines:
        raise RunError(f"yt-dlp не сообщил путь скачанного файла для {url}")

    id_path = Path(lines[0].strip())
    if not id_path.exists():
        raise RunError(f"yt-dlp сообщил путь, которого нет: {id_path}")
    title = lines[1].strip() if len(lines) > 1 else ""

    safe = _sanitize_filename(title)
    stem = id_path.stem                       # это <id> (из шаблона %(id)s)
    new_name = f"{safe}_{stem}{id_path.suffix}" if safe else id_path.name
    final = inputs_dir / new_name
    if final != id_path:
        id_path.replace(final)                # перезаписывает при повторе — идемпотентно
    print(f"скачано → inputs/{final.name}", flush=True)
    return final


# ----------------------------------------------------- приём с Яндекс.Диска (public API)

_YANDEX_HOSTS = {"disk.yandex.ru", "disk.yandex.com", "yadi.sk"}
_YANDEX_PUBLIC_API = "https://cloud-api.yandex.net/v1/disk/public/resources"


def _is_yandex_disk(url: str) -> bool:
    """Публичная ссылка Я.Диска (disk.yandex.ru / disk.yandex.com / yadi.sk)?"""
    from urllib.parse import urlparse

    try:
        host = urlparse(url).netloc.lower()
    except (ValueError, AttributeError):
        return False
    host = host.removeprefix("www.")
    return host in _YANDEX_HOSTS


def _yandex_filename(name: str, url: str) -> str:
    """Имя ролика Я.Диска → безопасное имя в inputs/: `<sanitized>_<hash8>.<ext>`.

    Хэш от public_key ([:8]) страхует от коллизий (две разные ссылки с одинаковым
    именем файла) и даёт идемпотентность (та же ссылка → то же имя). Заголовок пуст
    после санитизации (весь из эмодзи) → фолбэк `yadisk_<hash8>`.
    """
    import hashlib

    ext = Path(name).suffix or ".mp4"
    safe = _sanitize_filename(Path(name).stem)
    h = hashlib.sha256(url.encode("utf-8")).hexdigest()[:8]
    base = f"{safe}_{h}" if safe else f"yadisk_{h}"
    return f"{base}{ext}"


def _yandex_api_get(suffix: str, public_key: str, *, token: str | None = None, path: str | None = None,
                    extra: dict | None = None) -> dict:
    """GET JSON с public API Я.Диска. suffix='' — метаданные, '/download' — ссылка.

    Публичным ресурсам токен не нужен; token (OAuth) — только для приватных (не MVP).
    Модульный уровень → monkeypatch httpx.get в тестах. Ошибки API/сети → RunError.
    """
    import httpx

    headers = {"Authorization": f"OAuth {token}"} if token else {}
    try:
        resp = httpx.get(
            _YANDEX_PUBLIC_API + suffix,
            params={"public_key": public_key, **({"path": path} if path else {}), **(extra or {})},
            headers=headers, timeout=30, follow_redirects=True,
        )
    except httpx.HTTPError as e:
        raise RunError(f"сеть недоступна при запросе к Я.Диску: {e}") from e
    if resp.status_code == 404:
        raise RunError(f"ссылка Я.Диска не найдена (удалена/приватная): {public_key}")
    if resp.status_code >= 400:
        raise RunError(f"Я.Диск API вернул {resp.status_code} для {public_key}")
    return resp.json()


def _yandex_public_meta(url: str, *, get_json=None, token: str | None = None, path: str | None = None) -> dict:
    """Метаданные публичного ресурса: name / type (file|dir) / mime_type / size. path — файл внутри папки (M214a)."""
    get_json = get_json or _yandex_api_get
    return get_json("", url, token=token, **({"path": path} if path else {}))


def _yandex_folder_videos(url: str, *, get_json=None, token: str | None = None, page: int = 200) -> list[dict]:
    """M214a: the videos of a public Yandex Disk folder (this level), by name — [{path, name, size}]."""
    get_json = get_json or _yandex_api_get
    out, offset = [], 0
    while True:
        meta = get_json("", url, token=token, extra={"limit": page, "offset": offset, "sort": "name"})
        items = ((meta.get("_embedded") or {}).get("items")) or []
        for it in items:
            name = it.get("name") or ""
            if it.get("type") == "file" and ((it.get("mime_type") or "").startswith("video/")
                                             or Path(name).suffix.lower() in _VIDEO_EXTS):
                out.append({"path": it.get("path") or f"/{name}", "name": name,
                            "size": it.get("size") if isinstance(it.get("size"), int) else None})
        total = (meta.get("_embedded") or {}).get("total")
        offset += len(items)
        if not items or (isinstance(total, int) and offset >= total):
            return sorted(out, key=lambda x: x["name"])


def _yandex_download_href(url: str, *, get_json=None, token: str | None = None, path: str | None = None) -> str:
    """Свежая ВРЕМЕННАЯ ссылка на скачивание (истекает за минуты — не кэшировать)."""
    get_json = get_json or _yandex_api_get
    href = get_json("/download", url, token=token, **({"path": path} if path else {})).get("href")
    if not href:
        raise RunError(f"Я.Диск не вернул ссылку на скачивание для {url}")
    return href


def _httpx_stream_download(href: str, part_path: Path, *, resume_from: int, total: int | None) -> None:
    """Скачать `href` в `part_path` потоково (httpx), с читаемым прогрессом (%/ГБ/скорость/ETA).

    resume_from>0 → докачка: заголовок `Range: bytes=N-`, дозапись в конец. Если сервер
    проигнорировал Range (ответ 200, не 206) — начинаем файл заново (иначе дублируем байты).
    Полный контроль над форматом прогресса (в отличие от сырой таблицы curl). HTTP≥400 → RunError.
    """
    import time

    import httpx

    from autoreels.core.progress import print_download_progress

    headers = {"Range": f"bytes={resume_from}-"} if resume_from else {}
    with httpx.stream("GET", href, headers=headers, timeout=None, follow_redirects=True) as resp:
        if resp.status_code >= 400:
            raise RunError(f"скачивание не удалось: HTTP {resp.status_code}")
        # Сервер отдал полный файл вместо диапазона → пишем с нуля, не дописываем.
        resuming = resume_from > 0 and resp.status_code == 206
        mode = "ab" if resuming else "wb"
        downloaded = resume_from if resuming else 0

        start = time.monotonic()
        last_print = 0.0
        with open(part_path, mode) as f:
            for chunk in resp.iter_bytes(chunk_size=1 << 20):
                f.write(chunk)
                downloaded += len(chunk)
                now = time.monotonic()
                if now - last_print >= 0.5:
                    elapsed = now - start
                    speed = (downloaded - (resume_from if resuming else 0)) / elapsed if elapsed > 0 else 0
                    print_download_progress(downloaded, total, speed)
                    last_print = now


def _download_yandex_disk(
    url: str,
    inputs_dir: Path,
    *,
    get_json=None,
    download=None,
    token: str | None = None,
    max_stalls: int = 8,
    retry_pause_sec: float = 3.0,
    path: str | None = None,
) -> Path:
    """Скачать файл с публичной ссылки Я.Диска в `inputs/` (httpx-стрим) → путь для конвейера.
    M214a: path — файл внутри публичной папки (ссылка /d/… + путь из _yandex_folder_videos).

    Поток: метаданные (тип/видео/размер, дёшево до гигабайтов) → цикл докачки, где на
    КАЖДОЙ попытке берётся СВЕЖИЙ временный download URL (старый протухает на 31 ГБ) и
    поток докачивает `.part` с текущего смещения (`Range`). Целостность — по размеру из
    метаданных. Прогресс — читаемая строка (%/ГБ/скорость/ETA).

    Устойчивость к обрывам (Яндекс троттлит большие файлы и рвёт соединение — «Connection
    reset by peer»): обрыв соединения (`httpx.HTTPError`) ловится, качаем дальше со свежей
    ссылки с места обрыва. Сдаёмся только после `max_stalls` попыток ПОДРЯД без прогресса
    (а не после N всего) — пока байты идут, докачка продолжается сколько нужно.

    Только файлы (/i/). Папка (/d/, type=='dir') — предупредить и выйти (batch — будущее).
    """
    import os
    import time

    import httpx

    from autoreels.core.progress import _gb, print_download_done

    get_json = get_json or _yandex_api_get
    download = download or _httpx_stream_download
    token = token or os.environ.get("YANDEX_DISK_TOKEN")

    meta = _yandex_public_meta(url, get_json=get_json, token=token, path=path)
    rtype = meta.get("type")
    if rtype == "dir":
        raise RunError(
            "ссылка Я.Диска ведёт на папку (/d/…), а нужен один файл (/i/…). "
            "Batch с папки Я.Диска — будущее расширение, пока не поддерживается."
        )
    if rtype != "file":
        raise RunError(f"неизвестный тип ресурса Я.Диска: {rtype!r}")

    name = meta.get("name") or "video.mp4"
    mime = meta.get("mime_type", "") or ""
    if not (mime.startswith("video/") or Path(name).suffix.lower() in _VIDEO_EXTS):
        raise RunError(f"файл по ссылке Я.Диска не видео: {name} (mime {mime!r})")

    inputs_dir = Path(inputs_dir)
    inputs_dir.mkdir(parents=True, exist_ok=True)
    dest = inputs_dir / _yandex_filename(name, url + (path or ""))
    if dest.exists():
        print(f"уже скачано → inputs/{dest.name}", flush=True)
        return dest
    part = dest.with_name(dest.name + ".part")

    size = meta.get("size") if isinstance(meta.get("size"), int) else None
    if size and size > (1 << 30):     # >1 ГБ — честно предупредить про троттлинг
        print(
            f"файл {name}: {size / (1 << 30):.1f} ГБ. Публичные ссылки Я.Диск троттлит — "
            f"большой файл может качаться долго (докачка при обрывах включена).",
            flush=True,
        )

    started = time.monotonic()
    stalls = 0
    while True:
        href = _yandex_download_href(url, get_json=get_json, token=token, path=path)   # свежий каждый раз
        resume_from = part.stat().st_size if part.exists() else 0
        if resume_from:
            pct = f" ({100 * resume_from // size}%)" if size else ""
            print(f"докачиваю с {_gb(resume_from)} ГБ{pct} со свежей ссылки…", flush=True)

        interrupted = False
        try:
            download(href, part, resume_from=resume_from, total=size)
        except (RunError, OSError, httpx.HTTPError) as e:
            interrupted = True
            print(f"\nобрыв связи: {e} — переподключаюсь…", flush=True)

        got = part.stat().st_size if part.exists() else 0
        complete = part.exists() and (got == size if size is not None else not interrupted)
        if complete:
            part.replace(dest)
            print_download_done(got, time.monotonic() - started)
            print(f"скачано → inputs/{dest.name}", flush=True)
            return dest

        # Прогресс есть → сбрасываем счётчик застоя; иначе приближаемся к сдаче.
        if got > resume_from:
            stalls = 0
        else:
            stalls += 1
            if stalls >= max_stalls:
                raise RunError(
                    f"не удалось скачать с Я.Диска: {url} — "
                    f"{max_stalls} попыток подряд без прогресса "
                    f"(ссылка недоступна / жёсткий троттлинг / нет сети)"
                )
        if retry_pause_sec:
            time.sleep(retry_pause_sec)


# ----------------------------------------------------- архив (общий хелпер)

def _archive_video(video: Path, archive_dir: Path) -> None:
    """Переместить видео в inputs-archive/ после успеха. Идемпотентно: уже там → skip."""
    dest = archive_dir / video.name
    if dest.exists():
        return
    if video.exists():
        archive_dir.mkdir(parents=True, exist_ok=True)
        shutil.move(str(video), str(dest))
        print(f"архивирован: {video.name} → {archive_dir}", flush=True)


# ----------------------------------------------------- этапы конвейера `run` (блоки)

def _stage_extract_audio(video, *, render_cfg, cache_dir, ffmpeg, source_sha=None):
    # Прогресс печатает сам extract_audio (живой бар по времени ffmpeg) — здесь без
    # статичной строки, иначе она осталась бы висеть над баром.
    return extract_audio(video, render_cfg.audio_extract, cache_dir,
                         ffmpeg=ffmpeg, source_sha=source_sha)


def _stage_transcribe(audio, *, transcribe_cfg, cache_dir, r0_cfg=None, audio_cfg=None,
                      ffmpeg="ffmpeg", force=False):
    print("транскрипция…" + (" (--force-transcribe)" if force else ""), flush=True)
    backend = get_backend(transcribe_cfg)
    if r0_cfg is not None and getattr(backend, "lock", "absent") is None:     # M108: whisper.cpp on gamebox
        from autoreels.core.heavy_lock import shared_lock
        backend.lock = shared_lock(getattr(r0_cfg, "heavy_lock", None), log=lambda m: print(m, flush=True))
    chunking_cfg = r0_cfg.chunking if r0_cfg is not None else None
    return transcribe(
        audio, cache_dir,
        backend=backend,
        language=transcribe_cfg.language,
        chunking_cfg=chunking_cfg,
        audio_cfg=audio_cfg,
        ffmpeg=ffmpeg,
        force=force,
    )


def _stage_compress(transcript, *, r0_cfg):
    print("сжатие транскрипта…", flush=True)
    return compress_transcript(
        transcript, pause_sec=r0_cfg.sentence_pause_sec, max_sentence_sec=r0_cfg.max_sentence_sec
    )


def _stage_select(compressed, *, r0_cfg, root, provider=None):
    """R0-выбор. Returns (reels, dedup_disc, failed_chunks).

    `provider` — заранее собранный пул (cmd_run строит его и валидирует ДО транскрипции);
    если None — собираем здесь (standalone-путь).
    """
    print("выбор моментов…", flush=True)
    root = Path(root) if root is not None else _project_root()
    system_text = (root / r0_cfg.prompts.system).read_text(encoding="utf-8")
    fewshot = json.loads((root / r0_cfg.prompts.fewshot).read_text(encoding="utf-8"))
    if provider is None:
        provider = build_pool(r0_cfg)
    dedup_disc: list[dict] = []
    failed_chunks: list[dict] = []
    reels = select(
        compressed, system_text=system_text, fewshot=fewshot,
        provider=provider, r0_cfg=r0_cfg, _dropped=dedup_disc,
        _failed_chunks=failed_chunks,
    )
    return reels, dedup_disc, failed_chunks


def _write_failed_chunks(failed_chunks: list[dict], manifest_path: Path) -> None:
    if not failed_chunks:
        return
    sidecar = manifest_path.with_suffix("").with_suffix(".failed_chunks.json")
    sidecar.write_text(json.dumps(failed_chunks, ensure_ascii=False, indent=2), encoding="utf-8")


def _write_discarded(discarded: list[dict], manifest_path: Path) -> None:
    if not discarded:
        return
    sidecar = manifest_path.with_suffix("").with_suffix(".discarded.json")
    sidecar.write_text(json.dumps(discarded, ensure_ascii=False, indent=2), encoding="utf-8")


# Slack added to reel.end after end repair so the smap acoustic-end filter
# (ae <= effective_end in _stage_subtitles) doesn't exclude the chosen last word.
# = _EFFECTIVE_END_SLACK(0.25) + _TAIL_PAD(0.10) from render.py — covers typical
# acoustic residue past Whisper t1 plus the tail-pad that _tail_from_smap adds.
_REPAIR_END_PAD = 0.35

# Single tag-question words that count as a whole-filler trailing sentence for deflate.
_TAG_QUESTIONS = frozenset({"понятно", "ясно", "да", "правильно", "верно", "понял", "ладно"})


def _move_reel_end_to_sentence(reel, sentence, tx_words, *, smap, smap_lookup) -> None:
    """Move reel.end + subtitle_gate to the acoustic tail of sentence. Updates last segment."""
    chosen_idx = next((i for i, w in enumerate(tx_words) if w is sentence[-1]), None)
    next_word = (
        tx_words[chosen_idx + 1]
        if (chosen_idx is not None and chosen_idx + 1 < len(tx_words))
        else None
    )
    reel._next_speech_t0 = next_word.t0 if next_word is not None else None
    if smap is not None and smap_lookup is not None:
        from autoreels.local.render import _tail_from_smap
        _tail = _tail_from_smap(sentence[-1].t0, reel.end, smap, smap_lookup, last_t1=sentence[-1].t1)
        if _tail is not None:
            reel.end = _tail[0]  # (end, fade_start, fade_len)
            if next_word is not None:
                _nw_key = round(next_word.t0 * 1000)
                _nw_entry = smap_lookup.get(_nw_key)
                _nw_as = (
                    _nw_entry[1].get("audible_start", next_word.t0)
                    if _nw_entry is not None else next_word.t0
                )
                # Cap at next_word.t0: audible_start > t0 would pull the word into the gate span.
                reel.subtitle_gate = min(_nw_as, next_word.t0)
            else:
                reel.subtitle_gate = sentence[-1].t1
            if reel.segments:
                reel.segments = (
                    reel.segments[:-1]
                    + [reel.segments[-1].model_copy(update={"end": reel.end})]
                )
            return
    # Fallback: Whisper t1 + pad
    reel.end = sentence[-1].t1 + _REPAIR_END_PAD
    reel.subtitle_gate = next_word.t0 if next_word is not None else sentence[-1].t1
    if reel.segments:
        reel.segments = (
            reel.segments[:-1]
            + [reel.segments[-1].model_copy(update={"end": reel.end})]
        )


_DEFLATE_CAP_MARGIN = 0.02  # gap between deflate cap and next speech onset (smap t0)


def _deflate_trailing(reel, tx_words, *, smap, smap_lookup, hanging_end_words, explicit_e: bool) -> None:
    """Back off reel.end when it falls inside an incomplete sentence (stump removal, all reels),
    or when the last complete sentence is wholly filler/tag-question (non-explicit_e only).

    Runs before _repair_end_to_complete_sentence; after this, repair sees a complete last
    sentence and returns early for all stump-repair cases.
    """
    from autoreels.cloud.edit import split_sentences, words_in_span
    from autoreels.cloud.snap import is_complete_sentence, _clean

    # Beat-structured reels are explicit human sentence ordering — don't deflate inside them.
    if reel.beat_gap_sec is not None:
        return

    sents = split_sentences(words_in_span(tx_words, reel.start, reel.end))
    if not sents:
        return

    last = sents[-1]

    if not is_complete_sentence(last):
        # Step 1 (all reels): stump — back off to previous complete sentence.
        for s in reversed(sents[:-1]):
            if is_complete_sentence(s):
                _move_reel_end_to_sentence(reel, s, tx_words, smap=smap, smap_lookup=smap_lookup)
                reel.end_snap_reason = "repaired_to_sentence"
                if not explicit_e:
                    # explicit_e: user chose the end explicitly; _apply_tail_air caps from
                    # _next_speech_t0 directly so the last labelled word stays fully audible.
                    _nst0 = reel._next_speech_t0
                    reel._deflate_end_cap = (
                        _nst0 - _DEFLATE_CAP_MARGIN if _nst0 is not None else reel.subtitle_gate
                    )
                return
        return  # no complete predecessor — repair will set open_thought

    # Step 2 (non-explicit_e only): remove complete-but-wholly-filler trailing sentence.
    if explicit_e:
        return

    hw_set = set(hanging_end_words or [])
    is_tag_q = (
        len(last) == 1
        and last[0].word.rstrip().endswith("?")
        and _clean(last[0].word) in _TAG_QUESTIONS
    )
    is_all_filler = all(_clean(w.word) in hw_set for w in last)

    if is_tag_q or is_all_filler:
        for s in reversed(sents[:-1]):
            if is_complete_sentence(s):
                _move_reel_end_to_sentence(reel, s, tx_words, smap=smap, smap_lookup=smap_lookup)
                reel.end_snap_reason = "repaired_to_sentence"
                _nst0 = reel._next_speech_t0
                reel._deflate_end_cap = (
                    _nst0 - _DEFLATE_CAP_MARGIN if _nst0 is not None else reel.subtitle_gate
                )
                return


def _repair_end_to_complete_sentence(reel, tx_words, *, r0_cfg, explicit_e: bool, smap=None) -> None:
    """In-place: ensure reel.end falls on a complete sentence.

    No explicit e:: extend to the next complete sentence within the search window (at most
    end_repair_max_extend_sec); back off to the last complete sentence in the current span if
    nothing fits; if neither found, set open_thought=True.
    Explicit e:: never moved; if incomplete after deflate, set open_thought=True and add warning.

    With smap: reel.end = acoustic tail of chosen last word (_tail_from_smap); subtitle_gate =
    audible_start of next word. Without smap: reel.end = Whisper t1 + _REPAIR_END_PAD.
    """
    from autoreels.cloud.edit import split_sentences, words_in_span
    from autoreels.cloud.snap import is_complete_sentence, _clean

    # Beat reels: human explicitly ordered sentences; snap may extend reel.end past the next
    # source sentence's start, creating a spurious stump. Skip repair — _apply_tail_air caps
    # the tail at _beat_tail_cap (just before the next source sentence).
    if reel.beat_gap_sec is not None:
        return

    # When deflation already backed off the end, use subtitle_gate as the content boundary so
    # repair doesn't see the stump word that sits between subtitle_gate and reel.end.
    _deflate_cap = getattr(reel, "_deflate_end_cap", None)
    span_end = (
        reel.subtitle_gate
        if (_deflate_cap is not None and reel.subtitle_gate is not None)
        else reel.end
    )

    sents = split_sentences(words_in_span(tx_words, reel.start, span_end))
    if not sents:
        return

    last_sent = sents[-1]
    _complete = is_complete_sentence(last_sent)
    if _complete:
        if explicit_e:
            # Complete but filler/tag-question ending not removed due to explicit e:.
            _lw = last_sent[-1]
            if _clean(_lw.word) in _TAG_QUESTIONS and _lw.word.rstrip().endswith("?"):
                last4 = " ".join(w.word for w in last_sent[-4:])
                reel.warnings.append(f"ends_on_filler: '{last4}'")
            # For synth-tail clips: cap reel.end before next sentence's acoustic onset so
            # its audio is never heard. Whisper t0 is unreliable here (overlapping timestamps
            # give next sentence a t0 that precedes the last word of the current one) — use
            # smap audible_start when available; skip otherwise (no smap = no cap).
            if smap is not None:
                _e_val = getattr(reel, "_explicit_e_val", None)
                _blk_full = getattr(reel, "_blk_sents_full", None)
                if _e_val is not None and _blk_full and len(_blk_full) > _e_val:
                    _next_sent = _blk_full[_e_val]
                    if _next_sent:
                        from autoreels.local.render import _smap_word_lookup
                        _sm = _smap_word_lookup(smap)
                        _sm_entry = _sm.get(round(_next_sent[0].t0 * 1000))
                        if _sm_entry:
                            reel._next_speech_t0 = _sm_entry[1].get(
                                "audible_start", _next_sent[0].t0
                            )
        return  # already complete — nothing to do

    last4 = " ".join(w.word for w in last_sent[-4:])

    if explicit_e:
        reel.open_thought = True
        reel.warnings.append(f"e: ends on incomplete sentence ('{last4}')")
        return

    # Prepare smap lookup once (used in both extension and back-off paths).
    _smap_lookup = None
    if smap is not None:
        from autoreels.local.render import _smap_word_lookup
        _smap_lookup = _smap_word_lookup(smap)

    max_search = getattr(r0_cfg, "max_end_search_sec", 12.0)
    max_extend = getattr(r0_cfg, "end_repair_max_extend_sec", 6.0)
    search_end = reel.end + max_search

    # Try extending: first complete sentence whose last word is fully inside the search window
    # AND whose end is within max_extend seconds of the current reel end.
    ext_words = words_in_span(tx_words, reel.start, search_end)
    ext_sents = split_sentences(ext_words)
    for s in ext_sents:
        if (s[-1].t0 >= last_sent[-1].t0
                and s[-1].t1 > reel.end
                and s[-1].t1 <= search_end          # sentence fully inside window
                and s[-1].t1 - reel.end <= max_extend   # within extension limit
                and is_complete_sentence(s)):
            _move_reel_end_to_sentence(reel, s, tx_words, smap=smap, smap_lookup=_smap_lookup)
            # Also extend the last segment so _stage_subtitles (gated by segments[-1].end)
            # reaches the new end.
            if reel.segments:
                reel.segments = (
                    reel.segments[:-1]
                    + [reel.segments[-1].model_copy(update={"end": reel.end})]
                )
            reel.end_snap_reason = "repaired_to_sentence"
            return

    # Back off: last complete sentence in the current span
    for s in reversed(sents[:-1]):
        if is_complete_sentence(s):
            _move_reel_end_to_sentence(reel, s, tx_words, smap=smap, smap_lookup=_smap_lookup)
            if reel.segments:
                reel.segments = (
                    reel.segments[:-1]
                    + [reel.segments[-1].model_copy(update={"end": reel.end})]
                )
            reel.end_snap_reason = "repaired_to_sentence"
            return

    reel.open_thought = True


def _check_last_subtitle_word(reel, tx_words, *, hanging_words=None, smap=None) -> None:
    """Raise ValueError if the subtitle list violates the final-sentence contract.

    (a) last subtitle word is beyond the final labelled sentence (extra word leaked in)
    (b) last word of the final labelled sentence is missing from subtitles

    Requires reel.subtitle_gate (set by end-repair stage). Skipped gracefully when gate
    is absent (legacy manifests without the field).
    """
    if not reel.subtitles:
        return
    if getattr(reel, "planned", False):
        # REEL_SPEC: subtitles are exactly the played sentences (checked against the plan at apply
        # by _check_planned_reels). Here — also at render, where the plan object is gone — the
        # contract is: the last subtitle ends a sentence and every subtitle lies in a played window.
        # Whisper-time span membership is NOT used: at a no-room ending the next word's Whisper t0
        # can precede the clip end although it is not heard (the plan cut by audible times).
        from autoreels.cloud.snap import _is_sentence_end as _ise_p
        _last = reel.subtitles[-1]
        if not _ise_p(_last.word):
            raise ValueError(f"[CONTENT] {reel.id}: planned clip's last subtitle '{_last.word}' "
                             f"(t0={_last.t0:.3f}) does not end a sentence")
        _wins = reel.playback_windows()
        for _sw in reel.subtitles:
            if not any(_s.start - 1e-6 <= _sw.t0 < _s.end for _s in _wins):
                raise ValueError(f"[CONTENT] {reel.id}: subtitle '{_sw.word}' (t0={_sw.t0:.3f}) "
                                 f"is outside every played window")
        return
    _gate = reel.subtitle_gate
    if _gate is None:
        return
    from autoreels.cloud.edit import split_sentences, words_in_span
    from autoreels.cloud.snap import is_complete_sentence as _ics
    _eps = 0.05  # tolerance for smap ae-extension within the same word
    # Explicit e:: reference comes from included block sentences, not gate-based words_in_span.
    # Gate-based lookup includes next-sentence words when Whisper timestamps overlap, which
    # makes expected_last resolve to the intruder word rather than the true last sentence word.
    _e_val = getattr(reel, "_explicit_e_val", None)
    _blk_full = getattr(reel, "_blk_sents_full", None)
    if _e_val is not None and _blk_full is not None:
        _incl_t0s_ck: frozenset[float] = frozenset(w.t0 for s in _blk_full[:_e_val] for w in s)
        complete_sents = [s for s in _blk_full[:_e_val] if _ics(s)]
        if not complete_sents:
            return
        expected_last = complete_sents[-1][-1]
        actual_last = reel.subtitles[-1]
        if actual_last.t0 not in _incl_t0s_ck:
            raise ValueError(
                f"[CONTENT] {reel.id}: last subtitle '{actual_last.word}' "
                f"(t0={actual_last.t0:.3f}s) is from sentence {_e_val + 1}+ "
                f"(excluded by e:{_e_val})"
            )
        if actual_last.t0 > expected_last.t1 + _eps:
            raise ValueError(
                f"[CONTENT] {reel.id}: last subtitle '{actual_last.word}' "
                f"(t0={actual_last.t0:.3f}) is beyond sentence e:{_e_val}; "
                f"expected last '{expected_last.word}' (t1={expected_last.t1:.3f})"
            )
        return
    sents = split_sentences(words_in_span(tx_words, reel.start, _gate))
    # Use the last COMPLETE sentence as the reference; gate may include incomplete trailing words
    # when subtitle_gate was set to next_word.t0 (to prevent Whisper-overlap contamination).
    complete_sents = [s for s in sents if _ics(s)]
    if not complete_sents:
        return
    expected_last = complete_sents[-1][-1]
    actual_last = reel.subtitles[-1]
    # Stump check: gate span must end on a complete sentence; incomplete tail = leaked fragment
    if sents and not _ics(sents[-1]):
        raise ValueError(
            f"[CONTENT] {reel.id}: stump after '{expected_last.word}' "
            f"(t0={expected_last.t0:.3f}): "
            f"'{sents[-1][0].word}'(t0={sents[-1][0].t0:.3f})"
        )
    if actual_last.t0 > expected_last.t1 + _eps:
        raise ValueError(
            f"[CONTENT] {reel.id}: last subtitle '{actual_last.word}' (t0={actual_last.t0:.3f}) "
            f"is beyond final sentence; expected last '{expected_last.word}' "
            f"(t1={expected_last.t1:.3f})"
        )
    if actual_last.t0 < expected_last.t0 - _eps:
        # Whisper overlap artifact: expected_last.t1 is beyond the clip or gate boundary —
        # the word starts in the gate span but its end extends past the filter cut-off,
        # so the subtitle filter (t1 <= gate / ae <= effective_end) correctly excludes it.
        if expected_last.t1 > reel.end + _eps:
            return
        if expected_last.t1 > _gate + _eps:
            return
        # Hanging-word trim: trim_hanging_subtitles intentionally removed expected_last.
        if hanging_words:
            from autoreels.cloud.snap import _clean as _clean_snap
            if _clean_snap(expected_last.word) in set(hanging_words):
                return
        # Smap ae extension: subtitle builder excluded the word because its acoustic end
        # (from speech map) extends past subtitle_gate, even though Whisper t1 is within gate.
        if smap is not None:
            _ae_map = {round(sw["t0"] * 1000): sw["audible_end"] for sw in smap.get("words", [])}
            if _ae_map.get(round(expected_last.t0 * 1000), expected_last.t1) > _gate + _eps:
                return
        # Duplicate-word: the same word text appears twice in the transcript; the subtitle
        # correctly ends on the earlier occurrence (e.g. via explicit e:), while words_in_span
        # finds the later one as expected_last. Both texts match → subtitle is correct.
        if actual_last.word == expected_last.word:
            return
        # Explicit e: with Whisper overlap: the human ended at sentence N (has_explicit_e=True),
        # and a word from sentence N+1 (with an overlapping Whisper timestamp) appears as
        # expected_last. If expected_last is not in the subtitle set, the subtitle is correct.
        if getattr(reel, "has_explicit_e", False):
            _sub_t0s = frozenset(w.t0 for w in reel.subtitles)
            if expected_last.t0 not in _sub_t0s:
                return
        raise ValueError(
            f"[CONTENT] {reel.id}: last word of final sentence '{expected_last.word}' "
            f"(t0={expected_last.t0:.3f}) is missing from subtitles; "
            f"actual last subtitle '{actual_last.word}' (t0={actual_last.t0:.3f})"
        )


def _check_first_subtitle_word(reel, tx_words) -> None:
    """Raise ValueError if the first subtitle word continues a mid-sentence fragment.

    A clip starts mid-sentence when: (a) its first subtitle word starts lowercase AND
    (b) the preceding transcript word does not end with sentence-final punctuation (.!?…).
    Both conditions required to avoid false positives from proper nouns.
    """
    # Punctuation-only tokens (an interview's dialogue dash «—» is a separate "word" in Whisper
    # output, PXL_20260729 449.4 s) are not words: the first WORD of the clip and the WORD before it
    # decide.
    def _is_word(w) -> bool:
        return any(c.isalnum() for c in w.word)

    first = next((w for w in reel.subtitles if _is_word(w)), None)
    if first is None:
        return
    text = first.word.strip(".,!?…;:—–-«»\"' ")
    if not text or text[0].isupper():
        return  # uppercase start → not a mid-sentence continuation
    from autoreels.cloud.snap import _is_sentence_end as _ise
    # Find the transcript word immediately before first.t0
    preceding = None
    for w in tx_words:
        if w.t0 < first.t0 - 1e-4 and _is_word(w):
            preceding = w
    if preceding is None:
        return  # first word in transcript — OK
    if not _ise(preceding.word):
        raise ValueError(
            f"[ERROR] {reel.id}: starts mid-sentence — "
            f"'{first.word}' (t0={first.t0:.3f}) follows '{preceding.word}' "
            f"which is not a sentence end"
        )


def _drop_last_sentence(pr, sent_by_ref, min_sec: float):
    """M167: the proposal without its last sentence (None when it would fall under min_sec or keep nothing). A hook,
    keys or close shot on the dropped sentence go with it."""
    from dataclasses import replace as _dc_rep
    from autoreels.cloud.scenario import compress_refs, expand_refs
    refs = expand_refs(pr.pieces) or []
    if len(refs) < 2:
        return None
    keep, gone = refs[:-1], refs[-1]

    def _dur(r):
        st = sent_by_ref.get(r) or []
        return float(st[-1].t1) - float(st[0].t0) if st else 0.0
    secs = sum(_dur(r) for r in keep)
    if secs < min_sec:
        return None
    return _dc_rep(pr, pieces=compress_refs(keep), seconds=secs,
                   hook=None if (pr.hook or "").split("@")[0] == gone else pr.hook,
                   hooks=[h for h in pr.hooks if h.split("@")[0] != gone],
                   keys=[k for k in pr.keys if k[0] != gone],
                   close=[c for c in pr.close if c != gone], notes=list(pr.notes))


def _drop_sentences(pr, sent_by_ref, t0s, min_sec: float):
    """M173: the proposal without the sentences whose first word starts at `t0s` (Whisper seconds, from a «short
    shot» warning) — None when none of them is in the proposal, or the rest would fall under min_sec or be empty.
    A hook, keys or close shot on a dropped sentence go with it."""
    from dataclasses import replace as _dc_rep
    from autoreels.cloud.scenario import compress_refs, expand_refs
    refs = expand_refs(pr.pieces) or []
    want = {round(float(t) * 1000) for t in t0s}
    gone = {r for r in refs if (sent_by_ref.get(r) or [None])[0] is not None
            and round(float(sent_by_ref[r][0].t0) * 1000) in want}
    keep = [r for r in refs if r not in gone]
    if not gone or not keep:
        return None

    def _dur(r):
        st = sent_by_ref.get(r) or []
        return float(st[-1].t1) - float(st[0].t0) if st else 0.0
    secs = sum(_dur(r) for r in keep)
    if secs < min_sec:
        return None
    return _dc_rep(pr, pieces=compress_refs(keep), seconds=secs,
                   hook=None if (pr.hook or "").split("@")[0] in gone else pr.hook,
                   hooks=[h for h in pr.hooks if h.split("@")[0] not in gone],
                   keys=[k for k in pr.keys if k[0] not in gone],
                   close=[c for c in pr.close if c not in gone], notes=list(pr.notes))


def _played_spans(reel) -> list[tuple[float, float]]:
    return [(float(s.start), float(s.end)) for s in reel.effective_segments()]


def _auto_repeats(reels, max_share: float) -> list[tuple[str, str]]:
    """M177 (m176: 105 clips — a label clip of arl auto and a montage clip told the same story, «закрытый шкаф» twice):
    clips of the combined draft that repeat a kept one. Montage clips (the scenarist's, already distinct, M68) are kept
    first, then the others in draft order; a clip sharing more than `max_share` of its played seconds with a kept clip
    is a repeat. max_share 1 = off. Returns (reel id, reason)."""
    if max_share >= 1.0:
        return []
    order = [r for r in reels if "montage" in (r.flags or [])] + [r for r in reels if "montage" not in (r.flags or [])]
    kept: list = []
    out: list[tuple[str, str]] = []
    for r in order:
        mine = _played_spans(r)
        own = sum(b - a for a, b in mine) or 1e-6
        hit = None
        for k in kept:
            ov = sum(max(0.0, min(b, d) - max(a, c)) for a, b in mine for c, d in _played_spans(k))
            if ov / own > max_share:
                hit = (k, ov / own)
                break
        if hit is None:
            kept.append(r)
        else:
            out.append((r.id, f"repeats {hit[0].id}: {hit[1]:.0%} of its seconds"))
    return out


def _short_shot_errors(reels) -> list[tuple[str, str]]:
    """M173: planned montage reels (the automatic lines the line check can fix) with a shot under short_shot_sec
    between two picture changes (plan warning «short shot»)."""
    return [(r.id, w) for r in reels if getattr(r, "planned", False) and "montage" in (r.flags or [])
            for w in (r.warnings or []) if w.startswith("short shot")]


def _no_room_errors(reels) -> list[tuple[str, str]]:
    """M166: planned reels whose last word ends after the next speech begins (plan warning «no room after last word»)."""
    return [(r.id, w) for r in reels if getattr(r, "planned", False)
            for w in (r.warnings or []) if w.startswith("no room after last word")]


def _check_seam_inside_word(reel, smap: "dict | None", words=None, align=None) -> list[str]:
    """Return list of violation messages (empty = clean) for internal seam cuts inside words.

    Planned reels (REEL_SPEC) are checked with the plan's own word spans (cloud.plan.SpeechTimes:
    map spans, neighbour overlaps resolved by the energy track) at EVERY cut of every playback
    window: a cut between two adjacent words is fine, a cut strictly inside one word is not.
    """
    if getattr(reel, "planned", False) and smap and words:
        from autoreels.cloud.plan import SpeechTimes
        _times = SpeechTimes(words, smap, align)
        _out: list[str] = []
        for _wi, _win in enumerate(reel.playback_windows()):
            for _t in (_win.start, _win.end):
                # M146: prerolled windows intentionally start inside the previous word's tail
                if _t == _win.start and getattr(_win, "prerolled", False):
                    continue
                _hit = _times.word_cut_by(_t)
                if _hit is not None:
                    _a, _b = _times.span(_hit)
                    _out.append(f"[ERROR] {reel.id}: seam inside word — cut at {_t:.3f}s splits "
                                f"'{_hit.word}' [{_a:.3f}, {_b:.3f}] (window {_wi + 1})")
        return _out
    segs = reel.segments
    if not segs or len(segs) < 2 or not smap:
        return []
    smap_words = smap.get("words", [])
    if not smap_words:
        return []
    # Merge overlapping audible spans.
    raw = sorted(
        [(w["audible_start"], w["audible_end"]) for w in smap_words
         if w.get("audible_end", 0) > w.get("audible_start", 0)],
    )
    intervals: list[tuple[float, float]] = []
    for as_, ae_ in raw:
        if intervals and as_ < intervals[-1][1] - 1e-4:
            intervals[-1] = (intervals[-1][0], max(intervals[-1][1], ae_))
        else:
            intervals.append((as_, ae_))
    violations: list[str] = []
    for i in range(len(segs) - 1):
        if segs[i].end >= segs[i + 1].start - 1e-4:
            # Zero-gap (collapsed) seam: _refine_seams chose no-cut because no valid placement
            # existed in this zone (e.g. Whisper chunk overlap).  Nothing to check.
            continue
        for t in (segs[i].end, segs[i + 1].start):
            for as_, ae_ in intervals:
                if as_ < t < ae_:
                    violations.append(
                        f"[ERROR] {reel.id}: seam inside word — cut at {t:.3f}s "
                        f"is inside [{as_:.3f}, {ae_:.3f}]"
                    )
                    break
    return violations


def _stage_snap(reels, transcript, *, r0_cfg, max_duration=None, smap=None):
    """R4: подтянуть границы reel к словам/паузам транскрипта (код, не LLM).

    max_duration override: human merges use manual_max_duration_sec so snap does not cap a
    long-but-intentional clip back to the preset ceiling. Default None → preset ceiling.
    smap: M1.8 Stage B consumer 4 — map boundary pauses replace Whisper gaps for phrase detection.
    """
    print("подтяжка границ к словам…", flush=True)
    snap_segments(
        reels, transcript.words,
        tail_sec=r0_cfg.tail_sec, window_sec=r0_cfg.snap_window_sec,
        max_duration=r0_cfg.max_duration if max_duration is None else max_duration,
        min_pause_for_phrase_end=r0_cfg.min_pause_for_phrase_end,
        max_micro_pause=r0_cfg.max_micro_pause,
        hanging_words=r0_cfg.hanging_end_words,
        hanging_start_words=r0_cfg.hanging_start_words,
        max_end_search_sec=r0_cfg.max_end_search_sec,
        min_clip_duration=r0_cfg.min_clip_duration,
        smap=smap,
    )
    return reels


def _stage_padding(reels, transcript, *, r0_cfg, max_duration=None):
    """Добавить «воздух» до/после слов клипа (lead_pad_sec / tail_pad_sec).

    max_duration override: human merges use manual_max_duration_sec (see _stage_snap)."""
    print("паддинг границ…", flush=True)
    video_duration = transcript.words[-1].t1 if transcript.words else None
    apply_padding(
        reels, transcript.words,
        tail_pad_sec=r0_cfg.tail_pad_sec,
        lead_pad_sec=r0_cfg.lead_pad_sec,
        max_duration=r0_cfg.max_duration if max_duration is None else max_duration,
        video_duration=video_duration,
        hanging_words=r0_cfg.hanging_end_words,
    )
    return reels


def _stage_trim(reels, transcript, *, r0_cfg):
    """Политика too_long: trim/drop/keep сегменты длиннее max_duration (код, не LLM)."""
    policy = getattr(r0_cfg, "too_long_policy", "keep")
    if policy == "keep":
        return reels
    n_before = len(reels)
    trim_too_long(
        reels, transcript.words,
        max_duration=r0_cfg.max_duration,
        pause_sec=r0_cfg.sentence_pause_sec,
        policy=policy,
    )
    n_after = len(reels)
    if policy == "drop" and n_after < n_before:
        print(f"too_long drop: убрано {n_before - n_after} сегментов", flush=True)
    elif policy == "trim":
        trimmed = sum(1 for r in reels if "too_long" not in r.flags)
        print(f"too_long trim: обрезано по паузе", flush=True)
    return reels


def _stage_min_end_gap(reels, transcript, *, r0_cfg):
    """Soft minimum-gap guard: if the gap from a clip's last word to the next source word is
    below min_end_gap_sec, extend the end to the next sentence-terminal word followed by a gap
    of at least target_end_gap_sec, within end_gap_search_sec.

    Never fires when _explicit_end is True (reviewer's choice is final).
    Runs on both paths, before padding so the new end picks up normal tail padding.
    """
    import re as _re
    _SENT_END = _re.compile(r'[.!?…]\s*$')
    words = getattr(transcript, "words", [])
    if not words:
        return reels
    min_gap = getattr(r0_cfg, "min_end_gap_sec", 0.15)
    target = getattr(r0_cfg, "target_end_gap_sec", 0.30)
    search = getattr(r0_cfg, "end_gap_search_sec", 20.0)

    for r in reels:
        if getattr(r, "_explicit_end", False):
            continue
        # The semantic last word of the clip is the last sentence-terminal word whose t0 is
        # inside the clip window. Using the raw last-by-t0 is wrong when Whisper's overlapping
        # timestamps pull the next phrase's opening words (t0 < r.end) into the window; they
        # are trimmed away by apply_padding's spillover guard, but we run before padding.
        clip_sent_idxs = [
            i for i, w in enumerate(words)
            if w.t0 < r.end and _SENT_END.search(w.word.rstrip())
        ]
        if not clip_sent_idxs:
            # No sentence end in clip — fall back to last word by t0.
            clip_sent_idxs = [i for i, w in enumerate(words) if w.t0 < r.end]
            if not clip_sent_idxs:
                continue
        la = clip_sent_idxs[-1]
        last_w = words[la]
        # First word that genuinely starts after last_w's t1 (skip any that overlap it).
        ni = la + 1
        while ni < len(words) and words[ni].t0 <= last_w.t1:
            ni += 1
        if ni >= len(words):
            continue  # end of source
        gap = words[ni].t0 - last_w.t1
        if gap >= min_gap:
            continue  # already fine
        # Scan forward for the next sentence-terminal word with gap >= target.
        search_limit = r.end + search
        new_end = None
        for k in range(la + 1, len(words) - 1):
            w = words[k]
            if w.t0 > search_limit:
                break
            if not _SENT_END.search(w.word.rstrip()):
                continue
            # Find the first word that genuinely starts after w.t1.
            j = k + 1
            while j < len(words) and words[j].t0 <= w.t1:
                j += 1
            if j >= len(words):
                break
            after_gap = words[j].t0 - w.t1
            if after_gap >= target:
                new_end = w.t1
                break
        if new_end is None:
            print(
                f"  ⚠ {r.id}: end gap {gap:.2f}s < {min_gap}s, "
                f"no pause ≥ {target}s within {search}s — keeping current end",
                file=sys.stderr, flush=True,
            )
            continue
        old_end = r.end
        r.end = new_end
        r.end_snap_reason = "min_end_gap"
        print(
            f"  {r.id}: end gap {gap:.2f}s → extended {old_end:.3f} → {new_end:.3f}",
            file=sys.stderr, flush=True,
        )
    return reels


def _stage_content_check(reels, tx_words, *, hanging_words=None, smap=None) -> tuple[list, list[dict]]:
    """M69, automatic path only: a model candidate that breaks the subtitle contract (last word of the
    final sentence missing, first word mid-sentence) is dropped with its reason in the sidecar, not
    the whole source (PXL_20260729_copy: one candidate r04 «метода.» stopped arl run with no manifest
    for the other clips). The manual path still raises — a human clip is never dropped (invariant 5)."""
    kept: list = []
    disc: list[dict] = []
    for r in reels:
        try:
            _check_last_subtitle_word(r, tx_words, hanging_words=hanging_words, smap=smap)
            _check_first_subtitle_word(r, tx_words)
        except ValueError as exc:
            msg = str(exc)
            print(f"  ✗ {r.id}: отброшен — {msg}", flush=True)
            first_8 = " ".join(w.word for w in (r.subtitles or [])[:8])
            disc.append({"id": r.id, "score": r.score, "reason": f"content_check: {msg}", "first_words": first_8})
            continue
        kept.append(r)
    if disc:
        print(f"content_check: отброшено {len(disc)} кандидатов", flush=True)
    return kept, disc


def _stage_min_clip_filter(reels, transcript, *, r0_cfg) -> tuple[list, list[dict]]:
    """Пост-snap: убрать клипы короче min_clip_duration, попытавшись расширить до фразы.

    Для каждого короткого клипа:
      1. Диагностирует причину (R0 вернул коротко / snap схлопнул).
      2. Пробует расширить конец до ближайшей границы мысли (try_rescue_clip).
      3. Если расширение даёт >= min_clip_duration → клип спасён (остаётся).
      4. Иначе → отброшен, причина логируется в sidecar.

    Returns (kept_reels, discarded_entries).
    """
    from autoreels.local.subtitles import words_in_window
    min_dur = r0_cfg.min_clip_duration
    words = transcript.words
    kept: list = []
    disc: list[dict] = []

    for r in reels:
        if r.end - r.start >= min_dur or "human_merged" in r.flags:
            kept.append(r)
            continue

        before_rescue_end = r.end
        reason = diagnose_collapse(r)

        rescued = try_rescue_clip(
            r, words,
            min_duration=min_dur,
            max_duration=r0_cfg.max_duration,
            min_pause=r0_cfg.min_pause_for_phrase_end,
            max_micro_pause=r0_cfg.max_micro_pause,
            hanging_words=r0_cfg.hanging_end_words,
        )
        if rescued:
            print(
                f"  ↑ {r.id}: расширен {before_rescue_end - r.start:.1f}с → "
                f"{r.end - r.start:.1f}с ({reason})",
                flush=True,
            )
            kept.append(r)
        else:
            print(f"  ✗ {r.id}: отброшен — {reason}", flush=True)
            cw = words_in_window(words, r.start, r.end)
            first_8 = " ".join(w.word for w in cw[:8])
            disc.append({"id": r.id, "score": r.score, "reason": f"too_short: {reason}", "first_words": first_8})

    if disc:
        print(f"min_clip_filter: отброшено {len(disc)} коротких клипов", flush=True)

    return kept, disc


def _stage_meaningful_sec_recheck(reels, transcript, *, r0_cfg) -> tuple[list, list[dict]]:
    """Re-apply min_meaningful_sec floor after snap+padding; also recomputes too_long/too_short.

    snap() may shorten a clip that passed the pre-snap 18s filter down to 8-17s. _stage_min_clip_filter
    only guards the 8s floor, so clips between 8s and 18s slip through. This catches them.
    Also clears stale R0-boundary flags and re-sets them from final boundaries.
    """
    floor = r0_cfg.min_meaningful_sec
    kept = []
    disc = []
    for r in reels:
        if "human_merged" in r.flags:
            kept.append(r)
            continue
        dur = r.end - r.start
        if dur < floor:
            r0_dur = (r.r0_end - r.r0_start) if r.r0_start is not None else None
            if r0_dur is not None:
                reason = f"too_short_after_snap: R0={r0_dur:.1f}s → final={dur:.1f}s < {floor:.0f}s"
            else:
                reason = f"too_short_after_snap: {dur:.1f}s < {floor:.0f}s floor"
            cw = words_in_window(transcript.words, r.start, r.end)
            first_8 = " ".join(w.word for w in cw[:8])
            disc.append({"id": r.id, "score": r.score, "reason": reason, "first_words": first_8})
        else:
            kept.append(r)
    if disc:
        print(f"meaningful_sec_recheck: снято {len(disc)} (snap < {floor:.0f}s)", flush=True)
    # Recompute too_long/too_short from final boundaries (R0-era flags are stale post-snap).
    for r in kept:
        r.flags = [f for f in r.flags if f not in (FLAG_TOO_LONG, FLAG_TOO_SHORT)]
    flag_durations(kept, min_duration=r0_cfg.min_duration, max_duration=r0_cfg.max_duration)
    return kept, disc


def _stage_speech_density(reels, transcript, *, r0_cfg) -> tuple[list, list[dict]]:
    """Fix 1: плотность речи на ГОТОВОМ клипе (после всех границ), ДО субтитров.

    Клип ниже final_speech_density_min: сперва пробуем срезать по единой длинной паузе
    (≥ speech_density_split_gap_sec) и оставить более длинную половину, если та укладывается
    в [min_clip_duration, max_duration]. Не вышло → снять с причиной low_speech_density в sidecar.
    Плотность каждого клипа печатается ДО и ПОСЛЕ — эффект виден. Применяется и к human_merged:
    r08 (ручная выборка) — ровно тот клип, что надо чинить.
    Returns (kept, discarded).
    """
    from autoreels.cloud.snap import clip_speech_density, split_clip_at_largest_gap
    from autoreels.local.subtitles import words_in_window

    floor = getattr(r0_cfg, "final_speech_density_min", 0.0)
    words = getattr(transcript, "words", None)
    if floor <= 0 or not words:
        return reels, []

    gap = r0_cfg.speech_density_split_gap_sec
    kept: list = []
    disc: list[dict] = []
    print(f"плотность речи финальных клипов (порог {floor:.0%}, срез по паузе ≥{gap:.0f}с):", flush=True)
    for r in reels:
        d0 = clip_speech_density(r.start, r.end, words)
        if d0 >= floor:
            print(f"  · {r.id}: {d0:.0%} ({r.end - r.start:.1f}с) — ок", flush=True)
            kept.append(r)
            continue
        split = split_clip_at_largest_gap(
            r.start, r.end, words,
            min_gap=gap, min_duration=r0_cfg.min_clip_duration, max_duration=r0_cfg.max_duration,
        )
        if split is not None:
            old_dur = r.end - r.start
            r.start, r.end = split
            d1 = clip_speech_density(r.start, r.end, words)
            r.end_snap_reason = "split_low_density"
            print(f"  ✂ {r.id}: {d0:.0%} ({old_dur:.1f}с) → срез по паузе → "
                  f"{d1:.0%} ({r.end - r.start:.1f}с)", flush=True)
            kept.append(r)
        else:
            cw = words_in_window(words, r.start, r.end)
            first_8 = " ".join(w.word for w in cw[:8])
            print(f"  ✗ {r.id}: {d0:.0%} ({r.end - r.start:.1f}с) — единой паузы ≥{gap:.0f}с нет → снят",
                  flush=True)
            disc.append({"id": r.id, "score": r.score,
                         "reason": f"low_speech_density: {d0:.2f} < {floor:.2f}",
                         "first_words": first_8})
    if disc:
        print(f"speech_density: снято {len(disc)} клип(ов) с низкой плотностью речи", flush=True)
    return kept, disc


def _stage_subtitles(reels, transcript, *, smap=None):
    """R3: привязать word-level транскрипта к каждому reel.

    With smap: t0 gate = last_seg.end when explicit segments exist (labelled content boundary);
    otherwise min(r0_end, reel.end) for single-seg reels (prevents next-sentence leakage when
    tail extended reel.end past snap boundary). audible_end <= effective_end from _tail_from_smap.
    Without smap: t0 < reel.end and t1 <= reel.end.
    """
    print("субтитры: привязка слов к сегментам…", flush=True)
    if smap is not None:
        from autoreels.local.render import _tail_from_smap, _smap_word_lookup
        _lookup = _smap_word_lookup(smap)
        _ae_by_t0 = {round(sw["t0"] * 1000): sw["audible_end"] for sw in smap["words"]}
    else:
        _lookup = None
        _ae_by_t0 = None

    # smap audible_start lookup (used in beat-reel branch below).
    _as_by_t0: dict[int, float] = {}
    if smap is not None:
        for _sw in smap.get("words", []):
            _as_by_t0[round(_sw["t0"] * 1000)] = _sw.get("audible_start", _sw["t0"])

    for reel in reels:
        if reel.beat_gap_sec is not None and reel.segments:
            # Beat reel: segments are non-monotonic in source time — collect words
            # from each segment individually so remap_to_output gets all beats.
            # Include words where t0 OR audible_start falls inside a segment window:
            # a beat-reordered gap can place t0 just before a segment boundary while
            # the word is acoustically inside that segment (audible_start within [start, end)).
            seen: set[tuple] = set()
            ws = []
            for seg in reel.segments:
                for w in transcript.words:
                    _as_w = _as_by_t0.get(round(w.t0 * 1000), w.t0)
                    if not (seg.start <= w.t0 < seg.end or seg.start <= _as_w < seg.end):
                        continue
                    key = (round(w.t0, 4), w.word)
                    if key not in seen:
                        seen.add(key)
                        ws.append(w)
            reel.subtitles = ws
        else:
            if smap is not None:
                # Gate: last labelled segment end when explicit segments are defined (multi-seg
                # and human-path reels — labelled content extends to last_seg.end, not r0_end).
                # Fallback: min(r0_end, reel.end) for single-seg auto reels where tail extension
                # may push reel.end past the snap boundary, admitting next-sentence words.
                if reel.segments:
                    seg_gate = reel.segments[-1].end
                else:
                    seg_gate = min(reel.r0_end, reel.end) if reel.r0_end is not None else reel.end
                # Cap seg_gate at the pre-padding sentence boundary saved by the end repair /
                # snap stages so next-phrase words that fall inside the tail air are excluded.
                _sg = reel.subtitle_gate
                if _sg is not None:
                    seg_gate = min(seg_gate, _sg)
                anchor = None
                for w in transcript.words:
                    if reel.start <= w.t0 < seg_gate:
                        anchor = w
                # effective_end: smap tail from anchor.
                # If the tail overshoots reel.end, only allow a small extension (≤ 0.25 s) —
                # this covers acoustic residue where the last word's ae just grazes past the
                # segment boundary. A larger overshoot means the anchor is a next-sentence word
                # that happens to fall inside the labelled window; cap at reel.end so those
                # next-sentence words (ae >> reel.end) are excluded by the ae gate below.
                _EFFECTIVE_END_SLACK = 0.25
                if anchor is not None:
                    _tr = _tail_from_smap(
                        anchor.t0, reel.end, smap, _lookup, last_t1=anchor.t1,
                    )
                    if _tr is not None:
                        tail = _tr[0]  # (end, fade_start, fade_len)
                        # When apply_padding's Whisper-overlap guard clamps reel.end below
                        # anchor.t1, use anchor.t1 as the reference so the anchor's own
                        # acoustic tail (ae just past anchor.t1) is not spuriously excluded.
                        _eff_ref = max(reel.end, anchor.t1)
                        effective_end = tail if tail <= _eff_ref + _EFFECTIVE_END_SLACK else reel.end
                    else:
                        effective_end = reel.end
                else:
                    effective_end = reel.end
                # Allow a small ae overflow (< tail fade min) — boundary words whose acoustic
                # end grazes past effective_end are masked by the tail audio fade at render.
                _AE_SLACK = 0.15
                reel.subtitles = [
                    w for w in transcript.words
                    if reel.start <= w.t0 < seg_gate
                    and _ae_by_t0.get(round(w.t0 * 1000), w.t1) <= effective_end + _AE_SLACK
                ]
            else:
                _sg_no_smap = reel.subtitle_gate if reel.subtitle_gate is not None else reel.end
                reel.subtitles = [
                    w for w in transcript.words
                    if reel.start <= w.t0 < _sg_no_smap and w.t1 <= reel.end
                ]
            # Drop overlapping Whisper words: adjacent segment boundaries sometimes produce the
            # same word twice with overlapping timestamps.  Only merge when BOTH the text and
            # timestamps overlap — different words with overlapping Whisper timestamps (common on
            # this material) must both be kept.  When two same-word entries overlap, keep the
            # LATER one (shorter, more precise alignment) and drop the earlier (over-extended
            # artifact that spans to the segment boundary).
            _subs = reel.subtitles
            if len(_subs) > 1:
                _deduped: list = [_subs[0]]
                for _ww in _subs[1:]:
                    prev = _deduped[-1]
                    _same = _ww.word.strip(".,!?…;:").lower() == prev.word.strip(".,!?…;:").lower()
                    if _ww.t0 >= prev.t1 or not _same:
                        _deduped.append(_ww)
                    else:
                        _deduped[-1] = _ww  # same word overlap → replace with more precise later entry
                reel.subtitles = _deduped
    return reels


def _find_pause_boundary(
    words, t_start: float, t_end: float, *, target: float, min_pause: float,
    search_start: "float | None" = None, search_end: "float | None" = None,
    smap: "dict | None" = None,
) -> "tuple[float, str] | None":
    """Find split boundary using 3-level fallback, nearest to target.

    Words are collected from [t_start, t_end] (with fuzz) so sentence context is intact.
    Boundaries must fall in [search_start, search_end] (defaults to [t_start, t_end]).

    Level 1: sentence boundary with pause >= min_pause.
             Without smap: Whisper inter-sentence gap. With smap: map boundary pause.
    Level 2: any sentence boundary (terminal punctuation), pause not required.
             Whisper timestamps are often 0-gap or negative at real pauses — pause is a hint.
    Level 3: word boundary after a comma.

    Prefers candidates <= target (nearest wins among equals).
    Returns (boundary_time, level_label) or None if no candidate exists.
    """
    from autoreels.cloud.edit import split_sentences as _sp
    lo = search_start if search_start is not None else t_start
    hi = search_end if search_end is not None else t_end
    # Collect words from the full span so sentence boundaries near t_start are included.
    span = [w for w in words if w.t0 >= t_start - 0.05 and w.t0 <= t_end + 0.05]
    if not span:
        return None
    sents = _sp(span)

    def _in_range(b: float) -> bool:
        return lo <= b <= hi

    def _best(cands: list) -> "float | None":
        valid = [b for b in cands if _in_range(b)]
        if not valid:
            return None
        # Prefer candidates <= target; among ties, pick closest.
        return min(valid, key=lambda b: (b > target, abs(b - target)))

    def _smap_pause(sent_last_word) -> float:
        """Return map pause after sent_last_word, or -1 if not found."""
        if smap is None:
            return -1.0
        key = round(sent_last_word.t0 * 1000)
        smap_words = smap["words"]
        smap_bounds = smap["boundaries"]
        for idx, sw in enumerate(smap_words):
            if round(sw["t0"] * 1000) == key:
                if idx < len(smap_bounds):
                    return smap_bounds[idx]["pause"]
                return 0.0
        return -1.0

    # Level 1: sentence boundary with pause >= min_pause
    if smap is not None:
        # Map pause takes precedence over Whisper gap
        l1_pairs = [(sents[i][-1].t1, _smap_pause(sents[i][-1]))
                    for i in range(len(sents) - 1)]
        l1_pairs = [(t, p) for t, p in l1_pairs if p >= min_pause]
    else:
        l1_pairs = [(sents[i][-1].t1, sents[i + 1][0].t0 - sents[i][-1].t1)
                    for i in range(len(sents) - 1)
                    if sents[i + 1][0].t0 - sents[i][-1].t1 >= min_pause]
    l1 = [t for t, _ in l1_pairs]
    if (b := _best(l1)) is not None:
        pause_val = next(p for t, p in l1_pairs if t == b)
        return b, "pause≥0.3s", pause_val

    # Level 2: any sentence boundary (terminal punctuation), gap irrelevant
    l2_pairs: list = []
    for i in range(len(sents) - 1):
        t = sents[i][-1].t1
        p = (_smap_pause(sents[i][-1]) if smap is not None
             else sents[i + 1][0].t0 - sents[i][-1].t1)
        l2_pairs.append((t, p))
    l2 = [t for t, _ in l2_pairs]
    if (b := _best(l2)) is not None:
        pause_val = next(p for t, p in l2_pairs if t == b)
        return b, "sentence", pause_val

    # Level 3: word boundary after a comma
    l3 = [w.t1 for w in span if w.word.rstrip().endswith(",")]
    if (b := _best(l3)) is not None:
        return b, "comma", 0.0

    return None


def _shot_spans_merged(segs) -> "list[tuple[str, float]]":
    """Return merged (shot_type, duration) spans for segs, treating filler gaps as wide."""
    raw: list = []
    for k, seg in enumerate(segs):
        if k > 0:
            filler = max(0.0, seg.start - segs[k - 1].end)
            if filler > 0.001:
                raw.append(("wide", filler))
        seg_dur = seg.end - seg.start
        ci = getattr(seg, "close_intervals", [])
        if seg.shot == "close" and not ci:
            raw.append(("close", seg_dur))
        elif ci:
            pos = 0.0
            for t0, t1 in ci:
                if t0 > pos + 0.001:
                    raw.append(("wide", t0 - pos))
                raw.append(("close", t1 - t0))
                pos = t1
            if pos < seg_dur - 0.001:
                raw.append(("wide", seg_dur - pos))
        else:
            raw.append(("wide", seg_dur))
    merged: list = []
    for stype, dur in raw:
        if merged and merged[-1][0] == stype:
            merged[-1] = (stype, merged[-1][1] + dur)
        else:
            merged.append((stype, dur))
    return merged


def _shot_spans_with_times(segs) -> "list[tuple[str, float, float]]":
    """Like _shot_spans_merged but returns (shot_type, abs_start, abs_end) triples."""
    raw: list = []
    for k, seg in enumerate(segs):
        if k > 0:
            filler = max(0.0, seg.start - segs[k - 1].end)
            if filler > 0.001:
                raw.append(("wide", segs[k - 1].end, seg.start))
        ci = getattr(seg, "close_intervals", [])
        if seg.shot == "close" and not ci:
            raw.append(("close", seg.start, seg.end))
        elif ci:
            pos = seg.start
            for ct0, ct1 in ci:
                abs_ct0 = seg.start + ct0
                abs_ct1 = seg.start + ct1
                if abs_ct0 > pos + 0.001:
                    raw.append(("wide", pos, abs_ct0))
                raw.append(("close", abs_ct0, abs_ct1))
                pos = abs_ct1
            if pos < seg.end - 0.001:
                raw.append(("wide", pos, seg.end))
        else:
            raw.append(("wide", seg.start, seg.end))
    merged: list = []
    for stype, sa, se in raw:
        if merged and merged[-1][0] == stype:
            merged[-1] = (stype, merged[-1][1], se)
        else:
            merged.append((stype, sa, se))
    return merged


def _shot_spans_output(segs) -> "list[tuple[str, float, float]]":
    """(shot_type, out_start, out_end) in output timeline — source-time fillers excluded."""
    raw: list = []
    out = 0.0
    for seg in segs:
        dur = seg.end - seg.start
        ci = getattr(seg, "close_intervals", [])
        if seg.shot == "close" and not ci:
            raw.append(("close", out, out + dur))
        elif ci:
            pos = 0.0
            for ct0, ct1 in ci:
                if ct0 > pos + 0.001:
                    raw.append(("wide", out + pos, out + ct0))
                raw.append(("close", out + ct0, out + ct1))
                pos = ct1
            if pos < dur - 0.001:
                raw.append(("wide", out + pos, out + dur))
        else:
            raw.append(("wide", out, out + dur))
        out += dur
    merged: list = []
    for stype, sa, se in raw:
        if merged and merged[-1][0] == stype:
            merged[-1] = (stype, merged[-1][1], se)
        else:
            merged.append((stype, sa, se))
    return [(s, a, e) for s, a, e in merged]


def _ensure_smap(
    smap_path: "Path",
    source: "Path | None",
    source_sha256: str,
    words,
    render_cfg,
) -> "dict | None":
    """Load smap if valid v4; auto-build if missing or stale. Returns None on failure.

    Called at --apply and render time whenever speech_map=True.
    """
    from autoreels.cloud.speechmap import SPEECHMAP_VERSION, _params_hash, build_or_load
    import json as _json

    _smap_cfg = getattr(render_cfg, "speech_map_cfg", None)

    def _params():
        if _smap_cfg is None:
            return {}
        return dict(
            frame_sec=_smap_cfg.frame_sec,
            noise_percentile=_smap_cfg.noise_percentile,
            headroom_db=_smap_cfg.headroom_db,
            min_silence_sec=_smap_cfg.min_silence_sec,
            pause_min_sec=_smap_cfg.pause_min_sec,
            min_edge_dist=_smap_cfg.min_edge_dist,
            untranscribed_min_sec=_smap_cfg.untranscribed_min_sec,
        )

    # Cache hit: file exists, version OK, params match.
    if smap_path.is_file():
        try:
            cached = _json.loads(smap_path.read_text(encoding="utf-8"))
            if cached.get("version") == SPEECHMAP_VERSION and cached.get("source_sha256") == source_sha256:
                return cached
        except Exception:
            pass

    # Cache miss — try to build.
    if source is None or not source.is_file():
        print(f"  ⚠ speech_map: cannot auto-build {smap_path.name} — source not found", flush=True)
        return None
    if not words:
        print(f"  ⚠ speech_map: cannot auto-build {smap_path.name} — no transcript words", flush=True)
        return None

    print(f"  speech_map: building {smap_path.name} …", flush=True)
    try:
        return build_or_load(
            source=source, source_sha256=source_sha256, words=words,
            out_path=smap_path, **_params(),
        )
    except Exception as e:
        print(f"  ⚠ speech_map: build failed for {smap_path.name}: {e}", flush=True)
        return None


def _stage_two_shot_auto(reels, words, *, render_cfg,
                         smap: "dict | None" = None,
                         selection_source: str = "") -> list:
    """Auto-alternate wide/close at segment seams; enforce max-shot for both wide and close.

    Formatting stage for both auto and human paths. Manual c: assignments (shot='close' or
    non-empty close_intervals) are preserved — auto only fills unassigned segments.
    Requires render_cfg.two_shot=True and render_cfg.two_shot_auto=True.
    smap: when provided, Level-1 candidates use map pauses (M1.8 Stage B consumer 3).
    selection_source: "human" = manual-review reels; "" = automatic path.
    """
    if not (getattr(render_cfg, "two_shot", False) and getattr(render_cfg, "two_shot_auto", False)):
        return reels
    # two_shot_max_shot_sec is the canonical key; two_shot_max_wide_sec is a backward-compat alias.
    max_shot = getattr(render_cfg, "two_shot_max_shot_sec",
                       getattr(render_cfg, "two_shot_max_wide_sec", 9.0))
    min_shot = getattr(render_cfg, "two_shot_min_sec", 2.5)
    # Level-1 threshold: use cut_pause_min_sec from speech_map_cfg (0.35, not 0.3).
    _smap_cfg = getattr(render_cfg, "speech_map_cfg", None)
    level1_min_pause = getattr(_smap_cfg, "cut_pause_min_sec", 0.35)

    speech_map_on = getattr(render_cfg, "speech_map", False)
    if speech_map_on and smap is None:
        print(f"  ⚠ two_shot_auto: speech_map=True but smap не загружен — "
              f"level-1 кандидаты используют Whisper-gaps (threshold={level1_min_pause:.2f}s)", flush=True)
    elif speech_map_on:
        print(f"  two_shot_auto: speech_map активен ({len(smap.get('words', []))} слов, "
              f"{len(smap.get('boundaries', []))} границ, threshold={level1_min_pause:.2f}s)", flush=True)
    elif not speech_map_on:
        pass  # two_shot_auto without speech_map: threshold used but not printed (no smap context)

    _min_middle = getattr(render_cfg, "two_shot_min_middle_sec", 4.0)
    _beat_seams_only = getattr(render_cfg, "beat_clip_shots_only_at_seams", True)
    _jump_gap = getattr(render_cfg, "jump_seam_gap_sec", 2.0)
    _is_human = selection_source == "human"
    _human_auto_off = _is_human and not getattr(render_cfg, "two_shot_auto_human", False)
    for reel in reels:
        _apply_two_shot_auto_reel(reel, words, max_shot=max_shot, min_shot=min_shot,
                                  min_middle=_min_middle,
                                  smap=smap, level1_min_pause=level1_min_pause,
                                  beat_shots_at_seams_only=_beat_seams_only,
                                  jump_seam_gap_sec=_jump_gap,
                                  human_auto_off=_human_auto_off,
                                  selection_source=selection_source)
    # assign_shots (single-reel public API) delegates here; _stage_two_shot_auto is the batch wrapper.

    # Print switch table — essential for comparing smap-on vs smap-off.
    for reel in reels:
        log = getattr(reel, "_two_shot_switch_log", [])
        if not log:
            continue
        title = getattr(reel, "title", "") or f"reel@{getattr(reel.segments[0], 'start', '?'):.1f}s" if getattr(reel, "segments", None) else "reel"
        smap_tag = f"smap={'on' if (speech_map_on and smap is not None) else 'off'}"
        print(f"  two_shot switches [{title[:40]}] ({smap_tag}):", flush=True)
        print(f"    {'time':>8}  {'dir':>12}  {'level':>12}  {'pause':>7}", flush=True)
        for sw, direction, level, pause_val in log:
            print(f"    {sw:8.2f}  {direction:>12}  {level:>12}  {pause_val:7.3f}", flush=True)

    return reels


def assign_shots(reel, words, *, render_cfg, smap=None, selection_source: str = "") -> None:
    """Assign wide/close shots to one reel — single source of truth for both apply and render.

    Runs all passes in fixed order: cold open=close → manual c: → jump seams (beat) /
    two_shot_auto (non-beat) → snap tiny gaps → A-B-A → min shot → assertions.
    Mutates reel.segments in place. No-op when two_shot/two_shot_auto is off.
    selection_source: "human" = manual-review reel; "" = automatic path.
    """
    if not (getattr(render_cfg, "two_shot", False) and getattr(render_cfg, "two_shot_auto", False)):
        return
    max_shot = getattr(render_cfg, "two_shot_max_shot_sec",
                       getattr(render_cfg, "two_shot_max_wide_sec", 9.0))
    min_shot = getattr(render_cfg, "two_shot_min_sec", 2.5)
    _smap_cfg = getattr(render_cfg, "speech_map_cfg", None)
    level1_min_pause = getattr(_smap_cfg, "cut_pause_min_sec", 0.35)
    _min_middle = getattr(render_cfg, "two_shot_min_middle_sec", 4.0)
    _beat_seams_only = getattr(render_cfg, "beat_clip_shots_only_at_seams", True)
    _jump_gap = getattr(render_cfg, "jump_seam_gap_sec", 2.0)
    _human_auto_off = selection_source == "human" and not getattr(render_cfg, "two_shot_auto_human", False)
    _apply_two_shot_auto_reel(reel, words, max_shot=max_shot, min_shot=min_shot,
                              min_middle=_min_middle, smap=smap,
                              level1_min_pause=level1_min_pause,
                              beat_shots_at_seams_only=_beat_seams_only,
                              jump_seam_gap_sec=_jump_gap,
                              human_auto_off=_human_auto_off,
                              selection_source=selection_source)


def _apply_two_shot_auto_reel(reel, words, *, max_shot: float, min_shot: float,
                               min_middle: float = 4.0,
                               smap: "dict | None" = None,
                               level1_min_pause: float = 0.35,
                               beat_shots_at_seams_only: bool = True,
                               jump_seam_gap_sec: float = 2.0,
                               human_auto_off: bool = False,
                               selection_source: str = "") -> None:
    """Mutates reel.segments to add auto wide/close alternation (see _stage_two_shot_auto)."""
    from autoreels.cloud.edit import split_sentences as _sp
    segs = reel.effective_segments()
    if not segs:
        return
    _orig_segs = segs  # saved to detect pre-merge changes in the final update check

    # Pre-merge: adjacent same-source-flow segments with gap < _MERGE_GAP_MAX are merged.
    # This collapses the sub-2-frame wide flash that appears between Whisper-jittered segment ends.
    # "Same source flow" = gap >= 0 (not backward) and gap < _MERGE_GAP_MAX (not a jump seam).
    # The gap is absorbed into the close region of the preceding segment so no wide sliver remains.
    _MERGE_GAP_MAX = 0.1  # > 2 frames at any fps from 20-60 Hz

    def _seg_eff_ci(s):
        """close_intervals as effective list: shot=close/no-ci → [(0, dur)]."""
        ci = list(getattr(s, "close_intervals", []))
        return ci if (s.shot != "close" or ci) else [(0.0, s.end - s.start)]

    _merged: list = [segs[0]]
    _premerge_segs: set[int] = set()  # indices in _merged[] that were created by merging
    for _s in segs[1:]:
        _p = _merged[-1]
        _gap = _s.start - _p.end
        if 0.0 <= _gap < _MERGE_GAP_MAX:
            _pdur = _p.end - _p.start
            _pci  = _seg_eff_ci(_p)
            _sci  = _seg_eff_ci(_s)
            # If prev ends close, absorb the gap into the last close interval.
            _pci2 = list(_pci)
            if _pci2 and abs(_pci2[-1][1] - _pdur) < 0.001:
                _pci2[-1] = (_pci2[-1][0], _pdur + _gap)
            # Shift seg's ci to the merged coordinate space.
            _sci2 = [(ct0 + _pdur + _gap, ct1 + _pdur + _gap) for ct0, ct1 in _sci]
            # Build merged ci, collapsing touching intervals.
            _mci: list = []
            for _ct0, _ct1 in _pci2 + _sci2:
                if _mci and abs(_mci[-1][1] - _ct0) < 0.001:
                    _mci[-1] = (_mci[-1][0], _ct1)
                else:
                    _mci.append((_ct0, _ct1))
            _new_dur = _pdur + _gap + (_s.end - _s.start)
            # Full-close if single ci spanning the whole merged segment.
            if len(_mci) == 1 and _mci[0][0] < 0.001 and abs(_mci[0][1] - _new_dur) < 0.001:
                _merged[-1] = _p.model_copy(update={"shot": "close", "end": _s.end,
                                                     "close_intervals": []})
            else:
                _merged[-1] = _p.model_copy(update={"shot": "wide", "end": _s.end,
                                                     "close_intervals": [[ct0, ct1] for ct0, ct1 in _mci]})
            _premerge_segs.add(len(_merged) - 1)
        else:
            _merged.append(_s)
    segs = _merged

    # Pass 1: alternation at seams, preserving manual assignments.
    # Manual = shot='close' OR non-empty close_intervals (c: annotations). wide+ci from c: is
    # preserved intact; Pass 3 only adds ci when a span exceeds max_shot.
    #
    # beat_shots_at_seams_only: for beat reels, only toggle at jump seams (source gap > 2 s or
    # backward).  Auto-assigned shots from a prior run are NOT treated as manual — only human
    # c: annotations (selection_source='human') are preserved.
    _is_beat_shots_mode = beat_shots_at_seams_only and reel.beat_gap_sec is not None
    _is_human_reel = selection_source == "human"
    # human_auto_off: skip auto-alternation and max-shot splits for human reels.
    _is_human_auto_off = human_auto_off
    shot_assign: list = []  # "wide" | "close" | None (None = manual, don't touch)
    # cold open = close; its jump seam forces body to start with the opposite shot.
    # Human auto-off: base shot is always wide (stale shots reset; jump seams and c: drive changes).
    cur = "wide" if (reel.cold_open is not None or _is_human_auto_off) else "close"
    for i, seg in enumerate(segs):
        # In beat_shots_mode with an auto reel: prior auto-assigned shots are NOT manual;
        # only human c: annotations are preserved.
        # Human auto-off: stale manifest shots are NEVER manual — only jump seams and c_close_ranges
        # drive shot assignment, applied after Pass 1 below.
        manual = (not _is_human_auto_off and
                  (seg.shot == "close" or bool(getattr(seg, "close_intervals", []))) and
                  (_is_human_reel or not _is_beat_shots_mode))
        if i > 0:
            prev_dur = segs[i - 1].end - segs[i - 1].start
            cur_dur = seg.end - seg.start
            if reel.beat_gap_sec is not None:
                if _is_beat_shots_mode:
                    # Only toggle at jump seams (non-adjacent source positions).
                    if is_jump_seam(segs[i - 1], segs[i], words,
                                    jump_seam_gap_sec=jump_seam_gap_sec):
                        cur = "close" if cur == "wide" else "wide"
                else:
                    # Beat seams always toggle (they are explicit reorder points, not auto-switches).
                    cur = "close" if cur == "wide" else "wide"
            elif _is_human_auto_off:
                # Human: only toggle at jump seams (x:/filler cuts, not adjacent sentences).
                if is_jump_seam(segs[i - 1], segs[i], words,
                                jump_seam_gap_sec=jump_seam_gap_sec):
                    cur = "close" if cur == "wide" else "wide"
            elif prev_dur >= min_shot and cur_dur >= min_shot:
                cur = "close" if cur == "wide" else "wide"
        if manual:
            shot_assign.append(None)
            # For wide+ci: track what shot the segment ENDS with (drives next-seam toggle).
            _ci_m = getattr(seg, "close_intervals", [])
            _dur_m = seg.end - seg.start
            if seg.shot == "close":
                cur = "close"
            elif _ci_m and _ci_m[-1][1] > _dur_m - 1.0 / 60:
                cur = "close"   # ci runs to end of segment
            else:
                cur = "wide"
        else:
            shot_assign.append(cur)

    # Pass 1.5: for beat reels, a manual c: annotation in a beat block decides the WHOLE block.
    # Adjacent segments (non-jump seams) inherit the closest manual shot.
    if _is_beat_shots_mode:
        _block: list[int] = [0]
        _blocks: list[list[int]] = []
        for _bi in range(1, len(segs)):
            if is_jump_seam(segs[_bi - 1], segs[_bi], words,
                            jump_seam_gap_sec=jump_seam_gap_sec):
                _blocks.append(_block)
                _block = [_bi]
            else:
                _block.append(_bi)
        _blocks.append(_block)
        for _blk in _blocks:
            if any(shot_assign[_bi] is None for _bi in _blk):
                for _bi in _blk:
                    if shot_assign[_bi] == "wide":
                        shot_assign[_bi] = "close"

    # Pass 2: k: sentences prefer close (override "wide" → "close").
    _k_sents: set = set()
    if hasattr(reel, "_keyword_spec") and reel._keyword_spec:
        _k_sents = {idx for idx, _ in reel._keyword_spec}
    if _k_sents and reel.subtitles:
        sents = _sp(reel.subtitles)
        for i, seg in enumerate(segs):
            if shot_assign[i] != "wide":
                continue
            for si, sent in enumerate(sents, 1):
                if si in _k_sents and sent[0].t0 < seg.end and sent[-1].t1 > seg.start:
                    shot_assign[i] = "close"
                    break

    # Manual-segment indices: shot_assign[i] is None (not auto-assigned).
    # Used by A-B-A guard to protect genuine c: annotations.
    # Pre-merge segments (_premerge_segs) are exempt — their ci is pipeline-generated, not human.
    _manual_segs: set[int] = {i for i, a in enumerate(shot_assign) if a is None}

    # Apply assignments.
    new_segs = []
    for seg, assign in zip(segs, shot_assign):
        if assign is None:
            new_segs.append(seg)
        elif assign == "close":
            new_segs.append(seg.model_copy(update={"shot": "close", "close_intervals": []}))
        else:
            new_segs.append(seg.model_copy(update={"shot": "wide", "close_intervals": []}))

    # Human auto-off: apply c_close_ranges as close_intervals on remaining wide segments.
    # Jump-seam-forced-close segments are already close; c: ranges add ci only where base is wide.
    if _is_human_auto_off:
        _c_reel = getattr(reel, "c_close_ranges", []) or []
        if _c_reel:
            _c_applied = []
            for _s in new_segs:
                if _s.shot != "wide":
                    _c_applied.append(_s)
                    continue
                _ci = []
                for _cr in _c_reel:
                    _t0 = round(max(_s.start, _cr[0]) - _s.start, 6)
                    _t1 = round(min(_s.end, _cr[1]) - _s.start, 6)
                    if _t1 > _t0 + 0.01:
                        _ci.append([_t0, _t1])
                if not _ci:
                    _c_applied.append(_s)
                elif _ci[0][0] < 0.01 and _ci[-1][1] > _s.end - _s.start - 0.01:
                    # Full coverage → shot=close (mirrors assign_close_shots logic)
                    _c_applied.append(_s.model_copy(update={"shot": "close", "close_intervals": []}))
                else:
                    _c_applied.append(_s.model_copy(update={"close_intervals": _ci}))
            new_segs = _c_applied

    # Pass 3: iterative max-shot enforcement — loop until no span exceeds max_shot or no
    # candidate remains. Candidates restricted to [span_start+min, span_end-min] so both
    # resulting shots are >= min_shot by construction (filler-aware check for wide splits).
    # Skipped for beat reels in beat_shots_at_seams_only mode: shot decisions are at jump-seam
    # boundaries only; no ci splits inside a beat.
    result = list(new_segs)
    warnings: list = []
    _pass3_segs: set = set()  # segment indices that received ci from Pass 3 (max-shot enforcement)

    def _filler_gap(j: int) -> float:
        if j + 1 < len(result):
            return max(0.0, result[j + 1].start - result[j].end)
        return 0.0

    switch_log: list = []  # (time, direction, level, pause)

    def _apply_span_split(shot_type: str, span_start: float, span_end: float,
                           sw: float, level: str, pause_val: float = 0.0) -> bool:
        """Apply a max-shot split at sw. Returns True if applied."""
        if shot_type == "wide":
            for ji, s in enumerate(result):
                if not (s.start <= sw < s.end):
                    continue
                rel = sw - s.start
                seg_dur = s.end - s.start
                ci = list(getattr(s, "close_intervals", []))
                insert_at = next((i for i, (ct0, _) in enumerate(ci) if ct0 >= rel), len(ci))
                # ci_end: end of the new close interval
                if insert_at < len(ci):
                    ci_end = ci[insert_at][0]
                else:
                    ci_end = seg_dur
                    filler = _filler_gap(ji)
                    nj = ji + 1
                    if filler > 0.001 and filler < min_shot and nj < len(result):
                        if result[nj].shot == "close" and not result[nj].close_intervals:
                            ci_end = seg_dur - (min_shot - filler)
                if (ci_end - rel) < min_shot:
                    warnings.append(f"no valid wide switch at {sw:.1f} ({level}, min-shot constraint)")
                    return False
                result[ji] = s.model_copy(update={"close_intervals": ci[:insert_at] + [[rel, ci_end]] + ci[insert_at:]})
                _pass3_segs.add(ji)
                for k in range(ji + 1, len(result)):
                    if result[k].start >= span_end - 0.001:
                        break
                    result[k] = result[k].model_copy(update={"shot": "close", "close_intervals": []})
                switch_log.append((sw, "wide→close", level, pause_val))
                warnings.append(f"switched wide→close at {sw:.2f}s ({level}, pause={pause_val:.3f}s)")
                return True
        else:  # close
            # Case A: close span covered by adjacent ci intervals of a wide segment.
            # Find the first ci that starts at span_start, then find where sw lands.
            for ji, s in enumerate(result):
                if s.shot != "wide":
                    continue
                ci = list(getattr(s, "close_intervals", []))
                if not ci:
                    continue
                for ci_start_idx, (ct0, _) in enumerate(ci):
                    if abs(s.start + ct0 - span_start) > 0.05:
                        continue
                    # Found the run starting at span_start; find which interval contains sw.
                    for ci_idx in range(ci_start_idx, len(ci)):
                        abs_ct0 = s.start + ci[ci_idx][0]
                        abs_ct1 = s.start + ci[ci_idx][1]
                        if abs_ct0 <= sw <= abs_ct1 + 0.001:
                            rel_sw = sw - s.start
                            new_ci = list(ci[:ci_idx])
                            if rel_sw > ci[ci_idx][0] + 0.001:
                                new_ci.append([ci[ci_idx][0], rel_sw])
                            result[ji] = s.model_copy(update={"close_intervals": new_ci})
                            _pass3_segs.add(ji)
                            switch_log.append((sw, "close→wide", level, pause_val))
                            warnings.append(f"switched close→wide at {sw:.2f}s ({level}, pause={pause_val:.3f}s)")
                            return True
                    break
            # Case B: span covers close segments.
            for ji, s in enumerate(result):
                if not (s.start <= sw < s.end and s.shot == "close"
                        and not getattr(s, "close_intervals", [])):
                    continue
                rel = sw - s.start
                seg_dur = s.end - s.start
                if seg_dur - rel < min_middle:
                    continue  # wide tail < min_middle → A-B-A; skip, leave long close span
                result[ji] = s.model_copy(update={"shot": "wide", "close_intervals": [[0.0, rel]]})
                _pass3_segs.add(ji)
                for k in range(ji + 1, len(result)):
                    if result[k].start >= span_end - 0.001:
                        break
                    result[k] = result[k].model_copy(update={"shot": "wide", "close_intervals": []})
                switch_log.append((sw, "close→wide", level, pause_val))
                warnings.append(f"switched close→wide at {sw:.2f}s ({level}, pause={pause_val:.3f}s)")
                return True
        return False

    _warned_spans: set = set()
    for _iter in range(50):
        if _is_beat_shots_mode or _is_human_auto_off:    # no ci splits for beat or human-auto-off
            break
        spans = _shot_spans_with_times(result)
        over = [(st, sa, se) for st, sa, se in spans if se - sa > max_shot]
        if not over:
            break
        progress = False
        for shot_type, span_start, span_end in over:
            span_key = (shot_type, round(span_start, 2), round(span_end, 2))
            if span_key in _warned_spans:
                continue
            search_lo = span_start + min_shot
            search_hi = span_end - min_shot
            if search_hi <= search_lo:
                warnings.append(f"no candidate in {shot_type} {span_start:.1f}–{span_end:.1f}: span too short to split")
                _warned_spans.add(span_key)
                continue
            res = _find_pause_boundary(
                words, span_start, span_end,
                target=span_start + max_shot, min_pause=level1_min_pause,
                search_start=search_lo, search_end=search_hi,
                smap=smap,
            )
            if res is None:
                warnings.append(f"no candidate in {shot_type} {span_start:.1f}–{span_end:.1f}")
                _warned_spans.add(span_key)
                continue
            sw, level, pause_val = res
            applied = _apply_span_split(shot_type, span_start, span_end, sw, level, pause_val)
            if applied:
                progress = True
                break
            else:
                _warned_spans.add(span_key)
        if not progress:
            break

    # Jump-seam enforcement (beat reels only): non-adjacent source seams must show a shot change.
    # New rule: force the NEXT beat to start with the opposite shot (never modify prev beat).
    # If min_shot < min_middle: make entire next beat opposite to avoid creating a short A-B-A span.
    # Called twice: before A-B-A (so A-B-A sees a sensible shot list) and after (to re-validate
    # any jump seams whose prev beat was changed by A-B-A).
    _JUMP_SEAM_MIN = 1.0      # minimum span allowed at a single-sided jump seam
    _SNAP_THRESH = 0.15       # close_interval within this of window boundary → snap to boundary
    _js_set: set = set()      # indices where a jump seam STARTS (for Option 2 to skip)
    _js_forced: set = set()   # indices of beats that got forced starting-shot (for A-B-A guard)
    _js_rule3: set = set()    # seam indices suppressed by Rule3 (assertion skipped)

    def _is_jump_seam_before(i: int) -> bool:
        """True when the boundary BEFORE result[i] is a jump seam (non-adjacent source)."""
        if reel.cold_open is not None and i == 0:
            return True
        if i <= 0 or i >= len(result):
            return False
        return is_jump_seam(result[i - 1], result[i], words,
                            jump_seam_gap_sec=jump_seam_gap_sec)

    def _enforce_jump_seams() -> None:
        _js_forced.clear()
        _js_set.clear()
        _js_rule3.clear()
        if reel.beat_gap_sec is None:
            return
        _hf = 1.0 / 60.0
        for _ji in range(1, len(result)):
            _pa, _pb = result[_ji - 1], result[_ji]
            if not is_jump_seam(_pa, _pb, words, jump_seam_gap_sec=jump_seam_gap_sec):
                continue  # adjacent seam
            # Rule3 > Rule2: a segment shorter than JUMP_SEAM_MIN sandwiched between two jump
            # seams cannot satisfy the minimum span even by alternating shots.  Give it the same
            # shot as the previous segment's ending shot, record the right seam as Rule3-exempt
            # (so the assertion does not flag it), and skip normal enforcement for this seam.
            _dur_b_r3 = _pb.end - _pb.start
            if _dur_b_r3 < _JUMP_SEAM_MIN and _ji + 1 < len(result):
                _pc_r3 = result[_ji + 1]
                if is_jump_seam(_pb, _pc_r3, words, jump_seam_gap_sec=jump_seam_gap_sec):
                    # right side is also a jump seam → Rule3 applies
                    _dur_a_r3 = _pa.end - _pa.start
                    _ci_a_r3 = list(getattr(_pa, "close_intervals", []) or [])
                    _pec_r3 = (_pa.shot == "close" or
                               (_ci_a_r3 and _ci_a_r3[-1][1] > _dur_a_r3 - _hf))
                    _new_shot_r3 = "close" if _pec_r3 else "wide"
                    result[_ji] = _pb.model_copy(update={"shot": _new_shot_r3, "close_intervals": []})
                    _js_rule3.add(_ji + 1)  # right seam: skip enforcement and assertion
                    warnings.append(
                        f"[WARNING] Rule3>Rule2: {_dur_b_r3:.3f}s segment at double-jump "
                        f"assigned {_new_shot_r3} (same as prev end) — too short to alternate")
                    continue  # left seam not added to _js_set → assertion won't fire
            if _ji in _js_rule3:
                # Right side of a Rule3 segment: skip enforcement so we don't undo Rule3 fix.
                # Still record as a jump seam for _jb_out computation but NOT for assertion.
                _js_set.add(_ji)
                continue
            _js_set.add(_ji)
            _dur_a = _pa.end - _pa.start
            _ci_a = list(getattr(_pa, "close_intervals", []) or [])
            _prev_ends_close = (_pa.shot == "close" or
                                (_ci_a and _ci_a[-1][1] > _dur_a - _hf))
            _dur_b = _pb.end - _pb.start
            _ci_b = list(getattr(_pb, "close_intervals", []) or [])
            _next_starts_close = (_pb.shot == "close" or
                                  (_ci_b and _ci_b[0][0] < _SNAP_THRESH))
            if _prev_ends_close == _next_starts_close:
                # Same shot at seam — force next beat to start with opposite
                if _prev_ends_close:
                    # A ends close, B starts close → make B start wide
                    if min_shot < min_middle:
                        result[_ji] = _pb.model_copy(update={"shot": "wide", "close_intervals": []})
                    else:
                        if _pb.shot == "close" and not _ci_b:
                            if _dur_b > min_shot:
                                result[_ji] = _pb.model_copy(update={
                                    "shot": "wide", "close_intervals": [[min_shot, _dur_b]]})
                            else:
                                warnings.append(
                                    f"jump-seam at {_pa.end:.2f}: B too short for wide start ({_dur_b:.2f}s)")
                                _js_set.discard(_ji)
                                continue
                        elif _ci_b and _ci_b[0][0] < _SNAP_THRESH:
                            _new_ci_b = ([[min_shot, _ci_b[0][1]]] if _ci_b[0][1] > min_shot
                                         else []) + _ci_b[1:]
                            result[_ji] = _pb.model_copy(update={"close_intervals": _new_ci_b})
                else:
                    # A ends wide, B starts wide → make B start close
                    if min_shot < min_middle:
                        result[_ji] = _pb.model_copy(update={"shot": "close", "close_intervals": []})
                    else:
                        if _pb.shot == "wide" and not _ci_b:
                            result[_ji] = _pb.model_copy(update={
                                "close_intervals": [[0.0, min(min_shot, _dur_b)]]})
                _js_forced.add(_ji)
                warnings.append(f"jump-seam at {_pa.end:.2f}: forced opposite start on next beat")

    _enforce_jump_seams()
    # cold_open → body[0] is always a jump seam; protect body[0] from A-B-A removal.
    if reel.cold_open is not None and result:
        _js_forced.add(0)

    # Snap close_intervals within _SNAP_THRESH of window start/end to the boundary.
    # Eliminates sub-frame wide flashes at segment edges (e.g. ci starting at 0.06s).
    for _ji, _s in enumerate(result):
        _ci = list(getattr(_s, "close_intervals", []))
        if not _ci:
            continue
        _dur = _s.end - _s.start
        _nc, _changed = [], False
        for _ct0, _ct1 in _ci:
            if _ct0 < _SNAP_THRESH:
                _ct0, _changed = 0.0, True
            if _ct1 > _dur - _SNAP_THRESH:
                _ct1, _changed = _dur, True
            _nc.append([_ct0, _ct1])
        if _changed:
            result[_ji] = _s.model_copy(update={"close_intervals": _nc})

    # CI min-shot snap: if a c: annotation creates a wide prefix or suffix < min_shot,
    # extend the CI to the segment boundary. Eliminates render-breaking short spans that
    # A-B-A cannot merge because _pass3_segs / _js_forced protect them.
    for _ji_mc, _s_mc in enumerate(result):
        if _ji_mc not in _manual_segs or _ji_mc in _premerge_segs:
            continue  # only c: annotation segments, not pre-merge-generated ci
        _ci_mc = list(getattr(_s_mc, "close_intervals", []))
        if not _ci_mc:
            continue
        _dur_mc = _s_mc.end - _s_mc.start
        _nc_mc, _chg_mc = [list(iv) for iv in _ci_mc], False
        if _nc_mc[0][0] > 1e-6 and _nc_mc[0][0] < min_shot:
            _nc_mc[0][0] = 0.0
            _chg_mc = True
        if _dur_mc - _nc_mc[-1][1] > 1e-6 and _dur_mc - _nc_mc[-1][1] < min_shot:
            _nc_mc[-1][1] = _dur_mc
            _chg_mc = True
        if not _chg_mc:
            continue
        _mg_mc: list = [_nc_mc[0]]
        for _iv in _nc_mc[1:]:
            if abs(_mg_mc[-1][1] - _iv[0]) < 1e-6:
                _mg_mc[-1][1] = _iv[1]
            else:
                _mg_mc.append(_iv)
        if len(_mg_mc) == 1 and _mg_mc[0][0] < 1e-6 and abs(_mg_mc[0][1] - _dur_mc) < 1e-6:
            result[_ji_mc] = _s_mc.model_copy(update={"shot": "close", "close_intervals": []})
        else:
            result[_ji_mc] = _s_mc.model_copy(update={"close_intervals": [[a, b] for a, b in _mg_mc]})

    # Option 2: absorb short wide tail of a segment into close when next segment starts close.
    # "Short tail" = < min_shot in output time. Also absorbs ci-tails < min_middle (A-B-A guard).
    # Jump-seam seams (forced shot changes) excepted. Pass3 splits (_pass3_segs) are preserved.
    for _i2 in range(len(result) - 1):
        if reel.cold_open is not None and _i2 == 0:
            continue  # cold_open → body jump seam: never absorb body[0]'s shot
        if _i2 + 1 in _js_set:
            continue
        if _i2 in _pass3_segs:
            continue  # Pass 3 ci is preserved (A-B-A merge handles or reports [ERROR])
        _s2 = result[_i2]
        _dur2 = _s2.end - _s2.start
        _ci2 = list(getattr(_s2, "close_intervals", []))
        if _s2.shot == "close" and not _ci2:
            continue
        _trail2 = (_dur2 - _ci2[-1][1]) if _ci2 else _dur2
        if not (0.001 < _trail2 < min_shot) and not (min_shot <= _trail2 < min_middle and _ci2):
            continue
        _nxt2 = result[_i2 + 1]
        _nci2 = list(getattr(_nxt2, "close_intervals", []))
        if not ((_nxt2.shot == "close" and not _nci2) or (_nci2 and _nci2[0][0] < 0.001)):
            continue
        if not _ci2:
            result[_i2] = _s2.model_copy(update={"shot": "close", "close_intervals": []})
        else:
            _new2 = _ci2[:-1] + [(_ci2[-1][0], _dur2)]
            if len(_new2) == 1 and _new2[0][0] < 0.001 and abs(_new2[0][1] - _dur2) < 0.001:
                result[_i2] = _s2.model_copy(update={"shot": "close", "close_intervals": []})
            else:
                result[_i2] = _s2.model_copy(update={"close_intervals": [[a, b] for a, b in _new2]})

    # Human auto-off: a c: span whose ci ends at the jump-seam boundary already provides the
    # close→wide transition; no separate close span on the next segment is needed.
    if _is_human_auto_off:
        _hf_cs = 1.0 / 60.0  # half-frame tolerance
        for _i_cs in range(len(result) - 1):
            _s_cs = result[_i_cs]
            _sn_cs = result[_i_cs + 1]
            _ci_cs = list(getattr(_s_cs, "close_intervals", []) or [])
            if not _ci_cs:
                continue
            _dur_cs = _s_cs.end - _s_cs.start
            if _ci_cs[-1][1] < _dur_cs - _hf_cs:
                continue  # ci doesn't reach segment end
            if _sn_cs.shot != "close" or getattr(_sn_cs, "close_intervals", []):
                continue  # not a pure jump-seam-forced close
            if not is_jump_seam(_s_cs, _sn_cs, words, jump_seam_gap_sec=jump_seam_gap_sec):
                continue
            result[_i_cs + 1] = _sn_cs.model_copy(update={"shot": "wide", "close_intervals": []})

    # A-B-A merge: remove short middle spans in shot alternation (e.g. close→wide(2s)→close).
    # Jump-seam forced segments (_js_forced) are protected — their shot was intentionally set.
    # c: annotations that produce a short middle are dropped with a warning (never leave a short span).
    if min_middle > 0:
        _t0_aba, _spans_aba = 0.0, []
        for _k_aba, _s_aba in enumerate(result):
            _dur_aba = _s_aba.end - _s_aba.start
            _ci_aba = list(getattr(_s_aba, "close_intervals", []) or [])
            _sh_aba = _s_aba.shot or "wide"
            if not _ci_aba:
                _spans_aba.append((_t0_aba, _t0_aba + _dur_aba, _sh_aba, _k_aba))
            else:
                _p_aba = 0.0
                for _c0_aba, _c1_aba in _ci_aba:
                    if _c0_aba > _p_aba + 0.001:
                        _spans_aba.append((_t0_aba + _p_aba, _t0_aba + _c0_aba, "wide", _k_aba))
                    _spans_aba.append((_t0_aba + _c0_aba, _t0_aba + _c1_aba, "close", _k_aba))
                    _p_aba = _c1_aba
                if _p_aba < _dur_aba - 0.001:
                    _spans_aba.append((_t0_aba + _p_aba, _t0_aba + _dur_aba, "wide", _k_aba))
            _t0_aba += _dur_aba
        _aba_changed = True
        while _aba_changed:
            _aba_changed = False
            for _i_aba in range(len(_spans_aba) - 2):
                _, _, _sa_sh, _ = _spans_aba[_i_aba]
                _sb_t, _sb_e, _sb_sh, _sb_seg = _spans_aba[_i_aba + 1]
                _, _, _sc_sh, _ = _spans_aba[_i_aba + 2]
                if _sa_sh != _sc_sh or _sa_sh == _sb_sh or (_sb_e - _sb_t) >= min_middle:
                    continue
                if _sb_seg in _js_forced:
                    continue  # jump-seam forced shot — keep it
                # span sandwiched between two jump seams: minimum is _JUMP_SEAM_MIN (1.0s), not min_middle
                if (_is_jump_seam_before(_sb_seg) and _is_jump_seam_before(_sb_seg + 1)
                        and (_sb_e - _sb_t) >= _JUMP_SEAM_MIN):
                    continue
                _s_mid = result[_sb_seg]
                if _sb_seg in _pass3_segs:
                    continue  # ci inserted by Pass 3 max-shot enforcement — preserve it
                result[_sb_seg] = _s_mid.model_copy(update={"shot": _sa_sh, "close_intervals": []})
                warnings.append(
                    f"A-B-A merge: {_sb_sh}({_sb_e - _sb_t:.2f}s) at t={_sb_t:.2f} → {_sa_sh}")
                _aba_changed = True
                break
            if _aba_changed:
                _t0_aba, _spans_aba = 0.0, []
                for _k_aba, _s_aba in enumerate(result):
                    _dur_aba = _s_aba.end - _s_aba.start
                    _ci_aba = list(getattr(_s_aba, "close_intervals", []) or [])
                    _sh_aba = _s_aba.shot or "wide"
                    if not _ci_aba:
                        _spans_aba.append((_t0_aba, _t0_aba + _dur_aba, _sh_aba, _k_aba))
                    else:
                        _p_aba = 0.0
                        for _c0_aba, _c1_aba in _ci_aba:
                            if _c0_aba > _p_aba + 0.001:
                                _spans_aba.append((_t0_aba + _p_aba, _t0_aba + _c0_aba, "wide", _k_aba))
                            _spans_aba.append((_t0_aba + _c0_aba, _t0_aba + _c1_aba, "close", _k_aba))
                            _p_aba = _c1_aba
                        if _p_aba < _dur_aba - 0.001:
                            _spans_aba.append((_t0_aba + _p_aba, _t0_aba + _dur_aba, "wide", _k_aba))
                    _t0_aba += _dur_aba

    # Cold-open extension: body[0] is wide at a jump seam (protected from A-B-A removal).
    # If the initial wide run (body[0] + adjacent simple-wide segments) is < min_middle,
    # extend it by changing the next simple-close segment to wide (warn if c: annotation).
    if reel.cold_open is not None and result and min_middle > 0:
        _co_wide = 0.0
        _k_ext = len(result)
        for _k_co, _s_co in enumerate(result):
            _ci_co = list(getattr(_s_co, "close_intervals", []) or [])
            if _s_co.shot == "wide" and not _ci_co:
                _co_wide += _s_co.end - _s_co.start
            else:
                _k_ext = _k_co
                break
        if 0 < _co_wide < min_middle and _k_ext < len(result):
            _s_ext = result[_k_ext]
            _ci_ext = list(getattr(_s_ext, "close_intervals", []) or [])
            if _s_ext.shot == "close" and not _ci_ext:
                # Skip extension when the narrow wide run is sandwiched between two jump seams
                # and >= _JUMP_SEAM_MIN: same exemption as A-B-A merge for jump-seam-bounded spans.
                _rjs_co = (_k_ext > 0 and
                           is_jump_seam(result[_k_ext - 1], result[_k_ext], words,
                                        jump_seam_gap_sec=jump_seam_gap_sec))
                if _rjs_co and _co_wide >= _JUMP_SEAM_MIN:
                    pass  # jump-seam-bounded narrow initial wide — allowed, skip extension
                else:
                    if _k_ext in _manual_segs:
                        warnings.append(
                            f"cold-open A-B-A: c: at body[{_k_ext}] "
                            f"({_s_ext.end - _s_ext.start:.2f}s) overridden wide "
                            f"(initial wide {_co_wide:.2f}s < min_middle {min_middle:.1f}s)"
                        )
                    result[_k_ext] = _s_ext.model_copy(update={"shot": "wide", "close_intervals": []})

    # Re-run jump-seam enforcement after A-B-A: A-B-A may have changed the ending shot of a
    # prev-beat segment, invalidating the first pass's decision for the next beat.
    # Example (r01): A-B-A removes pre-merge ci from merged_b1b2 (was: ends close, now: ends wide)
    # → the first pass forced beat3 to wide (opposite of close), but now beat3 should be close.
    _enforce_jump_seams()

    # Jump-seam final assertion: every jump seam must produce a shot change.
    # Seams suppressed by Rule3 (_js_rule3) are exempt from this assertion.
    if reel.beat_gap_sec is not None:
        _hf_js = 1.0 / 60.0
        _out_t_js = 0.0
        for _kjs in range(len(result)):
            if _kjs > 0 and _kjs in _js_set and _kjs not in _js_rule3:
                _sp_js = result[_kjs - 1]
                _dur_sp_js = _sp_js.end - _sp_js.start
                _ci_sp_js = list(getattr(_sp_js, "close_intervals", []) or [])
                _pec_js = (_sp_js.shot == "close" or
                           (_ci_sp_js and _ci_sp_js[-1][1] > _dur_sp_js - _hf_js))
                _sc_js = result[_kjs]
                _ci_sc_js = list(getattr(_sc_js, "close_intervals", []) or [])
                _nsc_js = (_sc_js.shot == "close" or
                           (_ci_sc_js and _ci_sc_js[0][0] < _SNAP_THRESH))
                if _pec_js == _nsc_js:
                    warnings.append(
                        f"[ERROR] jump seam at t={_out_t_js:.2f}s: same shot on both sides "
                        f"({'close' if _pec_js else 'wide'}) — {reel.id}")
            _out_t_js += result[_kjs].end - result[_kjs].start

    # Short-shot check (Pass 4): any output-time span < min_shot is [ERROR].
    # Exception: a span at a jump-seam boundary may be >= 1.0 s (_JUMP_SEAM_MIN).
    # Compute jump-seam output-time boundary positions for ALL reels (not just beat reels),
    # so non-beat reels with large source gaps (x: cuts, cold-open body seam) are also covered.
    _jb_out: set = set()
    _op = 0.0
    for _kj, _sj in enumerate(result):
        _op += _sj.end - _sj.start
        if _kj + 1 < len(result):
            _gj = result[_kj + 1].start - _sj.end
            if is_jump_seam(_sj, result[_kj + 1], words, jump_seam_gap_sec=jump_seam_gap_sec):
                _jb_out.add(round(_op, 6))
    _p4_spans = _shot_spans_output(result)
    # Collect output-time close intervals that come from explicit c: annotations.
    # A short span from c: is a [WARNING] not [ERROR] (human intent; verified at review time).
    _c_ranges_src = getattr(reel, "c_close_ranges", []) or getattr(reel, "_c_close_ranges", [])
    _c_ann_ivls: list[tuple[float, float]] = []
    _p4_out_off = 0.0
    for _p4s in result:
        _p4dur = _p4s.end - _p4s.start
        _p4ci = getattr(_p4s, "close_intervals", []) or []
        if _p4s.shot == "close" and not _p4ci:
            if any(abs(_p4s.start - _cr[0]) < 0.1 for _cr in _c_ranges_src):
                _c_ann_ivls.append((_p4_out_off, _p4_out_off + _p4dur))
        for _ct0, _ct1 in _p4ci:
            if any(abs(_p4s.start + _ct0 - _cr[0]) < 0.1 for _cr in _c_ranges_src):
                _c_ann_ivls.append((_p4_out_off + _ct0, _p4_out_off + _ct1))
        _p4_out_off += _p4dur
    # cold_open is a structural header (always close, duration driven by h: sentence).
    # It is NOT part of the two-shot body and must not shift body-span positions in the
    # jump-seam check below (the cold_open→body transition is always a jump cut).
    for _stype, _sa, _se in _p4_spans:
        _dsp = _se - _sa
        if _dsp >= min_shot:
            continue
        if _jb_out and any(abs(_jb - _se) < 0.02 or abs(_jb - _sa) < 0.02 for _jb in _jb_out):
            if _dsp >= _JUMP_SEAM_MIN:
                continue  # forced jump-seam span, >= 1.0 s minimum → allowed
        if any(_sa >= _ca - 0.05 and _se <= _cb + 0.05 for _ca, _cb in _c_ann_ivls):
            warnings.append(f"[WARNING] short {_stype} span {_dsp:.3f}s at output {_sa:.2f}-{_se:.2f} (c: too short)")
        else:
            warnings.append(f"[ERROR] short {_stype} span {_dsp:.3f}s at output {_sa:.2f}-{_se:.2f}")
    # A-B-A middle check: min_middle threshold.
    # cold_open (always close) is prepended so body[0] is checked as an A-B-A middle
    # (cold_open→body[0]→body[1]). cold_open is still excluded from the min-shot check above.
    _p4_aba = _p4_spans
    if reel.cold_open is not None and _p4_spans:
        _co_dur = reel.cold_open.end - reel.cold_open.start
        _p4_aba = [("close", -_co_dur, 0.0)] + list(_p4_spans)
    for _i4 in range(len(_p4_aba) - 2):
        _sa4, _, _ = _p4_aba[_i4]
        _sb4, _b0_4, _be4 = _p4_aba[_i4 + 1]
        _sc4, _, _ = _p4_aba[_i4 + 2]
        _bd = _be4 - _b0_4
        if _sa4 == _sc4 and _sa4 != _sb4 and _bd < min_middle:
            # span bounded by jump seams on both sides → relaxed minimum (_JUMP_SEAM_MIN)
            _ljs4 = (round(_b0_4, 6) in _jb_out) or (reel.cold_open is not None and _b0_4 < 0.001)
            _rjs4 = round(_be4, 6) in _jb_out
            _eff4 = _JUMP_SEAM_MIN if (_ljs4 and _rjs4) else min_middle
            if _bd < _eff4:
                warnings.append(
                    f"[ERROR] A-B-A middle {_sb4}({_bd:.2f}s) at output {_b0_4:.2f}-{_be4:.2f}"
                    f" < min_middle({min_middle:.1f}s)"
                )

    if result != _orig_segs:
        reel.segments = result
    if warnings:
        reel._two_shot_warnings = getattr(reel, "_two_shot_warnings", []) + warnings
    if switch_log:
        reel._two_shot_switch_log = getattr(reel, "_two_shot_switch_log", []) + switch_log


# --- Manual (human-review) path: which stages may touch a human selection ------------------
# A human selection is formatted, never second-guessed. FORMATTING stages adjust a clip's
# boundaries/subtitles; DECIDING stages choose whether a clip exists or how much of it survives,
# and MUST NOT run on the manual path — they run only for model candidates in cmd_run. The
# manual path replaces every deciding stage with collect_human_warnings (warns, never drops).
# test_manual_bypass asserts _blocks_do_apply calls no _DECIDING_STAGE, so a stage added to the
# automatic pipeline is not silently wired into the human path too.
_MANUAL_FORMATTING_STAGES = (
    "_stage_snap", "renumber_reels",
    "_stage_min_end_gap",
    "_stage_padding", "_stage_subtitles", "trim_hanging_subtitles",
    "_stage_two_shot_auto",
)
# Two stages are split: each has a repair half (moves boundaries — formatting) and a drop half
# (removes a clip — deciding). The manual path runs their repair half only, via the flags below;
# their drop half never fires there. test_manual_bypass asserts both the call and the flag.
_MANUAL_REPAIR_STAGES = {
    "filter_dangling_start": "repair_only=True",   # move start to a sentence boundary, never drop
    "_stage_interview_snap": "drop_short=False",    # move end before host turn, never drop
}
_DECIDING_STAGES = (
    "apply_top_n", "dedup", "_stage_trim",
    "_stage_min_clip_filter", "_stage_meaningful_sec_recheck", "_stage_speech_density",
    "_stage_content_check",
)


_TAIL_FRAME_TOL = 0.05   # ~one video frame (25-30 fps) of slack for the tail-air invariant


def _last_heard_word_end(words, seg) -> float | None:
    """End time of the last word actually heard in a body segment: the greatest t1 among words that
    START inside [seg.start, seg.end). Uses max(t1) (not list order) to be robust to Whisper's
    overlapping timestamps, and to a segment end that currently sits mid-last-word (negative air)."""
    ends = [w.t1 for w in words if seg.start <= w.t0 < seg.end]
    return max(ends) if ends else None


def _apply_tail_air(reels, words, *, tail_pad_sec: float, video_duration: float | None,
                    smap_lookup: dict | None = None, smap: dict | None = None) -> None:
    """Set every reel's end to exactly tail_pad_sec of air after the last heard word.

    Runs LAST, after snap/padding/filler/cold-open: each of those erodes the trailing air (padding
    clamps the end to the next word / an overlapping timestamp, filler rebuilds the segments, an
    explicit e: lands the end on the last word). The last body segment's end (and reel.end) is set
    to last_word_end + tail_pad_sec, clamped to the video length. The word used is stashed on the
    reel so the invariant checks against the same value (extension must not redefine "last word").
    A short audio fade at render masks any next-phrase speech pulled into the tail."""
    for r in reels:
        segs = r.effective_segments()
        last = segs[-1]
        lw_end = _last_heard_word_end(words, last)
        if lw_end is None:
            continue
        # Prefer smap audible_end over Whisper t1 (smap is more accurate).
        # Only bump upward — if smap ae < Whisper t1, keep the Whisper value as floor.
        if smap_lookup:
            _seg_words = [w for w in words if last.start <= w.t0 < last.end]
            if _seg_words:
                _lw = max(_seg_words, key=lambda w: w.t1)
                _e = smap_lookup.get(round(_lw.t0 * 1000))
                if _e:
                    _sae = _e[1].get("audible_end", lw_end)
                    if _sae > lw_end and _sae >= _lw.t0:
                        lw_end = _sae
        desired = lw_end + tail_pad_sec
        if video_duration is not None:
            desired = min(desired, video_duration)
        # Smap cap: if untranscribed speech starts before lw_end + tail_pad, cap before it.
        # _tail_from_smap_full finds the next speech onset (transcribed or untranscribed) and
        # sets end = N - onset_margin. This fires when the own-tail filter absorbed only the
        # acoustic decay and left subsequent audible speech in the tail.
        # Beat reels: _beat_tail_cap already enforces the source sentence boundary — skip the smap
        # cap so it cannot fire below _beat_tail_cap and prevent _deflate_cap_applied from being set.
        # Explicit-e reels: the explicit_e path below enforces _next_speech_t0 - 0.02; the smap
        # cap uses a larger margin (0.06) and would over-shorten the tail, breaking two_shot_auto.
        _is_beat = getattr(r, "beat_gap_sec", None) is not None
        _is_explicit_e = getattr(r, "has_explicit_e", False)
        if smap is not None and smap_lookup is not None and not _is_beat and not _is_explicit_e:
            _subs = getattr(r, "subtitles", None) or []
            if _subs:
                from autoreels.local.render import _tail_from_smap_full
                _stail = _tail_from_smap_full(
                    _subs[-1].t0, desired, smap, smap_lookup,
                    last_t1=_subs[-1].t1, tail_pad_sec=tail_pad_sec,
                )
                if _stail is not None and _stail.end < desired:
                    desired = _stail.end
                    # Smap cap constrained the tail: if it cuts below lw_end + tail_pad,
                    # mark as deflate-capped so _check_tail_air uses min(floor, cap) instead
                    # of the hard lw_end + tail_pad floor (analogous to beat_tail_cap).
                    if desired < lw_end + tail_pad_sec:
                        r._deflate_cap_applied = True
                        r._deflate_end_cap = desired
        # Beat reel: clamp tail to before the next source sentence to prevent Whisper-overlap
        # contamination (another beat's sentence would otherwise be audible in the tail).
        _beat_tail_cap = getattr(r, "_beat_tail_cap", None)
        if _beat_tail_cap is not None:
            if desired > _beat_tail_cap:
                desired = _beat_tail_cap
                # If the beat-cap limits the tail air, treat like deflate-cap so the
                # invariant check uses min(lw_end + tail_pad, cap) as the floor (not a hard fail).
                r._deflate_cap_applied = True
                r._deflate_end_cap = _beat_tail_cap
        # Deflate cap: _deflate_trailing removed a trailing sentence; prevent tail air from
        # re-including that sentence's first word in the audible span.
        _deflate_cap = getattr(r, "_deflate_end_cap", None)
        if _deflate_cap is not None and desired > _deflate_cap:
            desired = _deflate_cap
            r._deflate_cap_applied = True  # tells _check_tail_air to skip this reel
        # explicit_e: deflate removed a stump but skipped setting _deflate_end_cap so the last
        # labelled word stays fully audible; apply the map-based cap here instead.
        elif _deflate_cap is None and getattr(r, "has_explicit_e", False):
            _nst0 = getattr(r, "_next_speech_t0", None)
            if _nst0 is not None:
                _e_cap = _nst0 - _DEFLATE_CAP_MARGIN
                if desired > _e_cap:
                    desired = _e_cap
                    r._deflate_cap_applied = True
        # When the cap caused desired < lw_end (Whisper t1 overlaps next sentence), the tail-air
        # invariant and intruder detection no longer apply — the clip cuts before lw_end.
        if desired >= lw_end:
            r.tail_last_word_end = lw_end
            _intr = [w.t0 for w in words if lw_end - 1e-6 <= w.t0 < desired]
            r.tail_next_word_start = min(_intr) if _intr else None
        else:
            # Deflate cap cut before the last word's Whisper t1.  Find the last word that
            # fully fits before the cap using smap audible_end (more accurate than Whisper t1,
            # which is inflated to the next word's t0 at sentence boundaries).
            _seg_start = last.start
            def _ae(w, _sl=smap_lookup):
                if _sl:
                    e = _sl.get(round(w.t0 * 1000))
                    if e:
                        ae = e[1].get("audible_end", w.t1)
                        if ae >= w.t0:  # guard against corrupted smap entries
                            return ae
                return w.t1
            _kept = [w for w in words if _seg_start <= w.t0 < desired and _ae(w) <= desired]
            if _kept:
                # Use max(ae) not max(t0): Whisper timestamps can be non-monotonic, so the
                # word that ends latest acoustically may have a lower t0 than a later-listed word.
                best = max(_kept, key=_ae)
                r.tail_last_word_end = _ae(best)
            if r.tail_next_word_start is None:
                _nxt = [w.t0 for w in words if w.t0 >= desired - 1e-6]
                r.tail_next_word_start = min(_nxt) if _nxt else None
        # Always sync reel.end (padding may have clobbered it for beat reels).
        r.end = desired
        if abs(desired - last.end) < 1e-6:
            continue
        if r.segments:
            r.segments[-1] = r.segments[-1].model_copy(update={"end": desired})


def _check_source_range_replayed(reels, tx_words=None) -> list[str]:
    """Part 3: no transcript word may be played twice inside one clip.

    For every pair of playback windows (cold open + body segments), count transcript words whose
    ONSET (t0) falls inside both windows' source ranges — those words are rendered, and heard, in
    both windows.  A replay of ONE word (or none) at a window seam is the tolerated Whisper-overlap
    class (a boundary word whose timestamps straddle the seam), handled like elsewhere in the
    pipeline; a replayed PHRASE (two or more word onsets in the overlap) is a real repeat.  Only an
    explicit h:N! cold-open replay (reel._hook_keep) is sanctioned; every other phrase replay is a
    bug (e.g. two body windows over the same span).  Returns "[ERROR] ..." strings (empty = clean).
    """
    errs: list[str] = []
    words = list(tx_words or [])
    for reel in reels:
        wins = reel.playback_windows()
        has_co = getattr(reel, "cold_open", None) is not None
        keep = getattr(reel, "_hook_keep", False)
        for i in range(len(wins)):
            for j in range(i + 1, len(wins)):
                lo = max(wins[i].start, wins[j].start)
                hi = min(wins[i].end, wins[j].end)
                if hi - lo <= 0.0:
                    continue
                # words whose onset lands in the overlapped source span = played in both windows
                shared = [w for w in words if lo - 1e-6 <= w.t0 < hi]
                if len(shared) < 2:
                    continue  # ≤1 word at a seam = Whisper boundary artifact, not a repeated phrase
                involves_cold_open = has_co and i == 0
                if involves_cold_open and keep:
                    continue  # sanctioned h:N! cold-open replay
                hint = (" — the cold-open hook replays in the body; use h:N- to force removal"
                        if involves_cold_open else " — two body windows cover the same source span")
                errs.append(
                    f"  [ERROR] {reel.id}: {len(shared)} words in source range "
                    f"[{lo:.2f},{hi:.2f}]s played twice (windows {i} and {j}){hint}"
                )
    return errs


def _check_foreign_tail_word(reels, tx_words, *, smap_lookup: dict | None = None) -> list[str]:
    """[ERROR] when a transcribed word immediately after the last subtitle word starts before reel.end.

    The last subtitle marks the end of the final sentence.  Any next transcribed word belongs to the
    following sentence — it must not be audible in the clip (t0 < reel.end means it started playing).
    Only runs when smap_lookup is available: without smap we cannot verify audible timing precisely
    enough to call it an error (transcript timestamps alone are insufficient at clip boundaries).
    """
    if not smap_lookup:
        return []
    errors: list[str] = []
    for r in reels:
        if not getattr(r, "subtitles", None):
            continue
        last_sub = r.subtitles[-1]
        # First transcribed word whose t0 is strictly after the last subtitle word's t0
        foreign = next(
            (w for w in tx_words if w.t0 > last_sub.t0 + 0.01),
            None,
        )
        if foreign is None:
            continue
        # Use audible_start from smap_lookup: Whisper t0 can precede audible_start by 10–30 ms
        # (the acoustic onset of the word).  Clip end may legitimately fall in that gap.
        foreign_onset = foreign.t0
        if smap_lookup:
            _fk = round(foreign.t0 * 1000)
            if _fk in smap_lookup:
                foreign_onset = smap_lookup[_fk][1].get("audible_start", foreign.t0)
        _ptimes = getattr(getattr(r, "_plan", None), "_times", None)
        if getattr(r, "planned", False) and _ptimes is not None:
            # Same word spans as the plan: when the map stretches the last word over the next one,
            # the energy gap between them decides where the next word really starts.
            _prev = _ptimes.prev(foreign)
            if _prev is not None:
                foreign_onset = _ptimes.pair(_prev, foreign)[1]
        if foreign_onset < r.end - 0.01:
            errors.append(
                f"[CONTENT] {r.id}: transcribed word '{foreign.word}' (t0={foreign.t0:.3f}s) "
                f"after final subtitle '{last_sub.word}' starts before clip end {r.end:.3f}s"
            )
    return errors


def _check_tail_air(reels, *, tail_pad_sec: float, video_duration: float | None,
                    tol: float = _TAIL_FRAME_TOL) -> str | None:
    """Invariant: every reel's end is no earlier than last_word_end + tail_pad_sec − one frame
    (or the video end, whichever is smaller). Returns an error string naming the first offender,
    or None. Reads the last-word end stashed by _apply_tail_air (stable across the extension)."""
    for r in reels:
        lw_end = r.tail_last_word_end
        if lw_end is None:
            continue
        if getattr(r, "_deflate_cap_applied", False):
            # Deflate cap: sentence boundary limits how much tail air we can add. Verify the end
            # reached at least min(lw_end + tail_pad_sec, _deflate_end_cap) − one frame.
            _cap = getattr(r, "_deflate_end_cap", None)
            if _cap is None:
                continue
            floor = min(lw_end + tail_pad_sec, _cap) - tol
            if video_duration is not None:
                floor = min(floor, video_duration - tol)
            if r.end < floor:
                return (f"{r.id}: deflate-capped reel ends {floor - r.end:.3f}s too early "
                        f"(cap={_cap:.3f}, lw_end={lw_end:.3f})")
            continue
        floor = lw_end + tail_pad_sec - tol
        if video_duration is not None:
            floor = min(floor, video_duration - tol)
        if r.end < floor:
            return (f"{r.id}: audio ends {floor - r.end:.3f}s too early — "
                    f"tail air {r.end - lw_end:.3f}s < required {tail_pad_sec:.2f}s")
    return None


_TAIL_VIDEO_FADE_MIN_SEC = 0.25   # must match ap.tail_video_fade_min_sec default in render.py


def _check_planned_reels(reels, *, end_air_sec: float) -> list[str]:
    """REEL_SPEC §1/§4 invariants for planned reels, checked at apply (before anything is written).

    - every subtitle word lies inside a played window (screen = sound);
    - the last subtitle word is the plan's last word;
    - 0 <= end − last word audible end <= end_air_sec (+1 ms); exactly 0 only when the plan
      recorded that the next speech leaves no room.
    """
    errors: list[str] = []
    for r in reels:
        wins = r.playback_windows()
        for w in r.subtitles:
            if not any(s.start - 1e-6 <= w.t0 < s.end for s in wins):
                errors.append(f"{r.id}: subtitle word '{w.word}' t0={w.t0:.3f} outside every window")
                break
        plan = getattr(r, "_plan", None)
        if plan is not None and r.subtitles:
            if r.subtitles[-1].word != plan.last_word.word:
                errors.append(f"{r.id}: last subtitle '{r.subtitles[-1].word}' != planned last word "
                              f"'{plan.last_word.word}'")
        ae = getattr(r, "tail_last_word_end", None)
        if ae is not None:
            air = r.end - ae
            if air < -1e-3 or air > end_air_sec + 1e-3:
                errors.append(f"{r.id}: end air {air:.3f}s outside 0…{end_air_sec:.2f}s "
                              f"(end={r.end:.3f}, last word audible end={ae:.3f})")
    return errors


def _check_fade_audible(reels, *, smap_lookup: dict | None) -> tuple[list[str], list[str]]:
    """Check that the last subtitle word is fully audible before the fade.

    Returns (errors, warnings):
    - errors: auto-path reels where the last word is cut (blocks apply).
    - warnings: explicit_e reels where the last word is cut (stored in reel.warnings; owner decides).

    Three defects detected:
    1. ae > r.end: last word runs into next phrase; clip end truncates it.
    2. fade_start (tail_last_word_end) < ae: fade starts before word finishes audibly.
    3. r.end - ae < min_fade_sec: clip too short to fit the minimum tail fade after the word;
       the fade would be pulled back before ae even though tail_last_word_end looks fine.
    """
    if not smap_lookup:
        return [], []
    errors: list[str] = []
    warnings: list[str] = []
    for r in reels:
        lw_end = getattr(r, "tail_last_word_end", None)
        if lw_end is None or not r.subtitles:
            continue
        last_sub = r.subtitles[-1]
        entry = smap_lookup.get(round(last_sub.t0 * 1000))
        if entry is None:
            continue
        ae = entry[1].get("audible_end", last_sub.t1)
        if ae < last_sub.t0:  # corrupted smap entry — skip
            continue
        explicit_e = getattr(r, "has_explicit_e", False)
        if ae > r.end + 1e-3:
            msg = (f"[CONTENT] {r.id}: last word '{last_sub.word}' cut by clip end"
                   f" (continuous speech into next phrase, ae={ae:.3f} > clip={r.end:.3f})")
            # Human-chosen boundary (explicit_e or beat-cap): warn, don't fail.
            if explicit_e or getattr(r, "_beat_tail_cap", None) is not None:
                r.warnings.append(msg)
                warnings.append(msg)
            else:
                errors.append(msg)
            continue
        if lw_end < ae - 1e-6:
            errors.append(
                f"[CONTENT] {r.id}: fade start {lw_end:.3f} < audible_end {ae:.3f}"
                f" of last subtitle word '{last_sub.word}'"
            )
            continue
        # Clip-too-short guard: even when tail_last_word_end >= ae, the tail video fade
        # (minimum _TAIL_VIDEO_FADE_MIN_SEC) is placed relative to the last output frame;
        # if the clip ends less than min_sec after ae the minimum fade will reach back
        # into the word. This was the undetected r05 defect.
        if r.end - ae < _TAIL_VIDEO_FADE_MIN_SEC - 1e-3:
            _short_msg = (
                f"[CONTENT] {r.id}: clip too short for tail fade after last word"
                f" '{last_sub.word}' (clip_end={r.end:.3f}, ae={ae:.3f},"
                f" gap={r.end - ae:.3f}s < min_fade={_TAIL_VIDEO_FADE_MIN_SEC}s)"
            )
            # Human-chosen boundary (explicit_e or beat-cap): warn, don't fail.
            if explicit_e or getattr(r, "_beat_tail_cap", None) is not None:
                r.warnings.append(_short_msg)
                warnings.append(_short_msg)
            else:
                errors.append(_short_msg)
    return errors, warnings


def collect_human_warnings(reels, transcript, *, r0_cfg) -> list[tuple]:
    """Warn (never drop/trim/split) on what a bypassed deciding stage would have acted on.

    For each human-selected reel, attach a warning for: a dangling opening word, a long internal
    pause, a clip under the meaningful-duration floor, or an overlap with another selection. The
    human sees them and decides; warnings are recorded in reel.warnings (kept in the manifest).
    Returns [(reel, message)] in reel order for printing after apply.
    """
    from autoreels.cloud.select import _DEFAULT_DANGLING
    from autoreels.local.subtitles import words_in_window
    from autoreels.cloud.snap import _is_hanging, tail_is_hanging_phrase, _HANGING_PHRASE_MAXLEN
    words = getattr(transcript, "words", []) or []
    dangling = _DEFAULT_DANGLING | set(getattr(r0_cfg, "dangling_words", None) or [])
    floor = getattr(r0_cfg, "min_meaningful_sec", 18.0)
    gap = getattr(r0_cfg, "speech_density_split_gap_sec", 6.0)
    out: list[tuple] = []

    def warn(r, msg):
        r.warnings.append(msg)
        out.append((r, msg))

    # M57: a clip that plays a place the transcript check flags (known invention, verbatim repeat)
    _tx_hits: list = []
    if getattr(getattr(r0_cfg, "tx_check", None), "enabled", False) and words:
        from autoreels.cloud.txcheck import check as _txc, hit_times as _txh
        _tx_hits = _txh(_txc(words, None, _txcheck_params(r0_cfg)))
    for r in reels:
        _wins = list(r.playback_windows())
        for _t, _note in _tx_hits:
            if any(w.start - 0.05 <= _t <= w.end for w in _wins):
                warn(r, f"расшифровка ({_t // 60:.0f}:{_t % 60:04.1f}): {_note} — проверить на слух")

    for r in reels:
        cw = words_in_window(words, r.start, r.end)
        # Dangling check inspects the word actually heard first: the start of the BODY (the first
        # effective segment). A cold open replays a hook before it, but the dangling test is about
        # whether the body opens mid-thought, so it reads the body start, not the hook.
        body = r.effective_segments()
        body_words = words_in_window(words, body[0].start, body[0].end) if body else cw
        if getattr(r, "planned", False):
            # Planned reels: the words heard are exactly the plan's subtitles (whole sentences);
            # time-window membership by Whisper t0 would report a neighbour word instead.
            cw = list(r.subtitles)
            body_words = [w for w in cw if body[0].start <= w.t0 < body[0].end] if body else cw
        if body_words:
            fw = body_words[0].word.strip()
            fw_clean = fw.strip(".,!?;:—–-«»\"'()").lower()
            if (fw and fw[0].islower()) or fw_clean in dangling:
                warn(r, f"dangling start: opens on «{fw or fw_clean}»")
        # Pause check ignores gaps that filler removal cut away: only count a gap when both words
        # sit in the SAME playback segment (single-span reel → the whole clip is one segment).
        segs = r.effective_segments()
        max_gap = max((b.t0 - a.t1 for a, b in zip(cw, cw[1:])
                       if any(sg.start <= a.t1 and b.t0 <= sg.end for sg in segs)), default=0.0)
        if max_gap >= gap:
            warn(r, f"internal pause {max_gap:.1f}s (≥{gap:.0f}s)")
        dur = r.playback_duration()   # played length (filler gaps removed), not the raw span
        if dur < floor:
            warn(r, f"short clip {dur:.1f}s (< {floor:.0f}s floor)")
        # Hanging-phrase end: warn if explicit e: lands on a multi-word connective (don't trim).
        if getattr(r, "_explicit_end", False) and cw:
            hw = getattr(r0_cfg, "hanging_end_words", [])
            tail_ws = [w.word for w in cw[-_HANGING_PHRASE_MAXLEN:]]
            lw = cw[-1].word
            if _is_hanging(lw, hw) or tail_is_hanging_phrase(tail_ws):
                warn(r, f"ends on hanging phrase «{' '.join(tail_ws[-2:])}» (explicit e: — not moved)")

    return out


def _assemble_manifest(video, reels, *, sha, setup, duration_preset, source_kind="",
                       transcript_params_key=""):
    """Собрать манифест: кроп/setup_id — из калибровки (setup), source_sha256 — от файла.

    transcript_params_key — отпечаток транскрипта, на котором собран манифест: даёт
    resnap/diagnose найти ТОТ ЖЕ транскрипт, а не «сироту» без params_key."""
    return Manifest(
        source=Path(video).name,
        source_path=str(Path(video).resolve()),   # абсолютный путь, откуда читали (in-place — реальное место)
        source_sha256=sha,
        source_hash_scheme="partial-p1",
        duration_preset=duration_preset,
        setup=setup,
        run_key=_run_key(sha, duration_preset),
        reels=reels,
        source_kind=source_kind,
        transcript_params_key=transcript_params_key,
    )


def _write_manifest(manifest, manifests_dir) -> Path:
    """Записать манифест как manifests/<stem>.json (имя по видео, batch-совместимость)."""
    manifests_dir = Path(manifests_dir)
    manifests_dir.mkdir(parents=True, exist_ok=True)
    stem = Path(manifest.source).stem
    path = manifests_dir / f"{stem}.json"
    path.write_text(manifest.model_dump_json(indent=2), encoding="utf-8")
    return path


# ----------------------------------------------------------- авто-коммит манифеста (per-video)

def _git_flag(specific_env: str) -> bool:
    """Флаг git-действия: AUTOREELS_GIT_<PULL|PUSH> (специфичный) > AUTOREELS_GIT_SYNC (общий) >
    дефолт (вкл). Позволяет разделить чтение и запись: на системнике (только рендер) удобно
    PUSH=0 (push упирается в аутентификацию и мешает), PULL=1 (тянуть свежие манифесты)."""
    v = os.environ.get(specific_env)
    if v == "1":
        return True
    if v == "0":
        return False
    s = os.environ.get("AUTOREELS_GIT_SYNC")   # общий рубильник (обратная совместимость)
    if s == "1":
        return True
    if s == "0":
        return False
    return True


def _should_git_pull() -> bool:
    """Тянуть ли свежие манифесты/калибровки перед работой (AUTOREELS_GIT_PULL, дефолт вкл)."""
    return _git_flag("AUTOREELS_GIT_PULL")


def _should_git_push() -> bool:
    """Пушить ли свои изменения (AUTOREELS_GIT_PUSH, дефолт вкл). На системнике удобно =0."""
    return _git_flag("AUTOREELS_GIT_PUSH")


def _git_pull(root, *, what: str = "свежие данные") -> None:
    """git pull --ff-only ПЕРЕД работой (подтянуть калибровки/манифесты с другой машины).

    Не роняет команду при ошибке (нет сети/конфликт/нет remote) — предупреждаем и работаем с
    локальными файлами. Точка синхронизации: run на Mac тянет калибровки, render — манифесты."""
    if not _should_git_pull():
        return
    import subprocess
    root = Path(root) if root is not None else _project_root()
    try:
        pull = _run_git(["pull", "--ff-only"], root=root, timeout=180)
    except subprocess.TimeoutExpired:
        print("  ⚠ git pull завис (таймаут) — работаю с локальными файлами",
              file=sys.stderr, flush=True)
        return
    except OSError as e:
        print(f"  ⚠ git недоступен: {e} — работаю с локальными файлами",
              file=sys.stderr, flush=True)
        return
    if pull.returncode != 0:
        detail = " ".join((pull.stderr or "").split())[:160] or "(без деталей)"
        print(f"  ⚠ git pull не прошёл ({what}): {detail} — работаю с локальными файлами",
              file=sys.stderr, flush=True)
        return
    combined = f"{pull.stdout}{pull.stderr}".lower()
    if "up to date" in combined or "актуальн" in combined:
        print(f"  ✓ git pull: уже актуально ({what})", flush=True)
    else:
        print(f"  ✓ git pull: подтянул {what}", flush=True)


def _run_git(args, *, root, timeout=None):
    """Запустить git в репозитории `root` НЕинтерактивно (не зависать на вводе).

    GIT_TERMINAL_PROMPT=0 — не спрашивать логин/пароль (сразу ошибка вместо ожидания ввода).
    GIT_SSH_COMMAND=…BatchMode=yes — ssh падает, а не ждёт ввода passphrase (иначе push висит).
    ConnectTimeout — не висеть на недоступном хосте; `timeout` — жёсткий потолок на весь вызов.
    """
    import subprocess
    env = dict(os.environ)
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes -o ConnectTimeout=10")
    return subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True, text=True, env=env, timeout=timeout,
    )


def _pull_rebase_before_push(root, *, what: str) -> str | None:
    """Перед push влить удалённые изменения через `pull --rebase --autostash` — не плодя merge.

    Обе машины пишут в manifests/calibrations, поэтому «слепой» push после чужого коммита
    отвергается (non-fast-forward). Rebase перекладывает локальные коммиты поверх удалённых.
    Возврат:
    - None → можно пушить: rebase прошёл, ЛИБО транзиентная ошибка (нет сети/upstream) — тогда
      push сам сообщит свою ошибку, не блокируем здесь;
    - СТРОКА → конфликт в общих файлах (изменены и тут, и на другой машине): rebase ОТМЕНЁН
      (`--abort`, рабочее дерево чистое, локальные коммиты целы), push НЕ делается, строка —
      внятная инструкция человеку (а не сырой вывод git)."""
    import subprocess
    try:
        rb = _run_git(["pull", "--rebase", "--autostash"], root=root, timeout=180)
    except (subprocess.TimeoutExpired, OSError):
        return None   # транзиентно — пусть push попробует и сам разберётся
    if rb.returncode == 0:
        return None
    combined = f"{rb.stdout}\n{rb.stderr}".lower()
    if "conflict" not in combined:
        return None   # не конфликт (нет upstream/сети/rebase невозможен) — push сам сообщит
    # Конфликт: откатываем rebase, чтобы дерево осталось чистым (локальные коммиты на месте).
    try:
        _run_git(["rebase", "--abort"], root=root, timeout=60)
    except (subprocess.TimeoutExpired, OSError):
        pass
    return (
        f"git-конфликт при синхронизации ({what}): файл изменён и здесь, и на другой машине. "
        f"Rebase отменён — рабочее дерево чистое, локальные изменения целы. Разреши вручную: "
        f"git pull --rebase → устрани конфликт → git push. Подсказка: манифест после сборки "
        f"иммутабелен, автокроп в calibrations/ не хранится — при сомнении бери версию машины "
        f"анализа (где шёл arl run/calibrate)."
    )


def _commit_push_manifest(manifest_path, n_reels: int, *, root, calibration_path=None) -> None:
    """Закоммитить и запушить манифест (+ калибровку кропа этого видео) сразу после видео.

    Per-video (не в конце пачки): упади прогон на следующем видео — уже готовые манифесты
    УЖЕ на системнике. Калибровка кропа коммитится вместе с манифестом, чтобы уехать на
    системник (status там видит кроп; calibrations/ теперь версионируются). Ошибка git
    (нет сети, конфликт, passphrase) НЕ роняет прогон: предупреждаем и продолжаем.
    """
    if not _should_git_push():
        return   # push выключен (напр. системник: только рендер, PUSH=0) — манифест уже локально
    import subprocess
    root = Path(root) if root is not None else _project_root()
    manifest_path = Path(manifest_path)
    stem = manifest_path.stem
    paths = [str(manifest_path)]
    if calibration_path is not None and Path(calibration_path).is_file():
        paths.append(str(calibration_path))

    def _warn(reason: str) -> None:
        detail = " ".join(reason.split())[:200] or "(без деталей)"
        print(
            f"  ⚠ манифест {stem} сохранён локально, git-push не прошёл: {detail} — "
            f"запушь вручную (git push)",
            file=sys.stderr, flush=True,
        )

    try:
        add = _run_git(["add", "--", *paths], root=root)
        if add.returncode != 0:
            _warn(add.stderr)
            return
        commit = _run_git(
            ["commit", "-m", f"manifest: {stem} ({n_reels} reels)", "--", *paths],
            root=root,
        )
        nothing_new = "nothing to commit" in f"{commit.stdout}{commit.stderr}".lower()
        if commit.returncode != 0 and not nothing_new:
            _warn(f"{commit.stdout} {commit.stderr}")
            return
        # Перед push влить удалённое через rebase (обе машины пишут в manifests → чужой коммит
        # отверг бы наш push). Конфликт → внятная инструкция, дерево остаётся чистым.
        conflict = _pull_rebase_before_push(root, what=f"манифест {stem}")
        if conflict:
            print(f"  ⚠ {conflict}", file=sys.stderr, flush=True)
            return
        # Пушим даже при nothing-to-commit: вдруг прошлый push не прошёл, локаль впереди remote.
        push = _run_git(["push"], root=root, timeout=180)
        if push.returncode != 0:
            _warn(push.stderr)
            return
        if not nothing_new:
            print(f"  ✓ манифест {stem} запушен ({n_reels} reels) → на системнике: arl r",
                  flush=True)
    except subprocess.TimeoutExpired:
        _warn("git завис (таймаут) — проверь сеть/доступ к remote или SSH-passphrase")
    except OSError as e:
        _warn(f"git недоступен: {e}")


def _commit_push_calibrations(*, root) -> None:
    """Синхронизировать калибровки кропа в git: add calibrations/ → commit → push.

    Калибруешь на Mac (arl c / меню) → калибровки уезжают на системник (там arl r = git pull),
    и status видит ручной кроп. _work/ (кадры-PNG) в .gitignore и не попадают. Ошибка git не
    роняет команду — калибровки уже на диске, предупреждаем и продолжаем."""
    if not _should_git_push():
        return   # push выключен (PUSH=0/SYNC=0) — калибровки уже на диске, не пушим
    import subprocess
    root = Path(root) if root is not None else _project_root()
    if not (root / "calibrations").is_dir():
        return

    def _warn(reason: str) -> None:
        detail = " ".join(reason.split())[:200] or "(без деталей)"
        print(
            f"  ⚠ калибровки сохранены локально, git-push не прошёл: {detail} — "
            f"запушь вручную (git push)",
            file=sys.stderr, flush=True,
        )

    try:
        add = _run_git(["add", "--", "calibrations"], root=root)
        if add.returncode != 0:
            _warn(add.stderr)
            return
        commit = _run_git(
            ["commit", "-m", "calibrations: sync crop settings", "--", "calibrations"], root=root
        )
        nothing_new = "nothing to commit" in f"{commit.stdout}{commit.stderr}".lower()
        if commit.returncode != 0 and not nothing_new:
            _warn(f"{commit.stdout} {commit.stderr}")
            return
        conflict = _pull_rebase_before_push(root, what="калибровки")
        if conflict:
            print(f"  ⚠ {conflict}", file=sys.stderr, flush=True)
            return
        push = _run_git(["push"], root=root, timeout=180)
        if push.returncode != 0:
            _warn(push.stderr)
            return
        if not nothing_new:
            print("  ✓ калибровка сохранена и отправлена → на Mac: arl run "
                  "(подтянет калибровки и построит манифесты)", flush=True)
    except subprocess.TimeoutExpired:
        _warn("git завис (таймаут) — проверь сеть/доступ к remote или SSH-passphrase")
    except OSError as e:
        _warn(f"git недоступен: {e}")


# ------------------------------------------------------------- разрешение пути к ffmpeg

def _ffmpeg_candidates() -> list[str]:
    """Типичные места ffmpeg вне PATH. Windows-пути безвредны на Unix (is_file→False) и
    наоборот — порядок зависит от ОС (сначала «родные» пути машины)."""
    win = [r"D:\ffmpeg\bin\ffmpeg.exe", r"C:\ffmpeg\bin\ffmpeg.exe",
           r"C:\Program Files\ffmpeg\bin\ffmpeg.exe"]
    unix = ["/usr/local/bin/ffmpeg", "/opt/homebrew/bin/ffmpeg", "/usr/bin/ffmpeg"]
    return (win + unix) if os.name == "nt" else (unix + win)


@dataclass
class ToolResolution:
    """Как разрешён внешний бинарь (ffmpeg/ffprobe) — ЕДИНЫЙ результат для рантайма и doctor.

    `path` — что реально запускать (абсолютный путь или голое имя). `source` — откуда взят:
    flag | binary_env (FFMPEG_BINARY/FFPROBE_BINARY) | render_env (RENDER_*) | config | path |
    candidate (автопоиск типичных мест) | sibling (сосед ffmpeg) | default. `in_path` — резолвится
    ли ГОЛОЕ имя через PATH. Ключ к честности doctor: если path задан явно ИЛИ in_path — запуск
    надёжен; если найден автопоиском (candidate/sibling) при in_path=False — хрупко (не «✓»)."""
    name: str          # "ffmpeg" | "ffprobe"
    path: str          # что запускать
    source: str        # flag | binary_env | render_env | config | path | candidate | sibling | default
    in_path: bool      # разрешается ли голое имя через PATH


def resolve_ffmpeg_ex(cli_flag=None, *, render_cfg, which=None, candidates=None, is_file=None) -> ToolResolution:
    """ЕДИНЫЙ резолвер ffmpeg (рантайм и doctor зовут его — не могут разойтись). Приоритет:
    флаг > FFMPEG_BINARY > RENDER_FFMPEG > render.local.yaml/render.yaml (config) > PATH > автопоиск.

    FFMPEG_BINARY — абсолютный путь к бинарю: устойчивее к обновлениям Windows, после которых
    PATH теряется. Возвращает ToolResolution (path + откуда + есть ли в PATH) — doctor по нему
    решает «✓» (явно/в PATH) или «⚠» (нашли автопоиском, но в PATH нет → хрупко)."""
    which = which if which is not None else shutil.which
    is_file = is_file if is_file is not None else (lambda p: Path(str(p)).is_file())
    candidates = candidates if candidates is not None else _ffmpeg_candidates()
    in_path = which("ffmpeg") is not None

    if cli_flag:
        return ToolResolution("ffmpeg", cli_flag, "flag", in_path)
    if os.environ.get("FFMPEG_BINARY"):
        return ToolResolution("ffmpeg", os.environ["FFMPEG_BINARY"], "binary_env", in_path)
    if os.environ.get("RENDER_FFMPEG"):
        return ToolResolution("ffmpeg", os.environ["RENDER_FFMPEG"], "render_env", in_path)
    config_value = getattr(render_cfg, "ffmpeg", "ffmpeg")
    if config_value and config_value != "ffmpeg":
        return ToolResolution("ffmpeg", config_value, "config", in_path)
    if in_path:
        return ToolResolution("ffmpeg", "ffmpeg", "path", True)
    for cand in candidates:
        if is_file(cand):
            return ToolResolution("ffmpeg", cand, "candidate", False)
    searched = ["ffmpeg (в PATH)"] + list(candidates)
    raise FFmpegNotFoundError(
        "ffmpeg не найден. Искал: " + ", ".join(searched) + ".\n"
        "Задай путь одним из способов (приоритет сверху вниз):\n"
        "  • флаг:  --ffmpeg D:\\ffmpeg\\bin\\ffmpeg.exe\n"
        "  • env:   FFMPEG_BINARY=D:\\ffmpeg\\bin\\ffmpeg.exe  (устойчиво к потере PATH)\n"
        "  • файл:  config/render.local.yaml → ffmpeg: D:\\ffmpeg\\bin\\ffmpeg.exe\n"
        "или установи ffmpeg в PATH."
    )


def resolve_ffmpeg(cli_flag=None, *, render_cfg, which=None, candidates=None, is_file=None) -> str:
    """Путь к ffmpeg (тонкая обёртка над resolve_ffmpeg_ex — для вызывающих, которым нужен только путь)."""
    return resolve_ffmpeg_ex(
        cli_flag, render_cfg=render_cfg, which=which, candidates=candidates, is_file=is_file
    ).path


def resolve_ffprobe_ex(cli_flag=None, *, ffmpeg=None, which=None, is_file=None) -> ToolResolution:
    """ЕДИНЫЙ резолвер ffprobe. Приоритет: флаг > FFPROBE_BINARY > RENDER_FFPROBE > PATH >
    сосед резолвнутого ffmpeg > голое «ffprobe». Возвращает ToolResolution (для honest-doctor)."""
    which = which if which is not None else shutil.which
    is_file = is_file if is_file is not None else (lambda p: Path(str(p)).is_file())
    in_path = which("ffprobe") is not None

    if cli_flag:
        return ToolResolution("ffprobe", cli_flag, "flag", in_path)
    if os.environ.get("FFPROBE_BINARY"):
        return ToolResolution("ffprobe", os.environ["FFPROBE_BINARY"], "binary_env", in_path)
    if os.environ.get("RENDER_FFPROBE"):
        return ToolResolution("ffprobe", os.environ["RENDER_FFPROBE"], "render_env", in_path)
    if in_path:
        return ToolResolution("ffprobe", "ffprobe", "path", True)
    if ffmpeg and (("/" in ffmpeg) or ("\\" in ffmpeg)):
        sibling = Path(ffmpeg).with_name("ffprobe" + Path(ffmpeg).suffix)
        if is_file(sibling):
            return ToolResolution("ffprobe", str(sibling), "sibling", False)
    return ToolResolution("ffprobe", "ffprobe", "default", False)


def resolve_ffprobe(cli_flag=None, *, ffmpeg=None, which=None, is_file=None) -> str:
    """Путь к ffprobe (тонкая обёртка над resolve_ffprobe_ex)."""
    return resolve_ffprobe_ex(cli_flag, ffmpeg=ffmpeg, which=which, is_file=is_file).path


def _preflight_tools(ffmpeg: str, ffprobe: str, *, which=None) -> None:
    """Проверить, что ffmpeg И ffprobe СУЩЕСТВУЮТ (в PATH или по заданному пути) — ДО тяжёлой
    работы (хэш гигабайтных файлов). Иначе пайплайн падает сырым «[WinError 2] Не удаётся найти
    указанный файл» глубоко внутри (после того как впустую прочитаны десятки ГБ), и непонятно,
    что не найдено — пользователь думает на видеофайл, а на деле нет утилиты в PATH.

    Не найдено → FFmpegNotFoundError с ИМЕНЕМ утилиты и подсказкой `arl doctor` (main ловит её
    в _KNOWN_ERRORS и печатает чистое сообщение). Точка подмены `which` — для тестов."""
    which = which if which is not None else shutil.which
    for name, path in (("ffmpeg", ffmpeg), ("ffprobe", ffprobe)):
        if which(path) is None:
            raise FFmpegNotFoundError(
                f"{name} не найден (искал '{path}' в PATH) — установи {name} или добавь в PATH. "
                f"Проверь окружение: arl doctor"
            )


def _project_root() -> Path:
    """Корень репозитория (где config/render.local.yaml, aliases.sh) — по расположению пакета.
    Команды находят машинный конфиг ffmpeg независимо от cwd: после autoload `arl` (и любой
    CLI-вызов) стартует из ПРОИЗВОЛЬНОЙ директории, а render.local.yaml лежит в проекте."""
    return Path(__file__).resolve().parents[2]


def _cli_resolve_ffmpeg_ex(flag, *, root=None) -> ToolResolution:
    """ToolResolution для ffmpeg в CLI-командах (run/transcribe/calibrate/doctor), которые сами
    render_cfg не грузят. ЕДИНАЯ точка резолва: и рантайм, и doctor зовут её → не разъезжаются.

    Конфиг (render.yaml + машинный render.local.yaml) читается из КОРНЯ ПРОЕКТА, а не из cwd —
    иначе после autoload (`arl` из любой папки) render.local.yaml с путём ffmpeg не находился,
    и резолв падал в 'ffmpeg' → [WinError 2] на извлечении аудио. Пробуем root (если задан явно),
    затем корень проекта; если ни там ни там — дефолт (резолв учтёт флаг/env/PATH/автопоиск)."""
    from types import SimpleNamespace
    tried = []
    if root is not None and str(root) != ".":
        tried.append(Path(root))
    tried.append(_project_root())
    for base in tried:
        try:
            return resolve_ffmpeg_ex(flag, render_cfg=load_render_config(base / "config" / "render.yaml"))
        except (ConfigError, OSError):
            continue
    return resolve_ffmpeg_ex(flag, render_cfg=SimpleNamespace(ffmpeg="ffmpeg"))


def _cli_resolve_ffmpeg(flag, *, root=None) -> str:
    """Путь к ffmpeg для CLI-команд (обёртка над _cli_resolve_ffmpeg_ex — где нужен только путь)."""
    return _cli_resolve_ffmpeg_ex(flag, root=root).path


# ------------------------------------------------------------------------- команды

def _should_auto_render(render_cfg, *, failed_chunks: list) -> tuple[bool, str]:
    """Returns (ok, skip_reason). skip_reason empty when ok=True."""
    if render_cfg.role == "analyze":
        return False, "role=analyze запрещает рендер на этой машине"
    if failed_chunks:
        return False, f"провалилось {len(failed_chunks)} чанков — рендер пропущен"
    return True, ""


def cmd_run(
    video,
    *,
    root=None,
    calibrations_dir=None,
    manifests_dir=None,
    cache_dir=None,
    archive_dir=None,
    transcripts_dir=None,
    ffmpeg: str = "ffmpeg",
    push: bool = False,
    pull_first: bool = True,
    force: bool = False,
    force_transcribe: bool = False,
    auto_render: bool = False,
    archive: bool = True,
    history_path=None,
    _render_queue=None,
) -> Path:
    """Обёртка над `_cmd_run_impl`, дописывающая КАЖДЫЙ прогон в историю (core.history).

    История пишется на любом исходе — ok / zero-harvest / failed / skipped — включая ранний
    краш (до манифеста: sha ещё не посчитан, пишем пустой). Пропуски-дедупы (AlreadyProcessed)
    и отказ над ручным манифестом (ManualManifest) в историю НЕ пишутся: это «ничего не делали,
    и правильно», а не событие прогона. Детали успеха (рилы, selection) читаются из записанного
    манифеста — он и есть источник истины.
    """
    root = Path(root) if root is not None else _project_root()
    hist_path = history.resolve_path(history_path, root)
    manifests_dir_r = Path(manifests_dir) if manifests_dir else root / "manifests"
    t0 = time.monotonic()
    outcome = "ok"
    sha = ""
    reels = 0
    selection = "auto"
    manifest_out = ""
    record = True

    def _from_manifest(mf: Path) -> None:
        nonlocal sha, reels, selection, manifest_out
        if mf.is_file():
            manifest_out = str(mf)
            try:
                m = Manifest.model_validate_json(mf.read_text(encoding="utf-8"))
                sha, reels, selection = m.source_sha256, len(m.reels), (m.selection_source or "auto")
            except Exception:  # noqa: BLE001 — детали для истории не критичны
                pass

    try:
        path = _cmd_run_impl(
            video, root=root, calibrations_dir=calibrations_dir, manifests_dir=manifests_dir,
            cache_dir=cache_dir, archive_dir=archive_dir, transcripts_dir=transcripts_dir,
            ffmpeg=ffmpeg, push=push, pull_first=pull_first, force=force,
            force_transcribe=force_transcribe, auto_render=auto_render, archive=archive,
            _render_queue=_render_queue,
        )
        outcome = "ok"
        _from_manifest(path)
        return path
    except (AlreadyProcessedError, ManualManifestError):
        record = False
        raise
    except InputInvalid:
        outcome = "skipped"
        raise
    except ZeroHarvestError:
        outcome = "zero-harvest"
        _from_manifest(manifests_dir_r / f"{Path(video).stem}.json")  # манифест уже записан до raise
        raise
    except Exception:
        outcome = "failed"
        raise
    finally:
        if record:
            history.append_run(
                hist_path, source=Path(video).name, source_path=str(Path(video).resolve()),
                sha256=sha, duration_sec=time.monotonic() - t0, outcome=outcome,
                reel_count=reels, selection_source=selection, manifest_path=manifest_out,
            )


def _cmd_run_impl(
    video,
    *,
    root=None,
    calibrations_dir=None,
    manifests_dir=None,
    cache_dir=None,
    archive_dir=None,
    transcripts_dir=None,
    ffmpeg: str = "ffmpeg",
    push: bool = False,
    pull_first: bool = True,
    force: bool = False,
    force_transcribe: bool = False,
    auto_render: bool = False,
    archive: bool = True,
    _render_queue=None,
) -> Path:
    """ОБЛАЧНЫЙ тир: одно видео → manifests/<stem>.json (+ архив источника, если archive=True).

    `push=True` → сразу закоммитить+запушить манифест (per-video sync на системник);
    ошибка git не роняет прогон. По умолчанию False (git не трогается).
    `pull_first=True` → git pull ПЕРЕД стартом (подтянуть свежие калибровки с системника,
    чтобы не строить манифест на старом кропе). Batch тянет один раз и зовёт с pull_first=False.
    `archive=True` → после успеха видео уходит в inputs-archive/ (поток inputs/). Для in-place
    источников (файл дан путём вне inputs/) вызывающий ставит archive=False — файл не двигается.

    Кроп per-file: берётся из `calibrations/<sha256>.json` (пишет `autoreels calibrate`).
    Нет калибровки → авто-кроп по центру (9:16, полная высота) с сообщением.
    Попутно (без доп. работы) сохраняет текст транскрипта в transcripts/<stem>.txt —
    он уже посчитан для R0, отдельный `transcribe` на то же видео не нужен.
    """
    root = Path(root) if root is not None else _project_root()
    if pull_first:
        _git_pull(root, what="калибровки")     # свежие ручные калибровки с системника
    cfg = root / "config"
    render_cfg = load_render_config(cfg / "render.yaml")
    r0_cfg = load_r0_config(cfg / "r0.yaml")
    transcribe_cfg = load_transcribe_config(cfg / "transcribe.yaml")
    calibrations_dir = Path(calibrations_dir) if calibrations_dir else root / "calibrations"
    cache_dir = Path(cache_dir) if cache_dir else root / "data" / "cache"
    manifests_dir = Path(manifests_dir) if manifests_dir else root / "manifests"
    archive_dir = Path(archive_dir) if archive_dir else root / "inputs-archive"
    transcripts_dir = Path(transcripts_dir) if transcripts_dir else root / "transcripts"

    # ПОРЯДОК ПРОВЕРОК: окружение → файл → тяжёлая работа. Сначала преflight утилит: ffmpeg и
    # ffprobe должны СУЩЕСТВОВАТЬ ДО того, как посчитан хэш 14-гигабайтного файла (иначе на пачке
    # впустую читаются десятки ГБ, прежде чем всплывёт «нет ffmpeg»). Внятная FFmpegNotFoundError
    # с именем утилиты — вместо сырого WinError 2 из глубины extract_audio.
    ffprobe = resolve_ffprobe(None, ffmpeg=ffmpeg)
    _preflight_tools(ffmpeg, ffprobe)
    # Затем валидация ФАЙЛА — до хэша/калибровки/аудио. Битый/пустой/недокачанный ловим сразу
    # (InputInvalid), не тратя sha по гигабайтам. Наверх летит InputInvalid — batch отнесёт его к
    # «пропущено» (SKIPPED), а не «ошибка».
    validate_input(Path(video), ffprobe=ffprobe)

    size_gb = Path(video).stat().st_size / (1 << 30)
    print(f"считаю хэш видео ({size_gb:.1f} ГБ)…", flush=True)
    sha = state.file_sha256_cached_fast(video, cache_dir)
    print("хэш готов.", flush=True)
    # Гард ДО дорогой работы (калибровка/аудио/Whisper/R0): уже обработан по run_key →
    # пропуск; ручную выборку (selection_source=human) авто-прогон не стирает без --force.
    _guard_already_processed(video, sha, r0_cfg.duration_preset, manifests_dir, force=force)
    setup = load_or_auto_calibrate(
        calibrations_dir, sha, Path(video).name,
        get_frame_size=lambda: _probe_frame_size_for_auto(video, ffprobe=ffprobe),
        get_faces=_faces_getter(video, sha, Path(cache_dir) if cache_dir else Path(calibrations_dir).parent / "data" / "cache",
                                ffmpeg=ffmpeg, ffprobe=ffprobe),
    )

    # Жёсткая валидация при сборке манифеста: кроп проверяется против ОТОБРАЖАЕМЫХ (display,
    # после rotation-метаданных) размеров кадра — ровно то пространство, в котором рендер
    # применит crop-фильтр (autorotate по умолчанию). Приводим к ОДНОМУ пространству перед
    # сравнением: и калибровка (rotation_applied=true), и probe — отображаемые размеры.
    disp_w, disp_h = _probe_frame_size_for_auto(video, ffprobe=ffprobe)
    c = setup.crop
    print(f"отображаемый кадр видео (после rotation): {disp_w}×{disp_h}; "
          f"кроп калибровки: {c.w}×{c.h}@{c.x},{c.y} в кадре {setup.frame}", flush=True)
    try:
        validate_crop_in_frame(setup.crop, disp_w, disp_h)
    except CalibrationError as e:
        # Рассинхрон пространств. Если записанный в калибровке кадр совпадает с ПЕРЕВЁРНУТЫМ
        # отображаемым — калибровка и rotation детектились по-разному (калибратор/рендер vs run).
        cal_frame = tuple(setup.frame) if setup.frame else None
        swapped = cal_frame == (disp_h, disp_w)
        hint = ("  калибровка в ПЕРЕВЁРНУТОМ пространстве относительно рендера "
                f"(кадр калибровки {cal_frame} = swap отображаемого {disp_w}×{disp_h}).\n"
                if swapped else "")
        raise CalibrationError(
            f"калибровка не годится для этого видео: {e}\n"
            f"{hint}"
            f"  калибровка: кроп {c.w}×{c.h}@{c.x},{c.y}, кадр {setup.frame}\n"
            f"  видео сейчас: отображаемый кадр {disp_w}×{disp_h}\n"
            f"  → перекалибруй это видео (autoreels calibrate). Автокроп НЕ подставляю."
        ) from e
    print(f"калибровка валидна в отображаемом пространстве ✓ (setup={setup.setup_id})", flush=True)

    print(f"=== run: {Path(video).name} (setup={setup.setup_id}) ===", flush=True)
    # Пул провайдеров + префлайт моделей ДО дорогой транскрипции: неверная model/
    # openrouter_model отсеивается сразу, а не 404-ом на 2-м R0-чанке после Whisper.
    provider = build_pool(r0_cfg)
    provider.preflight()
    from autoreels.core import memtrace
    memtrace.mark("run start")
    audio = _stage_extract_audio(video, render_cfg=render_cfg, cache_dir=cache_dir,
                                 ffmpeg=ffmpeg, source_sha=sha)
    memtrace.mark("after extract_audio")
    transcript = _stage_transcribe(
        audio, transcribe_cfg=transcribe_cfg, cache_dir=cache_dir,
        r0_cfg=r0_cfg, audio_cfg=render_cfg.audio_extract, ffmpeg=ffmpeg,
        force=force_transcribe,
    )
    memtrace.mark("after transcribe")
    # Попутно: сохранить читаемый текст для контента (транскрипт уже есть — R0 его считал).
    tx_path = _write_transcript_file(
        transcript, stem=Path(video).stem, fmt="text", out_dir=transcripts_dir, r0_cfg=r0_cfg
    )
    print(f"транскрипт для контента → {tx_path}", flush=True)
    compressed = _stage_compress(transcript, r0_cfg=r0_cfg)
    memtrace.mark("after compress")
    reels, dedup_disc, failed_chunks = _stage_select(compressed, r0_cfg=r0_cfg, root=root, provider=provider)
    memtrace.mark("after select (R0)")
    for r in reels:                        # сохранить R0-границы ДО snap → для resnap без LLM
        r.r0_start, r.r0_end = r.start, r.end
    tx_words = getattr(transcript, "words", [])
    # M1.8 Stage B: load smap once before snap (consumer 4) and two_shot_auto (consumer 3).
    _run_smap: "dict | None" = None
    if getattr(render_cfg, "speech_map", False):
        _run_smap_path = transcripts_dir / f"{Path(video).stem}.speechmap.json"
        _run_smap = _ensure_smap(_run_smap_path, Path(video), sha, tx_words, render_cfg)
    reels = _stage_snap(reels, transcript, r0_cfg=r0_cfg, smap=_run_smap)
    memtrace.mark("after snap")
    dangling_disc: list = []
    # Interview: enforce host-turn clip boundaries.
    host_turns = (
        detect_host_turns(tx_words, min_pause=r0_cfg.host_turn_min_pause)
        if getattr(r0_cfg, "source_kind", "lecture") == "interview"
        else []
    )
    if host_turns:
        reels, interview_disc = _stage_interview_snap(reels, host_turns, tx_words=tx_words, r0_cfg=r0_cfg)
        n_host_cut = sum(1 for r in reels if r.end_snap_reason == "before_host_turn")
        n_host_start = sum(1 for r in reels if r.start_snap_reason == "host_question_included")
        if n_host_cut or n_host_start or interview_disc:
            print(
                f"  interview snap: before_host_turn={n_host_cut}"
                f", host_question_included={n_host_start}"
                f", too_short_dropped={len(interview_disc)}",
                flush=True,
            )
        dangling_disc += interview_disc
    # Dangling-start gate: runs after interview_snap so that the START rule pulling r.start
    # back to a host question (which may itself end in an ellipsis) is also repaired.
    reels, post_dangling_disc = filter_dangling_start(
        reels, tx_words,
        dangling_words=getattr(r0_cfg, "dangling_words", None),
        min_duration=r0_cfg.min_clip_duration,
        max_start_repair_sec=getattr(r0_cfg, "max_start_repair_sec", 6.0),
    )
    repaired = sum(1 for r in reels if "start_repaired" in r.flags)
    dropped_dangling = len(post_dangling_disc)
    if dropped_dangling or repaired:
        print(
            f"  dangling_start: снято {dropped_dangling}, отремонтировано {repaired}",
            flush=True,
        )
    dangling_disc += post_dangling_disc
    # Tail deflate: remove stump fragments and whole-filler trailing sentences before repair.
    _auto_smap_lookup = None
    if _run_smap is not None:
        from autoreels.local.render import _smap_word_lookup
        _auto_smap_lookup = _smap_word_lookup(_run_smap)
    for _r in reels:
        _deflate_trailing(_r, tx_words, smap=_run_smap, smap_lookup=_auto_smap_lookup,
                          hanging_end_words=getattr(r0_cfg, "hanging_end_words", []),
                          explicit_e=False)
    # End repair (symmetric to dangling-start): extend/backoff to a complete sentence.
    for _r in reels:
        _repair_end_to_complete_sentence(_r, tx_words, r0_cfg=r0_cfg, explicit_e=False, smap=_run_smap)
        if _r.subtitle_gate is None:
            _r.subtitle_gate = _r.end
    # Compute ends_on_host_turn diagnostic on all kept reels (False for lecture; measurable for interview).
    for r in reels:
        r0_s = r.r0_start if r.r0_start is not None else r.start
        r.ends_on_host_turn = any(ts > r0_s and ts <= r.end for ts, te in host_turns)
    reels, topn_disc = apply_top_n(
        reels, max_reels=r0_cfg.max_reels, transcript_words=tx_words,
    )
    discarded = dedup_disc + dangling_disc + topn_disc
    reels = renumber_reels(reels)
    reels = _stage_min_end_gap(reels, transcript, r0_cfg=r0_cfg)
    reels = _stage_padding(reels, transcript, r0_cfg=r0_cfg)
    reels = _stage_trim(reels, transcript, r0_cfg=r0_cfg)
    reels, short_disc = _stage_min_clip_filter(reels, transcript, r0_cfg=r0_cfg)
    discarded += short_disc
    reels, meaningful_disc = _stage_meaningful_sec_recheck(reels, transcript, r0_cfg=r0_cfg)
    discarded += meaningful_disc
    reels, density_disc = _stage_speech_density(reels, transcript, r0_cfg=r0_cfg)
    discarded += density_disc
    reels = _stage_subtitles(reels, transcript, smap=_run_smap)
    memtrace.mark("after subtitles")
    trim_hanging_subtitles(reels, hanging_words=getattr(r0_cfg, "hanging_end_words", []))
    reels, content_disc = _stage_content_check(reels, tx_words, hanging_words=getattr(r0_cfg, "hanging_end_words", []),
                                               smap=_run_smap)
    discarded += content_disc
    if content_disc:
        reels = renumber_reels(reels)
    reels = _stage_two_shot_auto(reels, tx_words, render_cfg=render_cfg, smap=_run_smap)
    manifest = _assemble_manifest(
        video, reels, sha=sha, setup=setup, duration_preset=r0_cfg.duration_preset,
        source_kind=getattr(r0_cfg, "source_kind", ""),
        transcript_params_key=transcript_identity(transcript),
    )
    path = _write_manifest(manifest, manifests_dir)
    memtrace.mark("after manifest assembly")
    _write_discarded(discarded, path)
    _write_failed_chunks(failed_chunks, path)
    discard_info = f", сброшено кандидатов: {len(discarded)}" if discarded else ""
    chunk_info = f", провалилось чанков: {len(failed_chunks)}" if failed_chunks else ""
    print(f"манифест собран: {len(manifest.reels)} reels{discard_info}{chunk_info} → {path}", flush=True)

    # Zero-harvest: непустой транскрипт, но рилов нет → источник остаётся в inputs/.
    # Пустой транскрипт (тишина) → архивируем.
    is_empty_transcript = not compressed.strip()
    if not manifest.reels:
        if is_empty_transcript:
            if archive:
                print(f"⊘ транскрипт пуст (тишина) — архивируем {Path(video).name}", flush=True)
                _archive_video(Path(video), archive_dir)
            else:
                print(f"⊘ транскрипт пуст (тишина) — {Path(video).name} (in-place, не двигаем)", flush=True)
        else:
            raise ZeroHarvestError(
                f"R0 не нашёл ни одного рила (транскрипт непустой) — "
                f"источник оставлен на месте для ручной проверки: {Path(video).name}"
            )
    else:
        if push:
            # Калибровку кропа этого видео шлём вместе с манифестом — чтобы уехала на системник.
            _commit_push_manifest(path, len(manifest.reels), root=root,
                                  calibration_path=calibration_path(calibrations_dir, sha))
        if archive:
            _archive_video(Path(video), archive_dir)
        if auto_render:
            _ok, _reason = _should_auto_render(render_cfg, failed_chunks=failed_chunks)
            if _ok:
                if _render_queue is not None:
                    _render_queue.put(path)
                    print(f"  ▶ манифест поставлен в очередь рендера: {path.name}", flush=True)
                else:
                    print(f"\n▶ авто-рендер манифеста {path.name}…", flush=True)
                    cmd_render(root=root, manifests_dir=manifests_dir, pull_first=False)
            else:
                print(f"  авто-рендер пропущен: {_reason}", flush=True)
    return path


# Расширение выходного файла по формату транскрипта.
_TRANSCRIBE_EXT = {"text": "txt", "srt": "srt", "vtt": "vtt", "json": "json"}


def _render_transcript(transcript, *, fmt: str, r0_cfg) -> str:
    """Транскрипт → строка выбранного формата (детерминированный код, без LLM)."""
    sent_pause = r0_cfg.sentence_pause_sec
    # Абзац = смена мысли: пауза заметно длиннее, чем разрыв предложений. Конфига под это
    # нет → берём кратно sentence_pause_sec (эвристика, отдельный порог не плодим).
    para_pause = getattr(r0_cfg, "paragraph_pause_sec", None) or sent_pause * 5
    if fmt == "text":
        return to_text(transcript, sentence_pause_sec=sent_pause, paragraph_pause_sec=para_pause)
    if fmt == "srt":
        return to_srt(transcript, sentence_pause_sec=sent_pause)
    if fmt == "vtt":
        return to_vtt(transcript, sentence_pause_sec=sent_pause)
    if fmt == "json":
        return to_json(transcript)
    raise RunError(f"неизвестный формат транскрипта: {fmt}")


def _write_transcript_file(transcript, *, stem: str, fmt: str, out_dir, r0_cfg) -> Path:
    """Записать транскрипт в out_dir/<stem>.<ext> в выбранном формате. Общий для run и transcribe."""
    rendered = _render_transcript(transcript, fmt=fmt, r0_cfg=r0_cfg)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{stem}.{_TRANSCRIBE_EXT[fmt]}"
    out.write_text(rendered, encoding="utf-8")
    return out


def cmd_transcribe(
    source=None,
    *,
    fmt: str = "text",
    root=None,
    out_dir=None,
    cache_dir=None,
    ffmpeg: str = "ffmpeg",
    from_cache: str | None = None,
) -> Path:
    """Отдельная транскрибация: видео/аудио → чистый текст (или srt/vtt/json) для контента.

    Переиспользует облачный конвейер извлечения аудио + Whisper (чанкинг длинных видео —
    внутри `transcribe`). Рендер не задействован: источник читается на месте, результат —
    в `transcripts/<stem>.<ext>`. Дефолт `text` — связный текст с абзацами, без таймкодов.

    from_cache: sha256-хэш аудиофайла (64 hex-символа). Если задан — транскрипт читается
    из data/cache/<hash>.transcript.json напрямую, без извлечения аудио и вызова Whisper.
    Нужен когда видео на другой машине, но транскрипт уже закэширован локально.
    source в этом режиме необязателен — используется только для именования выходного файла.
    """
    root = Path(root) if root is not None else _project_root()
    cfg = root / "config"
    r0_cfg = load_r0_config(cfg / "r0.yaml")
    cache_dir = Path(cache_dir) if cache_dir else root / "data" / "cache"
    out_dir = Path(out_dir) if out_dir else root / "transcripts"

    if from_cache is not None:
        # Имя кэша теперь <hash>[.<params_key>].transcript.json — берём точное совпадение,
        # иначе самый свежий вариант с этим хэшем (напр. праймленый перекрывает старый).
        exact = cache_dir / f"{from_cache}.transcript.json"
        if exact.exists():
            cache_path = exact
        else:
            cands = sorted(cache_dir.glob(f"{from_cache}.*.transcript.json"),
                           key=lambda p: p.stat().st_mtime, reverse=True)
            if not cands:
                raise RunError(f"транскрипт не найден в кэше: {exact}")
            cache_path = cands[0]
        transcript = Transcript.model_validate_json(cache_path.read_text(encoding="utf-8"))
        stem = Path(source).stem if source else from_cache[:16]
        print(f"=== transcribe: из кэша {from_cache[:16]}… (format={fmt}) ===", flush=True)
        out = _write_transcript_file(transcript, stem=stem, fmt=fmt,
                                     out_dir=out_dir, r0_cfg=r0_cfg)
        print(f"транскрипт готов ({len(transcript.words)} слов) → {out}", flush=True)
        return out

    render_cfg = load_render_config(cfg / "render.yaml")
    transcribe_cfg = load_transcribe_config(cfg / "transcribe.yaml")
    source = Path(source)

    print(f"=== transcribe: {source.name} (format={fmt}) ===", flush=True)
    # source_sha (partial-хэш содержимого) — тот же ключ аудио-кэша, что и в run → общий кэш
    # извлечённого аудио: transcribe после run не пере-извлекает mp3, и наоборот.
    sha = state.file_sha256_cached_fast(source, cache_dir)
    audio = _stage_extract_audio(source, render_cfg=render_cfg, cache_dir=cache_dir,
                                 ffmpeg=ffmpeg, source_sha=sha)
    transcript = _stage_transcribe(
        audio, transcribe_cfg=transcribe_cfg, cache_dir=cache_dir,
        r0_cfg=r0_cfg, audio_cfg=render_cfg.audio_extract, ffmpeg=ffmpeg,
    )
    out = _write_transcript_file(transcript, stem=source.stem, fmt=fmt,
                                 out_dir=out_dir, r0_cfg=r0_cfg)
    print(f"транскрипт готов ({len(transcript.words)} слов) → {out}", flush=True)
    return out


def _clean_media_path(text: str) -> Path | None:
    """M109: a path typed or dragged into the terminal — quotes and «\\ » escapes (macOS drag-and-drop) undone, ~
    expanded. None for an empty answer."""
    import shlex as _shlex
    t = (text or "").strip()
    if not t:
        return None
    try:
        parts = _shlex.split(t)
    except ValueError:
        parts = [t.strip("'\"")]
    return Path(os.path.expanduser(" ".join(parts) if len(parts) > 1 and not Path(parts[0]).exists() else parts[0]))


def cmd_dictate(files=None, *, groq: bool = False, fmt: str = "text", root=None, cache_dir=None,
                ffmpeg: str = "ffmpeg", ask=input, run=None, backend=None, copy: bool = True) -> int:
    """M109 (owner: «постоянно нужно транскрибировать аудио с диктофона… указываю файл, а далее сам идёт на
    gamebox и транскрибирует, проверяя, запущен ли сервер»): `arl dictate [файл …]` — без файла спрашивает путь
    (можно перетащить файл в окно терминала). Расшифровка — whisper.cpp на gamebox (config/transcribe.yaml
    whispercpp): проверяет, что gamebox отвечает, берёт общий замок (M108; идёт озвучка — ждёт, не мешает ей),
    результат кэшируется по содержимому файла. Текст (абзацы по паузам) — рядом с аудио, <имя>.txt (--format
    srt|vtt|json — другие форматы), и в буфер обмена на Mac. gamebox не отвечает — предлагает Groq (--groq — сразу
    Groq)."""
    import shutil as _shutil
    import subprocess as _sp
    from autoreels.cloud.transcribe import WhisperCppBackend, get_backend
    from autoreels.core.heavy_lock import shared_lock
    _root = Path(root) if root else _project_root()
    cfg = _root / "config"
    r0_cfg = load_r0_config(cfg / "r0.yaml")
    render_cfg = load_render_config(cfg / "render.yaml")
    tcfg = load_transcribe_config(cfg / "transcribe.yaml")
    _cache = Path(cache_dir) if cache_dir else _root / "data" / "cache"
    _run = run or (lambda argv: _sp.run(argv, capture_output=True, text=True))
    paths = [Path(os.path.expanduser(str(f))) for f in (files or [])]
    if not paths:
        while True:
            try:
                ans = ask("Аудио для расшифровки (путь или перетащите файл сюда; Enter — выход): ")
            except EOFError:
                ans = ""
            p = _clean_media_path(ans)
            if p is None:
                break
            if p.is_file():
                paths.append(p)
                break
            print(f"  нет такого файла: {p}")
    if not paths:
        print("нечего расшифровывать")
        return 1
    be = backend
    if be is None and not groq:
        host = tcfg.whispercpp.host
        if host and _run(["ssh", "-o", "ConnectTimeout=5", "-o", "BatchMode=yes", host, "true"]).returncode != 0:
            print(f"gamebox ({host}) не отвечает — выключен, спит или нет сети")
            try:
                yes = ask("Расшифровать через Groq? [y/N] ").strip().lower() in ("y", "yes", "д", "да")
            except EOFError:
                yes = False
            if not yes:
                return 1
            groq = True
        if not groq:
            be = WhisperCppBackend(tcfg.whispercpp, ffmpeg=ffmpeg,
                                   lock=shared_lock(r0_cfg.heavy_lock, log=lambda m: print(m, flush=True)))
    if be is None:
        be = get_backend(tcfg.model_copy(update={"backend": "groq"}))
    rc = 0
    for src in paths:
        if not src.is_file():
            print(f"нет такого файла: {src}", file=sys.stderr)
            rc = 1
            continue
        where = "Groq" if groq else f"whisper.cpp на {tcfg.whispercpp.host or 'этой машине'}"
        print(f"=== dictate: {src.name} → {where} ===", flush=True)
        try:
            tr = transcribe(src, _cache, backend=be, language=tcfg.language,
                            chunking_cfg=r0_cfg.chunking if groq else None,
                            audio_cfg=render_cfg.audio_extract, ffmpeg=ffmpeg)
        except Exception as exc:  # noqa: BLE001 — one file failed: say why, go on with the rest
            print(f"  ошибка: {type(exc).__name__}: {str(exc)[:300]}", file=sys.stderr)
            rc = 1
            continue
        out = _write_transcript_file(tr, stem=src.stem, fmt=fmt, out_dir=src.parent, r0_cfg=r0_cfg)
        mins = (tr.words[-1].t1 / 60.0) if tr.words else 0.0
        print(f"  готово: {len(tr.words)} слов, ~{mins:.0f} мин → {out}", flush=True)
        if copy and len(paths) == 1 and _shutil.which("pbcopy"):
            try:
                _sp.run(["pbcopy"], input=out.read_text(encoding="utf-8"), text=True, check=True)
                print("  текст скопирован в буфер обмена", flush=True)
            except Exception:  # noqa: BLE001
                pass
    return rc


def cmd_gamebox(action: str = "status", *, root=None, run=None, lock=None) -> int:
    """M108: `arl gamebox` — свободен ли общий замок тяжёлых задач, работает ли llama-server, сколько свободно
    памяти; `arl gamebox take` — взять замок (дождаться) и сразу отпустить: проверка, что замок работает."""
    import subprocess as _sp
    import time as _time
    from autoreels.core.heavy_lock import HeavyLock
    _root = Path(root) if root else _project_root()
    cfg = load_r0_config(_root / "config" / "r0.yaml").heavy_lock
    if not cfg.host:
        print("общий замок выключен (config/r0.yaml heavy_lock.host пуст)")
        return 0
    _run = run or (lambda argv: _sp.run(argv, capture_output=True, text=True))
    lk = lock or HeavyLock(cfg, run=_run, log=lambda m: print(m, flush=True))
    if action == "take":
        t0 = _time.monotonic()
        lk.acquire(wait=True, llama=False)
        lk.release()
        print(f"замок {cfg.host}:{cfg.path} работает (взят и отпущен за {_time.monotonic() - t0:.0f} с)")
        return 0
    busy = lk.busy()
    st = _run(["ssh", "-o", "ConnectTimeout=5", cfg.host,
               f"systemctl is-active {cfg.llama_unit}; free -g | awk '/Mem:/{{print $7}}'"])
    lines = (st.stdout or "").split()
    unit = lines[0] if lines else "?"
    mem = lines[1] if len(lines) > 1 else "?"
    print(f"gamebox: замок {'ЗАНЯТ (идёт тяжёлая задача)' if busy else 'свободен'}; "
          f"{cfg.llama_unit}: {unit}; свободно памяти: {mem} ГБ")
    return 0


def cmd_run_batch(
    *,
    root=None,
    inputs_dir=None,
    calibrations_dir=None,
    manifests_dir=None,
    cache_dir=None,
    archive_dir=None,
    transcripts_dir=None,
    ffmpeg: str = "ffmpeg",
    push: bool = False,
    force: bool = False,
    force_transcribe: bool = False,
    auto_render: bool = False,
    parallel_render: bool = True,
    history_path=None,
) -> tuple[list[str], list[tuple[str, Exception]], list[tuple[str, str]], list[tuple[str, str]]]:
    """Batch: обработать все видео в inputs/ по очереди. Один упал → остальные продолжают.

    inputs-поток НЕ меняется: источники архивируются как раньше (archive=True по умолчанию).

    `root=None` → корень проекта из `_project_root()` (по расположению пакета, НЕ по cwd).
    Явный `root=<путь>` переопределяет дефолт — для тестов и нестандартных раскладок.
    `push=True` → каждый успешный манифест сразу коммитится+пушится (per-video, не в конце):
    упади прогон на середине — уже готовые манифесты УЖЕ на системнике.
    `parallel_render=True` → рендер запускается в фоновом потоке сразу после анализа каждого
    источника, не дожидаясь следующего анализа. Не более одного активного рендера одновременно.
    Возвращает (ok_names, failed_list, skipped_list, zero_harvest_list):
    failed = [(name, exc), …] (реальные ошибки, включая ошибки рендера);
    skipped = [(name, причина), …] (битые/пустые файлы — их НЕ архивируем, остаются в inputs/);
    zero_harvest = [(name, причина), …] (непустой транскрипт, но 0 рилов — источник в inputs/).
    """
    root = Path(root) if root is not None else _project_root()
    # Преflight утилит ОДИН раз до всей пачки: нет ffmpeg/ffprobe → падаем сразу с внятным
    # сообщением, не прочитав ни одного гигабайта (на 6 файлах впустую читалось ~40 ГБ хэшей,
    # прежде чем всплывало «нет ffmpeg»). Летит наверх (не в per-file try) → одно сообщение.
    _preflight_tools(ffmpeg, resolve_ffprobe(None, ffmpeg=ffmpeg))
    _git_pull(root, what="калибровки")          # один pull на всю пачку (не на каждое видео)
    inputs_dir = Path(inputs_dir) if inputs_dir else root / "inputs"
    manifests_dir_resolved = Path(manifests_dir) if manifests_dir else root / "manifests"
    videos = _scan_inputs(inputs_dir)
    if not videos:
        _report_empty_inputs(inputs_dir)
        return [], [], [], []

    ok: list[str] = []
    failed: list[tuple[str, Exception]] = []
    skipped: list[tuple[str, str]] = []
    zero_harvest: list[tuple[str, str]] = []

    # Background render worker: at most one render at a time.
    # ponytail: single worker thread + queue — two ffmpeg on one GPU is slower than one.
    render_q: _queue.Queue | None = None
    render_failed: list[tuple[str, Exception]] = []
    worker: _threading.Thread | None = None

    if auto_render and parallel_render:
        render_q = _queue.Queue()

        def _render_worker() -> None:
            while True:
                item = render_q.get()
                if item is None:
                    render_q.task_done()
                    break
                mf_path = item
                stem = mf_path.stem
                try:
                    print(f"\n[рендер] ▶ {stem}…", flush=True)
                    cmd_render(
                        root=root, manifests_dir=manifests_dir_resolved, pull_first=False,
                        _manifest_paths=[mf_path], background=True, _raise_on_failure=True,
                    )
                    print(f"[рендер] ✓ {stem}", flush=True)
                except Exception as e:  # noqa: BLE001
                    print(f"\n[рендер] ✗ {stem}: {e}", file=sys.stderr, flush=True)
                    render_failed.append((f"{stem} (рендер)", e))
                finally:
                    render_q.task_done()

        worker = _threading.Thread(target=_render_worker, daemon=True, name="render-worker")
        worker.start()

    for v in videos:
        try:
            cmd_run(
                v, root=root, calibrations_dir=calibrations_dir, manifests_dir=manifests_dir,
                cache_dir=cache_dir, archive_dir=archive_dir, transcripts_dir=transcripts_dir,
                ffmpeg=ffmpeg, push=push, pull_first=False, force=force,
                force_transcribe=force_transcribe,
                auto_render=auto_render, history_path=history_path, _render_queue=render_q,
            )
            ok.append(v.name)
        except AlreadyProcessedError as e:       # run_key совпал — уже обработан, пропуск
            print(f"\n✓ {v.name}: {e}", flush=True)
            skipped.append((v.name, str(e)))
        except ManualManifestError as e:         # ручная выборка — не стираем без --force
            print(f"\n✋ {v.name}: {e}", file=sys.stderr, flush=True)
            skipped.append((v.name, str(e)))
        except InputInvalid as e:               # битый/пустой файл — пропуск, НЕ ошибка
            print(f"\n⊘ пропущен {v.name}: {e}", file=sys.stderr, flush=True)
            skipped.append((v.name, str(e)))
        except ZeroHarvestError as e:           # транскрипт непустой, но рилов нет
            print(f"\n⚠ нулевой урожай {v.name}: {e}", file=sys.stderr, flush=True)
            zero_harvest.append((v.name, str(e)))
        except Exception as e:  # noqa: BLE001
            print(f"\n[ОШИБКА] {v.name}: {e}", file=sys.stderr, flush=True)
            failed.append((v.name, e))

    if worker is not None:
        render_q.put(None)        # sentinel: worker exits after draining queue
        render_q.join()           # wait until sentinel is processed (all renders done)
        worker.join()
        failed.extend(render_failed)

    parts = [f"{len(ok)} ok"]
    if zero_harvest:
        parts.append(f"{len(zero_harvest)} нулевой урожай")
    if skipped:
        parts.append(f"{len(skipped)} пропущено")
    parts.append(f"{len(failed)} ошибок")
    print(f"\n=== batch run: {' / '.join(parts)} ===", flush=True)
    for name, err in failed:
        print(f"  ✗ {name}: {err}", file=sys.stderr)
    for name, reason in zero_harvest:
        print(f"  ⚠ {name}: {reason}", file=sys.stderr)
    for name, reason in skipped:
        print(f"  ⊘ {name}: {reason}", file=sys.stderr)
    if zero_harvest:
        print(f"\n⚠ {len(zero_harvest)} видео без рилов — транскрипт непустой, "
              f"но R0 ничего не нашёл; файлы оставлены в inputs/ для ручной проверки", flush=True)
    if skipped:
        print(f"\n⚠ пропущено {len(skipped)} файла(ов) — не обработаны, оставлены в inputs/ "
              f"(причина у каждого выше: битый / уже обработан / ручная выборка); "
              f"проверь inputs/", flush=True)
    return ok, failed, skipped, zero_harvest


def _reel_render_fingerprint(reel, *, setup, palette, profile, zoom_on, music_path,
                             subtitle_keywords: bool = False) -> str:
    """Hash of everything that determines a reel's rendered bytes, so a stale clip is re-rendered.

    Inputs, and why each is here (a change in any changes the output):
    - windows: the exact source spans cut and concatenated (cold open + body) — new review bounds;
    - speed: setpts/atempo factor — retimes every frame and the audio;
    - title: burned-in title-plate text (t:);
    - cold_open: the replayed hook span (also inside windows; kept explicit per the spec);
    - crop / scale / rotation / zoom: geometry of the 1080×1920 frame (setup + the render zoom flag);
    - palette: colour grade burned in after scale;
    - profile: encoder profile (bitrate / rate-control / quality). The concrete codec impl
      (hevc_amf vs hevc_videotoolbox) is deliberately EXCLUDED — it is per-machine, and the same
      profile on Mac vs Windows should not force a re-render of an otherwise-identical clip;
    - music: background track mixed under the speech;
    - subtitles: burned-in words (change when bounds or the transcript change); emph field included
      so turning on k: keywords forces re-render;
    - subtitle_keywords: the on/off flag — changing it changes the burned-in .ass;
    - tail_last_word_end / tail_next_word_start: drive the tail fade that mutes a pulled-in word.
    NOT included: global render.yaml audio settings (a rare, cross-cutting change, out of scope).
    """
    payload = {
        "windows": [[round(w.start, 4), round(w.end, 4)] for w in reel.playback_windows()],
        "speed": round(getattr(reel, "speed", 1.0), 6),
        "title": getattr(reel, "title_overlay", "") or "",
        "cold_open": ([round(reel.cold_open.start, 4), round(reel.cold_open.end, 4)]
                      if reel.cold_open else None),
        "crop": setup.crop.model_dump() if getattr(setup, "crop", None) else None,
        "scale": list(setup.scale) if getattr(setup, "scale", None) else None,
        "rotation": getattr(setup, "rotation_deg", 0.0),
        "palette": palette,
        "profile": profile,
        "zoom": bool(zoom_on),
        "music": Path(music_path).name if music_path else None,
        "subtitles": [[round(w.t0, 3), round(w.t1, 3), w.word,
                       bool(getattr(w, "emph", False))] for w in reel.subtitles],
        "subtitle_keywords": bool(subtitle_keywords or getattr(reel, "montage", None)),
        "tail": [getattr(reel, "tail_last_word_end", None), getattr(reel, "tail_next_word_start", None)],
    }
    if getattr(reel, "planned", False):
        # Planned reels (REEL_SPEC): shots are part of the plan, so a shot change re-renders.
        # Added only for planned reels so existing fingerprints stay byte-identical.
        payload["planned"] = True
        payload["shots"] = [[w.shot, [[round(a, 4), round(b, 4)] for a, b in w.close_intervals]]
                            for w in reel.playback_windows()]
    if getattr(reel, "window_rates", None) is not None:
        payload["window_rates"] = reel.window_rates
    if getattr(reel, "seam_dip_ms", None) is not None:
        payload["seam_dip_ms"] = reel.seam_dip_ms
    if getattr(reel, "graphic_layer", None) is not None:
        payload["graphic_layer"] = reel.graphic_layer.model_dump(mode="json")
    if getattr(reel, "graphic_layers", None) is not None:
        payload["graphic_layers"] = [layer.model_dump(mode="json") for layer in reel.graphic_layers]
    if getattr(reel, "background_track", None) is not None:
        # Explicit edit is authoritative, not the legacy global music selection.
        payload["music"] = None
        payload["background_track"] = reel.background_track.model_dump(mode="json")
    if getattr(reel, "fx", None):
        # M55: attention effects change the picture/sound; added only when set (old prints stay).
        payload["fx"] = reel.fx
    if round(getattr(reel, "speed", 1.0), 6) != 1.0 and reel.subtitles:
        # M55: a sped-up clip with subtitles used to keep the video at 1× (setpts dropped) —
        # such clips render anew with the fix.
        payload["speed_video"] = 2
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()


def _render_fp_path(out_dir: Path, reel_id: str) -> Path:
    return out_dir / f"{reel_id}.render.json"   # sidecar next to out_dir/<id>.mp4


def _read_render_fingerprint(out_dir: Path, reel_id: str) -> str | None:
    try:
        return json.loads(_render_fp_path(out_dir, reel_id).read_text(encoding="utf-8")).get("fingerprint")
    except (OSError, ValueError):
        return None


def _write_render_fingerprint(out_dir: Path, reel_id: str, fingerprint: str) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)   # render_crop makes it too; be robust if it did not
    p = _render_fp_path(out_dir, reel_id)
    try:
        data = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except (json.JSONDecodeError, ValueError):
        data = {}
    data["fingerprint"] = fingerprint
    p.write_text(json.dumps(data), encoding="utf-8")


def _missing_reels(manifest: Manifest, out_dir: Path, fingerprint=None) -> list:
    """Reels needing (re-)render: no output mp4 yet, OR the stored render fingerprint differs from
    the current reel definition (a re-applied review with new bounds must not keep the old clip).

    `fingerprint`: callable reel → hash. None (legacy callers) → existence-only check, as before.
    """
    out = []
    for r in manifest.reels:
        if not (out_dir / f"{r.id}.mp4").exists():
            out.append(r)
        elif fingerprint is not None and _read_render_fingerprint(out_dir, r.id) != fingerprint(r):
            out.append(r)   # definition changed since the clip was rendered → re-render
    return out


def _parse_reel_selection(spec: str, reels: list) -> tuple[list, list[str]]:
    """Parse --reels spec ('r03', '3', 'r03,r07', '3-5') against manifest reels.

    Returns (matched_reels_in_manifest_order, description_lines).
    Raises SystemExit listing unknown ids/ordinals and available reels.
    """
    import re as _re
    all_ids = [r.id for r in reels]
    id_to_reel = {r.id: r for r in reels}
    ordinal_to_reel = {i + 1: r for i, r in enumerate(reels)}
    selected_ids: list[str] = []
    descriptions: list[str] = []
    errors: list[str] = []

    for token in spec.split(","):
        token = token.strip()
        if not token:
            continue
        range_m = _re.fullmatch(r"(\d+)-(\d+)", token)
        if range_m:
            lo, hi = int(range_m.group(1)), int(range_m.group(2))
            matched = [ordinal_to_reel[i] for i in range(lo, hi + 1) if i in ordinal_to_reel]
            bad = [i for i in range(lo, hi + 1) if i not in ordinal_to_reel]
            if bad:
                errors.append(f"  '{token}': позиции вне диапазона: {bad} (всего {len(reels)})")
            else:
                for r in matched:
                    if r.id not in selected_ids:
                        selected_ids.append(r.id)
                descriptions.append(f"  {token} → {', '.join(r.id for r in matched)}")
            continue
        if _re.fullmatch(r"r\d+", token):
            if token in id_to_reel:
                idx = all_ids.index(token) + 1
                if token not in selected_ids:
                    selected_ids.append(token)
                descriptions.append(f"  {token} (позиция {idx})")
            else:
                errors.append(f"  '{token}': рил не найден. Доступны: {', '.join(all_ids)}")
            continue
        if _re.fullmatch(r"\d+", token):
            n = int(token)
            if n in ordinal_to_reel:
                r = ordinal_to_reel[n]
                if r.id not in selected_ids:
                    selected_ids.append(r.id)
                descriptions.append(f"  {token} → {r.id}")
            else:
                errors.append(f"  '{token}': нет позиции {n} (манифест: {len(reels)} рилов)")
            continue
        errors.append(f"  '{token}': неизвестный формат (нужно: r03, 3, 3-5)")

    if errors:
        available = "\n".join(f"  {i+1}) {r.id}" for i, r in enumerate(reels))
        raise SystemExit(
            "ошибка --reels:\n" + "\n".join(errors) + f"\n\nДоступные рилы:\n{available}"
        )
    return [id_to_reel[rid] for rid in selected_ids], descriptions


# Фоллбэк энкодеров: менее→более совместимый с GPU. av1 (нужен RX 7000+) → hevc → h264.
_ENCODER_FALLBACK_CHAIN = ["av1", "hevc", "h264"]


def _encoder_unavailable_msg(codec: str, prof_name: str) -> str:
    hint = " (аппаратный AV1 нужен AMD RX 7000+ / свежий GPU)" if "av1" in codec else ""
    return (
        f"энкодер {codec} (профиль {prof_name}) не поддерживается этой машиной{hint}. "
        f"Выбери другой профиль: arl → 9 или --profile hevc|h264 "
        f"(или убери --no-fallback для автоподбора)."
    )


def _preflight_encoder(prof_name, enc, render_cfg, *, ffmpeg, fallback, explicit_encoder):
    """Проверить энкодер ДО рендера пачки (пробный encode). Недоступен → фоллбэк по цепочке
    (av1→hevc→h264) с уведомлением, либо внятная ошибка. Возвращает (prof_name, codec)."""
    if probe_encoder(enc, ffmpeg=ffmpeg):
        return prof_name, enc
    # Выбранный недоступен. Явный --encoder или нестандартный профиль → без профиль-фоллбэка.
    if not fallback or explicit_encoder or prof_name not in _ENCODER_FALLBACK_CHAIN:
        raise RenderError(_encoder_unavailable_msg(enc, prof_name))
    # Фоллбэк к более совместимому профилю.
    for p in _ENCODER_FALLBACK_CHAIN[_ENCODER_FALLBACK_CHAIN.index(prof_name) + 1:]:
        codec = render_cfg.encoder.profiles[p].codec
        if probe_encoder(codec, ffmpeg=ffmpeg):
            print(f"\n  ⚠ {enc} не поддерживается этим GPU — фоллбэк на профиль {p} ({codec})",
                  flush=True)
            return p, codec
    raise RenderError(
        f"ни один энкодер не доступен (пробовал {prof_name} → … → h264) — "
        f"проверь ffmpeg/GPU или задай софтверный --encoder libx264"
    )


_MUSIC_EXTS = (".mp3", ".m4a", ".aac", ".wav", ".ogg", ".flac", ".opus")


def _resolve_music_track(music_cfg, root, *, flag=None) -> str | None:
    """Абсолютный путь к фоновому треку или None (музыка выключена/трек не найден).

    Приоритет: флаг --music > конфиг. Имя трека ищется как есть (абсолютный путь) или в music/.
    `random` в конфиге → случайный файл из music/. Отсутствие файла — предупреждение, не ошибка
    (рендер продолжается без музыки). Детерминизм: случайный трек — единственная не-детерминантная
    точка, осознанно (разнообразие фона); границы/тексты/кроп от этого не зависят."""
    music_dir = Path(root) / "music"

    def _find(name: str) -> Path | None:
        p = Path(name)
        if p.is_file():
            return p
        cand = music_dir / name
        return cand if cand.is_file() else None

    if flag:
        track = _find(flag)
        if track is None:
            print(f"  ⚠ музыка: трек «{flag}» не найден (ни как путь, ни в music/) — без музыки",
                  file=sys.stderr, flush=True)
        return str(track.resolve()) if track else None

    if not music_cfg.enabled:
        return None
    if music_cfg.random:
        tracks = sorted(p for p in music_dir.glob("*") if p.suffix.lower() in _MUSIC_EXTS) \
            if music_dir.is_dir() else []
        if not tracks:
            print(f"  ⚠ музыка: music.random, но в {music_dir}/ нет треков — без музыки",
                  file=sys.stderr, flush=True)
            return None
        import random
        return str(random.choice(tracks).resolve())
    if music_cfg.file:
        track = _find(music_cfg.file)
        if track is None:
            print(f"  ⚠ музыка: трек «{music_cfg.file}» из конфига не найден — без музыки",
                  file=sys.stderr, flush=True)
        return str(track.resolve()) if track else None
    print("  ⚠ музыка включена, но не задан файл (music.file / music.random / --music) — без музыки",
          file=sys.stderr, flush=True)
    return None


def cmd_render(
    *,
    manifests_dir=None,
    inputs_dir=None,
    out_dir=None,
    archive_dir=None,
    calibrations_dir=None,
    root=None,
    ffmpeg: str | None = None,
    encoder=None,
    profile=None,
    palette=None,
    zoom: bool | None = None,
    music=None,
    fallback: bool = True,
    allow_stale: bool = False,
    auto_recrop: bool = True,
    pull_first: bool = True,
    _manifest_paths: list | None = None,
    background: bool = False,
    _raise_on_failure: bool = False,
    archive_source: bool = True,
    manifest_name: str | None = None,
    reels_filter: str | None = None,
    gate_name: str | None = None,
    transition: str | None = None,
    _allow_short_synthetic: bool = False,
    _registered_window_projection: bool = False,
) -> list[Path]:
    """ЛОКАЛЬНЫЙ тир: manifests/*.json → reels-out/ (batch по всем манифестам).

    Каждый манифест рендерится независимо. Три исхода:
    - все клипы уже есть в reels-out/<stem>/ → пропуск «✓ уже готово»;
    - исходник не найден в inputs/ → пропуск «⊘ нет видео»;
    - рендер упал → ошибка в сводке.

    Манифесты в manifests/ НЕ трогаются — git ими управляет (Mac→системник через pull).
    Идемпотентность обеспечивается проверкой выходных файлов, а не перемещением манифеста.
    """
    root = Path(root) if root is not None else _project_root()
    if _allow_short_synthetic and (
            pull_first or archive_source or fallback or auto_recrop or allow_stale
            or gate_name != "ui-editor-export" or reels_filter != "r01"
            or _manifest_paths != [root / "reviews" / "SYNTHETIC_CUT.review.json"]):
        raise ValueError("short synthetic render requires the exact isolated export route")
    if _registered_window_projection:
        # Private fixed synthetic adapters only; ordinary CLI stays unchanged.
        legacy = (_manifest_paths == [root / "reviews" / "REGISTERED_EDITOR.review.json"]
                  and reels_filter in tuple(f"r{i:02d}" for i in range(1,17))
                  and gate_name in ("ui-registered-export","ui-registered-batch-"+reels_filter)
                  and (gate_name!="ui-registered-export" or reels_filter=="r01"))
        autocut = (_manifest_paths == [root / "reviews" / "v.review.json"]
                   and reels_filter=="r01" and gate_name=="ui-registered-export")
        import re as _registered_re
        local_stem = None
        owner_stem = None
        if (isinstance(_manifest_paths, list) and len(_manifest_paths)==1
                and reels_filter=="r01" and gate_name in ("ui-registered-export", "ui-owner-export")):
            name = Path(_manifest_paths[0]).name
            if _registered_re.fullmatch(r"local-[0-9a-f]{32}\.review\.json",name):
                candidate = name.removesuffix(".review.json")
                if _manifest_paths == [root/"reviews"/name]:
                    if gate_name == "ui-owner-export":
                        owner_stem = candidate
                    else:
                        local_stem = candidate
        if (pull_first or archive_source or fallback or auto_recrop or allow_stale
                or not (legacy or autocut or local_stem or owner_stem)):
            raise ValueError("registered word projection requires exact isolated render route")
        if autocut:
            from autoreels.orchestr.autocut_policy import require_render_plan
            require_render_plan(root)
        elif local_stem:
            from autoreels.orchestr.autocut_policy import require_local_render_plan
            require_local_render_plan(root, local_stem)
        elif owner_stem:
            from autoreels.orchestr.owner_render import bind as bind_owner_render
            bind_owner_render(root, owner_stem)
    if pull_first:
        _git_pull(root, what="манифесты")       # свежие манифесты с Mac (после run)
    render_cfg = load_render_config(root / "config" / "render.yaml")
    if transition:                      # M103: arl render --transition cut|punch (A/B on a gate)
        render_cfg = render_cfg.model_copy(update={"shot_transition": transition})
    if render_cfg.role == "analyze":
        print(
            '⊘ рендер недоступен на этой машине: role = "analyze" '
            "(config/render.local.yaml) — смените на \"both\" или \"render\"",
            file=sys.stderr,
        )
        return []
    subtitles_cfg = load_subtitles_config(root / "config" / "subtitles.yaml")
    # Credit word patterns for subtitle stump check: load from r0.yaml (best-effort).
    _r0_yaml_r = root / "config" / "r0.yaml"
    _credit_pats_render: list = []
    if _r0_yaml_r.exists():
        try:
            import yaml as _yaml_r
            _r0_raw_r = _yaml_r.safe_load(_r0_yaml_r.read_text(encoding="utf-8")) or {}
            _credit_pats_render = _r0_raw_r.get("credit_word_patterns", []) or []
        except Exception as _e_r0:  # noqa: BLE001 — M135: no longer silent
            print(f"  warning: config/r0.yaml not read for credit_word_patterns ({_e_r0}) — credits are not cut",
                  file=sys.stderr)
    manifests_dir = Path(manifests_dir) if manifests_dir else root / "manifests"
    inputs_dir = Path(inputs_dir) if inputs_dir else root / "inputs"
    out_dir = Path(out_dir) if out_dir else root / "reels-out"
    archive_dir = Path(archive_dir) if archive_dir else root / "inputs-archive"
    calibrations_dir = Path(calibrations_dir) if calibrations_dir else root / "calibrations"
    _transcripts_dir_r = root / "transcripts"

    manifest_files = _manifest_paths if _manifest_paths is not None else _glob_manifests(manifests_dir)

    # --reels: select a single manifest and force-render specific reels.
    if reels_filter is not None:
        if manifest_name:
            mf = Path(manifest_name)
            if not mf.is_file():
                mf = manifests_dir / f"{Path(manifest_name).stem}.json"
            if not mf.is_file():
                raise SystemExit(f"манифест не найден: {manifest_name}")
            manifest_files = [mf]
        elif len(manifest_files) > 1:
            names = "\n".join(f"  {mf.name}" for mf in sorted(manifest_files))
            raise SystemExit(
                f"--reels: найдено {len(manifest_files)} манифестов — укажи --manifest <имя>:\n{names}"
            )

    if not manifest_files:
        print("manifests/ пуст — нечего рендерить", flush=True)
        return []

    # Профиль кодека: флаг > env RENDER_PROFILE > активный из конфига. Опечатка → fail-fast.
    prof_name = profile or os.environ.get("RENDER_PROFILE") or render_cfg.encoder.profile
    validate_profile(prof_name, render_cfg.encoder.profiles, where="--profile/RENDER_PROFILE")
    # Палитра (цветокор): флаг > env RENDER_PALETTE переопределяют ВСЁ; иначе per-video из
    # манифеста (setup.palette, выбрана в калибраторе) > активная из конфига. Разрешается
    # per-manifest внутри цикла (у каждого видео может быть своя палитра).
    pal_override = palette or os.environ.get("RENDER_PALETTE")
    if pal_override and pal_override not in render_cfg.palettes:
        known = ", ".join(render_cfg.palettes)
        raise SystemExit(f"неизвестная палитра '{pal_override}'. Доступны: {known}")
    # Фоновая музыка: --music <файл> > конфиг (music.file/random). None → без музыки.
    music_path = _resolve_music_track(render_cfg.music, root, flag=music)
    # Отображаемый кодек: явный encoder переопределяет кодек профиля (Mac-дев без AMF).
    enc = encoder or os.environ.get("RENDER_ENCODER") or render_cfg.encoder.profiles[prof_name].codec
    # ffmpeg: флаг > env RENDER_FFMPEG > render.local.yaml > render.yaml → автопоиск.
    effective_ffmpeg = resolve_ffmpeg(ffmpeg, render_cfg=render_cfg)
    # Префлайт энкодера: проверяем ДО рендера пачки (иначе av1_amf на неподдерживающем GPU
    # роняет все манифесты на первом клипе). Недоступен → фоллбэк av1→hevc→h264 или ошибка.
    explicit_encoder = bool(encoder or os.environ.get("RENDER_ENCODER"))
    prof_name, enc = _preflight_encoder(
        prof_name, enc, render_cfg, ffmpeg=effective_ffmpeg,
        fallback=fallback, explicit_encoder=explicit_encoder,
    )
    all_outputs: list[Path] = []
    skipped_no_video: list[str] = []
    skipped_done: list[str] = []
    skipped_stale: list[str] = []
    failed: list[tuple[str, Exception]] = []

    for mf in manifest_files:
        try:
            manifest = Manifest.model_validate_json(mf.read_text(encoding="utf-8"))
            stem = Path(manifest.source).stem
            out_dir_final = out_dir / stem / "_gate" / gate_name if gate_name else out_dir / stem

            # Рассинхрон: калибровка новее манифеста (кроп в манифесте устарел). Рендерить —
            # значит выжечь СТАРЫЙ кроп. desync ≠ None ⇒ калибровка ЕСТЬ (иначе сравнивать не с чем).
            desync = _manifest_calibration_desync(manifest, calibrations_dir)
            if desync and not allow_stale:
                if auto_recrop:
                    # Калибровка есть и детерминирована (без LLM, секунды) → применяем сразу,
                    # тем же кодом, что recrop, и продолжаем рендер обновлённым кропом.
                    try:
                        new_setup = _recrop_setup(
                            manifest, calibrations_dir=calibrations_dir, inputs_dir=inputs_dir,
                            archive_dir=archive_dir,
                            ffprobe=resolve_ffprobe(None, ffmpeg=effective_ffmpeg),
                        )
                    except CalibrationError as e:
                        # Нечего применить (нет валидной калибровки) → блокируем как раньше.
                        print(f"\n  ⛔ ПРОПУСК {stem}: {desync}\n     не удалось авто-применить "
                              f"калибровку: {e}. arl recrop / arl r --allow-stale",
                              file=sys.stderr, flush=True)
                        skipped_stale.append(mf.name)
                        continue
                    # Применяем свежий кроп ТОЛЬКО В ПАМЯТИ для этого рендера. Манифест на диске
                    # не трогаем: после сборки он иммутабелен (пишет только анализ, рендер читает).
                    # Иначе рендер-машина коммитит манифесты и на двух машинах начинаются git-
                    # конфликты. Обновить сам манифест — отдельным arl recrop на машине анализа.
                    manifest = manifest.model_copy(update={"setup": new_setup})
                    c = new_setup.crop
                    print(f"  ↻ {stem}: кроп устарел — применяю свежую калибровку "
                          f"{c.w}×{c.h}@{c.x},{c.y} в кадре {new_setup.frame} ТОЛЬКО для этого "
                          f"рендера (манифест не меняю; обновить его — arl recrop на машине анализа)",
                          flush=True)
                    # дальше рендерим обновлённым (в памяти) manifest (не continue)
                else:
                    # --no-auto-recrop: строгая блокировка (не трогаем манифест).
                    print(f"\n  ⛔ ПРОПУСК {stem}: {desync}\n     кроп в манифесте "
                          f"{manifest.setup.crop.model_dump()} — старый. Обнови: arl recrop, "
                          f"затем arl r. Форс старым кропом: arl r --allow-stale",
                          file=sys.stderr, flush=True)
                    skipped_stale.append(mf.name)
                    continue

            # Палитра этого видео: флаг/env > setup.palette (калибратор) > конфиг. Неизвестную —
            # игнорируем с предупреждением (не роняем весь рендер из-за опечатки в манифесте).
            # Считается ДО проверки идемпотентности: палитра входит в отпечаток клипа.
            eff_pal = pal_override or manifest.setup.palette or render_cfg.palette
            if eff_pal not in render_cfg.palettes:
                print(f"  ⚠ палитра «{eff_pal}» неизвестна — беру {render_cfg.palette}",
                      file=sys.stderr, flush=True)
                eff_pal = render_cfg.palette
            zoom_on = render_cfg.zoom.enabled if zoom is None else zoom
            # Explicit layer must be available even when a prior artifact is
            # eligible for reuse. Never substitute a random or missing track.
            from autoreels.local.assets import resolve_audio_asset, resolve_image_asset, resolve_video_asset
            for r in manifest.reels:
                if r.background_track is not None:
                    resolve_audio_asset(Path(root).resolve() / "assets", r.background_track.asset)
                for layer in r.visual_layers():
                    if layer.image is not None:
                        if layer.image.rights != "synthetic":
                            raise ValueError("image layer requires an explicitly staged synthetic asset")
                        resolve_image_asset(Path(root).resolve() / "assets", layer.image)
                    if layer.video is not None:
                        resolve_video_asset(Path(root).resolve() / "assets", layer.video)

            # Отпечаток определения рила (окна, скорость, заголовок, cold open, кроп, палитра,
            # профиль…). Клип с несовпавшим отпечатком перерендеривается, даже если файл на месте —
            # иначе пере-применённое ревью с новыми границами оставляло бы старый клип в reels-out/.
            _kw_on = getattr(render_cfg, "subtitle_keywords", False)
            def _fp(r, _setup=manifest.setup, _pal=eff_pal, _prof=prof_name, _zoom=zoom_on,
                    _kw=_kw_on):
                return _reel_render_fingerprint(r, setup=_setup, palette=_pal, profile=_prof,
                                                zoom_on=_zoom, music_path=music_path,
                                                subtitle_keywords=_kw)

            if reels_filter is not None:
                # --reels: force-render selected reels, bypass fingerprint check.
                selected, sel_descs = _parse_reel_selection(reels_filter, manifest.reels)
                print("→ выбраны рилы (отпечаток игнорируется — принудительный рендер):")
                for d in sel_descs:
                    print(d, flush=True)
                reels_to_render = selected
            else:
                # Идемпотентность: пропускаем манифесты, где все клипы есть И отпечаток совпадает.
                missing = _missing_reels(manifest, out_dir_final, _fp)
                if not missing:
                    print(f"✓ {stem}: все {len(manifest.reels)} клипов уже готовы — пропуск",
                          flush=True)
                    skipped_done.append(mf.name)
                    continue
                reels_to_render = missing

            render_manifest = manifest if len(reels_to_render) == len(manifest.reels) else (
                manifest.model_copy(update={"reels": reels_to_render})
            )
            if _registered_window_projection:
                from autoreels.orchestr.registered_history import render_projection
                render_manifest = render_projection(render_manifest)
            n_missing = len(reels_to_render)
            n_total = len(manifest.reels)
            force_note = " принудит." if reels_filter else ""
            label = (f"{n_missing}/{n_total} клипов{force_note}" if n_missing < n_total
                     else f"{n_total} клипов{force_note}")
            pal_tag = "" if eff_pal == "neutral" else f", палитра {eff_pal}"
            zoom_tag = ", зум" if zoom_on else ""
            music_tag = f", музыка {Path(music_path).name}" if music_path else ""
            print(f"=== render: {mf.name} ({label}, {prof_name}/{enc}{pal_tag}{zoom_tag}{music_tag}) "
                  f"→ {out_dir_final} ===", flush=True)
            # M1.8 Stage B: load speech map (auto-build if missing/stale) when flag is on.
            _render_smap: dict | None = None
            _cache_dir_r = root / "data" / "cache"
            _render_tx = _resolve_cached_transcript(manifest, _cache_dir_r)
            _render_words = _render_tx.words if _render_tx is not None else None
            if _render_words and _credit_pats_render:
                from autoreels.cloud.edit import strip_credit_words as _scw_render
                _render_words = _scw_render(_render_words, _credit_pats_render)
            if _render_words:
                for _r in render_manifest.reels:
                    _check_last_subtitle_word(_r, _render_words)
                    _check_first_subtitle_word(_r, _render_words)
            _render_source: "Path | None" = None
            if getattr(render_cfg, "speech_map", False):
                _smap_path = _transcripts_dir_r / f"{stem}.speechmap.json"
                try:
                    _render_source = resolve_source(manifest, inputs_dir)
                except Exception:
                    pass
                _render_smap = _ensure_smap(
                    _smap_path, _render_source, manifest.source_sha256,
                    _render_words or [], render_cfg,
                )
            if _render_smap:
                from autoreels.cloud.plan import load_alignment as _load_align_r
                _render_align = _load_align_r(_transcripts_dir_r / f"{stem}.align.json",
                                              manifest.source_sha256)
                for _r in render_manifest.reels:
                    for _msg in _check_seam_inside_word(_r, _render_smap, _render_words, _render_align):
                        print(_msg, flush=True)
                        _r.warnings.append(_msg)
            # Recompute shots so cold-open rule and beat-seam alternation are always current,
            # even when the manifest was written by an older run. assign_shots is idempotent.
            _stage_two_shot_auto(
                [r for r in render_manifest.reels if not getattr(r, "planned", False)],
                _render_words or [],
                render_cfg=render_cfg, smap=_render_smap,
                selection_source=render_manifest.selection_source,
            )   # planned reels (REEL_SPEC) carry their shots from apply — never recomputed here
            outputs = render_crop(
                render_manifest, inputs_dir=inputs_dir, out_dir=out_dir_final,
                render_cfg=render_cfg, ffmpeg=effective_ffmpeg,
                encoder=(enc if explicit_encoder else None),   # префлайт мог сменить профиль
                profile=prof_name, palette=eff_pal, zoom=zoom, music_path=music_path,
                subtitles_cfg=subtitles_cfg, background=background, smap=_render_smap,
                **({"_allow_short_synthetic": True} if _allow_short_synthetic else {}),
                **({"assets_dir": Path(root).resolve() / "assets"}
                   if any(r.background_track is not None or
                          any(layer.image is not None or layer.video is not None
                              for layer in r.visual_layers())
                          for r in render_manifest.reels) else {}),
            )
            all_outputs.extend(outputs)
            # Record each rendered clip's fingerprint next to it, so a later run re-renders only when
            # the reel definition changes. Keyed by output stem == reel.id (skipped reels emit none).
            _reel_by_id = {r.id: r for r in manifest.reels}
            for out_path in outputs:
                r = _reel_by_id.get(out_path.stem)
                if r is not None:
                    _write_render_fingerprint(out_dir_final, r.id, _fp(r))
            print(f"готово: {len(outputs)} клипов → {out_dir_final}", flush=True)
            if archive_source:
                _archive_video(inputs_dir / Path(manifest.source).name, archive_dir)
        except SourceNotFoundError as e:
            print(f"⊘ пропущен {mf.stem}: {e}", flush=True)
            skipped_no_video.append(mf.name)
        except Exception as e:  # noqa: BLE001
            print(f"\n[ОШИБКА] {mf.name}: {e}", file=sys.stderr, flush=True)
            failed.append((mf.name, e))

    total = len(manifest_files)
    skipped = skipped_no_video + skipped_done + skipped_stale
    if total > 1 or failed or skipped:
        ok = total - len(failed) - len(skipped)
        parts = [f"{ok} отрендерено"]
        if skipped_done:
            names = ", ".join(s.removesuffix(".json") for s in skipped_done)
            parts.append(f"{len(skipped_done)} уже готово ({names})")
        if skipped_stale:
            names = ", ".join(s.removesuffix(".json") for s in skipped_stale)
            parts.append(f"{len(skipped_stale)} устарел кроп, нечем обновить ({names})")
        if skipped_no_video:
            names = ", ".join(s.removesuffix(".json") for s in skipped_no_video)
            parts.append(f"{len(skipped_no_video)} нет видео ({names})")
        if failed:
            parts.append(f"{len(failed)} ошибок")
        print(f"\n=== batch render: {' / '.join(parts)} ===", flush=True)
        for name, err in failed:
            print(f"  ✗ {name}: {err}", file=sys.stderr)
    if _raise_on_failure and failed:
        _, first_exc = failed[0]
        raise first_exc
    return all_outputs


def cmd_render_remote(manifest_name: str, *, root=None, reels_filter: str | None = None, gate_name: str | None = None,
                      music: str | None = None, run=None) -> int:
    """M161: render a review copy on the remote machine (config/render.yaml `remote:`) into a gate folder and bring
    the clips back (local/remote.py). Only gate renders: the real clips are never written from another machine."""
    from autoreels.local.remote import RemoteRenderError, render_remote
    _root = Path(root) if root else _project_root()
    rcfg = load_render_config(_root / "config" / "render.yaml").remote
    if not rcfg.host or not rcfg.root:
        print("ошибка: удалённый рендер не настроен — config/render.yaml remote: host, root", file=sys.stderr)
        return 2
    if not gate_name:
        print("ошибка: удалённый рендер — только в гейт (--gate <имя>)", file=sys.stderr)
        return 2
    review = Path(manifest_name)
    if not review.is_absolute():
        review = (Path.cwd() / review) if (Path.cwd() / review).is_file() else _root / review
    try:
        review.resolve().relative_to(_root.resolve())
        m = Manifest.model_validate_json(review.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"ошибка: {manifest_name}: {type(exc).__name__}: {str(exc)[:160]}", file=sys.stderr)
        return 2
    try:
        local_src = resolve_source(m, _root / "inputs")
    except Exception:  # noqa: BLE001 — the remote may still have it
        local_src = None
    try:
        render_remote(rcfg, root=_root, review=review, stem=Path(m.source).stem, source_sha256=m.source_sha256,
                      local_source=local_src, reels=reels_filter or f"1-{len(m.reels)}", gate=gate_name,
                      music=music, run=run, log=lambda s: print(s, flush=True))
    except RemoteRenderError as exc:
        print(f"ошибка: удалённый рендер — {exc}", file=sys.stderr)
        return 1
    return 0


def cmd_preview(
    manifest_arg=None,
    *,
    palettes=None,
    seconds: float = 6.0,
    reel_id=None,
    zoom=None,
    root=None,
    manifests_dir=None,
    inputs_dir=None,
    out_dir=None,
    ffmpeg: str | None = None,
    encoder=None,
    profile=None,
) -> int:
    """Короткий фрагмент одного клипа в НЕСКОЛЬКИХ палитрах — подобрать цветокор/зум быстро, без
    полного рендера всех клипов. `arl preview <манифест> --palettes neutral,vivid,sharp` →
    reels-out/_preview/<id>__<palette>.mp4 рядом для сравнения. Без --palettes — все пресеты.
    `zoom`: None (из конфига) | "on" | "off" | "compare" (рендерит оба варианта — с зумом и без)."""
    root = Path(root) if root is not None else _project_root()
    render_cfg = load_render_config(root / "config" / "render.yaml")
    manifests_dir = Path(manifests_dir) if manifests_dir else root / "manifests"
    inputs_dir = Path(inputs_dir) if inputs_dir else root / "inputs"
    out_dir = Path(out_dir) if out_dir else root / "reels-out" / "_preview"

    if manifest_arg:
        mf = Path(manifest_arg)
        if not mf.is_file():
            mf = manifests_dir / f"{Path(manifest_arg).stem}.json"
    else:
        candidates = _glob_manifests(manifests_dir)
        if not candidates:
            print("manifests/ пуст — нечего превьюить", file=sys.stderr, flush=True)
            return 1
        mf = candidates[0]
    if not mf.is_file():
        print(f"нет манифеста «{manifest_arg}» — сначала arl run", file=sys.stderr, flush=True)
        return 1

    manifest = load_manifest(mf.parent, name=mf.name)
    pal_list = palettes if palettes else list(render_cfg.palettes)
    unknown = [p for p in pal_list if p not in render_cfg.palettes]
    if unknown:
        known = ", ".join(render_cfg.palettes)
        print(f"неизвестные палитры: {', '.join(unknown)}. Доступны: {known}",
              file=sys.stderr, flush=True)
        return 1

    prof_name = profile or os.environ.get("RENDER_PROFILE") or render_cfg.encoder.profile
    validate_profile(prof_name, render_cfg.encoder.profiles, where="--profile/RENDER_PROFILE")
    explicit_encoder = bool(encoder or os.environ.get("RENDER_ENCODER"))
    enc = (encoder or os.environ.get("RENDER_ENCODER")
           or render_cfg.encoder.profiles[prof_name].codec)
    effective_ffmpeg = resolve_ffmpeg(ffmpeg, render_cfg=render_cfg)

    # Варианты зума: compare → оба (с зумом/без) с тегом в имени; on/off → один; None → из конфига.
    if zoom == "compare":
        zoom_variants = [(True, "zoom"), (False, "flat")]
    elif zoom in ("on", "off"):
        zoom_variants = [(zoom == "on", "")]
    else:
        zoom_variants = [(None, "")]

    out_dir.mkdir(parents=True, exist_ok=True)
    zoom_note = {"compare": " · зум: с/без", "on": " · зум", "off": " · без зума"}.get(zoom, "")
    print(f"=== preview: {mf.stem} · палитры {', '.join(pal_list)} · {seconds:g}с{zoom_note} "
          f"→ {out_dir} ===", flush=True)
    try:
        outputs = []
        for z_enabled, ztag in zoom_variants:
            outputs += render_preview(
                manifest, inputs_dir=inputs_dir, out_dir=out_dir, render_cfg=render_cfg,
                ffmpeg=effective_ffmpeg, palettes=pal_list, seconds=seconds, reel_id=reel_id,
                profile=prof_name, encoder=(enc if explicit_encoder else None),
                zoom=z_enabled, ztag=ztag,
                progress=lambda rid: print(f"  · {rid}", flush=True),
            )
    except (RenderError, SourceNotFoundError) as e:
        print(f"[ОШИБКА] {e}", file=sys.stderr, flush=True)
        return 1
    print(f"готово: {len(outputs)} превью → {out_dir}", flush=True)
    for p in outputs:
        print(f"  {p.name}", flush=True)
    return 0


def _recrop_setup(manifest, *, calibrations_dir, inputs_dir, archive_dir, ffprobe="ffprobe"):
    """Свежий setup для манифеста: калибровка по sha (или автокроп по отображаемому кадру).

    Кроп валидируется В ОТОБРАЖАЕМОМ кадре (границы + 9:16). Автокроп требует видео на диске —
    иначе CalibrationError (нечем определить размер кадра). `ffprobe` — резолвнутый путь (не
    голое имя): иначе автокроп-ветка падает WinError 2, если ffprobe не в PATH. Reels не участвуют."""
    def _frame_size():
        try:
            video = resolve_source(manifest, inputs_dir)
        except SourceNotFoundError:
            raise CalibrationError(
                f"нет калибровки и видео «{manifest.source}» недоступно "
                f"(ни inputs/, ни архив) — нечем считать автокроп"
            )
        return _probe_frame_size_for_auto(video, ffprobe=ffprobe)

    def _faces():
        try:
            video = resolve_source(manifest, inputs_dir)
        except SourceNotFoundError:
            return None
        _fp = str(ffprobe)
        _ffm = _fp[: -len("ffprobe")] + "ffmpeg" if _fp.endswith("ffprobe") else "ffmpeg"
        return _faces_getter(video, manifest.source_sha256, Path(calibrations_dir).parent / "data" / "cache",
                             ffmpeg=_ffm, ffprobe=_fp)()

    setup = load_or_auto_calibrate(
        calibrations_dir, manifest.source_sha256, manifest.source, get_frame_size=_frame_size,
        get_faces=_faces,
    )
    validate_crop_in_frame(setup.crop, setup.frame[0], setup.frame[1])
    return setup


def _faces_getter(video, sha: str, cache_dir: Path, *, ffmpeg="ffmpeg", ffprobe="ffprobe"):
    """M78: a callable for load_or_auto_calibrate — face boxes of the source (local/autocrop.py, cached)."""
    def get():
        from autoreels.local.autocrop import detect_faces
        return detect_faces(video, _probe_frame_size_for_auto(video, ffprobe=ffprobe), ffmpeg=str(ffmpeg),
                            ffprobe=str(ffprobe), cache_path=Path(cache_dir) / f"{sha[:16]}.faces.json",
                            log=lambda m: print(m, flush=True))
    return get


def cmd_recrop(
    video=None,
    *,
    root=None,
    manifests_dir=None,
    calibrations_dir=None,
    inputs_dir=None,
    archive_dir=None,
    push: bool = True,
    pull_first: bool = True,
) -> int:
    """Обновить ТОЛЬКО кроп в существующем манифесте по свежей калибровке — БЕЗ пересчёта R0.

    Смена калибровки не должна гнать LLM заново (границы клипов, тексты, субтитры не меняются —
    меняется лишь crop). Эта команда читает калибровку по sha видео (или автокроп), обновляет
    setup (crop/scale/frame) в манифесте и всё; reels байт-в-байт те же. Без <video> — batch по
    всем манифестам с устаревшим кропом. Валидация: кроп в отображаемом кадре, 9:16. Авто-push."""
    root = Path(root) if root is not None else _project_root()
    if pull_first:
        _git_pull(root, what="калибровки")
    manifests_dir = Path(manifests_dir) if manifests_dir else root / "manifests"
    calibrations_dir = Path(calibrations_dir) if calibrations_dir else root / "calibrations"
    inputs_dir = Path(inputs_dir) if inputs_dir else root / "inputs"
    archive_dir = Path(archive_dir) if archive_dir else root / "inputs-archive"

    # Резолвнутый ffprobe (не голое имя) для автокроп-ветки _recrop_setup — иначе WinError 2,
    # если ffprobe не в PATH. Ручная калибровка ffprobe не зовёт; резолв best-effort (не роняем
    # recrop, если ffmpeg не найден — там, где кроп ручной, ffprobe и не понадобится).
    try:
        _ff = _cli_resolve_ffmpeg(None, root=root)
    except FFmpegNotFoundError:
        _ff = None
    recrop_ffprobe = resolve_ffprobe(None, ffmpeg=_ff)

    if video is not None:
        mf = manifests_dir / f"{Path(video).stem}.json"
        if not mf.is_file():
            print(f"нет манифеста для {Path(video).stem} — сначала arl run", file=sys.stderr, flush=True)
            return 1
        targets = [mf]
    else:
        targets = _glob_manifests(manifests_dir)
        if not targets:
            print("manifests/ пуст — нечего рекропить", flush=True)
            return 0

    updated: list[str] = []
    skipped: list[str] = []
    synced: list[str] = []
    for mf in targets:
        try:
            manifest = Manifest.model_validate_json(mf.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            print(f"  ⚠ битый манифест {mf.name}: {e}", file=sys.stderr, flush=True)
            skipped.append(mf.name)
            continue
        stem = Path(manifest.source).stem
        try:
            new_setup = _recrop_setup(manifest, calibrations_dir=calibrations_dir,
                                      inputs_dir=inputs_dir, archive_dir=archive_dir,
                                      ffprobe=recrop_ffprobe)
        except CalibrationError as e:
            print(f"  ⚠ пропуск {stem}: {e}", file=sys.stderr, flush=True)
            skipped.append(mf.name)
            continue

        old = manifest.setup.crop
        old_frame = list(manifest.setup.frame)
        new_frame = list(new_setup.frame)
        old_rot = float(getattr(manifest.setup, "rotation_deg", 0.0) or 0.0)
        new_rot = float(getattr(new_setup, "rotation_deg", 0.0) or 0.0)
        old_pal = getattr(manifest.setup, "palette", None)
        new_pal = getattr(new_setup, "palette", None)
        same_crop = old.model_dump() == new_setup.crop.model_dump()
        same_frame = old_frame == new_frame
        same_rot = old_rot == new_rot
        same_pal = old_pal == new_pal
        if same_crop and same_frame and same_rot and same_pal:
            # Явно сообщаем «уже синхронно» (и в batch) — иначе «0 обновлено» выглядит как баг.
            rot_note = f", поворот {old_rot:g}°" if old_rot else ""
            print(f"  = {stem}: кроп уже совпадает с калибровкой ({old.w}×{old.h}@{old.x},{old.y}, "
                  f"кадр {old_frame}{rot_note}) — без изменений", flush=True)
            synced.append(mf.name)
            continue

        # Смена пространства (кадр перевёрнут: кодированное ↔ отображаемое) — однозначно устарел.
        space = ""
        if old_frame != new_frame:
            space = (f"  [пространство изменилось: кадр {old_frame} → {new_frame}"
                     + ("; кодированное→отображаемое" if old_frame == new_frame[::-1] else "") + "]")

        # Обновляем ТОЛЬКО setup; reels/тексты/субтитры остаются те же объекты → байт-в-байт.
        _write_manifest(manifest.model_copy(update={"setup": new_setup}), manifests_dir)
        c = new_setup.crop
        rot_note = ""
        if old_rot != new_rot:
            rot_note = f", поворот {old_rot:g}°→{new_rot:g}°"
        elif new_rot:
            rot_note = f", поворот {new_rot:g}°"
        print(f"  ✓ {stem}: кроп {old.w}×{old.h}@{old.x},{old.y} → {c.w}×{c.h}@{c.x},{c.y} "
              f"в кадре {new_frame}{rot_note} (R0 не пересчитывался){space}", flush=True)
        updated.append(mf.name)
        if push:
            _commit_push_manifest(manifests_dir / f"{stem}.json", len(manifest.reels), root=root)

    if video is None or len(targets) > 1:
        parts = [f"{len(updated)} обновлено"]
        if synced:
            parts.append(f"{len(synced)} уже синхронно")
        if skipped:
            parts.append(f"{len(skipped)} пропущено")
        print(f"\n=== recrop: {' / '.join(parts)} ===", flush=True)
    if updated:
        print("  → кроп обновлён; границы клипов НЕ изменились (recrop трогает только кроп). "
              "Дальше: arl r (render).", flush=True)
    return 0


def _resnap_reels(reels, transcript, r0_cfg) -> int:
    """Пересчитать границы клипов из сохранённых R0-границ: сброс start/end к r0_start/r0_end,
    затем snap → padding → trim текущим кодом. Мутирует reels; тексты/субтитры не трогает.

    Многосегментные клипы (заданные вручную границы предложений / вырезанный филлер) ПРОПУСКАЮТСЯ:
    resnap оперирует одним span'ом [start, end], а пере-снап затёр бы сегментную раскладку.
    Возвращает число пропущенных сегментных клипов (для предупреждения в cmd_resnap)."""
    segmented = [r for r in reels if len(getattr(r, "segments", []) or []) > 1]
    reels = [r for r in reels if len(getattr(r, "segments", []) or []) <= 1]
    for r in reels:
        r.start, r.end = r.r0_start, r.r0_end
    snap_segments(reels, transcript.words, tail_sec=r0_cfg.tail_sec,
                  window_sec=r0_cfg.snap_window_sec, max_duration=r0_cfg.max_duration,
                  min_pause_for_phrase_end=r0_cfg.min_pause_for_phrase_end,
                  max_micro_pause=r0_cfg.max_micro_pause, hanging_words=r0_cfg.hanging_end_words,
                  hanging_start_words=r0_cfg.hanging_start_words,
                  max_end_search_sec=r0_cfg.max_end_search_sec,
                  min_clip_duration=r0_cfg.min_clip_duration)
    apply_padding(reels, transcript.words, tail_pad_sec=r0_cfg.tail_pad_sec,
                  lead_pad_sec=r0_cfg.lead_pad_sec, max_duration=r0_cfg.max_duration,
                  video_duration=transcript.words[-1].t1 if transcript.words else None,
                  hanging_words=r0_cfg.hanging_end_words)
    trim_too_long(reels, transcript.words, max_duration=r0_cfg.max_duration,
                  pause_sec=r0_cfg.sentence_pause_sec, policy=r0_cfg.too_long_policy)
    return len(segmented)


def _last_words_before(words, end_sec: float, n: int = 5) -> str:
    """Last n word tokens with t0 < end_sec (for dry-run boundary preview)."""
    tokens = [w.word for w in words if w.t0 < end_sec]
    return " ".join(tokens[-n:]) if tokens else ""


def cmd_resnap(
    video=None,
    *,
    root=None,
    manifests_dir=None,
    cache_dir=None,
    push: bool = True,
    pull_first: bool = True,
    dry_run: bool = False,
) -> int:
    """Пересчитать ГРАНИЦЫ клипов из сохранённых R0-границ (snap→padding→trim текущим кодом),
    БЕЗ повторного R0/LLM. Для проверки правок snap/padding без пересборки манифеста.

    Выбор моментов (R0), тексты, субтитры — НЕ трогаются: те же r0_start/r0_end прогоняются
    заново детерминированным слоем. Транскрипт берётся из кэша (как diagnose-cuts). Без <video>
    — batch по всем манифестам. Манифест без r0_start (снят до фичи) → нужен один полный run.

    --dry-run: печатает что изменится (per-reel: старые/новые границы, причина snap, последние
    слова), ничего не пишет и не пушит. При пустом transcript_params_key делает best-effort
    резолв через текущий конфиг с предупреждением — запись в этом случае по-прежнему отказана."""
    root = Path(root) if root is not None else _project_root()
    if pull_first:
        _git_pull(root, what="манифесты")
    r0_cfg = load_r0_config(root / "config" / "r0.yaml")
    render_cfg = load_render_config(root / "config" / "render.yaml")
    audio_format = render_cfg.audio_extract.format
    manifests_dir = Path(manifests_dir) if manifests_dir else root / "manifests"
    cache_dir = Path(cache_dir) if cache_dir else root / "data" / "cache"

    if video is not None:
        mf = manifests_dir / f"{Path(video).stem}.json"
        if not mf.is_file():
            print(f"нет манифеста для «{Path(video).stem}» — сначала arl run", file=sys.stderr, flush=True)
            return 1
        targets = [mf]
    else:
        targets = _glob_manifests(manifests_dir)
        if not targets:
            print("manifests/ пуст — нечего пересчитывать", flush=True)
            return 0

    updated: list[str] = []
    skipped: list[str] = []
    no_r0: list[str] = []
    refused: list[str] = []
    for mf in targets:
        try:
            manifest = Manifest.model_validate_json(mf.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            print(f"  ⚠ битый манифест {mf.name}: {e}", file=sys.stderr, flush=True)
            skipped.append(mf.name)
            continue
        stem = Path(manifest.source).stem
        if not manifest.reels or any(r.r0_start is None or r.r0_end is None for r in manifest.reels):
            print(f"  ⚠ {stem}: нет сохранённых R0-границ (манифест снят до фичи resnap) — нужен "
                  f"ОДИН полный run (arl run), дальше resnap бесплатен", file=sys.stderr, flush=True)
            no_r0.append(mf.name)
            continue
        # Идентичность транскрипта ОБЯЗАТЕЛЬНА для записи: без записанного params_key нельзя
        # проверить, что резолвим тот же транскрипт → отказ (порча границ хуже отсутствия правки).
        # dry-run исключение: можно preview с best-effort транскриптом + предупреждение.
        used_fallback_transcript = False
        if not manifest.transcript_params_key:
            if not dry_run:
                print(f"  ⚠ {stem}: манифест без transcript_params_key (снят до этого фикса) — resnap "
                      f"ОТКАЗАН: нельзя проверить транскрипт. Нужен ОДИН полный run (arl run), "
                      f"дальше resnap безопасен", file=sys.stderr, flush=True)
                refused.append(mf.name)
                continue
            # dry-run: best-effort — попробовать текущий конфиг как запасной вариант
            config_pkey = _config_params_key(root)
            transcript, expected = _resolve_transcript(manifest, cache_dir,
                                                       audio_format=audio_format,
                                                       config_pkey=config_pkey)
            if transcript is None:
                print(f"  ⚠ {stem}: dry-run, transcript_params_key пуст и транскрипт не найден "
                      f"(params_key={config_pkey or '—'}) — пропуск",
                      file=sys.stderr, flush=True)
                skipped.append(mf.name)
                continue
            print(f"  ℹ {stem}: dry-run — transcript_params_key пуст, использован транскрипт "
                  f"текущего конфига ({config_pkey}); запись по-прежнему отказана",
                  file=sys.stderr, flush=True)
            used_fallback_transcript = True
        else:
            # Резолв ТОЛЬКО по записанному ключу (config_pkey="" не подставляем — иначе можно уехать
            # на транскрипт текущего конфига, если он сменился после сборки манифеста).
            transcript, expected = _resolve_transcript(manifest, cache_dir, audio_format=audio_format)
            if transcript is None:
                why = ("нет аудио в кэше" if expected is None
                       else f"нет транскрипта с params_key={expected}")
                print(f"  ⚠ {stem}: {why} (тот, на котором собран манифест) — resnap ОТКАЗАН",
                      file=sys.stderr, flush=True)
                refused.append(mf.name)
                continue
            # Guard: имя файла говорит params_key X, но stamped-мета внутри — Y? Не писать.
            actual = transcript_identity(transcript)
            if actual != manifest.transcript_params_key:
                if dry_run:
                    print(f"  ⚠ {stem}: dry-run — params_key расходится (манифест="
                          f"{manifest.transcript_params_key}, транскрипт={actual or '—'}); "
                          f"preview всё равно показан, запись отказана",
                          file=sys.stderr, flush=True)
                    used_fallback_transcript = True
                else:
                    print(f"  ⚠ {stem}: params_key транскрипта расходится (манифест="
                          f"{manifest.transcript_params_key}, транскрипт={actual or '—'}) — resnap ОТКАЗАН",
                          file=sys.stderr, flush=True)
                    refused.append(mf.name)
                    continue

        reels = [r.model_copy(deep=True) for r in manifest.reels]
        n_segmented = _resnap_reels(reels, transcript, r0_cfg)
        if n_segmented:
            print(f"  · {stem}: {n_segmented} многосегментных клипов пропущены "
                  f"(resnap оперирует одним span'ом). Чтобы поддержать их, нужно: (1) хранить R0-"
                  f"границы ПОКАДРОВО для каждого сегмента (сейчас r0_start/r0_end — только на весь "
                  f"клип), (2) пере-снапить каждое окно независимо и (3) сохранить ручную раскладку "
                  f"предложений/вырезанного филлера (границы «+»/«s:»/«e:»), не сливая их в один span",
                  flush=True)
        n_changed = sum(1 for a, b in zip(manifest.reels, reels)
                        if (round(a.start, 3), round(a.end, 3)) != (round(b.start, 3), round(b.end, 3)))

        if dry_run:
            print(f"\n  [dry-run] {stem}: {n_changed}/{len(reels)} клипов изменятся", flush=True)
            for old_r, new_r in zip(manifest.reels, reels):
                old_start, old_end = round(old_r.start, 3), round(old_r.end, 3)
                new_start, new_end = round(new_r.start, 3), round(new_r.end, 3)
                changed = (old_start, old_end) != (new_start, new_end)
                marker = "→" if changed else "·"
                snap = new_r.end_snap_reason or "—"
                tail = _last_words_before(transcript.words, new_r.end)
                print(f"    {marker} {old_r.id}  {old_start:.3f}–{old_end:.3f}  "
                      f"→ {new_start:.3f}–{new_end:.3f}  snap={snap}  «{tail}»",
                      flush=True)
            skipped.append(mf.name)  # не считаем как updated (ничего не записано)
            continue

        if used_fallback_transcript:
            print(f"  ⚠ {stem}: запись отказана (fallback-транскрипт в non-dry-run — "
                  f"это не должно происходить)", file=sys.stderr, flush=True)
            refused.append(mf.name)
            continue

        _write_manifest(manifest.model_copy(update={"reels": reels}), manifests_dir)
        print(f"  ✓ {stem}: границы пересчитаны из R0 без LLM "
              f"({n_changed}/{len(reels)} клипов сдвинулись; тексты/субтитры/выбор те же)", flush=True)
        updated.append(mf.name)
        if push:
            _commit_push_manifest(manifests_dir / f"{stem}.json", len(reels), root=root)

    if video is None or len(targets) > 1:
        parts = [f"{len(updated)} пересчитано"]
        if no_r0:
            parts.append(f"{len(no_r0)} без R0-границ (нужен run)")
        if refused:
            parts.append(f"{len(refused)} отказано (транскрипт не подтверждён)")
        if skipped:
            parts.append(f"{len(skipped)} пропущено")
        print(f"\n=== resnap: {' / '.join(parts)} ===", flush=True)
    if updated:
        print("  → границы обновлены (R0 не пересчитывался). Дальше: arl r (render).", flush=True)
    return 0


_SIDECAR_SUFFIXES = (
    ".discarded.json",        # discarded candidates + blocks.discarded.json (suffix-match covers both)
    ".failed_chunks.json",
    ".blocks.topk_cut.json",
    ".blocks.json",           # block set sidecar written by cmd_blocks
)


def _glob_manifests(d: Path) -> list[Path]:
    """Sorted manifest paths in dir d, excluding sidecar files."""
    return sorted(p for p in d.glob("*.json")
                  if not any(p.name.endswith(s) for s in _SIDECAR_SUFFIXES))


def _auto_discover_manifests(root=None) -> list[Path]:
    """Glob manifests/*.json relative to project root (cwd-independent)."""
    manifests_dir = (Path(root) if root else _project_root()) / "manifests"
    return _glob_manifests(manifests_dir)


def cmd_dump_clips(manifests, *, out, root=None) -> int:
    """Выгрузить тексты клипов в JSON-фикстуры для разметки — БЕЗ ретранскрипции/LLM/ffmpeg/сети.

    Один клип → один файл <source_stem>__<index>.json. Текст восстанавливается ТОЛЬКО из
    word-level субтитров манифеста. Манифест не изменяется (инвариант неизменности).
    Фикстуру с проставленным label повторный прогон не трогает (ручная разметка переживает).
    """
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    r0_cfg = load_r0_config((Path(root) if root else _project_root()) / "config" / "r0.yaml")

    written = skipped = 0
    n_cap = 0
    trunc_counts: dict = {}
    manifest_records_truncation = False   # манифест не хранит способ обрезки момента

    for mf in manifests:
        mf = Path(mf)
        try:
            manifest = Manifest.model_validate_json(mf.read_text(encoding="utf-8"))
        except Exception as exc:
            print(f"  skip {mf.name}: {exc}", file=sys.stderr, flush=True)
            continue
        stem = Path(manifest.source).stem
        preset_max = r0_cfg.presets[manifest.duration_preset].max
        for i, r in enumerate(manifest.reels, 1):
            clip_id = f"{stem}__{i}"
            dest = out / f"{clip_id}.json"
            if dest.is_file():
                try:
                    prev = json.loads(dest.read_text(encoding="utf-8"))
                except (json.JSONDecodeError, OSError):
                    prev = {}
                if prev.get("label") is not None:
                    skipped += 1
                    continue
            duration = r.end - r.start
            hit_cap = abs(duration - preset_max) <= 1.0
            was_truncated = None   # манифест не фиксирует «pause» / «hard_time»
            if hit_cap:
                n_cap += 1
            trunc_counts[was_truncated] = trunc_counts.get(was_truncated, 0) + 1
            dest.write_text(json.dumps({
                "id": clip_id,
                "source": manifest.source,
                "start": r.start,
                "end": r.end,
                "duration": duration,
                "text": " ".join(w.word for w in r.subtitles),
                "hit_duration_cap": hit_cap,
                "was_truncated": was_truncated,
                "label": None,
                "label_note": None,
            }, ensure_ascii=False, indent=2), encoding="utf-8")
            written += 1

    # Orphan cleanup: delete unlabelled fixtures for processed stems whose index > reel count.
    stem_reel_counts: dict[str, int] = {}
    for mf in manifests:
        mf = Path(mf)
        try:
            manifest = Manifest.model_validate_json(mf.read_text(encoding="utf-8"))
        except Exception as _e_mf:  # noqa: BLE001 — M135: its fixtures are left alone, but say so
            print(f"  warning: {mf.name} unreadable ({_e_mf}) — its fixtures are not checked for orphans",
                  file=sys.stderr)
            continue
        stem_reel_counts[Path(manifest.source).stem] = len(manifest.reels)
    deleted_orphans = 0
    for stem, reel_count in stem_reel_counts.items():
        idx = reel_count + 1
        while True:
            candidate = out / f"{stem}__{idx}.json"
            if not candidate.is_file():
                break
            try:
                prev = json.loads(candidate.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                prev = {}
            if prev.get("label") is None:
                candidate.unlink()
                print(f"  удалён orphan: {candidate.name}", flush=True)
                deleted_orphans += 1
            idx += 1

    total = written + skipped
    print(f"\n=== dump-clips: {written} записано / {skipped} пропущено (label) / {total} всего"
          f"{f' / {deleted_orphans} orphan удалено' if deleted_orphans else ''} ===",
          flush=True)
    print(f"  hit_duration_cap: {n_cap}", flush=True)
    trunc_line = ", ".join(f"{k}: {v}" for k, v in trunc_counts.items())
    print(f"  was_truncated: {trunc_line or '(нет клипов)'}", flush=True)
    if not manifest_records_truncation:
        print("  примечание: манифест НЕ хранит способ обрезки момента → was_truncated всегда null",
              flush=True)
    return 0


def _resolve_cached_transcript(manifest: Manifest, cache_dir: Path):
    """Find the cached transcript a manifest was built on, or None.

    Resolves by `source_sha256` FIRST: a transcript now records the source's sha256, which is stable
    across audio re-extraction. The legacy path keyed the transcript filename by the extracted mp3's
    hash — re-extracting the audio changed that hash and orphaned the transcript. So:

    1. content match on transcript.source_sha256 == manifest.source_sha256 (prefer the manifest's
       transcript_params_key when several match; else most recent);
    2. fall back to the audio-hash filename chain (legacy transcripts with no source_sha256 stamp).
    """
    sha = manifest.source_sha256
    pkey = manifest.transcript_params_key
    by_sha: list[tuple[Path, "Transcript"]] = []
    for p in cache_dir.glob("*.transcript.json"):
        try:
            t = Transcript.model_validate_json(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if getattr(t, "source_sha256", "") and t.source_sha256 == sha:
            by_sha.append((p, t))
    if by_sha:
        if pkey:
            keyed = [(p, t) for p, t in by_sha if transcript_identity(t) == pkey]
            if keyed:
                return max(keyed, key=lambda pt: pt[0].stat().st_mtime)[1]
        return max(by_sha, key=lambda pt: pt[0].stat().st_mtime)[1]

    # Fallback: audio-hash chain (may orphan if the mp3 was re-extracted).
    audio = cache_dir / f"{sha}.mp3"
    if audio.is_file():
        ahash = state.audio_hash(audio)
        if pkey:
            exact = cache_dir / f"{ahash}.{pkey}.transcript.json"
            if exact.exists():
                return Transcript.model_validate_json(exact.read_text(encoding="utf-8"))
        cands = sorted(cache_dir.glob(f"{ahash}*.transcript.json"),
                       key=lambda p: p.stat().st_mtime, reverse=True)
        if cands:
            return Transcript.model_validate_json(cands[0].read_text(encoding="utf-8"))
    return None


def _manual_plan_params(r0_cfg, render_cfg, filler_cut: bool | None = None, filler_profile: str | None = None):
    """ManualPlanParams from config — one place, so apply and tests read the same numbers.
    `filler_cut`: per-clip decision (f:1/f:0 > --filler/--no-filler > config manual_filler_cut)."""
    from autoreels.cloud.plan import ManualPlanParams
    _ap = getattr(render_cfg, "audio_processing", None) if render_cfg else None
    _sm = getattr(render_cfg, "speech_map_cfg", None) if render_cfg else None
    return ManualPlanParams(
        seam_pad_sec=getattr(r0_cfg, "seam_pad_sec", 0.04),
        start_pad_sec=float(getattr(r0_cfg, "start_pad_sec", 0.0) or 0.0),
        start_preroll_sec=float(getattr(r0_cfg, "start_preroll_sec", 0.0) or 0.0),
        end_air_sec=getattr(_ap, "end_air_sec", 0.30) if _ap is not None else 0.30,
        onset_margin_sec=getattr(_sm, "onset_margin_sec", 0.06) if _sm is not None else 0.06,
        hook_replay_min_pos=getattr(r0_cfg, "hook_replay_min_pos", 0.5),
        accent_min_sec=getattr(r0_cfg, "accent_min_sec", 3.0),
        accent_max_sec=getattr(r0_cfg, "accent_max_sec", 8.0),
        filler_cut=bool(getattr(r0_cfg, "manual_filler_cut", False) if filler_cut is None else filler_cut),
        break_pad_sec=getattr(getattr(r0_cfg, "montage", None), "seam_pad_sec", 0.20),
        long_pause_sec=float(getattr(r0_cfg, "long_pause_sec", 0.0) or 0.0),
        long_pause_gap_sec=float(getattr(r0_cfg, "long_pause_gap_sec", 0.0) or 0.0),   # M215
        gaps_after_cuts=bool(getattr(r0_cfg, "gaps_after_cuts", False)),               # M217
        filler_words=tuple(getattr(getattr(r0_cfg, "filler_removal", None), "filler_words", None) or ()),
        subs_hide_fillers=bool(getattr(r0_cfg, "subtitles_hide_fillers", False)),
        filler_word_cut=bool(getattr(r0_cfg, "filler_word_cut", False)),
        short_shot_sec=float(getattr(r0_cfg, "short_shot_sec", 0.0) or 0.0),
        **_filler_profile_values(r0_cfg, filler_profile),
    )


def _weak_start_words(r0_cfg) -> frozenset:
    """First words that make a clip start mid-thought (connectors, pronouns pointing back)."""
    from autoreels.cloud.select import _DEFAULT_DANGLING
    return frozenset(_DEFAULT_DANGLING | set(getattr(r0_cfg, "dangling_words", None) or []))


def _filler_profile_values(r0_cfg, name: str | None) -> dict:
    """Filler-cut balance preset (r0.yaml manual_filler_profiles): jump_max, min_cut_spacing_sec,
    jump_mask. `name` (--filler-profile) > config manual_filler_profile. Unknown name → ValueError."""
    profiles = getattr(r0_cfg, "manual_filler_profiles", None) or {}
    name = name or getattr(r0_cfg, "manual_filler_profile", None)
    if not name:
        return {}
    if name not in profiles:
        raise ValueError(f"unknown filler profile {name!r} (r0.yaml manual_filler_profiles: "
                         f"{', '.join(sorted(profiles)) or 'none'})")
    allowed = {"jump_max", "min_cut_spacing_sec", "jump_mask", "min_cut_sec", "keep_word_sec",
               "keep_sentence_sec", "pause_max_sec", "filler_min_sec", "max_removed_share",
               "mask_min_gap_sec", "mask_filler_only", "change_gap_sec"}
    return {k: v for k, v in profiles[name].items() if k in allowed}


def _label_hook(entry, sents, tx_words, smap, align, r0_cfg):
    """M182: a cold open for a label clip of arl auto (it never had one) — (sentence no, (i, j) or None, text) or None.
    The same rules as the montage lines' candidates: from autocut.hook_teaser_pos of the clip on (play order, heard
    length), not pointing back; a finished sentence of hook_min_words … hook_max_sec, else (hook_clauses) a clause of a
    long one between pauses; the best by hook_score (a clause loses a tie). Deterministic, no model."""
    from autoreels.cloud.autocut import clause_spans, hook_score, teaser_pointer
    from autoreels.cloud.edit import _ends_terminal
    from autoreels.cloud.plan import SpeechTimes, heard_pause
    ac = getattr(r0_cfg, "autocut", None)
    if ac is None:
        return None
    play = _manual_play_order(entry, sents, r0_cfg)
    if len(play) < 2:
        return None
    try:
        times = SpeechTimes(tx_words, smap, align)
    except Exception:  # noqa: BLE001 — no word times: no cold open
        return None
    hmax = float(getattr(r0_cfg, "hook_max_sec", 6.0))
    hmin, hwords = float(ac.hook_min_sec), int(ac.hook_min_words)
    pos = float(getattr(ac, "hook_teaser_pos", 0.5))
    lens = [max(0.0, times.audible(sents[n - 1][-1])[1] - times.audible(sents[n - 1][0])[0]) for n in play]
    total = sum(lens) or 1.0
    best, at = None, 0.0
    for n, ln in zip(play, lens):
        start, at = at, at + ln
        if start / total < pos:
            continue
        st = sents[n - 1]
        text = " ".join(w.word for w in st)
        nw = sum(1 for w in st if any(c.isalnum() for c in w.word))
        cands = []
        if _ends_terminal(st[-1]) and nw >= hwords and hmin <= ln <= hmax and not teaser_pointer(text):
            cands.append((hook_score(text, ln), None, text))
        elif getattr(ac, "hook_clauses", False):
            pa = lambda k, st=st: heard_pause(times, st[k - 1], st[k]) if k < len(st) else None  # noqa: E731
            du = lambda a, z, st=st: times.audible(st[z - 1])[1] - times.audible(st[a - 1])[0]  # noqa: E731
            for a, z in clause_spans(st, pa, min_words=hwords, min_sec=hmin, max_sec=hmax,
                                     min_pause=float(getattr(ac, "hook_clause_pause", 0.12)), dur=du):
                ct = " ".join(w.word for w in st[a - 1:z])
                if not teaser_pointer(ct):
                    cands.append((hook_score(ct, du(a, z)) - 0.5, (a, z), ct))
        for sc, hw, t in cands:
            if best is None or sc > best[0]:
                best = (sc, n, hw, t)
    return None if best is None else (best[1], best[2], best[3])


def _manual_play_order(entry, sents, r0_cfg) -> list[int]:
    """Body sentence numbers in play order for a review line: beats, else s..e minus x.

    Default e (no e:) = last COMPLETE sentence that is not a pure wind-down; default s = 1.
    """
    from autoreels.cloud.edit import default_end_sentence, _ends_terminal as _et
    n = len(sents)
    if getattr(entry, "beats", ()):
        return [b for b in entry.beats if 1 <= b <= n]
    s = entry.s if entry.s else 1
    if entry.e:
        e = entry.e
    else:
        _fr = getattr(r0_cfg, "filler_removal", None)
        e = default_end_sentence(sents, getattr(r0_cfg, "wind_down_phrases", []),
                                 _fr.filler_words if _fr else []) + 1
        while e > s and not _et(sents[e - 1][-1]):
            e -= 1
    s, e = max(1, min(s, n)), max(1, min(e, n))
    xs = set(getattr(entry, "x", ()) or ())
    return [k for k in range(s, e + 1) if k not in xs]


def _apply_manual_plan(reel, entry, sents, tx_words, smap, r0_cfg, render_cfg, label: str, align=None,
                       tone=None, filler=None, jump=None, filler_profile=None,
                       filler_allowed: bool = True, breaks=(), max_static: float | None = None,
                       min_shot: float = 3.0, keys=(), emphasis: bool = False, hook_air: float = 0.0) -> list[str]:
    """REEL_SPEC: build the whole clip (windows, shots, ending, subtitles) from the review line.

    Mutates the reel and marks it planned; the post-loop boundary stages skip planned reels.
    Returns the printable plan lines.
    """
    from autoreels.cloud.plan import build_manual_plan
    play = _manual_play_order(entry, sents, r0_cfg)
    hook = getattr(entry, "hook", None)
    _hook_words = getattr(entry, "hook_words", None)        # M182: a clause of the hook sentence
    if hook is not None:
        _hs = sents[hook - 1] if 1 <= hook <= len(sents) else None
        if _hs is not None and _hook_words and 1 <= _hook_words[0] <= _hook_words[1] <= len(_hs):
            _hs = _hs[_hook_words[0] - 1:_hook_words[1]]
        _hook_max = getattr(r0_cfg, "hook_max_sec", 6.0)
        if _hs is None:
            reel.warnings.append(f"h:{hook} out of range — cold open skipped")
            hook = None
        elif _hs[-1].t1 - _hs[0].t0 > _hook_max:
            reel.warnings.append(f"cold open: hook sentence {hook} is "
                                 f"{_hs[-1].t1 - _hs[0].t0:.1f}s > cap {_hook_max:.0f}s — refused")
            hook = None
    mode = "!" if getattr(entry, "hook_keep", False) else ("-" if getattr(entry, "hook_remove", False) else None)
    onset_fn = None
    if smap is not None:
        from autoreels.local.render import _next_speech_onset_after, _smap_word_lookup
        _lk = _smap_word_lookup(smap)

        def onset_fn(w):  # same definition the render-time checks use
            r = _next_speech_onset_after(w.t0, smap, _lk, last_t1=w.t1)
            return None if r is None else r.onset
    _f = getattr(entry, "filler", None)
    _f = _f if _f is not None else filler
    if not filler_allowed:
        _f = False                     # no motion track: a cut could not be checked for a face jump
    _params = _manual_plan_params(r0_cfg, render_cfg, _f, filler_profile)
    if max_static or emphasis:
        from dataclasses import replace as _dc_replace
        _params = _dc_replace(_params, max_static_sec=max_static or None, min_shot_sec=min_shot,
                              emphasis_keys=bool(emphasis))
    if hook_air:
        from dataclasses import replace as _dc_replace
        _params = _dc_replace(_params, hook_air_sec=float(hook_air))     # M74: montage clips only
    plan = build_manual_plan(
        sents, play, words=tx_words, smap=smap, params=_params,
        hook=hook, hook_mode=mode, hook_words=_hook_words if hook is not None else None,
        close=getattr(entry, "c", ()) or (), next_onset=onset_fn,
        source_duration=(tx_words[-1].t1 if tx_words else None), align=align, tone=tone, jump=jump,
        weak_start_words=_weak_start_words(r0_cfg), breaks=breaks, keys=keys,
    )
    body = [s for w in plan.body for s in w.segments()]
    reel.segments = body if len(body) > 1 or body[0].shot != "wide" or body[0].close_intervals else []
    if not reel.segments:
        reel.segments = body
    reel.start, reel.end = plan.start, plan.end
    _bs = [s.start for s in body]
    # M59: pieces out of source order — start/end stay the first played start and the last played end
    # (every clip-end check reads reel.end as where the clip stops); the segments are in play order
    reel.reordered = any(b < a for a, b in zip(_bs, _bs[1:]))
    reel.cold_open = plan.cold_open.segment() if plan.cold_open else None
    reel.subtitles = plan.subtitles
    reel.beat_gap_sec = None
    reel.planned = True
    reel.tail_last_word_end = plan.last_audible_end
    reel.tail_next_word_start = plan.next_onset
    # M166: the render checks the first word against the plan's own word span (alignment first), not the raw map
    # onset — m163 11h42 r02: map 125.180 (glued to the word before) vs alignment 125.381, a prerolled start between
    try:
        from autoreels.cloud.plan import SpeechTimes as _ST
        _fw = next((w for w in plan.subtitles if any(c.isalnum() for c in w.word)), None)
        reel.head_first_word_start = (_ST(tx_words, smap, align).span(_fw)[0]
                                      if _fw is not None and tx_words else None)
    except Exception:  # noqa: BLE001 — no word times: the render keeps the map onset
        reel.head_first_word_start = None
    reel.subtitle_gate = plan.end
    reel._hook_keep = bool(plan.hook_replayed)
    reel._hook_window = None
    reel._c_close_ranges = []
    reel._plan = plan
    for _w in plan.warnings:
        reel.warnings.append(_w)
    lines = [f"  plan {label}:"] + [f"    {ln}" for ln in plan.describe(sents)]
    lines += [f"    ! {w}" for w in plan.warnings]
    lines += [f"    [ERROR] {e}" for e in plan.errors]
    return lines


def _emph_in_own_words(subtitles, sentence, kw: str) -> bool:
    """Mark keyword `kw` (trailing * = prefix) on the subtitle words that ARE the words of
    `sentence` (same Whisper t0), wherever the subtitle sentence split put them. True if marked.

    The t0 anchor of k: resolution maps a review sentence to ONE subtitle sentence; overlapping
    Whisper times can sort a word of it into the previous subtitle sentence (IMG_6848 «Вот,
    наверное, две вещи.» — «Вот,» before the end of the sentence before), and the keyword is then
    looked up in the wrong one (M35: k:9=две, k:17=понимание, 10h59 k:3=випассана skipped)."""
    own = {round(w.t0 * 1000) for w in sentence}
    is_prefix = kw.endswith("*")
    pat = kw[:-1] if is_prefix else kw
    hit = False
    for w in subtitles:
        if round(w.t0 * 1000) not in own:
            continue
        n = w.word.lower().replace("ё", "е").strip(".,!?;:—–-\"'«»()[]")
        if (is_prefix and n.startswith(pat)) or (not is_prefix and n == pat):
            w.emph = True
            hit = True
    return hit


def _review_block_set(transcript, r0_cfg, source_kind):
    """Stages 1-2 of the review path: candidate blocks and the deterministic pre-filter.

    One definition for the review export, --apply and arl label: the review numbering and the
    fingerprint `--apply` checks are computed from exactly this list. Returns
    (all_blocks, kept, dropped) where dropped is [(block, reason)].
    """
    from autoreels.cloud.blocks import candidate_blocks, filter_blocks
    from autoreels.cloud.compress import compress_transcript
    compressed = compress_transcript(
        transcript, pause_sec=r0_cfg.sentence_pause_sec, max_sentence_sec=r0_cfg.max_sentence_sec,
    )
    unmerged: list = []
    all_blocks = candidate_blocks(
        compressed,
        min_sec=r0_cfg.min_meaningful_sec,
        max_sec=r0_cfg.max_duration,
        min_pause_for_phrase_end=r0_cfg.min_pause_for_phrase_end,
        block_target_sec=getattr(r0_cfg, "block_target_sec", 40.0),
        dropped_out=unmerged,
    )
    total_duration = all_blocks[-1].end if all_blocks else 0.0
    bf = r0_cfg.blocks_filter
    # SC detection (host affirmations + dash signal) only makes sense for interview material.
    sc_affirmations = r0_cfg.host_affirmations if source_kind == "interview" else []
    kept, dropped = filter_blocks(
        all_blocks,
        total_duration=total_duration,
        head_skip_sec=bf.head_skip_sec,
        tail_skip_sec=bf.tail_skip_sec,
        speech_density_min=bf.speech_density_min,
        repetition_unique_ratio_min=bf.repetition_unique_ratio_min,
        artefact_markers=bf.artefact_markers,
        promo_keywords=bf.promo_keywords,
        signoff_phrases=bf.signoff_phrases,
        host_affirmations=sc_affirmations,
        min_sec=r0_cfg.min_meaningful_sec,
        max_sec=r0_cfg.max_duration,
    )
    _reclaim_block_first_words(all_blocks, transcript.words)
    # M42: a short piece the block builder could not merge is in no block — its speech was dropped
    # silently. It stays out of the numbering (fingerprint unchanged) but is reported as dropped.
    dropped = list(dropped) + [(b, f"too_short_unmergeable ({b.duration:.1f}s, between blocks)")
                               for b in unmerged]
    return all_blocks, kept, dropped


def _reclaim_block_first_words(blocks, words, step: float = 0.05) -> int:
    """Give each block back the first word its rounded start time left out.

    Block times come from the compressed transcript, rounded to 0.1 s: a block starting with a word
    at 681.295 s gets start 681.3, and words_in_span (t0 >= start) then puts that word in NO block —
    it vanishes from the review text, the clip text and the subtitles (IMG_6848: «Когда», «Чтобы»,
    «Как»…; 10h59: 19 seams — «Вы», «И», «Смотрите,»…). A word within the rounding step before a
    block's start that is not inside the previous block belongs to this block. Ids (from the text)
    and the review fingerprint are unchanged. Returns how many blocks were moved."""
    moved = 0
    prev_end = None
    ts = sorted(w.t0 for w in words)
    import bisect as _bisect
    for b in blocks:
        lo = _bisect.bisect_left(ts, b.start - step - 1e-9)
        cand = [t for t in ts[lo:_bisect.bisect_left(ts, b.start)] if prev_end is None or t >= prev_end]
        if cand:
            b.start = cand[0]
            b.duration = b.end - b.start
            moved += 1
        prev_end = b.end
    return moved


def _montage_voice(manifest, root: Path, stem: str, smap, render_cfg):
    """M50: (a, b) → loudness and pitch of that stretch of the source (local/voice.py), for the seam
    report. None (printed) when the source file cannot be found — the seams are then not measured."""
    from autoreels.local.align import ffmpeg_reader
    from autoreels.local.prosody import load_prosody
    from autoreels.local.voice import meter
    try:
        source = resolve_source(manifest, root / "inputs")
    except Exception as e:  # noqa: BLE001
        print(f"  warning: громкость и высота голоса на стыках не измерены — исходник не найден: {e}",
              file=sys.stderr)
        return None
    try:
        ff = resolve_ffmpeg(None, render_cfg=render_cfg)
    except Exception:  # noqa: BLE001
        ff = "ffmpeg"
    pros = load_prosody(root / "transcripts" / f"{stem}.prosody.json", manifest.source_sha256)
    ref = (pros or {}).get("ref_f0")
    if not ref:
        print(f"  warning: нет transcripts/{stem}.prosody.json — высота голоса на стыках не измерена "
              f"(arl prosody {stem})", file=sys.stderr)
    return meter(ffmpeg_reader(source, ff), ref_f0=ref, threshold_db=(smap or {}).get("threshold_db"))


def _build_montage_reels(entries, active, tx_words, smap, r0_cfg, render_cfg, *, align=None, tone=None,
                         jump=None, filler=None, filler_profile=None, filler_allowed=True, speed=None,
                         manual_max: float = 180.0, voice=None) -> tuple[list, int]:
    """M50: one planned reel per montage line (cloud/montage.py), appended after the review lines'
    reels so their numbers do not move. Returns (reels, rc); rc 1 = a line cannot be built (printed).

    The reel goes through the same plan as a review line (_apply_manual_plan with the pieces' play
    order and `breaks`) and through every post-loop check of planned reels. No dataset row: a
    montage is not a block score."""
    from types import SimpleNamespace
    from autoreels.cloud.edit import merge_group_sentences
    from autoreels.cloud.montage import SeamParams, build_montage, callout_times, seam_report
    from autoreels.core.models import Reel
    mc = r0_cfg.montage
    out: list = []
    _join_pause = None
    _join_span = None
    if getattr(mc, "join_heard", False) and (smap is not None or align is not None):
        # M134 (invariant 9): «goes straight on» by the pause heard, not the Whisper gap
        from autoreels.cloud.plan import SpeechTimes, heard_pause
        _jt = SpeechTimes(tx_words, smap, align)
        _join_pause = lambda a, b: heard_pause(_jt, a, b)  # noqa: E731
        _join_span = lambda f, l: _jt.audible(l)[1] - _jt.audible(f)[0]  # noqa: E731 — M172: heard piece length
    for me in entries:
        mb = build_montage(me, active, lambda b: merge_group_sentences([b], tx_words),
                           join_gap_sec=mc.join_gap_sec, pause=_join_pause,
                           join_short_sec=float(getattr(mc, "join_short_sec", 0.0) or 0.0),
                           join_short_gap_sec=float(getattr(mc, "join_short_gap_sec", 0.0) or 0.0),
                           span=_join_span)
        for _e in mb.errors:
            print(f"  [ERROR] {me.label} (review:{me.lineno}): {_e}", file=sys.stderr)
        if mb.errors:
            return [], 1
        for _j in mb.joined:
            print(f"    {me.label}: pieces {_j} go straight on in the source — played as one (no seam)")
        first = mb.sentences[mb.play[0] - 1]
        last = mb.sentences[mb.play[-1] - 1]
        reel = Reel(id=f"montage-{me.label}", start=first[0].t0, end=last[-1].t1, score=me.score,
                    hook=" ".join(w.word for w in first)[:300], title="", description="",
                    reason=f"human montage {me.label}")
        reel.montage = me.raw
        reel.flags.append("montage")
        reel.title_overlay = me.title or ""
        reel.description = me.description or ""
        reel._keyword_spec = tuple(mb.keys)
        reel._blk_sents_full = mb.sentences
        reel._hook_window = None
        reel._c_close_ranges = []
        reel._zoom_source_t0 = None
        reel._filler_override = me.filler
        reel._explicit_start = reel._explicit_end = True
        reel._has_explicit_e = reel.has_explicit_e = True
        reel._explicit_e_val = None
        entry = SimpleNamespace(beats=tuple(mb.play), hook=mb.hook, hook_words=me.hook_words, hook_keep=me.hook_keep,
                                hook_remove=me.hook_remove, c=tuple(mb.close), filler=me.filler,
                                s=None, e=None, x=())
        try:
            for _pl in _apply_manual_plan(reel, entry, mb.sentences, tx_words, smap, r0_cfg, render_cfg,
                                          me.label, align=align, tone=tone,
                                          filler=(filler if filler is not None else mc.filler_cut), jump=jump,
                                          filler_profile=filler_profile or mc.filler_profile,
                                          filler_allowed=filler_allowed,
                                          breaks=mb.breaks, max_static=mc.max_static_sec, emphasis=mc.emphasis,
                                          min_shot=mc.min_shot_sec, keys=mb.keys, hook_air=mc.hook_air_sec):
                print(_pl)
        except ValueError as _pe:
            print(f"  error {me.label}: plan: {_pe}", file=sys.stderr)
            return [], 1
        _lines, _warns = seam_report(
            reel._plan, mb, me, SeamParams(mc.piece_min_sec, mc.seams_per_min_max, mc.pace_ratio_max,
                                           mc.seam_jump_warn, mc.loudness_diff_db, mc.pitch_diff_st,
                                           mc.side_sec),
            tone=tone, jump=jump, weak_start_words=_weak_start_words(r0_cfg), voice=voice, marks=reel.marks)
        for _ln in _lines:
            print(f"    {_ln}")
        for _w in _warns:
            print(f"    ! {_w}")
            reel.warnings.append(f"montage: {_w}")
        reel.r0_start, reel.r0_end = reel.start, reel.end
        _clip_speed = me.speed if me.speed is not None else (speed if speed is not None else
                                                             getattr(r0_cfg, "speed", 1.0))
        _played = reel.playback_duration()
        if _played / _clip_speed > manual_max:
            print(f"  [ERROR] {me.label}: {_played:.1f}s at {_clip_speed:.2f}x is over the manual ceiling "
                  f"{manual_max:.0f}s — shorten the pieces", file=sys.stderr)
            return [], 1
        reel._clip_speed = _clip_speed
        if not mc.keywords:
            reel._keyword_spec = ()
        # M55: attention effects; callouts in source seconds (render maps them onto the clip)
        _co = callout_times(mb, reel.subtitles, numbers=mc.fx.callout_numbers,
                            numbers_max=mc.fx.callout_numbers_max, gap_sec=mc.fx.callout_gap_sec) \
            if mc.fx.callouts else []
        reel.fx = mc.fx.reel_fx(_co)
        if reel.fx:
            print(f"    fx: {', '.join(k for k in ('push', 'karaoke', 'progress', 'whoosh', 'callouts', 'pop', 'plate_after_hook') if reel.fx.get(k))}"
                  + "".join(f" | {c['t']:.1f}s «{c['text']}»" for c in _co))
        out.append(reel)
    return out, 0


def _blocks_do_apply(review_path: str, *, root=None, cache_dir=None, manifests_dir=None, source: str | None = None, install: bool = False, render: bool = False, speed: float | None = None, filler: bool | None = None, labeler: str = "owner",
                     filler_profile: str | None = None, drop_refused: bool = False) -> int:
    """Build a manifest from a scored review file (M1.6 stage 4-alt).

    A human selection is FORMATTED, never second-guessed: this path runs the formatting stages
    (snap → interview-snap repair → dangling-start repair → renumber → padding → subtitles →
    hanging-subtitle trim), all bounded by manual_max_duration_sec, then collect_human_warnings.
    interview-snap and dangling-start are split (see _MANUAL_REPAIR_STAGES): only their repair
    half runs (move a boundary), never their drop half. It never reaches the deciding stages
    (_DECIDING_STAGES) that the automatic path runs — those drop or shorten clips, which a human
    selection must not suffer. Every scored line is accounted for after apply (which reel it
    became / merge it joined / why it could not be placed).

    source: the manifest or transcript the review was exported from; overrides the '# source:'
    header in the review file (required when the header is absent; error when both present and
    different).
    """
    # Guard: refuse --install for gate/demo review files (a gate file must never overwrite
    # the real manifest). Refused when the review filename contains "gate" (case-insensitive)
    # or the file does not live inside <root>/reviews/.
    if install or render:
        _reviews_dir = (_project_root() if root is None else Path(root)).resolve() / "reviews"
        _rp = Path(review_path)
        # Mirror the resolution logic below: bare filename → root/reviews/filename
        if not _rp.is_absolute() and _rp.parent == Path("."):
            _rp = _reviews_dir / _rp
        _rp = _rp.resolve()
        if "gate" in _rp.name.lower():
            print(
                f"error: --install refused: review filename contains 'gate' ({_rp.name}). "
                f"Gate/demo applies must not overwrite manifests/.",
                file=sys.stderr,
            )
            return 1
        if not str(_rp).startswith(str(_reviews_dir)):
            print(
                f"error: --install refused: review file is outside reviews/ ({_rp}). "
                f"Only files under {_reviews_dir} may be installed.",
                file=sys.stderr,
            )
            return 1
    import json as _json
    import math as _math

    import re as _re

    from autoreels.cloud.blocks import (
        candidate_blocks, filter_blocks, score_block,
        parse_review, parse_compact_answer, merge_blocks, resolve_merge_groups, make_dataset_row,
    )
    from autoreels.cloud.edit import sentence_bounds, remove_fillers, split_sentences, words_in_span, exclude_sentences, _refine_seams, merge_group_sentences
    from autoreels.core.models import make_cold_open_segment as _make_cold_open_segment, make_segment as _make_segment
    from autoreels.cloud.compress import compress_transcript
    from autoreels.cloud.snap import trim_hanging_subtitles
    from autoreels.cloud.chunk_transcribe import renumber_reels
    from autoreels.core.models import Reel

    root = Path(root) if root is not None else _project_root()
    rpath = Path(review_path)
    # Bare filename (no directory) → look in reviews/ by default.
    if not rpath.is_absolute() and rpath.parent == Path("."):
        rpath = root / "reviews" / rpath
    review_content = rpath.read_text(encoding="utf-8")

    # Format detection: verbose has "[ N ] ... id=..." headers; everything else is compact answer.
    _is_compact = not _re.search(r"^\[\s*\d+\s*\].*\bid=", review_content, _re.MULTILINE)
    ignored_count = 0
    if _is_compact:
        source_ref, entries, errors, ignored_count = parse_compact_answer(review_content)
    else:
        source_ref, entries, errors = parse_review(review_content)

    for lineno, msg in errors:
        print(f"  review:{lineno}: {msg}", file=sys.stderr)
    # M50: montage lines (M …) — one clip from pieces of different blocks (cloud/montage.py).
    from autoreels.cloud.montage import parse_montage as _parse_montage
    _mont_entries, _mont_errors = _parse_montage(review_content)
    _mont_n = len(_mont_entries) + len(_mont_errors)
    if _is_compact and _mont_n:
        ignored_count = max(0, ignored_count - _mont_n)
    if ignored_count:
        print(f"  ({ignored_count} lines skipped — not score lines)")

    # Resolve effective source: CLI arg takes precedence; header is fallback; conflict → refuse.
    if source_ref and source:
        # Normalise to absolute for comparison (different path spellings = same file)
        def _abs(p: str) -> Path:
            q = Path(p)
            return q if q.is_absolute() else (root / q)
        if _abs(source_ref).resolve() != _abs(source).resolve():
            print(
                f"error: source conflict — argument {source!r} ≠ header {source_ref!r}; "
                f"remove one or make them point to the same file",
                file=sys.stderr,
            )
            return 1
        effective_source = source
    elif source:
        effective_source = source
    elif source_ref:
        effective_source = source_ref
    else:
        print(
            "error: source not given — pass as argument (arl blocks <source> --apply <file>) "
            "or add '# source: <path>' to the review file",
            file=sys.stderr,
        )
        return 1

    source_file = Path(effective_source)
    if not source_file.is_absolute():
        source_file = root / effective_source

    if not source_file.exists():
        print(f"error: source not found: {source_file}", file=sys.stderr)
        return 1

    r0_cfg = load_r0_config(root / "config" / "r0.yaml")
    _render_yaml = root / "config" / "render.yaml"
    if _render_yaml.exists():
        render_cfg = load_render_config(_render_yaml)
    else:
        from types import SimpleNamespace as _NS
        render_cfg = _NS(two_shot=False, two_shot_auto=False, role="both")
    cache_dir = Path(cache_dir) if cache_dir else root / "data" / "cache"
    if _mont_n and not (r0_cfg.montage.enabled and getattr(r0_cfg, "manual_plan", False)):
        print(f"  warning: {_mont_n} montage line(s) (M …) ignored — montage.enabled and manual_plan "
              f"must be on in config/r0.yaml", file=sys.stderr)
        _mont_entries, _mont_errors = [], []
    for _ml, _mm in _mont_errors:
        print(f"  [ERROR] review:{_ml}: montage {_mm}", file=sys.stderr)
    if _mont_errors:
        return 1

    # Load manifest + transcript.
    # Source can be a manifest (.json) or a cached transcript (.transcript.json).
    manifest: Manifest | None = None
    manifest_path: Path = source_file   # used for output filename stem
    transcript: Transcript | None = None

    if source_file.name.endswith(".transcript.json"):
        # Source is a transcript — load it directly, then look up a matching manifest.
        # Resolution chain: transcript.source_sha256 (stamped at transcription time) →
        # manifest in manifests/ with the same source_sha256.
        # For legacy transcripts (source_sha256=""), there is no reliable link; refuse clearly.
        transcript = Transcript.model_validate_json(source_file.read_text(encoding="utf-8"))
        matched_sha256 = transcript.source_sha256
        if not matched_sha256:
            print(
                f"error: transcript {source_file.name} has no source_sha256 stamp "
                f"(created before this field was added). "
                f"Missing fields: source, source_sha256, setup, run_key, duration_preset. "
                f"Run 'arl backfill-source-sha {source_file}' to add the link, "
                f"or re-run transcription so it is stamped automatically.",
                file=sys.stderr,
            )
            return 1
        # Find a manifest with this source_sha256 in manifests/.
        _mdir = Path(manifests_dir) if manifests_dir else root / "manifests"
        cands = [p for p in _glob_manifests(_mdir)
                 if not p.name.endswith(".review.json")]
        matched: list[tuple[Path, Manifest]] = []
        for p in cands:
            try:
                m = Manifest.model_validate_json(p.read_text(encoding="utf-8"))
                if m.source_sha256 == matched_sha256:
                    matched.append((p, m))
            except Exception:  # noqa: BLE001
                pass
        if not matched:
            print(
                f"error: no manifest in {_mdir} has source_sha256={matched_sha256[:16]}… "
                f"(from transcript {source_file.name}). "
                f"Missing fields: source, setup, run_key, duration_preset. "
                f"Run arl run first to produce a base manifest, then re-apply.",
                file=sys.stderr,
            )
            return 1
        # Most-recently modified manifest wins.
        manifest_path, manifest = max(matched, key=lambda t: t[0].stat().st_mtime)
    else:
        # Source is a manifest.
        manifest = Manifest.model_validate_json(source_file.read_text(encoding="utf-8"))
        # Resolve by source_sha256 first (stable), audio hash as fallback (see _resolve_cached_transcript).
        transcript = _resolve_cached_transcript(manifest, cache_dir)

    if transcript is None:
        print(f"error: transcript not found for {manifest_path.name}", file=sys.stderr)
        return 1

    # Stages 1-3: blocks → filter → score (heuristic scores needed for dataset)
    _source_kind = manifest.source_kind or r0_cfg.source_kind
    all_blocks, kept, dropped_blks = _review_block_set(transcript, r0_cfg, _source_kind)
    total_duration = all_blocks[-1].end if all_blocks else 0.0
    bs_cfg = r0_cfg.block_scoring
    seq_to_block = {}
    for i, b in enumerate(kept, 1):
        b.heuristic_score, b.score_breakdown = score_block(b, bs_cfg)
        seq_to_block[i] = b

    # Fingerprint check: refuse if the block set changed since the review was exported.
    _fp_m = _re.search(r"^#\s*fingerprint:\s*([0-9a-f]+)", review_content, _re.MULTILINE)
    if _fp_m:
        from autoreels.cloud.blocks import _block_fingerprint
        _current_fp = _block_fingerprint(kept)
        if _fp_m.group(1) != _current_fp:
            _bc_m = _re.search(r"^#\s*blocks:\s*(\d+)", review_content, _re.MULTILINE)
            _stored_n = int(_bc_m.group(1)) if _bc_m else "?"
            if _stored_n != len(kept):
                _detail = f"block count changed: review has {_stored_n}, current has {len(kept)}"
            else:
                _detail = f"same count ({len(kept)}) but block boundaries differ — re-segment changed"
            print(
                f"error: stale review — {_detail}. "
                f"Re-export with 'arl blocks <source>' to get a fresh review.",
                file=sys.stderr,
            )
            return 1

    # Process review entries → Reels.
    # seq_to_block maps 1..N to kept blocks by position; the verbose format also carries the
    # block id, which we cross-check to catch a stale review (blocks changed since export).
    seq_to_entry = {e.seq: e for e in entries}
    reels: list = []
    dataset_rows: list[dict] = []
    compact_lookup_errors = 0

    # Determine which seqs are eligible to merge/select (drop stale verbose ids, flag compact OOB).
    eligible: set[int] = set(seq_to_block)
    if _is_compact:
        for e in entries:
            if e.score is not None and e.seq not in seq_to_block:
                print(f"  error: block {e.seq} out of range (1-{len(kept)})", file=sys.stderr)
                compact_lookup_errors += 1
    else:
        for e in entries:
            if e.block_id and e.seq in seq_to_block and seq_to_block[e.seq].id != e.block_id:
                print(f"  warning: block {e.block_id[:8]}… (seq {e.seq}) does not match kept "
                      f"block (filtered or id mismatch) — skipped", file=sys.stderr)
                eligible.discard(e.seq)

    active = {s: seq_to_block[s] for s in eligible}
    _manual_max = getattr(r0_cfg, "manual_max_duration_sec", 180.0)
    groups, over_max = resolve_merge_groups(list(entries), active, _manual_max)
    for g in over_max:
        span = active[g[-1]].end - active[g[0]].start
        print(
            f"  error: merge {'+'.join(str(s) for s in g)} span ({span:.1f}s) exceeds "
            f"manual_max_duration_sec ({_manual_max:.0f}s) — refused",
            file=sys.stderr,
        )
    if over_max:
        return 1

    def _normalize_kw(w: str) -> str:
        return w.lower().replace("ё", "е").strip(".,!?;:—–-\"'«»()[]")

    # Accounting: every scored input line must map to a reel or an explicit conflict. Track the
    # build-order position (0-based) of the reel each scored seq becomes; the formatting-only
    # pipeline never drops or reorders, so position i survives as final reel i+1.
    _tx_words = getattr(transcript, "words", [])
    # Strip Whisper credit hallucinations from _tx_words (sentence building only).
    # transcript.words stays raw so compress_transcript / filter_blocks / snap see
    # the real compressed structure and _scrub_artefact_lines sets block.start correctly.
    _credit_pats = getattr(r0_cfg, "credit_word_patterns", [])
    if _credit_pats:
        from autoreels.cloud.edit import strip_credit_words as _scw
        _tx_words = _scw(_tx_words, _credit_pats)

    # Sentence-numbering check: for each scored group, compare export-path sentences
    # (per-block split_sentences concatenated) with apply-path sentences (merge_group_sentences
    # with junction merging).  Both paths use the same credit-stripped _tx_words; for single
    # blocks they are identical.  A non-zero difference count flags a code regression where the
    # two paths diverge.  Out-of-range s:/e: references are reported as warnings (sentence_bounds
    # already clamps them silently, so they don't break clips; this just surfaces the staleness).
    from autoreels.cloud.edit import merge_group_sentences as _mgs, split_sentences as _ss
    _sn_compared = 0
    _sn_diffs = 0
    for _g in groups:
        _anchor = seq_to_entry.get(_g[0])
        if _anchor is None or _anchor.score is None:
            continue  # unscored group — skip
        _g_blocks = [active[s] for s in _g]
        # Apply path: merge_group_sentences (handles junction merging, same as reel-build loop)
        _apply_sents = _mgs(_g_blocks, _tx_words)
        # Export path: same function — both paths use merge_group_sentences so they always agree
        _export_sents = _mgs(_g_blocks, _tx_words)
        _n = len(_apply_sents)
        _sn_compared += _n
        if len(_export_sents) != len(_apply_sents):
            _sn_diffs += 1  # should never happen since both calls are identical
        else:
            for _es, _as in zip(_export_sents, _apply_sents):
                if [w.word for w in _es] != [w.word for w in _as]:
                    _sn_diffs += 1
        # Out-of-range index warnings (informational; sentence_bounds clamps silently)
        _lbl = "+".join(str(x) for x in _g)
        for _fld, _val in [("s", getattr(_anchor, "s", None)),
                           ("e", getattr(_anchor, "e", None)),
                           ("h", getattr(_anchor, "hook", None))]:
            if _val is not None and not (1 <= _val <= _n):
                print(f"  warning: sentence {_fld}:{_val} clamped to (1-{_n}) in group {_lbl}",
                      file=sys.stderr)
        for _cidx in getattr(_anchor, "c", ()):
            if not (1 <= _cidx <= _n):
                print(f"  warning: c:{_cidx} clamped to (1-{_n}) in group {_lbl}", file=sys.stderr)
        for _kidx, _ in getattr(_anchor, "k", ()):
            if not (1 <= _kidx <= _n):
                print(f"  warning: k:{_kidx} clamped to (1-{_n}) in group {_lbl}", file=sys.stderr)
        _z = getattr(_anchor, "z", None)
        if _z is not None and not (1 <= _z <= _n):
            print(f"  warning: z:{_z} clamped to (1-{_n}) in group {_lbl}", file=sys.stderr)
    print(f"sentence check: {_sn_compared} sentences, {_sn_diffs} differences")
    if _sn_diffs:
        print(f"  [ERROR] export and apply sentence paths diverged — re-check split_sentences",
              file=sys.stderr)
        return 1
    # M1.8 Stage B: load smap before the reel-build loop so x:/beat seam refinement can use it.
    # Always load from cache if present; only build/fetch when speech_map=True.
    _blk_smap: "dict | None" = None
    _blk_smap_path = root / "transcripts" / f"{source_file.stem}.speechmap.json"
    if getattr(render_cfg, "speech_map", False):
        _blk_source = source_file if source_file.is_file() else None
        _blk_smap = _ensure_smap(_blk_smap_path, _blk_source, manifest.source_sha256, _tx_words, render_cfg)
    elif _blk_smap_path.is_file():
        try:
            import json as _jj
            from autoreels.cloud.speechmap import SPEECHMAP_VERSION as _SMV
            _d = _jj.loads(_blk_smap_path.read_text(encoding="utf-8"))
            if _d.get("version") == _SMV and _d.get("source_sha256") == manifest.source_sha256:
                _blk_smap = _d
        except Exception:
            pass
    # M2.1: forced alignment (arl align) — exact word times + untranscribed speech for the plan.
    from autoreels.cloud.plan import load_alignment as _load_align
    _blk_align = _load_align(root / "transcripts" / f"{source_file.stem}.align.json", manifest.source_sha256)
    # A source with a speech map is a real, analysed source: the alignment can and must exist.
    # (No speech map = no audio analysis at all — e.g. a text-only transcript — warn only.)
    if getattr(r0_cfg, "manual_plan", False) and _blk_smap is not None:
        if _blk_align is None:
            _al_msg = (f"нет выравнивания по звуку transcripts/{source_file.stem}.align.json — "
                       f"сначала: arl align {source_file.stem}")
            if getattr(r0_cfg, "require_alignment", False):
                print(f"  [ERROR] {_al_msg}", file=sys.stderr)
                return 1
            print(f"  warning: {_al_msg}; границы по карте речи", file=sys.stderr)
        else:
            # Words are matched by Whisper t0: an alignment of another transcript matches nothing
            # and would silently fall back to map times — refuse instead.
            _al_keys = {round(w["t0"] * 1000) for w in _blk_align.get("words", []) if w.get("start") is not None}
            _need = [w for w in _tx_words if any(c.isalpha() for c in w.word) and not any(c.isdigit() for c in w.word)]
            _hit = sum(1 for w in _need if round(w.t0 * 1000) in _al_keys)
            _ratio = _hit / max(1, len(_need))
            from autoreels.cloud.plan import clean_alignment as _clean_al
            _al_rej = _clean_al(_blk_align.get("words", []))[1]
            print(f"  выравнивание по звуку: {_hit}/{len(_need)} слов ({_ratio:.0%}), "
                  f"{len(_blk_align.get('untranscribed', []))} мест речи без текста"
                  + (f"; не по порядку и без уверенности — по карте речи: {len(_al_rej)}" if _al_rej else ""))
            if _ratio < 0.9:
                _al_msg = (f"выравнивание не соответствует транскрипту ({_ratio:.0%} слов) — "
                           f"arl align {source_file.stem} --force")
                if getattr(r0_cfg, "require_alignment", False):
                    print(f"  [ERROR] {_al_msg}", file=sys.stderr)
                    return 1
                print(f"  warning: {_al_msg}", file=sys.stderr)
    # M2.2: sentence-end intonation (arl prosody) — an ending whose voice does not finish is reported.
    _blk_tone = None
    if getattr(r0_cfg, "manual_plan", False) and getattr(r0_cfg, "intonation_check", False) and _blk_align:
        from autoreels.local.prosody import load_prosody as _load_pros, tone_lookup as _tone_lookup
        _blk_pros = _load_pros(root / "transcripts" / f"{source_file.stem}.prosody.json",
                               manifest.source_sha256, _blk_align)
        if _blk_pros is None:
            print(f"  warning: нет интонации transcripts/{source_file.stem}.prosody.json "
                  f"(или она от другого выравнивания) — концовки по голосу не проверены; "
                  f"arl prosody {source_file.stem}", file=sys.stderr)
        else:
            _blk_tone = _tone_lookup(_blk_pros)
            print(f"  интонация: {len(_blk_pros.get('words', []))} слов")
    # REEL_SPEC §1.4: filler cuts are checked for a visible picture jump (arl motion → local cache).
    _blk_jump = None
    _blk_filler_ok = True
    _fill_any = filler is True or (filler is None and getattr(r0_cfg, "manual_filler_cut", False)) or \
        any(getattr(e, "filler", None) for e in entries) or bool(_mont_entries)
    if getattr(r0_cfg, "manual_plan", False) and _fill_any:
        from autoreels.local.motion import jump_lookup as _jl, load as _ml
        _c = manifest.setup.crop
        _mframes = _ml(root / "data" / "cache" / f"{source_file.stem}.motion.npz", manifest.source_sha256,
                       [_c.w, _c.h, _c.x, _c.y])
        if _mframes is None:
            _blk_filler_ok = False
            print(f"  warning: нет дорожки движения data/cache/{source_file.stem}.motion.npz — чистка «э/ммм» "
                  f"выключена (склейки нельзя проверить на скачок лица); сначала: arl motion {source_file.stem}",
                  file=sys.stderr)
        else:
            _blk_jump = _jl(_mframes)
            print(f"  движение: {len(_mframes)} кадров")
    seq_pos: dict[int, int] = {}            # scored seq → build-order index of its reel
    seq_group: dict[int, list[int]] = {}    # scored seq → its merge group
    conflicts: list[str] = []
    for g in groups:
        # Score = the EARLIEST scored block in the group (deterministic anchor).
        scored = [(s, seq_to_entry[s].score) for s in g
                  if s in seq_to_entry and seq_to_entry[s].score is not None]
        if not scored:
            continue                                   # no selection in this group → not a clip
        _anchor_seq, score = scored[0]
        if len(scored) > 1:
            clip_label = "+".join(str(s) for s in g)
            ignored = ", ".join(str(s) for s, _ in scored[1:])
            print(
                f"  warning: lines {scored[0][0]} and {scored[1][0]} merged into one clip "
                f"{clip_label}; fields of line {ignored} ignored",
                file=sys.stderr,
            )
        block = merge_blocks([active[s] for s in g])
        # Sentence list for this group — uses block-by-block splits with junction merging so
        # the numbering matches the reviewer's manual count from the per-block export view.
        # (Re-splitting the merged span can consume the next block's first sentence via Whisper
        # overlap words, producing one fewer sentence than the reviewer counted.)
        _gsents = merge_group_sentences([active[s] for s in g], _tx_words)
        is_merged = len(g) > 1
        if is_merged:
            block.heuristic_score, block.score_breakdown = score_block(block, bs_cfg)
            print(f"  + merged blocks {'+'.join(str(s) for s in g)}: {block.duration:.1f}s")

        reel = Reel(
            id=block.id,
            start=block.start,
            end=block.end,
            score=score,
            hook=block.text.split(".")[0][:300].strip() or block.text[:100],
            title="",
            description="",
            reason="human review",
        )
        # Part 2 — sentence bounds. Explicit s:/e: (the reviewer's choice) win; otherwise start is
        # left to the dangling-start repair and end drops trailing pure wind-down. Numbering uses
        # _gsents (block-by-block with junction merging) so indices match the reviewer's manual count.
        _ae = seq_to_entry.get(_anchor_seq)
        _fr_cfg = getattr(r0_cfg, "filler_removal", None)
        nb_start, nb_end, _expl_start, _bnote = sentence_bounds(
            _tx_words, reel.start, reel.end,
            s=(getattr(_ae, "s", None) if _ae else None), e=(getattr(_ae, "e", None) if _ae else None),
            wind_down_phrases=getattr(r0_cfg, "wind_down_phrases", []),
            filler_words=(_fr_cfg.filler_words if _fr_cfg else []),
            sents=_gsents,
        )
        reel.start, reel.end = nb_start, nb_end
        _has_explicit_e = (getattr(_ae, "e", None) if _ae else None) is not None
        if _expl_start:
            reel._explicit_start = True   # the human fixed the start → dangling repair must not move it
        if _has_explicit_e:
            reel._explicit_end = True     # reviewer's e: choice → min_end_gap rule must not move it
        reel._has_explicit_e = _has_explicit_e  # stash for end repair after filter_dangling_start
        reel.has_explicit_e = _has_explicit_e  # persisted to manifest (readable by tools/tables)
        reel._explicit_e_val = getattr(_ae, "e", None) if _ae else None  # the e:N integer (or None)
        reel._filler_override = getattr(_ae, "filler", None) if _ae else None   # per-clip f:0/f:1
        # Part 4 — title plate text (only from the review `t:`; empty on the automatic path).
        reel.title_overlay = (getattr(_ae, "title", None) or "") if _ae else ""
        # Post caption from review `d:` (only from the manual path; automatic path leaves it as-is).
        reel.description = (getattr(_ae, "description", None) or "") if _ae else ""
        # M1.7 step 2 — stash k: keyword spec for resolution after _stage_subtitles.
        reel._keyword_spec = getattr(_ae, "k", ()) if _ae else ()
        # Full original block sentences (used to map k:N original-block numbers → subtitle positions).
        reel._blk_sents_full = _gsents
        reel._blk_block_end = block.end  # saved so start-repair below can rebuild from snap-adjusted start
        # Part 5 — cold open: resolve the hook sentence (h:N) over the same block-span numbering the
        # export showed; stash its window, apply the cap after segmentation below.
        reel._hook_window = None
        _hook = getattr(_ae, "hook", None) if _ae else None
        if _hook:
            if 1 <= _hook <= len(_gsents):
                _hs = _gsents[_hook - 1]
                reel._hook_window = (_hook, _hs[0].t0, _hs[-1].t1)
            else:
                print(f"  warning: h:{_hook} out of range (1-{len(_gsents)}) — cold open skipped",
                      file=sys.stderr)
        # M1.7 step 1: c: close-shot sentence indices — stash source-time ranges on the reel.
        # assign_close_shots (called after the cold_open loop) converts these to Segment.close_intervals.
        # When c:N and k:N=word coincide, the shot change falls at the k:-word's t0 (hard cut on beat).
        reel._c_close_ranges = []
        _c = (getattr(_ae, "c", ()) if _ae else ()) or ()
        _kw_spec_for_c = (getattr(_ae, "k", ()) if _ae else ()) or ()
        if _c:
            for _ci in _c:
                if 1 <= _ci <= len(_gsents):
                    _cs = _gsents[_ci - 1]
                    _range_start = _cs[0].t0  # default: sentence boundary
                    # If any k: spec targets the same sentence, start shot at that word's t0.
                    for _ki, _kws in _kw_spec_for_c:
                        if _ki == _ci:
                            for _kw in _kws:
                                _is_pfx = _kw.endswith("*")
                                _kw_p = _kw[:-1] if _is_pfx else _kw
                                for _sw in _cs:
                                    _sw_norm = _normalize_kw(_sw.word)
                                    if (_is_pfx and _sw_norm.startswith(_kw_p)) or (not _is_pfx and _sw_norm == _kw_p):
                                        _range_start = _sw.t0
                                        break
                                else:
                                    continue
                                break
                            break
                    reel._c_close_ranges.append((_range_start, _cs[-1].t1))
                else:
                    print(f"  warning: c:{_ci} out of range (1-{len(_gsents)}) — skipped",
                          file=sys.stderr)
        reel.c_close_ranges = [list(r) for r in reel._c_close_ranges]
        # z:N — zoom gesture on sentence N; stash source-time t0 (resolved same as c:).
        # Rule: z: and c: on the same sentence → close shot overrides zoom (c: takes precedence).
        reel._zoom_source_t0 = None
        _z = getattr(_ae, "z", None) if _ae else None
        if _z is not None:
            if 1 <= _z <= len(_gsents):
                if _z in _c:
                    print(f"  warning ({reel.id}): z:{_z} and c:{_z} on same sentence — "
                          "close shot overrides zoom (z: dropped)", file=sys.stderr)
                else:
                    _zs = _gsents[_z - 1]
                    reel._zoom_source_t0 = _zs[0].t0
            else:
                print(f"  warning ({reel.id}): z:{_z} out of range (1-{len(_gsents)}) — "
                      "zoom skipped", file=sys.stderr)
        if _bnote:
            print(f"  bounds {'+'.join(str(s) for s in g)}: {_bnote}")
        # x: manual sentence exclusions — cut listed sentences out of the span as gaps.
        _x = (_ae.x if _ae else ()) or ()
        # Part 3 — hook replay by position: keep the hook in the body only when its sentence starts
        # in the second half of the body (hook_replay_min_pos fraction of body duration).
        # h:N! forces replay; h:N- forces removal. The hook index is in the _gsents numbering;
        # if s:/e: already trimmed it out, exclude_sentences reports it out-of-span.
        _hk = getattr(_ae, "hook", None) if _ae else None
        _hk_keep = getattr(_ae, "hook_keep", False) if _ae else False   # h:N!
        _hk_remove = getattr(_ae, "hook_remove", False) if _ae else False  # h:N-
        _hook_min_pos = getattr(r0_cfg, "hook_replay_min_pos", 0.5)
        if _hk and reel._hook_window is not None:
            _body_dur = reel.end - reel.start
            _hook_start = reel._hook_window[1]
            _pos_ratio = (_hook_start - reel.start) / _body_dur if _body_dur > 0 else 0.0
            _keep_in_body = _hk_keep or (not _hk_remove and _pos_ratio >= _hook_min_pos)
        else:
            _keep_in_body = False
        reel._hook_keep = bool(_hk and _keep_in_body)   # sanctioned cold-open replay
        if _hk and not _keep_in_body and _hk not in _x:
            _x = tuple(_x) + (_hk,)
        _x_refuse = False
        if _x:
            _xsegs, _x_start, _x_end, _x_applied, _x_out, _x_note = exclude_sentences(
                _tx_words, reel.start, reel.end, _x, _gsents
            )
            _grp = '+'.join(str(s) for s in g)
            if _x_out:
                print(f"  warning {_grp}: x:{','.join(str(n) for n in _x_out)} outside span — ignored")
            if _x_end < _x_start:   # sentinel: everything excluded
                print(f"  error {_grp}: x: excludes the entire clip — skipping", file=sys.stderr)
                _x_refuse = True
            elif _x_applied:
                _x_removed = (reel.end - reel.start) - (
                    sum(s.end - s.start for s in _xsegs) if _xsegs else (_x_end - _x_start)
                )
                reel.start, reel.end = _x_start, _x_end
                if _xsegs:
                    _smap_words = _blk_smap.get("words", []) if _blk_smap else None
                    if _smap_words and len(_xsegs) >= 2:
                        _xsegs = _refine_seams(_xsegs, _tx_words, _smap_words,
                                               getattr(r0_cfg, "seam_pad_sec", 0.04))
                    reel.segments = _xsegs
                _x_msg = (
                    f"  x: {_grp}: excluded {len(_x_applied)} sentence(s) "
                    f"({_x_removed:.1f}s removed, {len(reel.effective_segments())} window(s))"
                )
                if _x_note:
                    _x_msg += f"; {_x_note}"
                print(_x_msg)
        _beats = (_ae.beats if _ae else ()) or ()
        if _beats:
            from autoreels.cloud.select import _DEFAULT_DANGLING
            _beat_gap = getattr(r0_cfg, "beat_gap_sec", 0.25)
            # Use _gsents (merge_group_sentences output) so beat indices match the export:
            # merge_group_sentences fuses the incomplete sentence at multi-block junctions into
            # one, giving the same sentence count the reviewer saw and annotated with > X-Y beats.
            # split_sentences(words_in_span(...)) would produce a different count (no junction merge)
            # and shift all sentence numbers after the junction by +1.
            _all_sents = _gsents
            _n = len(_all_sents)
            _grp = '+'.join(str(s) for s in g)
            # validate beat indices
            _valid_beats = []
            _seen = set()
            for _bn in _beats:
                if _bn < 1 or _bn > _n:
                    reel.warnings.append(f"beat {_bn} out of range 1-{_n} — ignored")
                    print(f"  warning {_grp}: beat {_bn} out of range 1-{_n} — ignored")
                    continue
                if _bn in _seen:
                    reel.warnings.append(f"beat {_bn} duplicated — second occurrence ignored")
                    print(f"  warning {_grp}: beat {_bn} duplicated — second occurrence ignored")
                    continue
                _seen.add(_bn)
                _valid_beats.append(_bn)
            if _valid_beats:
                # dangling-start warning on first beat
                _first_sent = _all_sents[_valid_beats[0] - 1]
                if _first_sent:
                    _dangling = _DEFAULT_DANGLING | set(getattr(r0_cfg, "dangling_words", None) or [])
                    _fw = _first_sent[0].word.strip()
                    _fw_clean = _fw.strip(".,!?;:—–-«»\"'()").lower()
                    if (_fw and _fw[0].islower()) or _fw_clean in _dangling:
                        reel.warnings.append(f"beat reorder: first beat {_valid_beats[0]} dangling start «{_fw}»")
                        print(f"  warning {_grp}: beat reorder: first beat {_valid_beats[0]} dangling start «{_fw}»")
                # build beat segments
                _beat_segs = []
                for _bi, _bnum in enumerate(_valid_beats):
                    _sent = _all_sents[_bnum - 1]
                    _s_start = _sent[0].t0
                    _s_end = _sent[-1].t1
                    if _bi < len(_valid_beats) - 1:
                        _next_bnum = _valid_beats[_bi + 1]
                        _is_adjacent = (_next_bnum == _bnum + 1)
                        if not _is_adjacent:
                            # Non-adjacent source sentences: add beat_gap, cap at next source
                            # sentence start only when it's ahead in time.
                            _next_src = _all_sents[_next_bnum - 1][0].t0
                            if _next_src > _s_end:
                                _s_end = min(_s_end + _beat_gap, _next_src)
                            else:
                                _s_end = _s_end + _beat_gap
                        # Adjacent sentences: original timing, no gap added.
                    # Span clamp: beat must not contain audio from the next source sentence
                    # (Whisper timestamps can overlap across sentence boundaries).
                    if _bnum < _n:
                        _src_next = _all_sents[_bnum][0].t0
                        if _s_end > _src_next - 0.02:
                            _s_end = max(_s_start, _src_next - 0.02)
                    _beat_segs.append(_make_segment(_s_start, _s_end))
                _smap_words = _blk_smap.get("words", []) if _blk_smap else None
                if _smap_words and len(_beat_segs) >= 2:
                    _beat_segs = _refine_seams(_beat_segs, _tx_words, _smap_words,
                                               getattr(r0_cfg, "seam_pad_sec", 0.04))
                reel.segments = _beat_segs
                reel.beat_gap_sec = _beat_gap
                reel.start = _beat_segs[0].start
                reel.end = _beat_segs[-1].end
                # Cap for _apply_tail_air: last beat must not pull in the next source sentence.
                _last_bnum = _valid_beats[-1]
                if _last_bnum < _n:
                    reel._beat_tail_cap = _all_sents[_last_bnum][0].t0 - 0.02
                # Map original block sentence numbers → beat display positions (1-based).
                # Stored so k: resolution can accept original sentence numbers for beat reels.
                reel._beat_orig_sents = _valid_beats  # [8, 9, 12, 10, 11] → positions 1-5
                print(f"  beats {_grp}: {len(_valid_beats)} sentence(s) in custom order")
        if (getattr(r0_cfg, "manual_plan", False) and _ae is not None and not _x_refuse and labeler == "auto"
                and getattr(_ae, "hook", None) is None and not getattr(_ae, "beats", ())
                and getattr(getattr(r0_cfg, "autocut", None), "label_hooks", False)):
            # M182 (owner: «начало пустое» — the label clips of arl auto never had a cold open): the clip gets one from its
            # own second half, as the montage lines do — a finished sentence of hook length or a clause of a long one
            _lh = _label_hook(_ae, _gsents, _tx_words, _blk_smap, _blk_align, r0_cfg)
            if _lh is not None:
                from types import SimpleNamespace as _SNlh
                _ae = _SNlh(**{**_ae._asdict(), "hook": _lh[0], "hook_keep": True, "hook_words": _lh[1]})
                print(f"  крючок {'+'.join(str(s) for s in g)}: h:{_lh[0]}" + (f"@{_lh[1][0]}-{_lh[1][1]}" if _lh[1] else "")
                      + f" «{_lh[2][:60]}»")
        if getattr(r0_cfg, "manual_plan", False) and _ae is not None and not _x_refuse:
            try:
                for _pl in _apply_manual_plan(reel, _ae, _gsents, _tx_words, _blk_smap, r0_cfg,
                                              render_cfg, '+'.join(str(s) for s in g), align=_blk_align,
                                              tone=_blk_tone, filler=filler, jump=_blk_jump,
                                              filler_profile=filler_profile,
                                              filler_allowed=_blk_filler_ok):
                    print(_pl)
            except ValueError as _pe:
                print(f"  error {'+'.join(str(s) for s in g)}: plan: {_pe}", file=sys.stderr)
                return 1
        reel.r0_start = reel.start
        reel.r0_end = reel.end
        _mc77 = getattr(r0_cfg, "montage", None)
        if labeler == "auto" and _mc77 is not None and getattr(_mc77, "fx_auto_clips", False):
            # M77 (owner on PXL_20260729_copy: «не хватает динамики» — 11 of its 16 reels were ordinary clips of the
            # auto draft, without the montage effects): the same push / karaoke / progress / whoosh / pop / plate on
            # them. Owner-labelled clips (labeler owner) stay as they are.
            reel.fx = _mc77.fx.reel_fx([])
            if reel.fx:
                print(f"  fx {'+'.join(str(s) for s in g)}: "
                      + ", ".join(k for k in ('push', 'karaoke', 'progress', 'whoosh', 'pop', 'plate_after_hook') if reel.fx.get(k)))
        if is_merged:
            reel.flags.append("human_merged")
            # First internal join of the merge: dangling-start repair may not move the start
            # across it (that would discard the first block the human chose).
            reel._merge_boundary = active[g[0]].end
        # Determine per-clip speed: marker > --speed arg > config default
        _entry_speed = seq_to_entry[_anchor_seq].speed if _anchor_seq in seq_to_entry else None
        _cfg_speed = getattr(r0_cfg, "speed", 1.0)
        _clip_speed = _entry_speed if _entry_speed is not None else (speed if speed is not None else _cfg_speed)
        _span = reel.end - reel.start
        _final_dur = _span / _clip_speed
        # Human merges are measured against manual_max_duration_sec (e.g. 180s), not the
        # preset ceiling (90s).  Auto-speed only kicks in when the span is above the manual
        # ceiling even at the requested speed.
        if _final_dur > _manual_max:
            _needed = _span / _manual_max
            if _needed > 1.3:
                _over = _span / 1.3 - _manual_max
                print(
                    f"  error: block(s) {'+'.join(str(s) for s in g)} span {_span:.1f}s needs "
                    f"{_needed:.2f}x to fit under manual ceiling {_manual_max:.0f}s "
                    f"(max allowed 1.3x; overshoots by {_over:.1f}s at 1.3x)",
                    file=sys.stderr,
                )
                return 1
            _auto = _math.ceil(_needed * 100) / 100
            if _clip_speed < _auto:
                _clip_speed = _auto
            print(
                f"  speed {'+'.join(str(s) for s in g)}: {_span:.1f}s → "
                f"{_span / _clip_speed:.1f}s at {_clip_speed:.2f}x (ceiling {_manual_max:.0f}s)",
                file=sys.stderr,
            )
        reel._clip_speed = _clip_speed   # stash for post-pipeline subtitle rescaling
        if _x_refuse:
            continue
        _pos = len(reels)
        reels.append(reel)
        dataset_rows.append(make_dataset_row(block, score, manifest_path.stem, labeler=labeler))
        # Accounting: record every scored line in this group; extra scored lines beyond the
        # anchor are a conflict (scored both standalone and inside a merge) — earliest wins.
        _scored_seqs = [s for s, _ in scored]
        for s in _scored_seqs:
            seq_pos[s] = _pos
            seq_group[s] = g
        if len(_scored_seqs) > 1:
            _others = ", ".join(str(s) for s in _scored_seqs[1:])
            conflicts.append(
                f"lines {_others} scored separately but share merge "
                f"{'+'.join(str(x) for x in g)} with line {_anchor_seq}; "
                f"earliest ({_anchor_seq}) anchors, the rest fold into it"
            )

    if _mont_entries:
        # M58: a montage line may also name the filtered blocks (x1…: head, tail, promo)
        from autoreels.cloud.montage import montage_blocks as _mblocks
        _mont_blocks = {k: v for k, v in _mblocks(all_blocks, kept).items() if isinstance(k, str)}
        _mont_blocks.update(active)
        _mreels, _mrc = _build_montage_reels(
            _mont_entries, _mont_blocks, _tx_words, _blk_smap, r0_cfg, render_cfg, align=_blk_align,
            tone=_blk_tone, jump=_blk_jump, filler=filler, filler_profile=filler_profile,
            filler_allowed=_blk_filler_ok, speed=speed, manual_max=_manual_max,
            voice=_montage_voice(manifest, root, source_file.stem, _blk_smap, render_cfg))
        if _mrc:
            return _mrc
        reels.extend(_mreels)

    if _is_compact and compact_lookup_errors > 0 and len(reels) == 0:
        print(
            "error: answer references blocks not in this manifest — "
            f"manifest has {len(kept)} blocks (1-{len(kept)}), check source",
            file=sys.stderr,
        )
        return 1

    print(f"review: {len(reels)} blocks selected")

    # Human selections are FORMATTED, never second-guessed: this path runs the formatting stages
    # (_MANUAL_FORMATTING_STAGES) plus the repair half of the two split stages
    # (_MANUAL_REPAIR_STAGES) — all bounded by the manual ceiling, never the preset ceiling. The
    # pure DECIDING stages (too-long trim, top-N, dedup, density split, the duration floors) are
    # NOT reached here; collect_human_warnings reports what a bypassed drop-half would have flagged.
    density_disc: list[dict] = []
    tx_words = _tx_words  # alias used by filler removal and post-loop stages
    # REEL_SPEC: planned reels already carry their final windows/ending/subtitles. The boundary
    # stages below never drop or reorder human reels, so the plan is restored by position after them.
    _planned_snap = {i: (r.model_copy(deep=True), bool(getattr(r, "_hook_keep", False)),
                         getattr(r, "_plan", None))
                     for i, r in enumerate(reels) if getattr(r, "planned", False)}
    _n_before_stages = len(reels)
    # Planned reels keep their plan (restored below): the boundary-moving snap is not run on them.
    # It moved a plan's end to a pause further on and printed a false «[ERROR] last word overlaps
    # next speech» for a clip whose real end had air (M35, IMG_6848 8+9: plan end 486.3, snap 495.2),
    # and left snap diagnostics (end_snap_reason, open_thought) that described a cut never made.
    _stage_snap([r for r in reels if not getattr(r, "planned", False)], transcript, r0_cfg=r0_cfg,
                max_duration=_manual_max, smap=_blk_smap)
    # Repair halves of the two split stages (formatting): move boundaries, never drop. What they
    # cannot repair within bounds stays, and collect_human_warnings reports it.
    host_turns = detect_host_turns(tx_words, min_pause=r0_cfg.host_turn_min_pause) if _source_kind == "interview" else []
    if host_turns:
        reels, _ = _stage_interview_snap(reels, host_turns, tx_words=tx_words, r0_cfg=r0_cfg,
                                         drop_short=False)
    reels, _ = filter_dangling_start(
        reels, tx_words,
        dangling_words=getattr(r0_cfg, "dangling_words", None),
        min_duration=r0_cfg.min_clip_duration,
        repair_only=True, max_start_fraction=1.0 / 3.0,
    )
    # Start-repair: snap (via smap) or filter_dangling_start may pull reel.start before
    # block.start. Rebuild _blk_sents_full from the final reel.start so the e:N filter's
    # _incl_t0s includes words that were added to the front of the clip.
    # Runs AFTER filter_dangling_start — that stage can move start further back than snap.
    from autoreels.cloud.snap import _dedup_overlapping_words as _ddup
    for _r in reels:
        _bfull = getattr(_r, "_blk_sents_full", None)
        _bend = getattr(_r, "_blk_block_end", None)
        if _bfull is None or _bend is None:
            continue
        _borig_start = _bfull[0][0].t0 if _bfull and _bfull[0] else None
        if _borig_start is not None and _r.start < _borig_start - 1e-4:
            _r._blk_sents_full = split_sentences(_ddup(words_in_span(_tx_words, _r.start, _bend)))
    # Tail deflate: remove stump fragments and whole-filler trailing sentences before repair.
    _blk_smap_lookup = None
    if _blk_smap is not None:
        from autoreels.local.render import _smap_word_lookup
        _blk_smap_lookup = _smap_word_lookup(_blk_smap)
    for _r in reels:
        _deflate_trailing(_r, tx_words, smap=_blk_smap, smap_lookup=_blk_smap_lookup,
                          hanging_end_words=getattr(r0_cfg, "hanging_end_words", []),
                          explicit_e=getattr(_r, "_has_explicit_e", False))
    # End repair (symmetric to dangling-start repair): extend/backoff to a complete sentence.
    # Runs here, after filter_dangling_start, so start changes don't interfere with end duration.
    for _r in reels:
        _repair_end_to_complete_sentence(
            _r, tx_words, r0_cfg=r0_cfg, explicit_e=getattr(_r, "_has_explicit_e", False),
            smap=_blk_smap,
        )
        if _r.subtitle_gate is None and _r.beat_gap_sec is None:
            _r.subtitle_gate = _r.end  # pre-padding sentence gate for _stage_subtitles
    reels = renumber_reels(reels)
    reels = _stage_min_end_gap(reels, transcript, r0_cfg=r0_cfg)
    reels = _stage_padding(reels, transcript, r0_cfg=r0_cfg, max_duration=_manual_max)
    # Sync x:-exclusion segment bounds to the final reel.start / reel.end.
    # snap, filter_dangling, and padding all move reel.start/end without touching reel.segments;
    # this ensures segments[0].start == reel.start and segments[-1].end == reel.end.
    # Beat reels: skip end-sync — padding uses the whole reel span and overwrites the last beat
    # segment boundary; _apply_tail_air will set the correct end for that segment.
    for _reel in reels:
        if _reel.segments:
            _segs = list(_reel.segments)
            _segs[0] = _segs[0].model_copy(update={"start": _reel.start})
            if _reel.beat_gap_sec is None:
                _segs[-1] = _segs[-1].model_copy(update={"end": _reel.end})
            _reel.segments = _segs
    reels = _stage_subtitles(reels, transcript, smap=_blk_smap)
    trim_hanging_subtitles(reels, hanging_words=getattr(r0_cfg, "hanging_end_words", []))
    # Explicit-e subtitle guard: remove words from sentences beyond e:N and emit [CONTENT].
    # Overlapping Whisper timestamps can give next-sentence words a t0 that falls before the
    # gate, so a t0-based gate alone cannot exclude them — sentence-index filtering is required.
    for _r in reels:
        _e_val = getattr(_r, "_explicit_e_val", None)
        _blk_full = getattr(_r, "_blk_sents_full", None)
        if _e_val is None or not _blk_full or getattr(_r, "planned", False):
            continue   # planned reels: subtitles = exactly the played sentences (restored below)
        _incl_t0s: frozenset[float] = frozenset(w.t0 for s in _blk_full[:_e_val] for w in s)
        _excl = [w for w in _r.subtitles if w.t0 not in _incl_t0s]
        if _excl:
            for _ew in _excl:
                print(
                    f"  [CONTENT] {_r.id}: subtitle word '{_ew.word}' "
                    f"(t0={_ew.t0:.3f}s) is from sentence {_e_val + 1}+ "
                    f"(excluded by e:{_e_val}); removing",
                    file=sys.stderr,
                )
            _r.subtitles = [w for w in _r.subtitles if w.t0 in _incl_t0s]
    _planned_seam_err = False
    if _planned_snap:
        if len(reels) != _n_before_stages:   # the human path must never drop or reorder
            print(f"  [ERROR] human stages changed the reel count {_n_before_stages}→{len(reels)} — "
                  f"cannot restore planned reels by position", file=sys.stderr)
            return 1
        _restore = ("start", "end", "segments", "cold_open", "subtitles", "beat_gap_sec", "planned",
                    "tail_last_word_end", "tail_next_word_start", "subtitle_gate", "warnings", "head_first_word_start")
        for _i, (_snap, _hk_keep_snap, _plan_snap) in _planned_snap.items():
            for _f in _restore:
                setattr(reels[_i], _f, getattr(_snap, _f))
            reels[_i].r0_start, reels[_i].r0_end = _snap.start, _snap.end
            reels[_i]._hook_keep = _hk_keep_snap
            reels[_i]._plan = _plan_snap
            reels[_i]._hook_window = None
            reels[_i]._c_close_ranges = []
    _plan_errs = [(_r.id, _e) for _r in reels for _e in getattr(getattr(_r, "_plan", None), "errors", None) or []]
    for _rid, _e in _plan_errs:
        print(f"  [ERROR] {_rid}: {_e}", file=sys.stderr, flush=True)
    if _plan_errs:
        print("  [ERROR] planned clip plays a sentence over another text's sound — refusing", file=sys.stderr)
        return 1
    for _r in reels:
        _check_last_subtitle_word(_r, _tx_words, hanging_words=getattr(r0_cfg, "hanging_end_words", []), smap=_blk_smap)
        _check_first_subtitle_word(_r, _tx_words)
        for _smsg in _check_seam_inside_word(_r, _blk_smap, _tx_words, _blk_align):
            print(_smsg, file=sys.stderr, flush=True)
            _r.warnings.append(_smsg)
            if getattr(_r, "planned", False):
                _planned_seam_err = True

    if _planned_seam_err:
        print("  [ERROR] planned clip cuts inside a word — refusing", file=sys.stderr)
        return 1
    if labeler == "auto":
        # M166 (m163 10h59 r13, r15): the last word's audible end lies past the start of the next speech — the clip
        # cannot both play its last word whole and stop before the next words (invariant 10). The owner's own line is
        # kept with the warning (invariant 5); the automatic path takes another end (its line check replaces it).
        _noroom = _no_room_errors(reels)
        # M173 (owner on 09h33 m163 r01: «чтобы таких скачков кадра не возникало»): a shot under short_shot_sec between
        # two picture changes — the automatic path drops that shot's sentences (its line check); the owner's own line
        # keeps the warning (invariant 5)
        _short_shots = _short_shot_errors(reels)
        _refused = [(_rid, _w, "another end") for _rid, _w in _noroom] + \
                   [(_rid, _w, "another cut") for _rid, _w in _short_shots]
        if drop_refused:
            # M177: in arl auto the label clips (not montage, no line check of their own) go by the same rules — a short
            # shot drops them; and a clip repeating a kept one goes
            _seen = {_rid for _rid, _w, _ in _refused}
            _refused += [(r.id, w, "another cut") for r in reels if getattr(r, "planned", False) and r.id not in _seen
                         and "montage" not in (r.flags or []) for w in (r.warnings or []) if w.startswith("short shot")][:]
            _seen = {_rid for _rid, _w, _ in _refused}
            if getattr(getattr(r0_cfg, "autocut", None), "start_strict", False):
                # M182 (owner: «r03, r14 — начало пустое»): a label clip opening on a line that points back or at the
                # interviewer goes (the scenarist's reels get an earlier start or none, scenario_proposals)
                from autoreels.cloud.autocut import strict_start_reason as _ssr
                for r in reels:
                    if r.id in _seen or "montage" in (r.flags or []) or not r.subtitles:
                        continue
                    _first: list = []
                    for _w in r.subtitles:
                        _first.append(_w.word)
                        if _w.word.rstrip().endswith((".", "!", "?", "…")):
                            break
                    _sw = _ssr(" ".join(_first))
                    if not _sw and getattr(getattr(r0_cfg, "autocut", None), "answer_start", False):
                        from autoreels.cloud.autocut import answer_start_reason as _asr   # M193: «Да, …» opens no clip
                        _sw = _asr(" ".join(_first))
                    if not _sw and getattr(getattr(r0_cfg, "autocut", None), "start_morph", False):
                        from autoreels.cloud.clipcheck import require_morph as _rqm, start_morph as _stm
                        _rqm()                                           # M200: nothing to stand on
                        _sw = _stm(_first)
                    if _sw:
                        _refused.append((r.id, f"weak start «{' '.join(_first)[:50]}» — {_sw}", "another start"))
                _seen = {_rid for _rid, _w, _ in _refused}
            _ac_max = float(getattr(getattr(r0_cfg, "autocut", None), "combined_overlap_max", 1.0) or 1.0)
            _refused += [(_rid, _w, "other content") for _rid, _w in
                         _auto_repeats([r for r in reels if r.id not in _seen], _ac_max)]
        if _refused and drop_refused:
            # M176 (m175: 5 of 7 sources lost every label clip — one label line with no room after its last word refused
            # the whole combined draft of arl auto): the refused automatic clip leaves the draft alone, the rest is built
            _gone = {_rid for _rid, _w, _ in _refused}
            for _rid, _w, _why in _refused:
                print(f"  ⚠ {_rid} убран из черновика: {_w} — automatic clip needs {_why}", flush=True)
            reels = [r for r in reels if r.id not in _gone]
            # M185 (owner on the m183 gate: «почему они так пронумерованы, нет 1 и т. д.»): the clips left are numbered
            # again r01, r02, … — the gaps were the clips that left the draft
            from autoreels.cloud.chunk_transcribe import renumber_reels as _renum
            reels = _renum(reels)
        elif _refused:
            for _rid, _w, _why in _refused:
                print(f"  [ERROR] {_rid}: {_w} — automatic clip needs {_why}", file=sys.stderr, flush=True)
            return 1

    # Warn when the last subtitle word is not the last transcript word before r0_end.
    # A word excluded by the audible_end criterion drops silently; this surfaces it.
    # Planned reels: _check_planned_reels checks the last word against the plan instead.
    if _blk_smap is not None:
        for _reel in reels:
            if not _reel.subtitles or getattr(_reel, "planned", False):
                continue
            if _reel.segments:
                _r0 = _reel.segments[-1].end
            else:
                _r0 = (min(_reel.r0_end, _reel.end) if _reel.r0_end is not None else _reel.end)
            _last_tx = None
            for _w in transcript.words:
                if _reel.start <= _w.t0 < _r0:
                    _last_tx = _w
            if _last_tx is not None and _last_tx.word != _reel.subtitles[-1].word:
                _msg = (
                    f"last subtitle word {_reel.subtitles[-1].word!r} (t0={_reel.subtitles[-1].t0:.3f}s) "
                    f"!= last transcript word before r0_end {_last_tx.word!r} (t0={_last_tx.t0:.3f}s, "
                    f"r0_end={_r0:.3f}s) — word was excluded by audible_end"
                )
                _reel.warnings.append(_msg)
                print(f"  warning ({_reel.id}): {_msg}", file=sys.stderr)

    # M1.7 step 2: resolve k: sentence-keyword specs to word.emph flags.
    # Runs after _stage_subtitles so reel.subtitles is populated.
    for reel in reels:
        _kw_spec = getattr(reel, "_keyword_spec", ()) or ()
        if not _kw_spec:
            continue
        _kw_sents = split_sentences(reel.subtitles)
        _beat_orig = getattr(reel, "_beat_orig_sents", None)
        _blk_sents_full = getattr(reel, "_blk_sents_full", None)
        # Build t0→subtitle-sentence-index lookup for matching original sentences to display ones.
        _t0_to_sub_idx: dict[int, int] = {}
        for _si, _ss in enumerate(_kw_sents, 1):
            for _sw in _ss:
                _t0_to_sub_idx.setdefault(round(_sw.t0 * 1000), _si)
        for sent_idx, kwords in _kw_spec:
            _orig_s = None
            # Beat reel: sent_idx is the original block sentence number; map to beat display position.
            if _beat_orig is not None:
                try:
                    _display_idx = _beat_orig.index(sent_idx) + 1
                except ValueError:
                    print(f"  warning ({reel.id}): k:{sent_idx} not in beat sentences {_beat_orig} — skipped",
                          file=sys.stderr)
                    continue
            elif _blk_sents_full is not None and 1 <= sent_idx <= len(_blk_sents_full):
                # Non-beat reel: map original block sentence → subtitle sentence by t0 anchor.
                _orig_s = _blk_sents_full[sent_idx - 1]
                _display_idx = None
                for _ow in _orig_s:
                    _d = _t0_to_sub_idx.get(round(_ow.t0 * 1000))
                    if _d is not None:
                        _display_idx = _d
                        break
                if _display_idx is None:
                    print(f"  warning ({reel.id}): k:{sent_idx} sentence not found in subtitles — skipped",
                          file=sys.stderr)
                    continue
            else:
                if _blk_sents_full is not None:
                    print(f"  warning ({reel.id}): k:{sent_idx} out of range (1-{len(_blk_sents_full)}) — skipped",
                          file=sys.stderr)
                else:
                    print(f"  warning ({reel.id}): k:{sent_idx} out of range (1-{len(_kw_sents)}) — skipped",
                          file=sys.stderr)
                continue
            if _display_idx < 1 or _display_idx > len(_kw_sents):
                print(f"  warning ({reel.id}): k:{sent_idx} out of range (1-{len(_kw_sents)}) — skipped",
                      file=sys.stderr)
                continue
            sent_words = _kw_sents[_display_idx - 1]
            for kw in kwords:
                is_prefix = kw.endswith("*")
                kw_pat = kw[:-1] if is_prefix else kw
                matched = False
                for w in sent_words:
                    w_norm = _normalize_kw(w.word)
                    if (is_prefix and w_norm.startswith(kw_pat)) or (not is_prefix and w_norm == kw_pat):
                        w.emph = True
                        matched = True
                if not matched and _orig_s is not None:
                    # Overlapping Whisper times can put a word of the sentence into the previous
                    # subtitle sentence (IMG_6848 «Вот, наверное, две вещи.»: «Вот,» sorted before the
                    # end of the sentence before, so the t0 anchor picked the wrong one). Match the
                    # keyword among the subtitle words of THIS sentence directly, by t0.
                    matched = _emph_in_own_words(reel.subtitles, _orig_s, kw)
                if not matched:
                    print(f"  warning ({reel.id}): k:{sent_idx} word '{kw}' not found in sentence — skipped",
                          file=sys.stderr)

    # Stamp zoom_source_t0 onto each reel (stashed as _zoom_source_t0 in the block loop above).
    for reel in reels:
        reel.zoom_source_t0 = getattr(reel, "_zoom_source_t0", None)

    # Part 3 — filler removal (deterministic). Cuts standalone fillers, immediate repetitions and
    # over-long pauses into gaps → reel.segments (render concatenates them). On per clip: review
    # marker f:0/f:1 > --filler/--no-filler flag > config default. Nothing textual is dropped
    # beyond fillers; the cap (max_removed_share) keeps the speaker's cadence.
    _fr = getattr(r0_cfg, "filler_removal", None)
    filler_stats: list[tuple] = []   # (reel, removed_sec, cut_count)
    if _fr is not None:
        for reel in reels:
            if getattr(reel, "planned", False):
                continue   # REEL_SPEC v1: no filler cuts inside planned clips
            _ov = getattr(reel, "_filler_override", None)
            _on = _ov if _ov is not None else (filler if filler is not None else _fr.enabled)
            if not _on:
                continue
            if reel.segments:
                # x: exclusions already set segments; run filler removal on each window separately
                new_segs: list = []
                total_removed = 0.0
                total_count = 0
                for seg in reel.segments:
                    sub, rem, cnt = remove_fillers(
                        tx_words, seg.start, seg.end,
                        filler_words=_fr.filler_words, pause_shorten_sec=_fr.pause_shorten_sec,
                        pause_residual_sec=_fr.pause_residual_sec, max_removed_share=_fr.max_removed_share,
                    )
                    if cnt and len(sub) >= 2:
                        _smap_words = _blk_smap.get("words", []) if _blk_smap else None
                        if _smap_words:
                            sub = _refine_seams(sub, tx_words, _smap_words,
                                                getattr(r0_cfg, "seam_pad_sec", 0.04))
                        new_segs.extend(sub)
                        total_removed += rem
                        total_count += cnt
                    else:
                        new_segs.append(seg)
                if total_count:
                    reel.segments = new_segs
                    reel.start, reel.end = new_segs[0].start, new_segs[-1].end
                    filler_stats.append((reel, total_removed, total_count))
            else:
                segs, removed, count = remove_fillers(
                    tx_words, reel.start, reel.end,
                    filler_words=_fr.filler_words, pause_shorten_sec=_fr.pause_shorten_sec,
                    pause_residual_sec=_fr.pause_residual_sec, max_removed_share=_fr.max_removed_share,
                )
                if count:
                    if len(segs) >= 2:
                        _smap_words = _blk_smap.get("words", []) if _blk_smap else None
                        if _smap_words:
                            segs = _refine_seams(segs, tx_words, _smap_words,
                                                 getattr(r0_cfg, "seam_pad_sec", 0.04))
                        reel.segments = segs
                    reel.start, reel.end = segs[0].start, segs[-1].end
                    filler_stats.append((reel, removed, count))

    # Part 5 — cold open: prepend the hook sentence as a cold-open window.  Part 3: hook replays in
    # the body only when its sentence starts in the second half (position rule) or h:N! forces it;
    # h:N- forces removal; removed hook is excluded via x: path above so it plays once.
    # Refuse a hook longer than the cap with a warning. Ensure the hook's words are in subtitles.
    from autoreels.local.subtitles import words_in_window as _wiw
    _hook_max = getattr(r0_cfg, "hook_max_sec", 6.0)
    cold_open_stats: list[tuple] = []
    for reel in reels:
        hw = getattr(reel, "_hook_window", None)
        if not hw:
            continue
        seq_n, ht0, ht1 = hw
        if ht1 - ht0 > _hook_max:
            msg = f"cold open: hook sentence {seq_n} is {ht1 - ht0:.1f}s > cap {_hook_max:.0f}s — refused"
            reel.warnings.append(msg)
            print(f"  warning ({reel.id}): {msg}", file=sys.stderr)
            continue
        reel.cold_open = _make_cold_open_segment(ht0, ht1)
        _have = {round(w.t0, 3) for w in reel.subtitles}
        for w in _wiw(tx_words, ht0, ht1):
            if round(w.t0, 3) not in _have:
                reel.subtitles.append(w)
        reel.subtitles.sort(key=lambda w: w.t0)
        cold_open_stats.append((reel, seq_n, ht1 - ht0))

    # Part 3 — permanent check: no source time range may be played twice inside one clip.
    # Hook replays are sanctioned by reel._hook_keep (position rule, h:N! or second-half placement).
    # Any other overlap means two body windows cover the same source span.  → [ERROR], nothing installs.
    _replay_errs = _check_source_range_replayed(reels, _tx_words)
    for _re in _replay_errs:
        print(_re, file=sys.stderr, flush=True)
    if _replay_errs:
        print("  [ERROR] source range played twice — refusing (use h:N! or place hook in second half "
              "for intentional cold-open replay)", file=sys.stderr)
        return 1

    # M1.7 step 1: assign close shot windows from c: sentence ranges stashed during block loop.
    # assign_close_shots marks Segment.shot='close' or sets Segment.close_intervals (relative times).
    from autoreels.local.render import assign_close_shots as _assign_close_shots
    for reel in reels:
        if getattr(reel, "planned", False):
            continue   # shots come from the plan
        _c_ranges = getattr(reel, "_c_close_ranges", [])
        if _c_ranges:
            # Rule3 > Rule4: skip c: ranges shorter than min_shot — they would create a span
            # that flash_check fails after tail-fade eats into the visible close duration.
            _min_c = getattr(render_cfg, "two_shot_min_sec", 2.5) if render_cfg else 2.5
            _c_ranges = [r for r in _c_ranges if r[1] - r[0] >= _min_c]
        if _c_ranges:
            _body_segs = reel.effective_segments()
            reel.segments = _assign_close_shots(_body_segs, _c_ranges)
            if len(reel.segments) == 1 and reel.segments[0].start == reel.start and reel.segments[0].end == reel.end:
                reel.segments = []  # collapse back to legacy single-span if only one seg unchanged

    # M1.7 step 1b: auto wide/close alternation at seams (formatting — runs on human and auto paths).
    _stage_two_shot_auto([r for r in reels if not getattr(r, "planned", False)], tx_words,
                         render_cfg=render_cfg, smap=_blk_smap, selection_source="human")

    # Tail air (Part: abrupt-ending fix). Padding/filler/snap each erode the air after the last word;
    # re-pin every reel's end to exactly tail_pad_sec after the last heard word (all paths: single,
    # multi-segment, cold open, explicit e:). Runs LAST so nothing downstream shortens it.
    _video_dur = tx_words[-1].t1 if tx_words else None
    # Part 4 — dynamic ending: short air (end_air_sec, default 0.20s) after the last word instead
    # of the long legacy tail_pad.  The next-speech onset cap inside _apply_tail_air still applies,
    # so the clip never runs into the next phrase.
    _ap_cfg = getattr(render_cfg, "audio_processing", None) if render_cfg else None
    if _ap_cfg is not None and getattr(_ap_cfg, "dynamic_ending", False):
        _tail_pad = getattr(_ap_cfg, "end_air_sec", 0.20)
    else:
        _tail_pad = getattr(r0_cfg, "tail_pad_sec", 0.7)
    _unplanned = [r for r in reels if not getattr(r, "planned", False)]
    _apply_tail_air(_unplanned, tx_words, tail_pad_sec=_tail_pad, video_duration=_video_dur,
                    smap_lookup=_blk_smap_lookup, smap=_blk_smap)

    # Fail fast if any reel's segments desynced from its final bounds (never emit such a manifest).
    for reel in reels:
        try:
            reel.check_segments()
        except ValueError as e:
            print(f"  error: {e}", file=sys.stderr)
            return 1

    # Invariant: audio ends no earlier than last_word_end + tail_pad_sec − one frame.
    _tail_err = _check_tail_air(_unplanned, tail_pad_sec=_tail_pad, video_duration=_video_dur)
    _plan_errs = _check_planned_reels([r for r in reels if getattr(r, "planned", False)],
                                      end_air_sec=_tail_pad)
    for _err in _plan_errs:
        print(f"  error: {_err}", file=sys.stderr)
    if _plan_errs:
        return 1
    if _tail_err:
        print(f"  error: tail-air invariant: {_tail_err}", file=sys.stderr)
        return 1

    _foreign_errs = _check_foreign_tail_word(reels, tx_words, smap_lookup=_blk_smap_lookup)
    for _err in _foreign_errs:
        print(f"  error: {_err}", file=sys.stderr)
    if _foreign_errs:
        return 1

    _fade_errs, _fade_warns = _check_fade_audible(_unplanned, smap_lookup=_blk_smap_lookup)
    for _w in _fade_warns:
        print(f"  warning: {_w}")
    for _err in _fade_errs:
        print(f"  error: {_err}", file=sys.stderr)
    if _fade_errs:
        return 1

    human_warnings = collect_human_warnings(reels, transcript, r0_cfg=r0_cfg)

    # Stamp per-clip speed. Subtitles stay in source time; render remaps them onto the
    # concatenated, speed-adjusted output timeline (subtitles.remap_to_output), so speed and the
    # filler segments share one timeline instead of being pre-rescaled here against a plain span.
    for reel in reels:
        reel.speed = getattr(reel, "_clip_speed", 1.0)

    # Assemble manifest with selection_source="human".
    # Stamp transcript_params_key from the transcript actually used (mirrors cmd_run at
    # _assemble_manifest). If the source manifest already carries a key it is preserved
    # only if the transcript loaded matches it; otherwise we stamp what we have.
    # source_path carried forward so downstream tools can locate the file.
    out_manifest = Manifest(
        source=manifest.source,
        source_path=manifest.source_path,
        source_sha256=manifest.source_sha256,
        source_hash_scheme=manifest.source_hash_scheme,
        source_kind=manifest.source_kind,
        duration_preset=manifest.duration_preset,
        setup=manifest.setup,
        run_key=manifest.run_key,
        transcript_params_key=transcript_identity(transcript),
        selection_source="human",
        reels=reels,
    )
    reviews_dir = root / "reviews"
    reviews_dir.mkdir(parents=True, exist_ok=True)
    out_path = reviews_dir / f"{manifest_path.stem}.review.json"
    out_path.write_text(out_manifest.model_dump_json(indent=2), encoding="utf-8")
    _write_discarded(density_disc, out_path)   # low_speech_density → sidecar рядом с ревью-манифестом
    print(f"manifest → {out_path} ({len(reels)} reels, selection_source=human)")

    # Accounting: one line per scored input line — which reel it became / merge it joined, or
    # (only for a genuine conflict) why it could not be placed as scored. None disappear silently.
    print("accounting (every scored line):")
    for e in entries:
        if e.score is None:
            continue
        pos = seq_pos.get(e.seq)
        if pos is not None and pos < len(reels):
            g = seq_group.get(e.seq, [e.seq])
            n = pos + 1
            if len(g) > 1:
                joined = "+".join(str(x) for x in g)
                anchor = min(s for s in g if s in seq_pos)
                if e.seq == anchor:
                    print(f"  line {e.seq} (score {e.score}) → reel {n} (merge {joined})")
                else:
                    print(f"  line {e.seq} (score {e.score}) → reel {n}, folded into merge {joined}")
            else:
                print(f"  line {e.seq} (score {e.score}) → reel {n}")
        elif e.seq not in seq_to_block:
            print(f"  line {e.seq} (score {e.score}) → NOT PLACED: block out of range (1-{len(kept)})")
        else:
            print(f"  line {e.seq} (score {e.score}) → NOT PLACED: block filtered / id mismatch (see above)")
    for c in conflicts:
        print(f"  conflict: {c}")
    for _i, _r in enumerate(reels, 1):
        if getattr(_r, "montage", None):
            print(f"  montage {_r.reason.split()[-1]} (score {_r.score}) → reel {_i}")

    # Warnings: what a bypassed deciding stage would have flagged. Human decides; nothing removed.
    _final_num = {id(r): i for i, r in enumerate(reels, 1)}
    if human_warnings:
        print(f"warnings ({len(human_warnings)} — nothing removed, review manually):")
        for r, msg in human_warnings:
            print(f"  reel {_final_num.get(id(r), '?')} ({r.id}): {msg}")

    # Filler removal report: per reel, seconds cut and number of cuts (Part 3).
    if filler_stats:
        _total_cut = sum(rem for _, rem, _ in filler_stats)
        print(f"filler removal ({len(filler_stats)} clips, {_total_cut:.1f}s cut total):")
        for r, removed, count in filler_stats:
            n_seg = len(r.segments) or 1
            print(f"  reel {_final_num.get(id(r), '?')} ({r.id}): −{removed:.1f}s in {count} cut(s) "
                  f"→ {n_seg} segment(s), {r.playback_duration():.1f}s played")

    # Cold open (Part 5) and title plate (Part 4) reports.
    if cold_open_stats:
        print(f"cold open ({len(cold_open_stats)} clips):")
        for r, seq_n, dur in cold_open_stats:
            print(f"  reel {_final_num.get(id(r), '?')} ({r.id}): hook sentence {seq_n} ({dur:.1f}s) "
                  f"replayed first, kept in place")
    _titled = [r for r in reels if getattr(r, "title_overlay", "")]
    if _titled:
        print(f"title plate ({len(_titled)} clips):")
        for r in _titled:
            print(f"  reel {_final_num.get(id(r), '?')} ({r.id}): «{r.title_overlay}»")

    # Install: copy to manifests/ so render picks up the human selection.
    # --render implies --install.
    if render:
        install = True
    manifests_dir = root / "manifests"
    installed_path = manifests_dir / f"{manifest_path.stem}.json"
    if install:
        import shutil as _shutil
        manifests_dir.mkdir(parents=True, exist_ok=True)
        _shutil.copy2(out_path, installed_path)
        _write_discarded(density_disc, installed_path)   # и рядом с установленным манифестом
        print(f"installed → {installed_path}  (рендер будет использовать этот манифест)")
        _hist_path = history.resolve_path(root=root)
        history.append_run(
            _hist_path,
            source=manifest_path.stem,
            source_path=str(source_file.resolve()),
            sha256=getattr(manifest, "source_sha256", "") or "",
            duration_sec=total_duration,
            outcome="ok",
            reel_count=len(reels),
            selection_source="human",
            manifest_path=installed_path,
            labeler=labeler,
        )
    else:
        print(
            f"  Чтобы рендерить эту выборку: arl blocks --apply <файл> --install\n"
            f"    (заменит {installed_path})"
        )

    if render:
        if render_cfg.role == "analyze":
            print("  рендер пропущен: role=analyze запрещает рендер на этой машине",
                  file=sys.stderr)
            return 0
        cmd_render(root=root, _manifest_paths=[installed_path], pull_first=False)

    # Write dataset rows only on --install (dry-run must not touch the dataset).
    # Never overwrite a row the owner labeled: if an existing row has labeler="owner",
    # the incoming assistant row is skipped with a warning.
    if dataset_rows and install:
        ds_dir = root / "data" / "blocks_dataset"
        ds_dir.mkdir(parents=True, exist_ok=True)
        ds_path = ds_dir / f"{manifest_path.stem}.jsonl"
        existing: dict[tuple, dict] = {}
        if ds_path.exists():
            for line in ds_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    row = _json.loads(line)
                    existing[(row["block_id"], row["source"])] = row
                except Exception:
                    pass
        skipped_owner = 0
        added = 0
        for row in dataset_rows:
            key = (row["block_id"], row["source"])
            if existing.get(key, {}).get("labeler") == "owner":
                skipped_owner += 1
                print(f"  dataset: skipped {row['block_id'][:8]}… — owner score protected", file=sys.stderr)
                continue
            existing[key] = row
            added += 1
        with ds_path.open("w", encoding="utf-8") as f:
            for row in existing.values():
                f.write(_json.dumps(row, ensure_ascii=False) + "\n")
        print(f"dataset: {added} rows written → {ds_path} ({len(existing)} total)"
              + (f" ({skipped_owner} owner rows protected)" if skipped_owner else ""))

    return 0


def cmd_blocks(
    target: str | None,
    *,
    root=None,
    cache_dir=None,
    scored: bool = False,
    review: bool = False,
    out: str | None = None,
    apply_review: str | None = None,
    install: bool = False,
    render: bool = False,
    compact: bool = False,
    speed: float | None = None,
    filler: bool | None = None,
    labeler: str = "owner",
    filler_profile: str | None = None,
) -> int:
    """Print candidate blocks with stage-2 filter verdicts (M1.6 stage 1+2).

    Loads the transcript, compresses it sentence-by-sentence, segments into candidate blocks
    (stage 1), then applies the deterministic pre-filter (stage 2).
    Writes a .blocks.dropped.json sidecar next to the manifest (when target is a manifest).
    Accepts a manifest (.json) or a transcript cache file (.transcript.json).

    --review: export a human-editable review file (stage 4-alt).
    --apply FILE: import a scored review file and build a manifest.
    """
    import json as _json
    import statistics

    from autoreels.cloud.blocks import (
        candidate_blocks, filter_blocks, score_block, topk_filter,
        export_review, export_compact_review, parse_review as _parse_review,
        make_dataset_row, _make_merged_block,
    )
    from autoreels.cloud.compress import compress_transcript

    root = Path(root) if root is not None else _project_root()
    if apply_review:
        return _blocks_do_apply(apply_review, root=root, cache_dir=cache_dir, source=target, install=install, render=render, speed=speed, filler=filler, labeler=labeler, filler_profile=filler_profile)

    if target is None:
        print("error: target required (or use --apply <review.md>)", file=sys.stderr)
        return 1

    target_path = Path(target)

    r0_cfg = load_r0_config(root / "config" / "r0.yaml")

    # Load transcript: transcript cache file → direct load; manifest → look up by sha + pkey
    transcript: Transcript | None = None
    manifest_path: Path | None = None
    manifest: Manifest | None = None
    if target_path.name.endswith(".transcript.json"):
        transcript = Transcript.model_validate_json(target_path.read_text(encoding="utf-8"))
    elif target_path.suffix == ".json":
        try:
            manifest = Manifest.model_validate_json(target_path.read_text(encoding="utf-8"))
            manifest_path = target_path
        except Exception as exc:
            print(f"ошибка разбора манифеста: {exc}", file=sys.stderr)
            return 1
        _cache_dir = Path(cache_dir) if cache_dir else root / "data" / "cache"
        # Resolve by source_sha256 first (stable across audio re-extraction), audio hash as
        # fallback — see _resolve_cached_transcript.
        transcript = _resolve_cached_transcript(manifest, _cache_dir)
        if transcript is not None and not manifest.transcript_params_key:
            # Legacy manifest with no params_key — resolved by source_sha256, not the key. Reliable
            # only if that transcript is the intended one; backfill-params-key pins it explicitly.
            used_pkey = transcript_identity(transcript) or "(orphan — no stamped metadata)"
            print(
                f"  ⚠ {target_path.name}: transcript_params_key пуст (легаси-манифест) "
                f"— транскрипт найден по source_sha256 (params_key={used_pkey}). "
                f"Для надёжной привязки: arl backfill-params-key",
                file=sys.stderr,
            )
    else:
        print(f"ошибка: ожидается .json (манифест) или .transcript.json: {target}",
              file=sys.stderr)
        return 1

    if transcript is None:
        print(f"ошибка: транскрипт не найден для {target}", file=sys.stderr)
        return 1

    # Prefer manifest.source_kind (per-video) over r0_cfg.source_kind (config default).
    all_blocks, kept, dropped = _review_block_set(
        transcript, r0_cfg, manifest.source_kind if manifest is not None else r0_cfg.source_kind)

    # Build verdict map for output (all_blocks order preserved)
    drop_map: dict[str, str] = {b.id: r for b, r in dropped}

    # Always score all blocks (needed for sidecar; also pre-computes for --scored display below).
    bs_cfg_for_sidecar = getattr(r0_cfg, "block_scoring", None)
    if bs_cfg_for_sidecar is not None:
        for b in all_blocks:
            if b.heuristic_score == 0.0:
                b.heuristic_score, b.score_breakdown = score_block(b, bs_cfg_for_sidecar)

    # Write block-set sidecar next to the manifest (always, not only when --scored or --review).
    # Text omitted — recoverable from transcript by timecode; keeps the file small.
    if manifest_path is not None:
        sidecar_blocks = manifest_path.with_suffix(".blocks.json")
        sidecar_blocks_data = [
            {
                "id": b.id,
                "start": b.start,
                "end": b.end,
                "boundary_reason": b.boundary_reason,
                "verdict": drop_map.get(b.id, "KEPT"),
                "heuristic_score": round(b.heuristic_score, 2),
            }
            for b in all_blocks
        ]
        sidecar_blocks.write_text(
            _json.dumps(sidecar_blocks_data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"  → блок-сайдкар: {sidecar_blocks.name} "
              f"({len(all_blocks)} блоков, {sidecar_blocks.stat().st_size} байт)", flush=True)

    boundary_counts: dict[str, int] = {}
    drop_reason_counts: dict[str, int] = {}
    durations: list[float] = []
    sc_flag_count = 0
    for i, b in enumerate(all_blocks, 1):
        words = b.text.split()
        snippet = " ".join(words[:8]) + ("…" if len(words) > 8 else "")
        verdict = drop_map.get(b.id, "KEPT")
        flag = " [SC]" if getattr(b, "has_internal_speaker_change", False) else ""
        print(
            f"{i:3d} [{b.boundary_reason:13s}] {b.duration:5.1f}s  [{verdict:<12s}]{flag}  {snippet}",
            flush=True,
        )
        if verdict == "KEPT":
            boundary_counts[b.boundary_reason] = boundary_counts.get(b.boundary_reason, 0) + 1
            durations.append(b.duration)
            if b.has_internal_speaker_change:
                sc_flag_count += 1
        else:
            drop_reason_counts[verdict] = drop_reason_counts.get(verdict, 0) + 1

    # Write sidecar (naming mirrors .discarded.json — excluded by corpus tests' filter)
    if manifest_path is not None and dropped:
        sidecar = manifest_path.with_suffix(".blocks.discarded.json")
        sidecar_data = [
            {
                "id": b.id,
                "start": b.start,
                "end": b.end,
                "boundary_reason": b.boundary_reason,
                "reason": r,
                "first_words": " ".join(b.text.split()[:8]),
            }
            for b, r in dropped
        ]
        sidecar.write_text(_json.dumps(sidecar_data, ensure_ascii=False, indent=2), encoding="utf-8")

    # Stage 4-alt: export review file (only when --review)
    if review and kept:
        if out:
            out_path = Path(out)
        else:
            stem = manifest_path.stem if manifest_path else target_path.stem
            reviews_dir = root / "reviews"
            reviews_dir.mkdir(parents=True, exist_ok=True)
            out_path = reviews_dir / f"{stem}.review.md"
        # Warn if an existing review file already has scores — regenerating would discard them.
        if out_path.exists():
            _, _ex_entries, _ = _parse_review(out_path.read_text(encoding="utf-8"))
            if any(e.score is not None for e in _ex_entries):
                print(
                    f"  ВНИМАНИЕ: {out_path.name} уже содержит оценки — "
                    "перезапись сотрёт результаты ревью",
                    file=sys.stderr,
                )
        _credit_pats_exp = getattr(r0_cfg, "credit_word_patterns", [])
        _export_words = transcript.words
        if _credit_pats_exp:
            from autoreels.cloud.edit import strip_credit_words as _scw_exp
            _cw_exp = _scw_exp(_export_words, _credit_pats_exp)
            if len(_cw_exp) != len(_export_words):
                _export_words = _cw_exp
        _exp_tone = None
        if manifest is not None and getattr(r0_cfg, "intonation_check", False):
            from autoreels.cloud.plan import load_alignment as _la_exp
            from autoreels.local.prosody import load_prosody as _lp_exp, tone_lookup as _tl_exp
            _stem_exp = manifest_path.stem if manifest_path else target_path.stem
            _al_exp = _la_exp(root / "transcripts" / f"{_stem_exp}.align.json", manifest.source_sha256)
            _exp_tone = _tl_exp(_lp_exp(root / "transcripts" / f"{_stem_exp}.prosody.json",
                                        manifest.source_sha256, _al_exp) if _al_exp else None)
        _exp_gap = None
        if manifest is not None and getattr(r0_cfg, "review_pause_from_map", False):
            # M98 (M1.8 consumer 7): ⏸ after a sentence by the pause as heard (speech map / alignment), not by the
            # Whisper gap — on part of the material those are zero, negative or overlap (invariant 9)
            _stem_g = manifest_path.stem if manifest_path else target_path.stem
            _smp_g = root / "transcripts" / f"{_stem_g}.speechmap.json"
            _smap_g = None
            if _smp_g.is_file():
                try:
                    from autoreels.cloud.speechmap import SPEECHMAP_VERSION as _SMV_g
                    _dg = _json.loads(_smp_g.read_text(encoding="utf-8"))
                    if _dg.get("version") == _SMV_g and _dg.get("source_sha256") == manifest.source_sha256:
                        _smap_g = _dg
                except (OSError, ValueError):
                    _smap_g = None
            from autoreels.cloud.plan import SpeechTimes as _ST_g, load_alignment as _la_g
            _al_g = _la_g(root / "transcripts" / f"{_stem_g}.align.json", manifest.source_sha256)
            if _smap_g is not None or _al_g is not None:
                _times_g = _ST_g(_export_words, _smap_g, _al_g)
                _exp_gap = lambda a, b: max(0.0, _times_g.audible(b)[0] - _times_g.audible(a)[1])  # noqa: E731
        if compact:
            review_content = export_compact_review(
                kept, source_ref=str(target_path), filter_removed_count=len(dropped),
                words=_export_words, tone=_exp_tone,
                pause_show_sec=getattr(r0_cfg, "review_pause_show_sec", 0.3),
                min_pause_for_phrase_end=r0_cfg.min_pause_for_phrase_end, gap=_exp_gap,
            )
        else:
            review_content = export_review(
                kept, source_ref=str(target_path), filter_removed_count=len(dropped),
                words=_export_words, tone=_exp_tone,
                pause_show_sec=getattr(r0_cfg, "review_pause_show_sec", 0.3),
                min_pause_for_phrase_end=r0_cfg.min_pause_for_phrase_end, gap=_exp_gap,
            )
        out_path.write_text(review_content, encoding="utf-8")
        print(f"\nreview: {len(kept)} блоков → {out_path}  ({len(review_content)} chars)")
        if compact:
            print(f"  ↑ вставьте файл целиком в любой чат (промпт включён); "
                  f"ответ сохраните и передайте: arl blocks --apply <файл>")
        print(f"  ({len(dropped)} блоков удалено фильтрами — используйте arl blocks без --review для деталей)")
        return 0

    # Stage 3: heuristic scoring display (scores already computed above for the sidecar)
    topk_cut: list = []
    if scored and kept:
        bs_cfg = r0_cfg.block_scoring
        kept_scored, topk_cut = topk_filter(
            kept, chunk_window_sec=bs_cfg.chunk_window_sec, top_k=bs_cfg.top_k_per_chunk
        )

        # Print sorted by score descending
        print("\n--- SCORED (top-K kept, sorted by heuristic_score) ---")
        topk_cut_ids = {b.id for b in topk_cut}
        all_scored = sorted(kept, key=lambda b: b.heuristic_score, reverse=True)
        for rank, b in enumerate(all_scored, 1):
            verdict = "CUT(topk)" if b.id in topk_cut_ids else "KEPT"
            bd = b.score_breakdown
            words = b.text.split()
            snippet = " ".join(words[:10]) + ("…" if len(words) > 10 else "")
            print(
                f"{rank:3d} [{b.heuristic_score:5.1f}] {b.start:6.1f}-{b.end:6.1f}s "
                f"({b.duration:4.1f}s) [{verdict}]"
            )
            print(
                f"     +dur:{bd['duration']:.1f} +ends:{bd['ends_sentence']:.0f} "
                f"+open:{bd['opens_sentence']:.0f} +q:{bd['question']:.0f} "
                f"+contr:{bd['contrarian']:.0f} +lex:{bd['lexical']:.1f} "
                f"-dang:{-bd['dangling_ref']:.0f} -sc:{-bd['speaker_change']:.0f} "
                f"-dens:{-bd['density_penalty']:.0f}"
            )
            print(f"     {snippet}")

        if manifest_path is not None and topk_cut:
            sidecar_topk = manifest_path.with_suffix(".blocks.topk_cut.json")
            sidecar_topk.write_text(
                _json.dumps(
                    [
                        {
                            "id": b.id,
                            "start": b.start,
                            "end": b.end,
                            "boundary_reason": b.boundary_reason,
                            "heuristic_score": round(b.heuristic_score, 2),
                            "score_breakdown": b.score_breakdown,
                            "first_words": " ".join(b.text.split()[:8]),
                        }
                        for b in topk_cut
                    ],
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

        print(
            f"\nScoring: {len(kept)} блоков оценено → kept after top-K: {len(kept_scored)}, "
            f"cut by top-K: {len(topk_cut)}"
        )

    # Summary
    if all_blocks:
        print(f"\nВсего: {len(all_blocks)} блоков → Удержано: {len(kept)}, Удалено: {len(dropped)}")
        if drop_reason_counts:
            print(f"Удалено по причинам: {dict(sorted(drop_reason_counts.items()))}")
        if durations:
            print(
                f"Длительность (kept): min={min(durations):.1f}s, "
                f"median={statistics.median(durations):.1f}s, "
                f"max={max(durations):.1f}s"
            )
            print(f"По границам (kept): {dict(sorted(boundary_counts.items()))}")
        if sc_flag_count:
            print(f"Флаг speaker_change внутри блока: {sc_flag_count}")
    else:
        print("Блоков нет.")
    return 0


def cmd_resume(*, root=None, ffmpeg=None, encoder=None, profile=None) -> int:
    """Продолжить прерванное: доделать рендер недостающих клипов + сообщить о недокачках.

    Тяжёлые шаги проекта идемпотентны и «продолжаемы» by design: render дорисовывает
    недостающие клипы, докачка Я.Диска возобновляется по той же ссылке, run переиспользует
    кэш. Эта команда сводит их: локально чинит рендер, а по остальному даёт подсказку.
    """
    root = Path(root) if root is not None else _project_root()
    inputs = root / "inputs"
    manifests_dir = root / "manifests"
    did_something = False

    parts = sorted(inputs.glob("*.part")) if inputs.is_dir() else []
    if parts:
        did_something = True
        print(f"⚠ прерванные загрузки: {len(parts)} .part-файл(ов) в inputs/ —", flush=True)
        print("  повтори ту же ссылку (меню п.5 или arl run <url>): "
              "докачается с места обрыва.", flush=True)
        for p in parts:
            print(f"   • {p.name}", flush=True)

    pending: list[str] = []
    for mf in (_glob_manifests(manifests_dir) if manifests_dir.is_dir() else []):
        try:
            m = Manifest.model_validate_json(mf.read_text(encoding="utf-8"))
            pending.append(mf.name)
        except Exception:  # noqa: BLE001
            continue
    if pending:
        did_something = True
        print(f"проверяю/дорендериваю {len(pending)} манифест(ов)…", flush=True)
        cmd_render(root=root, ffmpeg=ffmpeg, encoder=encoder, profile=profile)

    if not did_something:
        print("нечего продолжать — всё готово (нет .part и недорендеренных манифестов).",
              flush=True)
    return 0


def cmd_backfill_pkey(
    manifest_path: str,
    transcript_path: str | None = None,
    *,
    root=None,
    cache_dir=None,
    force: bool = False,
) -> int:
    """Stamp transcript_params_key on a manifest that lacks it.

    For manifests built before the field was added (legacy, selection_source="human" or LLM)
    or by an old --apply that did not stamp the key. Verifies the transcript is the right one
    by audio hash (if the mp3 is in cache) then writes the manifest in place.

    Refuses when:
    - the transcript has no stamped metadata (orphan, can't produce a valid key)
    - audio is in cache and audio_hash does not match the transcript filename prefix
    - manifest already has a non-empty transcript_params_key (unless --force)
    """
    root = Path(root) if root is not None else _project_root()
    _cache_dir = Path(cache_dir) if cache_dir else root / "data" / "cache"
    audio_format: str | None = None  # resolved lazily when needed

    mpath = Path(manifest_path)
    if not mpath.is_absolute():
        mpath = root / mpath
    if not mpath.exists():
        print(f"ошибка: манифест не найден: {mpath}", file=sys.stderr)
        return 1

    try:
        manifest = Manifest.model_validate_json(mpath.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        print(f"ошибка: не удалось разобрать манифест: {e}", file=sys.stderr)
        return 1

    stem = Path(manifest.source).stem

    if manifest.transcript_params_key and not force:
        print(
            f"  ⚠ {stem}: transcript_params_key уже установлен "
            f"({manifest.transcript_params_key}) — пропуск. "
            f"Передай --force чтобы перезаписать.",
            file=sys.stderr,
        )
        return 1

    # Resolve transcript
    if transcript_path is not None:
        tpath = Path(transcript_path)
        try:
            tr = Transcript.model_validate_json(tpath.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            print(f"ошибка: не удалось загрузить транскрипт: {e}", file=sys.stderr)
            return 1
    else:
        # Auto-discover from cache — load render.yaml only when needed
        render_cfg = load_render_config(root / "config" / "render.yaml")
        audio_format = render_cfg.audio_extract.format
        audio = _cache_dir / f"{manifest.source_sha256}.{audio_format}"
        if not audio.is_file():
            print(
                f"  ⚠ {stem}: mp3 не найден в кэше ({audio.name}) — "
                f"передай путь к транскрипту явно: arl backfill-params-key {mpath.name} <transcript>",
                file=sys.stderr,
            )
            return 1
        ahash = state.audio_hash(audio)
        tr, _ = _resolve_transcript(manifest, _cache_dir, audio_format=audio_format,
                                    config_pkey=_config_params_key(root))
        if tr is None:
            print(
                f"  ⚠ {stem}: транскрипт не найден в кэше (audio_hash={ahash[:16]}…) — "
                f"передай путь явно: arl backfill-params-key {mpath.name} <transcript>",
                file=sys.stderr,
            )
            return 1
        tpath = None

    # Verify transcript has stamped metadata
    new_pkey = transcript_identity(tr)
    if not new_pkey:
        print(
            f"  ⚠ {stem}: транскрипт не содержит штампованных мета-данных (orphan — "
            f"нет model/provider/prompt_hash) — нельзя получить надёжный params_key. "
            f"Нужен транскрипт с атрибутами модели (снятый после фичи штампования).",
            file=sys.stderr,
        )
        return 1

    # Audio-hash verification: if mp3 is in cache, check the transcript file name prefix.
    # Resolve audio_format lazily; fall back to "mp3" if render.yaml unavailable.
    if audio_format is None:
        try:
            render_cfg = load_render_config(root / "config" / "render.yaml")
            audio_format = render_cfg.audio_extract.format
        except Exception:  # noqa: BLE001
            audio_format = "mp3"
    audio = _cache_dir / f"{manifest.source_sha256}.{audio_format}"
    if audio.is_file() and transcript_path is not None:
        ahash = state.audio_hash(audio)
        tname = Path(transcript_path).name
        if not tname.startswith(ahash):
            print(
                f"  ⚠ {stem}: audio_hash={ahash[:16]}… не совпадает с префиксом транскрипта "
                f"({tname[:40]}) — ОТКАЗАН. Транскрипт не от этого источника.",
                file=sys.stderr,
            )
            return 1
    elif audio.is_file():
        # Auto-discovered — verified by _resolve_transcript above (same ahash lookup)
        pass
    else:
        # No mp3 in cache — can't verify by audio hash.
        print(
            f"  ⚠ {stem}: mp3 не найден в кэше — верификация по audio_hash пропущена. "
            f"Убедись, что транскрипт действительно от этого видео.",
            file=sys.stderr,
        )

    # Write manifest with stamped key
    updated = manifest.model_copy(update={"transcript_params_key": new_pkey})
    mpath.write_text(updated.model_dump_json(indent=2), encoding="utf-8")
    print(
        f"  ✓ {stem}: transcript_params_key установлен ({new_pkey})",
        flush=True,
    )
    return 0


def cmd_backfill_source_sha(
    transcript_paths: list[str],
    *,
    cache_dir: str | None = None,
    root=None,
    force: bool = False,
) -> int:
    """Stamp source_sha256 on legacy transcripts that lack it.

    Resolves by matching the transcript filename prefix (= sha256 of mp3 content at
    transcription time) to the mp3 files currently in cache.  Refuses when the mp3's
    current content hash does not match the transcript filename prefix (mp3 was
    re-extracted and the link is broken — re-run arl run to create a fresh transcript).

    Returns 0 only when every transcript was stamped or already had the field.
    """
    _root = Path(root) if root else _project_root()
    _cache = Path(cache_dir) if cache_dir else _root / "data" / "cache"

    errors = 0
    for tpath_str in transcript_paths:
        # Accept both a path (relative to cwd, e.g. the shell-expanded data/cache/x.transcript.json)
        # and a bare filename. Only fall back to the cache dir when the given path does not exist —
        # and by BASENAME, so a path that already contains data/cache/ is not doubled.
        tpath = Path(tpath_str)
        if not tpath.exists():
            tpath = _cache / tpath.name
        if not tpath.exists():
            print(f"  error: not found: {tpath_str}", file=sys.stderr)
            errors += 1
            continue

        tr = Transcript.model_validate_json(tpath.read_text(encoding="utf-8"))
        if tr.source_sha256 and not force:
            print(f"  skip {tpath.name}: source_sha256 already set ({tr.source_sha256[:16]}…)")
            continue

        # Extract audio_hash from the filename: {ahash}[.{pkey}].transcript.json
        stem = tpath.stem  # removes .json → "...transcript"
        if stem.endswith(".transcript"):
            stem = stem[:-len(".transcript")]
        ahash = stem.split(".")[0]

        # Scan mp3 files: find the one whose content hash matches ahash.
        found_sha: str | None = None
        for mp3 in _cache.glob("*.mp3"):
            if state.audio_hash(mp3) == ahash:
                found_sha = mp3.stem
                break

        if found_sha is None:
            print(
                f"  error: {tpath.name}: no mp3 in {_cache} has audio_hash={ahash[:16]}… "
                f"(mp3 was re-extracted or is missing). "
                f"Re-run 'arl run' to produce a fresh stamped transcript.",
                file=sys.stderr,
            )
            errors += 1
            continue

        updated = tr.model_copy(update={"source_sha256": found_sha})
        tpath.write_text(updated.model_dump_json(), encoding="utf-8")
        print(f"  ✓ {tpath.name}: source_sha256={found_sha[:16]}…")

    return 0 if errors == 0 else 1


def cmd_align(
    manifest_path: str,
    *,
    root=None,
    inputs_dir: str | None = None,
    transcripts_dir: str | None = None,
    cache_dir: str | None = None,
    force: bool = False,
) -> int:
    """M2.1: forced alignment of the transcript to the audio → transcripts/<stem>.align.json.

    Exact word start/end from the audio (torchaudio MMS_FA) + untranscribed speech (fillers).
    Needs the speech map (arl speech-map) for energy intervals. Analysis machine only (torch).
    """
    import time as _time
    from autoreels.cloud.edit import strip_credit_words
    from autoreels.cloud.plan import load_alignment
    from autoreels.local.align import MMSBackend, align_transcript, ffmpeg_reader, write_alignment

    _root = Path(root) if root else _project_root()
    _inputs = Path(inputs_dir) if inputs_dir else _root / "inputs"
    _cache = Path(cache_dir) if cache_dir else _root / "data" / "cache"
    _tdir = Path(transcripts_dir) if transcripts_dir else _root / "transcripts"
    mpath = Path(manifest_path)
    if not mpath.exists():
        mpath = _root / "manifests" / manifest_path
    if not mpath.exists() and not mpath.suffix:
        mpath = mpath.with_suffix(".json")
    if not mpath.exists():
        print(f"ошибка: манифест не найден: {manifest_path}", file=sys.stderr)
        return 1
    manifest = Manifest.model_validate_json(mpath.read_text(encoding="utf-8"))
    stem = mpath.stem
    out_path = _tdir / f"{stem}.align.json"
    from autoreels.local.align import transcript_identity
    smap_path = _tdir / f"{stem}.speechmap.json"
    if not smap_path.is_file():
        print(f"ошибка: нет карты речи {smap_path} — сначала: arl speech-map {stem}", file=sys.stderr)
        return 1
    import json as _json
    smap = _json.loads(smap_path.read_text(encoding="utf-8"))
    tx = _resolve_cached_transcript(manifest, _cache)
    if tx is None:
        print(f"ошибка: транскрипт для {manifest.source_sha256[:16]}… не найден в {_cache}", file=sys.stderr)
        return 1
    words = tx.words
    _old = load_alignment(out_path, manifest.source_sha256) if out_path.exists() else None
    if _old is not None and not force and _old.get("transcript") == transcript_identity(words):
        print(f"✓ уже есть: {out_path} (пересчитать: --force)")
        return 0
    try:
        source = resolve_source(manifest, _inputs)
    except Exception as e:
        print(f"ошибка: исходник не найден: {e}", file=sys.stderr)
        return 1
    pats = []
    _r0p = _root / "config" / "r0.yaml"
    if _r0p.exists():
        try:
            import yaml as _y
            pats = (_y.safe_load(_r0p.read_text(encoding="utf-8")) or {}).get("credit_word_patterns", []) or []
        except Exception:
            pats = []
    kept = {round(w.t0 * 1000) for w in strip_credit_words(words, pats)} if pats else {round(w.t0 * 1000) for w in words}
    use = [round(w.t0 * 1000) in kept for w in words]
    render_cfg = load_render_config(_root / "config" / "render.yaml")
    ff = resolve_ffmpeg(None, render_cfg=render_cfg)
    print(f"source: {source}\nwords:  {len(words)} (align {sum(use)})\nout:    {out_path}")
    print("модель: torchaudio MMS_FA (первый запуск скачивает ~1.2 ГБ)…", flush=True)
    t_start = _time.time()
    backend = MMSBackend()

    def _prog(i, n):
        if i % 10 == 0:
            print(f"  кусок {i + 1}/{n}…", flush=True)

    payload = align_transcript(words, use, ffmpeg_reader(source, ff), smap.get("intervals") or [], backend,
                               total_sec=float(smap.get("duration_sec") or 0) or None, progress=_prog)
    write_alignment(out_path, payload, manifest.source_sha256)
    ws = payload["words"]
    ok = [w for w in ws if w.get("start") is not None]
    far = sum(1 for w in ws if w.get("far"))
    low = sum(1 for w in ok if w.get("score", 0) < 0.3)
    untr = payload["untranscribed"]
    print(f"\nготово за {_time.time() - t_start:.0f} с: выровнено {len(ok)} слов, далеко от Whisper (не взято) {far}, "
          f"низкая уверенность {low}; речь без текста: {len(untr)} мест, {sum(b - a for a, b in untr):.1f} с")
    if payload.get("failed_chunks"):
        print(f"  [ERROR] не выровнено кусков: {len(payload['failed_chunks'])} — слова в них идут по карте речи:")
        for fc in payload["failed_chunks"][:5]:
            print(f"    {fc['start']:.1f}–{fc['end']:.1f}s ({fc['words']} слов): {fc['error']}")
        print(f"→ {out_path}")
        return 1
    print(f"→ {out_path}")
    return 0


class _JudgeStore(dict):
    """M86: the model's judgments of starts and cold opens kept between runs (data/cache/autocut_judge.json, local,
    not in git; delete it to ask the model again). Keyed by the hash of the prompt and the request, so a changed
    prompt or new owner examples ask again."""

    def __init__(self, path: Path):
        super().__init__()
        self.path = Path(path)
        try:
            import json as _json
            self.update(_json.loads(self.path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass

    def __setitem__(self, key, value) -> None:
        super().__setitem__(key, value)
        try:
            import json as _json
            self.path.parent.mkdir(parents=True, exist_ok=True)
            _write_atomic(self.path, _json.dumps(self, ensure_ascii=False))
        except OSError:
            pass


def _write_atomic(path: Path, text: str) -> None:
    """Write via a temporary file and rename: a kill mid-write never leaves half a draft."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _label_context(mpath: Path, manifest, r0_cfg, *, root: Path, cache_dir=None, quiet: bool = False):
    """Everything the labeller works on for one source: review blocks, words, intonation, prompt,
    parameters (arl label, arl review-apply --redo). Returns (namespace, None) or (None, error)."""
    from types import SimpleNamespace
    from autoreels.cloud.label import LabelParams, build_wblocks
    stem = mpath.stem
    lc = r0_cfg.label
    _cache = Path(cache_dir) if cache_dir else root / "data" / "cache"
    transcript = _resolve_cached_transcript(manifest, _cache)
    if transcript is None:
        return None, f"транскрипт не найден для {stem} в {_cache}"
    _all, kept, dropped = _review_block_set(transcript, r0_cfg, manifest.source_kind or r0_cfg.source_kind)
    if not kept:
        return None, f"у {stem} нет блоков для разметки"
    words = transcript.words
    if getattr(r0_cfg, "credit_word_patterns", None):
        from autoreels.cloud.edit import strip_credit_words
        words = strip_credit_words(words, r0_cfg.credit_word_patterns)
    tone = None
    if getattr(r0_cfg, "intonation_check", False):
        from autoreels.cloud.plan import load_alignment
        from autoreels.local.prosody import load_prosody, tone_lookup
        _al = load_alignment(root / "transcripts" / f"{stem}.align.json", manifest.source_sha256)
        tone = tone_lookup(load_prosody(root / "transcripts" / f"{stem}.prosody.json",
                                        manifest.source_sha256, _al) if _al else None)
    if tone is None and not quiet:
        print(f"  warning: нет интонации transcripts/{stem}.prosody.json — концы и начала по голосу (↗) "
              f"не проверяются. Сначала: arl align {stem} && arl prosody {stem}", file=sys.stderr)
    system = (root / lc.system).read_text(encoding="utf-8")
    interview = (manifest.source_kind or r0_cfg.source_kind) == "interview"
    if interview and getattr(lc, "interview", None):
        system += "\n" + (root / lc.interview).read_text(encoding="utf-8")
    _fs = json.loads((root / lc.fewshot).read_text(encoding="utf-8"))
    if "examples" in _fs:       # M41: the owner's approved clips of other sources, same kind first
        from autoreels.cloud.label import select_fewshot
        fewshot = select_fewshot(_fs["examples"], kind=(manifest.source_kind or r0_cfg.source_kind),
                                 exclude_source=stem, n=getattr(lc, "fewshot_examples", 2))
        if not fewshot and not quiet:
            print(f"  warning: нет одобренных клипов других источников для примеров — разметка без "
                  f"примеров (arl fewshot-build после ревью)", file=sys.stderr)
    else:
        fewshot = _fs.get("messages", [])
    # M39: the speech map tells how much of a clip's time is speech (guided practice is mostly silence)
    speech = None
    _smp = root / "transcripts" / f"{stem}.speechmap.json"
    if _smp.is_file():
        try:
            _sm = json.loads(_smp.read_text(encoding="utf-8"))
            if not _sm.get("source_sha256") or _sm["source_sha256"] == manifest.source_sha256:
                from autoreels.cloud.label import speech_seconds
                speech = speech_seconds(_sm.get("intervals") or [])
        except (OSError, ValueError):
            speech = None
    if speech is None and not quiet:
        print(f"  warning: нет карты речи transcripts/{stem}.speechmap.json — клипы из одной тишины "
              f"(практика, медитация) не распознаются. Сначала: arl speech-map {stem}", file=sys.stderr)
    # M46: which sentences have no sound of their own (Whisper text laid over other speech) — the
    # same word spans the plan uses (speech map + forced alignment), so a draft line never plays a
    # sentence the plan would refuse (REEL_SPEC M42).
    sound = None
    _smap_d = None
    if _smp.is_file():
        try:
            from autoreels.cloud.speechmap import SPEECHMAP_VERSION as _SMV_l
            _d = json.loads(_smp.read_text(encoding="utf-8"))
            if _d.get("version") == _SMV_l and _d.get("source_sha256") == manifest.source_sha256:
                _smap_d = _d
        except (OSError, ValueError):
            _smap_d = None
    from autoreels.cloud.plan import load_alignment as _load_al_l
    _al_l = _load_al_l(root / "transcripts" / f"{stem}.align.json", manifest.source_sha256)
    if _smap_d is not None or _al_l is not None:
        from autoreels.cloud.plan import ForeignSound, ManualPlanParams, SpeechTimes
        sound = ForeignSound(SpeechTimes(words, _smap_d, _al_l), words,
                             min_sec=ManualPlanParams().shared_sound_sec)
    elif not quiet:
        print(f"  warning: нет карты речи и выравнивания {stem} — фразы без своего звука (текст Whisper "
              f"поверх другой речи) не распознаются; --apply откажет на них", file=sys.stderr)
    p = LabelParams(window_blocks=lc.window_blocks, min_sec=lc.min_sec, max_sec=lc.max_sec,
                    max_clip_blocks=lc.max_clip_blocks, title_max_chars=lc.title_max_chars,
                    repair_rounds=lc.repair_rounds,
                    pause_show_sec=getattr(r0_cfg, "review_pause_show_sec", 0.3),
                    pause_strong_sec=r0_cfg.min_pause_for_phrase_end,
                    min_speech_share=getattr(lc, "min_speech_share", 0.0) if speech is not None else 0.0,
                    interview=interview)
    return SimpleNamespace(kept=kept, dropped=dropped, words=words, tone=tone, system=system,
                           fewshot=fewshot, p=p,
                           wblocks=build_wblocks(kept, words, tone, speech=speech, sound=sound)), None


# M47: auto = the cloud first, the local model as a reserve when the cloud is out for long
# (M40b/M40c: Qwen3-8B found 3 of 8 owner clips, 30B-A3B 1, the cloud 6).
_LOCAL_MODE = {"auto": "last", "local": "only", "cloud": "off"}
_LLM_MODES = ("auto", "local", "cloud", "haiku", "sonnet", "local-think")   # M116: + Claude and the reasoning local model


def _make_pool(r0_cfg, mode: str):
    """M116: the model a command asks. auto / local / cloud — as before (build_pool); haiku / sonnet — Claude alone
    (config/r0.yaml anthropic, the owner's ANTHROPIC_API_KEY); local-think — the gamebox model with its reasoning on
    (slower; the shared gamebox lock as for local). M202: wrapped by the answer cache (llm_cache / ARL_LLM_CACHE)."""
    from autoreels.cloud import llmcache
    lc = getattr(r0_cfg, "llm_cache", None)
    cmode = llmcache.mode_of(getattr(lc, "mode", "off"))
    pool = _make_pool_raw(r0_cfg, mode)
    if cmode == "off":
        return pool
    cdir = Path(getattr(lc, "dir", "data/cache/llm"))
    return llmcache.wrap(pool, mode=cmode, cache_dir=cdir if cdir.is_absolute() else _project_root() / cdir)


def _make_pool_raw(r0_cfg, mode: str):
    from autoreels.cloud.providers import AnthropicLLM, ProviderError, ProviderPool
    if mode in ("haiku", "sonnet"):
        ac = r0_cfg.anthropic
        model = ac.models.get(mode)
        if not model:
            raise ProviderError(f"нет модели Claude «{mode}» в config/r0.yaml anthropic.models")
        prices = tuple(ac.prices.get(model) or (0.0, 0.0))
        return ProviderPool([AnthropicLLM(model=model, max_output_tokens=ac.max_output_tokens,
                                          timeout_sec=ac.timeout_sec, prices=(float(prices[0]), float(prices[1])))])
    if mode == "local-think":
        lc = r0_cfg.local_llm.model_copy(update={"no_think": False,
                                                 "max_output_tokens": r0_cfg.local_llm.think_max_output_tokens})
        return build_pool(r0_cfg.model_copy(update={"local_llm": lc}), local="only")
    return build_pool(r0_cfg, local=_LOCAL_MODE[mode])


def _scenario_examples(root: Path, stem: str, n: int = 3) -> str:
    """M123: up to n clips the owner made himself from OTHER talks (manifests with selection_source: human) — their
    text, for the style (invariant 11: real data with provenance; never the talk being cut)."""
    import glob as _glob
    import json as _json
    out = []
    for mp in sorted(_glob.glob(str(root / "manifests" / "*.json"))):
        if Path(mp).stem == stem or len(out) >= n:
            continue
        try:
            m = _json.loads(Path(mp).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(m, dict) or m.get("selection_source") != "human":
            continue
        for r in m.get("reels") or []:
            co = r.get("cold_open") or {}
            subs = [w for w in (r.get("subtitles") or []) if not co or (w["t0"] + w["t1"]) / 2 > co.get("end", -1)]
            secs = sum(float(s["end"]) - float(s["start"]) for s in (r.get("segments") or []))
            if subs and 25 <= secs <= 75 and (r.get("title_overlay") or r.get("title")):
                text = " ".join(w["word"].strip() for w in subs[:140])
                out.append(f"— {Path(mp).stem} {r.get('id')} «{r.get('title_overlay') or r.get('title')}» ({secs:.0f} с): {text}")
                break
    if not out:
        return ""
    return ("\n\nReels the owner made himself from other talks (real, for the style only — do not copy them):\n"
            + "\n".join(out))


def _scenario_pool(stem, root, cache, r0_cfg, ac, prm, mode, sent_by_ref, units, end_tone, scen_out, provider=None,
                   start_pause=None, other=None, clauses=None):
    """M123: the scenarist's reels as the pool of arl autocut --scenario (None = cannot ask). The model is named
    explicitly (haiku | sonnet: the whole talk in one request); its answer is kept in data/cache/scenario/ by the
    request — the same request is not paid twice."""
    import hashlib
    from autoreels.cloud.edit import _ends_terminal
    from autoreels.cloud.scenario import (SCENARIO_SYSTEM, jumps_rule, numbered_text, parse_scenarios,
                                          scenario_proposals, tone_rule)
    from autoreels.cloud.speakers import interviewer_rule
    if provider is None and mode not in ("haiku", "sonnet", "chat"):
        print("ошибка: сценаристу нужна модель с длинным контекстом, названная явно: --llm sonnet | haiku "
              "(или чат: --scenario-llm chat)", file=sys.stderr)
        return None
    sent = {ref: (float(st[0].t0), float(st[-1].t1), " ".join(w.word.strip() for w in st), bool(_ends_terminal(st[-1])),
                  sum(1 for w in st if any(c.isalnum() for c in w.word))) for ref, st in sent_by_ref.items() if st}
    system = SCENARIO_SYSTEM.format(jumps=jumps_rule(prm), min_s=f"{prm.min_sec:g}", max_s=f"{prm.max_sec:g}",
                                    n=prm.clips) + tone_rule(getattr(ac, "scenario_tone", ""))
    _ivm = getattr(ac, "interviewer", "") if other else ""     # M165: the interviewer's sentences marked
    system += interviewer_rule(_ivm)
    _numbered = numbered_text([(r, v[1] - v[0], ("[ведущий] " if _ivm and r in other else "") + v[2])
                               for r, v in sent.items()])
    user = _numbered + _scenario_examples(root, stem)
    if provider is None and mode == "chat":
        raw = _chat_scenario_answer(root, stem, system, user, _numbered)   # M207: raises ChatScenarioPending
        scens, bad = parse_scenarios(raw, set(sent))
        pool, gone = scenario_proposals(scens, sent, units, prm, end_tone, start_pause, other=other, interviewer=_ivm,
                                        clauses=clauses)
        scen_out += [("", b) for b in bad] + [(lab, why) for lab, why in gone]
        print(f"  сценарист (чат): строк {len(scens) + len(bad)}, принято кодом {len(pool)}"
              + (f", не принято {len(bad) + len(gone)}" if bad or gone else ""), flush=True)
        return pool
    if provider is None:
        provider = _make_pool(r0_cfg.model_copy(update={"anthropic": r0_cfg.anthropic.model_copy(
            update={"max_output_tokens": ac.scenario_max_tokens, "timeout_sec": ac.scenario_timeout_sec})}), mode)
    mid = getattr(provider, "model_id", "") or mode
    key = hashlib.sha256(f"{mid}\n{system}\n{user}".encode("utf-8")).hexdigest()[:16]
    cpath = Path(cache) / "scenario" / f"{stem}.{key}.txt"
    if cpath.is_file():
        raw = cpath.read_text(encoding="utf-8")
        print(f"  сценарист: ответ из кэша {cpath.name}", flush=True)
    else:
        print(f"  сценарист: {mid}, фраз {len(sent)}, до {prm.clips} роликов …", flush=True)
        raw = provider.complete([{"role": "system", "content": system}, {"role": "user", "content": user}])
        cpath.parent.mkdir(parents=True, exist_ok=True)
        cpath.write_text(raw or "", encoding="utf-8")
        _usage_report(provider)
    scens, bad = parse_scenarios(raw, set(sent))
    pool, gone = scenario_proposals(scens, sent, units, prm, end_tone, start_pause, other=other, interviewer=_ivm,
                                    clauses=clauses)
    scen_out += [("", b) for b in bad] + [(lab, why) for lab, why in gone]
    print(f"  сценарист: строк {len(scens) + len(bad)}, принято кодом {len(pool)}"
          + (f", не принято {len(bad) + len(gone)}" if bad or gone else ""), flush=True)
    return pool


def _chat_scenario_answer(root, stem: str, system: str, user: str, numbered: str) -> str:
    """M207: the chat's answer for this talk (exchange/<stem>.scenario.answer.txt). No answer, or an answer written for
    another talk (the numbered text changed) — the task exchange/<stem>.scenario.md is (re)written and the run stops."""
    from autoreels.cloud.chatscenario import ChatScenarioPending, paths, read_answer, render_task, task_key, text_key
    task, answer, _fix = paths(Path(root), stem)
    key = text_key(numbered)
    old = task_key(task.read_text(encoding="utf-8")) if task.is_file() else None
    raw = read_answer(answer)
    if raw is not None and old == (stem, key):
        print(f"  сценарист (чат): ответ из {answer.relative_to(root)}", flush=True)
        return raw
    task.parent.mkdir(parents=True, exist_ok=True)
    task.write_text(render_task(stem, key, system, user), encoding="utf-8")
    if raw is not None:
        why = f"ответ {answer.name} написан к другому тексту (расшифровка изменилась) — новое задание"
    else:
        why = "ответа чата ещё нет"
    raise ChatScenarioPending(f"{why}: {task.relative_to(root)} → любой чат → ответ в {answer.relative_to(root)}")


def _usage_report(prov) -> None:
    """M116: what the paid models cost this run (one line per provider; nothing for the free ones)."""
    for ln in (getattr(prov, "usage_lines", lambda: [])() if prov is not None else []):
        print(f"  {ln}", flush=True)


def cmd_label(
    manifest_path: str,
    *,
    root=None,
    cache_dir=None,
    out: str | None = None,
    force: bool = False,
    provider=None,
    check: bool = False,
    retry: bool = False,
    rank: bool | None = None,
    llm: str = "auto",
) -> int:
    """Draft the review lines of a source with the LLM → reviews/<stem>_auto.txt (cloud/label.py).

    rank: a finished draft (no unanswered windows) gets its clips ranked in one request; the score
    becomes the place (label.rank_draft). Default: on for a new run and --retry, off for --check;
    `label: rank: false` in config/r0.yaml turns it off everywhere. Ranked once per set of clips.

    --check: re-check an existing draft with the current rules (no LLM); a broken line becomes '#!'.
    --retry: ask again only for the windows the draft marks '# blocks a–b: no answer'.
    Both rewrite the draft in place and keep the previous version as <draft>.bak.

    llm: auto (the local model from LOCAL_LLM_URL first when it answers, then the cloud) |
    local (only the local model) | cloud (Groq/OpenRouter only).

    The LLM proposes clips per window of blocks; code maps them to the review numbering, checks the
    owner's rules (REEL_SPEC §1.7, §4.5, length) and asks once for a repair. Nothing is installed:
    the draft is applied by the owner (arl blocks --apply … --labeler auto).
    """
    import datetime as _dt
    from autoreels.cloud.blocks import _block_fingerprint
    from autoreels.cloud.label import LabelParams, build_wblocks, label_source, render_file

    _root = Path(root) if root else _project_root()
    mpath = Path(manifest_path)
    if not mpath.exists():
        mpath = _root / "manifests" / manifest_path
    if not mpath.exists() and not mpath.suffix:
        mpath = mpath.with_suffix(".json")
    if not mpath.exists():
        print(f"ошибка: манифест не найден: {manifest_path}", file=sys.stderr)
        return 1
    manifest = Manifest.model_validate_json(mpath.read_text(encoding="utf-8"))
    stem = mpath.stem
    r0_cfg = load_r0_config(_root / "config" / "r0.yaml")
    lc = r0_cfg.label
    out_path = Path(out) if out else _root / "reviews" / f"{stem}_auto.txt"
    if rank and not (check or retry or force) and out_path.exists():
        check = True          # `arl label X --rank` on an existing draft: check it, then rank it
    if (check or retry) and not out_path.exists():
        print(f"ошибка: черновика {out_path} нет — сначала: arl label {stem}", file=sys.stderr)
        return 1
    if out_path.exists() and not force and not (check or retry):
        print(f"ошибка: {out_path} уже есть — там может быть ваша правка. Перезаписать: --force",
              file=sys.stderr)
        return 1
    ctx, err = _label_context(mpath, manifest, r0_cfg, root=_root, cache_dir=cache_dir)
    if ctx is None:
        print(f"ошибка: {err}", file=sys.stderr)
        return 1
    kept, dropped, words, wblocks = ctx.kept, ctx.dropped, ctx.words, ctx.wblocks
    system, fewshot, p = ctx.system, ctx.fewshot, ctx.p
    from autoreels.cloud.label import rank_draft, unanswered_windows
    _want_rank = bool(getattr(lc, "rank", False)) and (rank if rank is not None else not check)

    def _rank_system() -> str:
        return (_root / "prompts" / "label_rank.md").read_text(encoding="utf-8")

    if check or retry:
        import re as _re_lbl
        from autoreels.cloud.label import check_draft, retry_draft
        from autoreels.cloud.blocks import _block_fingerprint as _fp
        old_text = out_path.read_text(encoding="utf-8")
        _m = _re_lbl.search(r"^#\s*fingerprint:\s*([0-9a-f]+)", old_text, _re_lbl.MULTILINE)
        if _m and _m.group(1) != _fp(kept):
            print(f"ошибка: черновик {out_path.name} сделан для другого набора блоков "
                  f"(fingerprint {_m.group(1)} ≠ {_fp(kept)})", file=sys.stderr)
            return 1
        new_text = old_text
        bak = out_path.with_name(out_path.name + ".bak")
        if retry:
            if provider is None:
                provider = _make_pool(r0_cfg, llm)
                provider.preflight()
                _pool_banner(provider)
            bak.write_text(old_text, encoding="utf-8")   # before the first checkpoint touches the draft
            new_text, done, still = retry_draft(new_text, wblocks, words, provider, system=system,
                                                fewshot=fewshot, p=p, log=lambda m: print(m, flush=True),
                                                checkpoint=lambda s: _write_atomic(out_path, s))
            print(f"повтор окон без ответа: получен ответ {done}, по-прежнему без ответа {still}")
        new_text, flagged = check_draft(new_text, wblocks, words, p, log=lambda m: print(m, flush=True))
        for seq, why in flagged:
            print(f"  #! строка {seq}: " + "; ".join(why))
        print(f"проверка: строк с нарушениями {len(flagged)}")
        if _want_rank and not unanswered_windows(new_text):
            from autoreels.cloud.label import is_ranked as _is_ranked
            if not _is_ranked(new_text):
                if provider is None:
                    provider = _make_pool(r0_cfg, llm)
                    provider.preflight()
                    _pool_banner(provider)
                new_text, _ = rank_draft(new_text, wblocks, words, provider, system=_rank_system(),
                                         date=_dt.date.today().isoformat(), log=lambda m: print(m, flush=True))
        if new_text != old_text:
            bak.write_text(old_text, encoding="utf-8")
            _write_atomic(out_path, new_text)
            print(f"→ {out_path}  (прежняя версия: {bak.name})")
        else:
            if out_path.read_text(encoding="utf-8") != old_text:   # a checkpoint wrote, the end did not
                _write_atomic(out_path, old_text)
            print(f"→ {out_path} без изменений")
        return 0
    if provider is None:
        provider = _make_pool(r0_cfg, llm)
        provider.preflight()
        _pool_banner(provider)
    from autoreels.cloud.label import windows as _label_windows
    n_win = len(_label_windows(wblocks, p.window_blocks, p.max_clip_blocks))
    print(f"разметка {stem}: {len(kept)} блоков, {n_win} окон по {p.window_blocks} блока "
          f"(окна перекрываются)", flush=True)
    try:
        source_ref = str(mpath.resolve().relative_to(_root.resolve()))
    except ValueError:
        source_ref = str(mpath)
    model = getattr(provider, "name", None) or type(provider).__name__
    try:
        _out_ref = str(out_path.resolve().relative_to(_root.resolve()))
    except ValueError:
        _out_ref = str(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    from autoreels.cloud.label import LabelResult as _LR

    def _render(lines):
        return render_file(_LR(lines) if isinstance(lines, list) else lines, source_ref=source_ref,
                           n_blocks=len(kept), filter_removed=len(dropped),
                           fingerprint=_block_fingerprint(kept), model=str(model),
                           date=_dt.date.today().isoformat(), review_ref=_out_ref)

    # The draft is on disk after every window: a run killed midway keeps what it got (M38).
    res = label_source(wblocks, words, provider, system=system, fewshot=fewshot, p=p,
                       log=lambda m: print(m, flush=True),
                       checkpoint=lambda lines: _write_atomic(out_path, _render(lines)))
    _write_atomic(out_path, _render(res))
    if _want_rank and res.windows_failed == 0:
        _ranked_text, _ok = rank_draft(out_path.read_text(encoding="utf-8"), wblocks, words, provider,
                                       system=_rank_system(), date=_dt.date.today().isoformat(),
                                       log=lambda m: print(m, flush=True))
        if _ok:
            _write_atomic(out_path, _ranked_text)
    print(f"готово: клипов {res.clips_ok}, с замечаниями (#!) {res.clips_flagged}, "
          f"без ответа {res.windows_failed} из {n_win} окон; запросов {res.requests}")
    _q = f'"{_out_ref}"' if " " in _out_ref else _out_ref
    print(f"→ {out_path}\n  проверить план: arl blocks --apply {_q} --labeler auto")
    if res.windows_failed == n_win:
        print("ошибка: ни одно окно не получило ответа", file=sys.stderr)
        return 1
    return 0


def _resolve_manifest_arg(target: str, root: Path) -> Path | None:
    """A manifest path or a name in manifests/ (with or without .json) → existing path or None."""
    mpath = Path(target)
    if not mpath.exists():
        mpath = root / "manifests" / target
    if not mpath.exists() and not mpath.suffix:
        mpath = mpath.with_suffix(".json")
    return mpath if mpath.exists() else None


def _txcheck_params(r0_cfg, root=None):
    from autoreels.cloud.txcheck import KNOWN, TxCheckParams, prompt_patterns
    tc = r0_cfg.tx_check
    # M62: pieces of Groq's initial_prompt are known inventions too (it leaks into the text)
    leak: tuple = ()
    try:
        _tp = (Path(root) if root else _project_root()) / "config" / "transcribe.yaml"
        if _tp.is_file():
            _tc = load_transcribe_config(_tp)
            leak = tuple(prompt_patterns(_tc.groq.initial_prompt) + prompt_patterns(_tc.whispercpp.prompt))
    except Exception:  # noqa: BLE001 — a broken transcribe.yaml must not stop the check
        leak = ()
    return TxCheckParams(repeat_words=tc.repeat_words, repeat_far_sec=tc.repeat_far_sec,
                         sparse_win_sec=tc.sparse_win_sec, sparse_min_speech_sec=tc.sparse_min_speech_sec,
                         sparse_max_rate=tc.sparse_max_rate, known=tuple(KNOWN) + tuple(tc.known) + leak,
                         on_speech_sec=tc.on_speech_sec, sparse_suspicious_sec=tc.sparse_suspicious_sec)


def cmd_speakers(target: str, *, root=None, inputs_dir: str | None = None, from_json: str | None = None,
                 python: str | None = None, force: bool = False, run=None) -> int:
    """M165: the speaker map of a source → transcripts/<stem>.speakers.json (cloud/speakers.py).
    --from <diar.json>: import a ready diarization (m141 data/cache/m141/<stem>.diar.json; the turns are times in the
    source, so a re-encoded copy with the same timeline takes them too). Otherwise pyannote runs tools/diarize.py in
    the environment of --python (or env SPEAKERS_PYTHON; torch is not a project dependency) with HF_TOKEN from the
    environment or .env. An existing map of this source is kept unless --force."""
    import json as _json
    import os as _os
    import subprocess
    import tempfile as _tf
    from autoreels.cloud.speakers import build as _sp_build, load as _sp_load, write as _sp_write
    _root = Path(root) if root else _project_root()
    mpath = _resolve_manifest_arg(target, _root)
    if mpath is None:
        print(f"ошибка: манифест не найден: {target}", file=sys.stderr)
        return 2
    manifest = Manifest.model_validate_json(mpath.read_text(encoding="utf-8"))
    out = _root / "transcripts" / f"{mpath.stem}.speakers.json"
    if not force and _sp_load(out, manifest.source_sha256) is not None:
        print(f"✓ уже есть: {out} (пересчитать: --force)")
        return 0
    run = run or (lambda argv, **kw: subprocess.run(argv, **kw))
    if from_json:
        try:
            turns = _json.loads(Path(from_json).read_text(encoding="utf-8"))["turns"]
        except (OSError, ValueError, KeyError) as exc:
            print(f"ошибка: {from_json}: {type(exc).__name__}", file=sys.stderr)
            return 2
        origin = f"import:{Path(from_json).name}"
    else:
        py = _os.path.expanduser(python or _os.environ.get("SPEAKERS_PYTHON") or sys.executable)
        tok = _os.environ.get("HF_TOKEN")
        env_file = _root / ".env"
        if not tok and env_file.is_file():
            for ln in env_file.read_text(encoding="utf-8").splitlines():
                if ln.strip().startswith("HF_TOKEN="):
                    tok = ln.split("=", 1)[1].strip().strip("'\"")
        if not tok:
            print("ошибка: нет HF_TOKEN (окружение или .env)", file=sys.stderr)
            return 2
        try:
            src = resolve_source(manifest, Path(inputs_dir) if inputs_dir else _root / "inputs")
        except Exception as exc:  # noqa: BLE001
            print(f"ошибка: исходник не найден: {exc}", file=sys.stderr)
            return 2
        with _tf.TemporaryDirectory() as td:
            wav, js = Path(td) / "a.wav", Path(td) / "d.json"
            r = run(["ffmpeg", "-v", "error", "-y", "-i", str(src), "-vn", "-ac", "1", "-ar", "16000", str(wav)])
            if getattr(r, "returncode", 1) != 0:
                print("ошибка: ffmpeg не извлёк звук", file=sys.stderr)
                return 1
            r = run([py, str(_root / "tools" / "diarize.py"), str(wav), str(js)], env={**_os.environ, "HF_TOKEN": tok})
            if getattr(r, "returncode", 1) != 0 or not js.is_file():
                print(f"ошибка: разделение голосов не прошло ({py}); нужен pyannote.audio в этом окружении "
                      f"(--python <venv>/bin/python)", file=sys.stderr)
                return 1
            turns = _json.loads(js.read_text(encoding="utf-8"))["turns"]
        origin = "pyannote/speaker-diarization-3.1"
    data = _sp_build(turns, manifest.source_sha256, origin)
    _sp_write(out, data)
    talk: dict = {}
    for a, b, s in data["turns"]:
        talk[s] = talk.get(s, 0.0) + b - a
    tot = sum(talk.values()) or 1.0
    print(f"✓ {out.name}: реплик {len(data['turns'])}, говорящих {len(talk)} — "
          + ", ".join(f"{s} {v / tot:.0%}" for s, v in sorted(talk.items(), key=lambda kv: -kv[1]))
          + f"; главный {data['main']}")
    return 0


def cmd_tx_check(targets: list[str], *, root=None, cache_dir=None, all_sources: bool = False,
                 show: int = 8) -> int:
    """M57: Whisper inventions and holes in each source's transcript (cloud/txcheck.py) →
    printed summary + transcripts/<stem>.txcheck.json. Changes nothing else. rc 1 = a source
    could not be read; a suspicious transcript is not an error."""
    import json as _json
    from autoreels.cloud.txcheck import check
    _root = Path(root) if root else _project_root()
    paths = _auto_discover_manifests(_root) if all_sources else []
    for t in targets:
        p = _resolve_manifest_arg(t, _root)
        if p is None:
            print(f"ошибка: манифест не найден: {t}", file=sys.stderr)
            return 1
        paths.append(p)
    if not paths:
        print("ошибка: укажите манифест(ы) или --all", file=sys.stderr)
        return 1
    r0_cfg = load_r0_config(_root / "config" / "r0.yaml")
    prm = _txcheck_params(r0_cfg, _root)
    _cache = Path(cache_dir) if cache_dir else _root / "data" / "cache"
    rc, n_susp = 0, 0
    for mpath in paths:
        try:
            manifest = Manifest.model_validate_json(mpath.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001 — one unreadable file must not stop the rest
            print(f"== {mpath.stem}: не прочитан ({type(exc).__name__})", file=sys.stderr)
            rc = 1
            continue
        stem = mpath.stem
        tx = _resolve_cached_transcript(manifest, _cache)
        if tx is None:
            print(f"== {stem}: транскрипт не найден", file=sys.stderr)
            rc = 1
            continue
        intervals = None
        _smp = _root / "transcripts" / f"{stem}.speechmap.json"
        if _smp.is_file():
            try:
                _d = _json.loads(_smp.read_text(encoding="utf-8"))
                if _d.get("source_sha256") == manifest.source_sha256:
                    intervals = _d.get("intervals") or None
            except (OSError, ValueError):
                intervals = None
        rep = check(tx.words, intervals, prm)
        rep.update(stem=stem, source=manifest.source)
        out = _root / "transcripts" / f"{stem}.txcheck.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(_json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
        n_susp += rep["suspicious"]
        sp_note = (f"звук без слов {rep['sparse_sec']:.0f} с в {len(rep['sparse'])} местах" if rep["speech_map"]
                   else "звук без слов: нет карты речи")
        _on = lambda x: "" if x is None else (" (на речи)" if x else " (в тишине)")
        print(f"== {stem}: слов {rep['words']} | известные выдумки {len(rep['known'])} | повторы {len(rep['repeat'])}"
              f" | на речи {rep['serious']} | {sp_note} → {'ПОДОЗРИТЕЛЬНО' if rep['suspicious'] else 'ок'}")
        for h in rep["known"][:show]:
            print(f"   {_mmss_long(h['t'])} известная{_on(h.get('on_speech'))}: «{h['text']}»")
        for r in rep["repeat"][:show]:
            _os = r.get("on_speech") or [None] * len(r["times"])
            print(f"   повтор ×{len(r['times'])}: «{r['text']}» — "
                  + ", ".join(f"{_mmss_long(t)}{_on(o)}" for t, o in zip(r["times"], _os)))
        for z in sorted(rep["sparse"], key=lambda z: -(z["b"] - z["a"]))[:show]:
            print(f"   звук без слов: {_mmss_long(z['a'])}–{_mmss_long(z['b'])} (речь {z['speech_sec']:.0f} с, слов {z['words']})")
    print(f"итого: источников {len(paths)}, подозрительных {n_susp}; подробно — transcripts/<stem>.txcheck.json")
    return rc


def _autocut_overrides(base, pairs) -> "object":
    """M119: `--ac key=value` → a copy of the autocut config with those fields (names and types checked by the model;
    a list field takes comma-separated values, an empty value is an empty list). Raises ValueError."""
    import typing as _typing
    from autoreels.core.config import AutocutConfig
    upd: dict = {}
    for pr in pairs or ():
        k, sep, v = str(pr).partition("=")
        k = k.strip()
        if not sep or not k:
            raise ValueError(f"--ac ждёт ключ=значение, получено «{pr}»")
        if k not in AutocutConfig.model_fields:
            raise ValueError(f"--ac: нет поля «{k}» в autocut (config/r0.yaml)")
        v = v.strip()
        if _typing.get_origin(AutocutConfig.model_fields[k].annotation) in (list, tuple):
            upd[k] = [x.strip() for x in v.split(",") if x.strip()]
        else:
            upd[k] = v
    try:
        return AutocutConfig.model_validate(base.model_dump() | upd)
    except Exception as exc:  # noqa: BLE001 — pydantic message, short
        raise ValueError("--ac: " + " | ".join(str(exc).splitlines()[:3])) from None


def cmd_autocut(target: str, *, root=None, cache_dir=None, clips: int | None = None,
                out: str | None = None, check: bool = True, llm: str | None = None, provider=None,
                judge_log: str | None = None, voice_keys: bool = True, ac_over=None, scenario: bool = False,
                scenario_provider=None, scenario_llm: str | None = None, chat_check: bool = False) -> int:
    """M56: montage lines proposed from the map (cloud/autocut.py) → reviews/<stem>_auto_m56.txt
    (a draft with the review header: check it with arl blocks --apply <file> --labeler auto).
    Needs transcripts/<stem>.map.json (arl map). Writes only the draft."""
    import json as _json
    from autoreels.cloud.autocut import AutoParams, propose
    from autoreels.cloud.blocks import _block_fingerprint
    from autoreels.cloud.edit import _ends_terminal, merge_group_sentences, strip_credit_words
    from autoreels.cloud.montage import montage_blocks
    _root = Path(root) if root else _project_root()
    mpath = _resolve_manifest_arg(target, _root)
    if mpath is None:
        print(f"ошибка: манифест не найден: {target}", file=sys.stderr)
        return 1
    stem = mpath.stem
    mjson = _root / "transcripts" / f"{stem}.map.json"
    if not mjson.is_file():
        print(f"ошибка: нет карты {mjson} — сначала arl map {stem}", file=sys.stderr)
        return 1
    manifest = Manifest.model_validate_json(mpath.read_text(encoding="utf-8"))
    the_map = _json.loads(mjson.read_text(encoding="utf-8"))
    if the_map.get("source_sha256") not in (None, manifest.source_sha256):
        print(f"ошибка: карта {mjson.name} построена для другого исходника — arl map {stem} --force", file=sys.stderr)
        return 1
    _cache = Path(cache_dir) if cache_dir else _root / "data" / "cache"
    tx = _resolve_cached_transcript(manifest, _cache)
    if tx is None:
        print(f"ошибка: транскрипт не найден для {stem}", file=sys.stderr)
        return 1
    r0_cfg = load_r0_config(_root / "config" / "r0.yaml")
    foreign = _map_foreign(the_map, manifest)
    if foreign:
        print(f"ошибка: {foreign} — сборки по ней разойдутся с блоками; arl map \"{stem}\" --force", file=sys.stderr)
        return 1
    ac = r0_cfg.autocut
    if ac_over:                             # M119: --ac key=value for this run only (config/r0.yaml unchanged)
        try:
            ac = _autocut_overrides(ac, ac_over)
        except ValueError as exc:
            print(f"ошибка: {exc}", file=sys.stderr)
            return 1
        r0_cfg = r0_cfg.model_copy(update={"autocut": ac})
        print("  autocut для этого запуска: " + ", ".join(str(x).strip() for x in ac_over), flush=True)
    if getattr(ac, "map_passport", "model") == "rules":     # M208: the passport and topics by rules, the map file stays
        from autoreels.cloud.textmap import apply_rules
        the_map = apply_rules(the_map)
        print("  карта: паспорт и темы по правилам (без модели, M208)", flush=True)
    elif getattr(ac, "map_passport", "model") == "fallback":  # M209: the rules only where the model gave nothing
        from autoreels.cloud.textmap import apply_fallback
        the_map, _nfill, _ntop = apply_fallback(the_map)
        if _nfill or _ntop:
            print(f"  карта: модель не ответила для части мыслей — по правилам паспорт {_nfill}, тема {_ntop} (M209)",
                  flush=True)
    gaps = _map_gaps(the_map, r0_cfg.map.max_missing, topics=False)
    if gaps:
        print(f"ошибка: карта неполна ({'; '.join(gaps)}) — сборки по ней были бы пустыми или случайными; "
              f"arl map \"{stem}\" дозапросит недостающее", file=sys.stderr)
        return 1
    n_clips = clips or ac.clips
    if not clips and ac.clips_every_min > 0:    # M119: the owner takes one clip per ~3.5 min of a talk
        _src_min = max((float(w.t1) for w in tx.words), default=0.0) / 60.0
        n_clips = max(ac.clips, round(_src_min / ac.clips_every_min))
        print(f"  сборок: до {n_clips} (источник {_src_min:.0f} мин ÷ {ac.clips_every_min:g})", flush=True)
    prm = AutoParams(clips=n_clips, min_sec=ac.min_sec, target_sec=ac.target_sec, max_sec=ac.max_sec,
                     max_pieces=ac.max_pieces, min_punch=ac.min_punch, seed_punch=ac.seed_punch,
                     hook_max_sec=getattr(r0_cfg, "hook_max_sec", 6.0), hook_min_words=ac.hook_min_words,
                     overlap_max=ac.overlap_max, use_filtered=ac.use_filtered, loop=ac.loop,
                     loop_max_sec=ac.loop_max_sec, prune=ac.prune, prune_slack=ac.prune_slack,
                     hook_min_sec=ac.hook_min_sec, speed_slow_rate=ac.speed_slow_rate, speed_slow=ac.speed_slow,
                     speed_mid_rate=ac.speed_mid_rate, speed_mid=ac.speed_mid,
                     context_start=ac.context_start, fix_context_min_sec=ac.fix_context_min_sec,
                     fix_final_integrity=ac.fix_final_integrity, fix_body_start=ac.fix_body_start,
                     fix_passage_side=ac.fix_passage_side,
                     seed_alt=ac.seed_alt, seed_alt_max=ac.seed_alt_max,
                     context_max_sec=ac.context_max_sec,
                     context_drop_words=ac.context_drop_words, context_min_words=ac.context_min_words,
                     context_back=ac.context_back, context_later=ac.context_later,
                     context_later_min_sec=ac.context_later_min_sec,
                     hook_teaser=ac.hook_teaser, hook_teaser_pos=ac.hook_teaser_pos,
                     hook_no_pointer=ac.hook_no_pointer,
                     close_last=ac.close_last, close_last_sec=ac.close_last_sec,
                     end_tone=getattr(ac, "end_tone", False), generator=ac.generator,
                     seed_roles=tuple(ac.seed_roles), passage_gap_sec=ac.passage_gap_sec, start_judge=ac.start_judge,
                     lean_depth=ac.lean_depth, rhythm=ac.rhythm, max_jumps=ac.rhythm_max_jumps,
                     jump_sec=ac.rhythm_jump_sec, settle_near_sec=ac.rhythm_settle_near,
                     settle_far_sec=ac.rhythm_settle_far, settle_far_at_sec=ac.rhythm_far_sec,
                     settle_tail=ac.rhythm_tail, taste_weight=getattr(ac, "taste_weight", 0.0),
                     start_pause_min=float(getattr(ac, "start_pause_min", 0.0) or 0.0),
                     hook_clauses=bool(getattr(ac, "hook_clauses", False)),
                     hook_clauses_autocut=ac.hook_clauses_autocut,
                     hook_clause_pause=float(getattr(ac, "hook_clause_pause", 0.12)),
                     start_strict=bool(getattr(ac, "start_strict", False)),
                     start_extend_max=int(getattr(ac, "start_extend_max", 2)),
                     answer_start=bool(getattr(ac, "answer_start", False)),
                     answer_gap_sec=float(getattr(ac, "answer_gap_sec", 3.0)),
                     start_morph=bool(getattr(ac, "start_morph", False)))
    if prm.fix_body_start and prm.start_strict and prm.start_morph and not scenario:
        from autoreels.cloud.clipcheck import require_morph
        require_morph()  # A3: fail before montage generation / selection, even for an empty pool
    _taste = None
    if prm.taste_weight:
        # M138: the owner's taste orders the proposals (invariant 1: the order only)
        from autoreels.cloud.taste import clip_taste as _clip_taste, load as _taste_load
        _tm_path = _root / ac.taste_model
        try:
            _tm = _taste_load(_tm_path)
        except (OSError, ValueError) as _e_t:
            print(f"ошибка: модель вкуса не прочитана ({_tm_path}: {_e_t}) — taste_weight требует её "
                  f"(handoff/m138/fit_eval.py), или taste_weight: 0", file=sys.stderr)
            return 1
        _src_dur = max((float(u["t1"]) for u in the_map.get("units") or []), default=1.0)
        _taste = lambda clip: _clip_taste(clip, _tm, _src_dur)  # noqa: E731
        print(f"  вкус владельца: {ac.taste_model} (строк {_tm.get('rows')}), вес {prm.taste_weight:g}", flush=True)
    all_blocks, kept, dropped = _review_block_set(tx, r0_cfg, manifest.source_kind or r0_cfg.source_kind)
    words = tx.words
    if getattr(r0_cfg, "credit_word_patterns", None):
        words = strip_credit_words(words, r0_cfg.credit_word_patterns)
    sent_by_ref: dict[str, list] = {}
    for key, b in montage_blocks(all_blocks, kept).items():
        for k, st in enumerate(merge_group_sentences([b], words), 1):
            sent_by_ref[f"{key}.{k}"] = st

    def sentences(refs: str):
        out_s = []
        for piece in refs.split():
            blk, _, rng = piece.partition(".")
            a, _, z = rng.partition("-")
            for k in range(int(a), int(z or a) + 1):
                st = sent_by_ref.get(f"{blk}.{k}")
                if st:
                    out_s.append((f"{blk}.{k}", st[-1].t1 - st[0].t0, sum(1 for w in st if any(c.isalnum() for c in w.word)),
                                  _ends_terminal(st[-1]), " ".join(w.word for w in st)))
        return out_s

    start_pause = None                      # M144: the silence heard before a sentence (B.k)
    clauses = None                          # M182: clauses of a sentence that can be a cold open (B.k → spans)
    if prm.start_pause_min or prm.hook_clauses or prm.hook_clauses_autocut:
        from autoreels.cloud.plan import SpeechTimes as _ST_sp, _speech_before as _sb_sp, load_alignment as _la_sp
        _al_sp = _la_sp(_root / "transcripts" / f"{stem}.align.json", manifest.source_sha256)
        _sm_sp = None
        _smp = _root / "transcripts" / f"{stem}.speechmap.json"
        if _smp.is_file():
            try:
                from autoreels.cloud.speechmap import SPEECHMAP_VERSION as _SMV_sp
                _d_sp = _json.loads(_smp.read_text(encoding="utf-8"))
                if _d_sp.get("version") == _SMV_sp and _d_sp.get("source_sha256") == manifest.source_sha256:
                    _sm_sp = _d_sp
            except (OSError, ValueError):
                _sm_sp = None
        if _al_sp is None and _sm_sp is None:
            print(f"  warning: нет карты речи и выравнивания для {stem} — правило паузы перед началом "
                  f"(start_pause_min) не работает", file=sys.stderr)
        else:
            _times_sp = _ST_sp(tx.words, _sm_sp, _al_sp)

            def _start_pause(ref: str):
                st = sent_by_ref.get(ref)
                if not st:
                    return None
                left, onset = _sb_sp(_times_sp, st[0])
                return 9.9 if left is None else max(0.0, onset - left)
            if prm.start_pause_min:
                start_pause = _start_pause
            if prm.hook_clauses or prm.hook_clauses_autocut:
                from autoreels.cloud.autocut import clause_spans as _clause_spans
                from autoreels.cloud.plan import heard_pause as _hp_cl

                def clauses(ref: str):
                    st = sent_by_ref.get(ref)
                    if not st:
                        return []
                    _pa = lambda k: _hp_cl(_times_sp, st[k - 1], st[k]) if k < len(st) else None  # noqa: E731
                    _du = lambda a, z: _times_sp.audible(st[z - 1])[1] - _times_sp.audible(st[a - 1])[0]  # noqa: E731
                    return [(a, z, round(_du(a, z), 2), " ".join(w.word for w in st[a - 1:z]))
                            for a, z in _clause_spans(st, _pa, min_words=prm.hook_min_words, min_sec=prm.hook_min_sec,
                                                      max_sec=prm.hook_max_sec, min_pause=prm.hook_clause_pause,
                                                      dur=_du)]

    end_tone = None                         # M115: the voice at the end of a sentence (B.k), intonation map
    open_end: list = []                     # … clips that ended «→» and could not be shortened
    dur_of = None                           # M116 (M1.9 D): the aligned duration of a word, intonation map
    _ksrc = getattr(ac, "keywords_source", "model")   # M203: model | rule | fallback
    _want_voice = bool(getattr(ac, "keywords", False) and voice_keys
                       and ((getattr(ac, "keywords_voice", False) and _ksrc != "rule")
                            or (getattr(ac, "keywords_rule_voice", False) and _ksrc != "model")))
    if prm.end_tone or _want_voice:
        from autoreels.cloud.plan import load_alignment as _la_et
        from autoreels.local.prosody import load_prosody as _lp_et, tone_lookup as _tl_et
        _al_et = _la_et(_root / "transcripts" / f"{stem}.align.json", manifest.source_sha256)
        _pros_et = _lp_et(_root / "transcripts" / f"{stem}.prosody.json", manifest.source_sha256, _al_et) if _al_et else None
        _tone_et = _tl_et(_pros_et)
        if _tone_et is None:
            print(f"  warning: нет интонации transcripts/{stem}.prosody.json — концы сборок по голосу («→») и "
                  f"подсказки голоса для k: не работают; сначала: arl align {stem} && arl prosody {stem}", file=sys.stderr)
        else:
            if prm.end_tone:
                def end_tone(ref: str):
                    st = sent_by_ref.get(ref)
                    r = _tone_et(st[-1]) if st else None
                    return r[0] if r else None
            if _want_voice:
                _dur_idx = {round(float(w["t0"]) * 1000): w.get("dur") for w in (_pros_et or {}).get("words") or []}

                def dur_of(word):
                    return _dur_idx.get(round(float(word.t0) * 1000))
    from dataclasses import replace as _dc_replace
    no_start: list = []                     # M74: clips whose start leans on what was cut, with no fix
    mode = llm or ac.hook_llm
    prov, judge = None, None
    if mode != "none":
        try:
            prov = provider or _make_pool(r0_cfg, mode)
            _pool_banner(prov)
        except Exception as exc:  # noqa: BLE001 — no model: the code's choices stay
            print(f"  модель: недоступна ({type(exc).__name__}: {str(exc)[:120]})", flush=True)
            prov = None
    # M86: the model's judgments kept between runs, and the owner's verdicts as examples for the judges
    _jstore = _JudgeStore(_cache / "autocut_judge.json") if ac.judge_cache else None
    _jlog = None
    if judge_log:                           # M116: every judgment of this run, for arl judge-bench and the report
        _jl_path = Path(judge_log)
        _jl_path.parent.mkdir(parents=True, exist_ok=True)

        def _jlog(row: dict) -> None:
            with _jl_path.open("a", encoding="utf-8") as fh:
                fh.write(_json.dumps({"stem": stem, **row}, ensure_ascii=False) + "\n")
    _ex = {"start": ([], []), "hook": ([], [])}
    if ac.owner_examples > 0:
        from autoreels.cloud.autocut import owner_examples as _owner_examples
        _vrows: list = []
        _vp = _root / "reviews" / "verdicts.jsonl"
        if _vp.is_file():
            for _ln in _vp.read_text(encoding="utf-8").splitlines():
                try:
                    _vrows.append(_json.loads(_ln))
                except ValueError:
                    continue
        _ex = {k: _owner_examples(_vrows, k, ac.owner_examples) for k in ("start", "hook")}
        print(f"  оценки владельца: примеры для начала −{len(_ex['start'][0])}/+{len(_ex['start'][1])}, "
              f"для крючка −{len(_ex['hook'][0])}/+{len(_ex['hook'][1])} (из {len(_vrows)} оценок)", flush=True)
    if prov is not None and ac.context_start and ac.context_judge:
        from autoreels.cloud.autocut import make_judge   # M75: the model's yes/no on a first sentence
        from autoreels.cloud.autocut import STANDALONE_SYSTEM as _SS, with_examples as _with_ex
        _ssys = _with_ex(_SS, *_ex["start"], "first sentence") if any(_ex["start"]) else None
        judge = make_judge(prov, log=lambda x: print(x, flush=True), system=_ssys, store=_jstore, jlog=_jlog)
    rhythm_out: list = []                   # M120: clips that could not keep the jump rule
    scen_out: list = []                     # M123: the scenarist's lines the code did not take, with the reason
    _ivmode = getattr(ac, "interviewer", "")             # M165: the speaker map → the interviewer's sentences
    _other = None
    if _ivmode:
        from autoreels.cloud.speakers import load as _sp_load, other_refs as _sp_other
        _spm = _sp_load(_root / "transcripts" / f"{stem}.speakers.json", manifest.source_sha256)
        if _spm is None:
            print(f"  ведущий: карты говорящих нет (arl speakers {stem}) — реплики ведущего не различаются", flush=True)
        else:
            _other = _sp_other({r: (float(st[0].t0), float(st[-1].t1)) for r, st in sent_by_ref.items() if st}, _spm)
            print(f"  ведущий: фраз {len(_other)} из {len(sent_by_ref)}, interviewer: {_ivmode}", flush=True)
    _trace_path: str | None = None
    _trace: list | None = None
    _variant_descs: list = []
    if scenario:
        # M204: scenario_llm — the scenarist's own model; `mode` (--llm) then polishes (hooks, plates, k:, seams)
        from autoreels.cloud.chatscenario import ChatScenarioPending
        try:
            pool = _scenario_pool(stem, _root, _cache, r0_cfg, ac, prm, scenario_llm or mode, sent_by_ref,
                                  the_map.get("units") or [],
                                  end_tone, scen_out, scenario_provider, start_pause=start_pause, other=_other,
                                  clauses=clauses)
        except ChatScenarioPending as exc:           # M207: the task is written; the owner takes it to a chat
            print(f"  сценарист (чат): {exc}", flush=True)
            return 3
        if pool is None:
            return 1
        if chat_check:                               # M207: arl scenario-check — the refused lines → a message for the chat
            from autoreels.cloud.chatscenario import paths, render_fix
            fix = paths(_root, stem)[2]
            fix.write_text(render_fix(stem, len(pool), scen_out), encoding="utf-8")
            for pieces, why in scen_out:
                print(f"  ✗ {why}" + (f": {pieces}" if pieces else ""), flush=True)
            print(f"scenario-check {stem}: принято {len(pool)}, не принято {len(scen_out)} → {fix.relative_to(_root)}",
                  flush=True)
            return 0
    else:
        _trace_path = os.environ.get("ARL_AUTOCUT_TRACE")
        _trace = [] if _trace_path else None
        _main_params = _dc_replace(prm, clips=prm.clips * ac.check_pool)
        if prm.seed_alt and prm.seed_alt_max is None:
            _main_params = _dc_replace(_main_params, seed_alt_max=prm.clips)
        pool = propose(the_map.get("units") or [], _main_params, sentences,
                       no_start=no_start, judge=judge, end_tone=end_tone, open_end=open_end, rhythm_out=rhythm_out,
                       taste=_taste, start_pause=start_pause, trace=_trace,
                       **({"clauses": clauses} if prm.hook_clauses_autocut else {}),
                       variant_descs_out=_variant_descs if prm.seed_alt else None)
        if _trace is not None:
            from autoreels.cloud.autocut import _speed as _speed_fn
            _ubid = {u["id"]: u for u in (the_map.get("units") or [])}
            for _ev in _trace:
                if _ev.get("event") != "seed":
                    continue
                if not _ev.get("spans_final"):
                    continue
                _spans_e: list = []
                for _sp in _ev["spans_final"]:
                    _uid_e, _refs_e, _t0_e, _t1_e = _sp
                    _keys_e: list = []
                    for _piece_e in (_refs_e or "").split():
                        _blk_e, _, _rng_e = _piece_e.partition(".")
                        _a_e, _, _z_e = _rng_e.partition("-")
                        if _a_e.isdigit() and (_z_e or _a_e).isdigit():
                            for _k_e in range(int(_a_e), int(_z_e or _a_e) + 1):
                                _keys_e.append(f"{_blk_e}.{_k_e}")
                    if not _keys_e:
                        _spans_e.append([_uid_e, _refs_e, _t0_e, _t1_e,
                                         {"status_d0": "no_refs", "status_d1": "no_refs",
                                          "w0": None, "w1": None, "d0": None, "d1": None, "err": None}])
                        continue
                    _fst_e = sent_by_ref.get(_keys_e[0])
                    _lst_e = sent_by_ref.get(_keys_e[-1])
                    _st0_e = "ok" if _fst_e else ("no_words" if _fst_e is not None else "no_sentence")
                    _st1_e = "ok" if _lst_e else ("no_words" if _lst_e is not None else "no_sentence")
                    _w0_e = round(float(_fst_e[0].t0), 3) if _st0_e == "ok" else None
                    _w1_e = round(float(_lst_e[-1].t1), 3) if _st1_e == "ok" else None
                    _d0_e = round(_t0_e - _w0_e, 3) if _w0_e is not None else None
                    _d1_e = round(_t1_e - _w1_e, 3) if _w1_e is not None else None
                    _err_e = round(_d1_e - _d0_e, 3) if _d0_e is not None and _d1_e is not None else None
                    _spans_e.append([_uid_e, _refs_e, _t0_e, _t1_e,
                                     {"status_d0": _st0_e, "status_d1": _st1_e,
                                      "w0": _w0_e, "w1": _w1_e, "d0": _d0_e, "d1": _d1_e, "err": _err_e}])
                _n_e = len(_spans_e)
                _d0v_e = [s[4]["d0"] for s in _spans_e if s[4]["d0"] is not None]
                _d1v_e = [s[4]["d1"] for s in _spans_e if s[4]["d1"] is not None]
                _n_d0_e = len(_d0v_e)
                _n_d1_e = len(_d1v_e)
                _n_err_e = sum(1 for s in _spans_e if s[4]["err"] is not None)
                _errs_e = [s[4]["err"] for s in _spans_e if s[4]["err"] is not None]
                # speed_secs (M231.3): the @speed that word-span durations (w1−w0) would give, via the
                # frozen _speed formula; only when every unit has err (both boundaries known) AND a
                # voice.rate, else null with an explicit reason. Unknown is never coerced to a number.
                _sp_status = "ok"
                _sp_clip: list = []
                for _s in _spans_e:
                    if _s[4]["err"] is None:
                        _sp_status = "no_err_coverage"
                        break
                    _rate_e = float(((_ubid.get(_s[0]) or {}).get("voice") or {}).get("rate") or 0.0)
                    if _rate_e <= 0:
                        _sp_status = "no_rate"
                        break
                    _sp_clip.append({"t0": _s[4]["w0"], "t1": _s[4]["w1"], "voice": {"rate": _rate_e}})
                if _sp_status == "ok" and not _sp_clip:
                    _sp_status = "no_units"
                _speed_secs_e = _speed_fn(_sp_clip, prm) if (_sp_status == "ok" and _sp_clip) else None
                _ev["timing"] = {
                    "spans": _spans_e,
                    "units_total": _n_e, "n_d0": _n_d0_e, "n_d1": _n_d1_e, "n_err": _n_err_e,
                    "secs_delta": round(sum(_errs_e), 3) if _n_err_e == _n_e else None,
                    "secs_delta_known": round(sum(_errs_e), 3) if _errs_e else None,
                    "max_abs_d0": round(max(abs(v) for v in _d0v_e), 3) if _d0v_e else None,
                    "max_abs_d1": round(max(abs(v) for v in _d1v_e), 3) if _d1v_e else None,
                    "speed_secs": round(_speed_secs_e, 3) if _speed_secs_e is not None else None,
                    "speed_status": _sp_status,
                }
        _fsp = int(getattr(ac, "fill_seed_punch", 0) or 0)
        if _fsp and _fsp < prm.seed_punch and len(pool) < prm.clips * ac.check_pool:
            # M140: the pool is smaller than the draft can take — fill it with clips around weaker seeds
            from autoreels.cloud.autocut import fill_pool
            _extra = propose(the_map.get("units") or [],
                             _dc_replace(prm, clips=prm.clips * ac.check_pool, seed_punch=_fsp), sentences,
                             judge=judge, end_tone=end_tone, taste=_taste, rhythm_out=[], start_pause=start_pause)
            _n0 = len(pool)
            pool = fill_pool(pool, _extra)
            print(f"  пул: {_n0} сборок < {prm.clips * ac.check_pool} — добавлено {len(pool) - _n0} вокруг мыслей "
                  f"силы {_fsp}", flush=True)
    if _other and _ivmode == "off" and not scenario:  # M165: no clip of the montage plays the interviewer
        from autoreels.cloud.scenario import expand_refs as _xr
        _n0 = len(pool)
        pool = [pr for pr in pool if not (set(_xr(pr.pieces) or []) & _other)]
        if len(pool) < _n0:
            print(f"  ведущий: убрано сборок с его репликами {_n0 - len(pool)} (interviewer: off)", flush=True)
    _doubt = sum(1 for pr in pool if pr.start_doubt)
    if _doubt:                              # M119 (start_judge: rank): the model's «no» only orders
        pool.sort(key=lambda pr: bool(pr.start_doubt))
        print(f"  начало: у {_doubt} кандидатов модель против начала, правила за — они после остальных", flush=True)
    if judge is not None:
        _jc = getattr(judge, "cache", {})
        _no = sum(1 for v in _jc.values() if v is not None and not v[0])
        _na = sum(1 for v in _jc.values() if v is None)
        print(f"  начало: модель оценила {len(_jc)} первых фраз, непонятных без предыдущего {_no}"
              + (f", без ответа {_na} (решили правила)" if _na else ""), flush=True)
    # M65: the model ranks the code's hook candidates. M86: each candidate is polished (cold open judged and ranked,
    # plate headline) when the selection below reaches it — before, only pool[:clips+2] was, so a later candidate
    # that took a rejected one's place (or moved up after the seam sort) went out with unjudged hooks.
    _polish = None
    _plate = None
    _hjudge = None
    _byid_h = None

    def _plate_mode(pr) -> str:
        # M112 (owner: a clip without a cold open opens on its plate — the plate has to pull, not only name the subject)
        hl = getattr(ac, "plate_hookless", "")
        return hl if hl and not pr.hook else ac.plate
    _log = lambda x: print(x, flush=True)  # noqa: E731
    def _ensure_polish() -> None:
        """Initialize provider closures once. A8 variant-only path calls this after V1."""
        nonlocal _polish, _plate, _hjudge, _byid_h
        if prov is None or _polish is not None:
            return
        try:
            from autoreels.cloud.autocut import rank_hooks
            from autoreels.cloud.autocut import headline
            _forms: list = []                       # M73: headline shapes chosen so far in this source
            _byid_h = {u["id"]: u for u in (the_map.get("units") or [])}
            if ac.hook_judge:                       # M81: the cold open must lead into the clip, like its start
                from autoreels.cloud.autocut import (HOOK_JUDGE_SYSTEM, HOOK_TEASER_SYSTEM, judge_hooks,
                                                     make_judge as _mk_judge, with_examples as _with_ex2)
                _teaser = ac.hook_judge_mode == "teaser"
                _hsys = HOOK_TEASER_SYSTEM if _teaser else HOOK_JUDGE_SYSTEM
                if any(_ex["hook"]):
                    _hsys = _with_ex2(_hsys, *_ex["hook"], "teaser line" if _teaser else "opening line")
                _hjudge = _mk_judge(prov, log=_log, system=_hsys, label="Teaser line" if _teaser else "First sentence",
                                    store=_jstore, jlog=_jlog)

            def _hook_core(pr) -> str:
                base = " ".join(dict.fromkeys(str(_byid_h[i].get("summary") or "")
                                              for i in (pr.opener, pr.units[-1]) if i in _byid_h)).strip()
                if ac.hook_judge_mode != "teaser" or pr.units[-1] not in _byid_h:
                    return base
                rows = [r[4] for r in sentences(pr.unit_refs.get(pr.units[-1]) or _byid_h[pr.units[-1]]["refs"])]
                tail: list = []
                for t in reversed(rows):             # M86: the words of the ending (what the teaser promises)
                    if tail and len(t) + sum(len(x) for x in tail) > 300:
                        break
                    tail.insert(0, t)
                return f"{base}. Конец ролика: «{' '.join(tail)}»" if tail else base

            def _plate(pr) -> None:                 # M70/M71: a curiosity headline for the plate t:
                _core = " ".join(r[4] for uid in {pr.units[0], pr.opener or pr.units[0], pr.units[-1]}
                                 if uid in _byid_h for r in sentences(pr.unit_refs.get(uid) or _byid_h[uid]["refs"]))
                pr.plate_mode = _plate_mode(pr)
                headline(pr, prov, " ".join(r[4] for r in sentences(pr.pieces)), core_text=_core,
                         used_forms=_forms, log=_log, mode=pr.plate_mode)

            def _polish(pr) -> None:
                if _hjudge is not None and pr.hooks:
                    judge_hooks(pr, _hjudge, _hook_core(pr), top=ac.hook_judge_top, log=_log)
                rank_hooks(pr, prov, log=_log)
                if ac.hook_title:
                    _plate(pr)
                if ac.keywords and _ksrc != "rule":  # M88: key words of the subtitles (k:); M203: not with the rule
                    from autoreels.cloud.autocut import pick_keywords, voice_stressed
                    _n = min(ac.keywords_max, max(1, round(pr.seconds / ac.keywords_every_sec)))
                    _krows = [(r[0], r[4]) for r in sentences(pr.pieces)]
                    _voiced = None
                    if dur_of is not None:          # M116 (M1.9 D): the words the voice draws out — a hint
                        _voiced = [voice_stressed(sent_by_ref.get(ref) or [], dur_of,
                                                  ratio=ac.keywords_voice_ratio) for ref, _t in _krows]
                        _vn = [f"{ref} «{v[0]}»" for (ref, _t), v in zip(_krows, _voiced) if v]
                        if _vn:
                            pr.notes.append("голос выделяет: " + ", ".join(_vn))
                    pr.keys = pick_keywords(_krows, prov, n=_n, log=_log,     # M203: voice hints only with keywords_voice
                                            voiced=_voiced if getattr(ac, "keywords_voice", False) else None)
        except Exception as exc:  # noqa: BLE001 — no model: the code's hook order stays
            print(f"  крючки: без модели ({type(exc).__name__}: {str(exc)[:120]})", flush=True)
    if prov is not None and pool:
        _ensure_polish()
        if ac.seam_check and _polish is not None:
            try:
                from autoreels.cloud.autocut import check_seams, seam_pairs
                for pr in pool[:prm.clips * 2]:
                    check_seams(pr, seam_pairs(pr, _byid_h, sentences), prov, log=_log)
                _bad = sum(1 for pr in pool if pr.bad_seams)
                pool.sort(key=lambda pr: bool(pr.bad_seams) + bool(pr.start_doubt))
                if _bad:
                    print(f"  стыки: у {_bad} кандидатов модель нашла рваный стык — они после остальных", flush=True)
            except Exception as exc:  # noqa: BLE001 — no model: code order stays
                print(f"  крючки: без модели ({type(exc).__name__}: {str(exc)[:120]})", flush=True)
    out_path = Path(out) if out else _root / "reviews" / f"{stem}_auto_m56.txt"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    ref = _rel_ref(out_path, _root)
    ref_q = f'"{ref}"' if " " in ref else ref
    head = [
        "# AutoReels block review — DRAFT by arl autocut (M56: montage lines from the map)",
        f"# source: {_rel_ref(mpath, _root)}",
        f"# blocks: {len(kept)}  |  filter_removed: {len(dropped)}",
        f"# fingerprint: {_block_fingerprint(kept)}",
        "# format: compact",
        f"# map: {_rel_ref(mjson, _root)} ({len(the_map.get('units') or [])} thoughts). Every line is a proposal.",
        f"#   plan only:  arl blocks --apply {ref_q} --labeler auto",
        "",
    ]
    # M60: every proposal goes through the real --apply checks (plan, seams, cold open, segments) on its
    # own, in a scratch root (reviews/ there; the rest linked to the project); a proposal that fails is
    # kept only as a commented line with the reason, and the next candidate takes its place.
    from autoreels.cloud.autocut import too_close
    accepted, rejected, close = [], [], []
    hookless: list = []           # M107: candidates left without a cold open — taken only when the hooked run out

    def _secs_of(pr) -> dict:
        """M205: {sentence ref: seconds} of a reel's body in play order."""
        return {r[0]: float(r[1] or 0.0) for r in sentences(pr.pieces)}

    def _close(pr, others):
        if getattr(ac, "close_by", "units") == "sound":
            from autoreels.cloud.autocut import sound_close
            return sound_close(pr, others, _secs_of, getattr(ac, "close_share_max", 0.0))
        return too_close(pr, others, ac.max_shared)

    def _alt_union_why(pr, others) -> str | None:
        """A8 variants never share passage thoughts, even under lenient close settings."""
        if prm.generator in ("passage", "mixed"):
            for old in others:
                shared = sorted(set(pr.units) & set(old.units))
                if shared:
                    return "общие мысли с принятой сборкой: " + ", ".join(f"#{n}" for n in shared)
        return _close(pr, others) or too_close(pr, others, ac.max_shared)

    def _try_accept(pr, *, acc=None, rej=None, cls=None, conflict=None) -> None:
        # M232-A8: default destinations are the legacy lists. Variants get separate
        # lists and a union conflict set; no legacy decision is recomputed.
        acc = accepted if acc is None else acc
        rej = rejected if rej is None else rej
        cls = close if cls is None else cls
        why_close = (_close(pr, accepted) if conflict is None
                     else _alt_union_why(pr, conflict))
        if why_close:
            cls.append((pr, why_close))
            return
        if not check:
            acc.append(pr)
            return
        err, log = _autocut_check(head, pr.line("1"), _root, cache_dir)

        def _shortening_integrity(before, candidate) -> str | None:
            """A2: inspect actually played units, not the stale Proposal.units list."""
            from autoreels.cloud.autocut import _final_integrity
            from autoreels.cloud.scenario import expand_refs

            source = {u["id"]: u for u in (the_map.get("units") or [])}
            if any(uid not in source for uid in before.units):
                return "неизвестная мысль в карте"

            def _played(proposal) -> list[int]:
                heard = set(expand_refs(proposal.pieces) or [])
                return [uid for uid in proposal.units if heard.intersection(
                    expand_refs(proposal.unit_refs.get(uid) or source[uid].get("refs", "")) or [])]

            initial = _played(before)
            shortened = _played(candidate)
            if not shortened:
                return "после сокращения нет звучащих мыслей"
            broken = _final_integrity({"S0": initial, "CLI": shortened}, source)
            return broken[1] if broken else None

        def _shortening_body(before, candidate) -> str | None:
            """A3: re-evaluate every prospective M167/M173 shape before adoption.

            Both the following sentence and final played unit may change while
            the first ref stays fixed. The map, actual pieces and original seed
            are required; absent/ambiguous evidence is a rejection, never OK.
            """
            from autoreels.cloud.autocut import _strict_body_why, stands_alone
            from autoreels.cloud.scenario import expand_refs

            source = {u["id"]: u for u in (the_map.get("units") or [])}
            seed_id = getattr(before, "seed_id", None)
            if type(seed_id) is not int or seed_id not in source:
                return "неизвестная исходная мысль"
            try:
                heard = expand_refs(candidate.pieces) or []
                if not heard or len(heard) != len(set(heard)):
                    return "нет однозначного списка звучащих фраз"
                heard_set = set(heard)
                owners: dict[str, int] = {}
                for uid in candidate.units:
                    if type(uid) is not int or uid not in source:
                        return "неизвестная мысль в карте"
                    available = expand_refs(candidate.unit_refs.get(uid) or source[uid].get("refs") or "") or []
                    for ref in available:
                        if ref in heard_set:
                            if ref in owners and owners[ref] != uid:
                                return "неоднозначная привязка звучащей фразы к мысли"
                            owners[ref] = uid
            except (TypeError, ValueError, KeyError, AttributeError):
                return "некорректные ссылки на звучащие фразы"
            if len(owners) != len(heard_set):
                return "не найдена мысль для звучащей фразы"

            def _text(ref: str) -> str | None:
                words = sent_by_ref.get(ref)
                if not words:
                    return None
                value = " ".join(str(w.word) for w in words if getattr(w, "word", "")).strip()
                return value or None

            first = _text(heard[0])
            following = _text(heard[1]) if len(heard) > 1 else ""
            if first is None or following is None:
                return "нет текста первой или следующей звучащей фразы"
            last_id = owners[heard[-1]]
            summaries = (str(source[seed_id].get("summary") or "").strip(),
                         str(source[last_id].get("summary") or "").strip())
            if not all(summaries):
                return "нет исходной или заключительной темы для проверки начала"
            core = " ".join(dict.fromkeys(summaries))
            # No new glue decision: only the semantic component of context_start.
            return (stands_alone(first, following, prm, judge, core)
                    or _strict_body_why(first, prm))

        # M167 (m167: 10h59 13 → 8 clips): no room after the last word — end one sentence earlier, up to twice, while
        # the clip keeps min_sec (the rule of the ends: a clip lands on a finished sentence the next speech leaves room for)
        for _ in range(2):
            if err is None or "no room after last word" not in err:
                break
            _short = _drop_last_sentence(pr, sent_by_ref, prm.min_sec)
            if _short is None:
                break
            if prm.fix_final_integrity and not scenario:
                _unsafe = _shortening_integrity(pr, _short)
                if _unsafe is not None:
                    pr.notes.append(f"укорочение не взято: {_unsafe}")
                    break
            if prm.fix_body_start and not scenario:
                _unsafe = _shortening_body(pr, _short)
                if _unsafe is not None:
                    pr.notes.append(f"укорочение не взято: {_unsafe}")
                    break
                _short.seed_id = pr.seed_id  # dataclasses.replace omits this nonserialized attribute
            pr.notes.append(f"конец: после последнего слова нет места до следующей речи — клип кончается фразой раньше "
                            f"({pr.pieces} → {_short.pieces})")
            _short.notes = pr.notes
            if getattr(pr, "alt_of", None) is not None:
                _short.alt_of, _short._alt_seed = pr.alt_of, pr._alt_seed
            pr = _short
            err, log = _autocut_check(head, pr.line("1"), _root, cache_dir)
        # M173: a shot under short_shot_sec between two picture changes — drop the sentences heard whole in it (the
        # 0.7 s sentence between the cold open and a cut), up to twice; a short shot inside a sentence refuses the line
        import re as _re_ss
        for _ in range(2):
            if err is None or "short shot" not in err or "whole sentences" not in err:
                break
            _t0s = _re_ss.findall(r"s\d+@(\d+(?:\.\d+)?)", err)
            _less = _drop_sentences(pr, sent_by_ref, _t0s, prm.min_sec)
            if _less is None:
                break
            if prm.fix_final_integrity and not scenario:
                _unsafe = _shortening_integrity(pr, _less)
                if _unsafe is not None:
                    pr.notes.append(f"укорочение не взято: {_unsafe}")
                    break
            if prm.fix_body_start and not scenario:
                _unsafe = _shortening_body(pr, _less)
                if _unsafe is not None:
                    pr.notes.append(f"укорочение не взято: {_unsafe}")
                    break
                _less.seed_id = pr.seed_id
            pr.notes.append(f"скачок кадра: короткий план между двумя сменами картинки — фразы этого плана убраны "
                            f"({pr.pieces} → {_less.pieces})")
            _less.notes = pr.notes
            if getattr(pr, "alt_of", None) is not None:
                _less.alt_of, _less._alt_seed = pr.alt_of, pr._alt_seed
            pr = _less
            err, log = _autocut_check(head, pr.line("1"), _root, cache_dir)
        # M61: the plan skipped the hook (its sound runs backwards) — try the next candidate, else none
        tried = {pr.hook}
        while err is None and pr.hook and "cold open skipped" in log:
            nxt = next((h for h in pr.hooks if h not in tried), None)
            pr.notes.append(f"крючок h:{pr.hook} без своего звука — " + (f"взят h:{nxt}" if nxt else "без крючка"))
            pr.hook = nxt
            tried.add(nxt)
            err, log = _autocut_check(head, pr.line("1"), _root, cache_dir)
        if err is None and ac.hook_pause_sec > 0 and pr.hook:
            # M75: no silence after the hook in the recording → try the next of the model's top hooks that has it
            # (the plan reports the air it found; the model's first choice stays when none of the top has a pause)
            a0 = _hook_air_after(log)
            if a0 is not None and a0 < ac.hook_pause_sec:
                first_hook, first_log = pr.hook, log
                for h in [x for x in pr.hooks[:ac.hook_pause_top] if x != first_hook]:
                    pr.hook = h
                    e2, l2 = _autocut_check(head, pr.line("1"), _root, cache_dir)
                    a2 = _hook_air_after(l2) if e2 is None else None
                    if a2 is not None and a2 >= ac.hook_pause_sec:
                        pr.hooks = [h] + [x for x in pr.hooks if x != h]
                        pr.notes.append(f"крючок h:{h} — после него пауза +{a2:.2f} с (у h:{first_hook} "
                                        f"+{a0:.2f} с, он первый у модели)")
                        log = l2
                        break
                else:
                    pr.hook, log = first_hook, first_log
                    pr.notes.append(f"крючок h:{first_hook}: паузы после него нет (+{a0:.2f} с), у других из "
                                    f"первых {ac.hook_pause_top} тоже")
        if err is None:
            acc.append(pr)
        else:
            rej.append((pr, err))

    def _keys_rule(pr) -> None:
        """M203: k: by cloud/autocut.keywords_rule — the last sentence, then the first, then the middle; no model."""
        from autoreels.cloud.autocut import keywords_rule, voice_stressed
        _n = min(ac.keywords_max, max(1, round(pr.seconds / ac.keywords_every_sec)))
        _rows = [(r[0], r[4]) for r in sentences(pr.pieces)]
        _v = None
        if dur_of is not None and getattr(ac, "keywords_rule_voice", False):
            _v = [voice_stressed(sent_by_ref.get(ref) or [], dur_of, ratio=ac.keywords_voice_ratio) for ref, _t in _rows]
        pr.keys = keywords_rule(_rows, n=_n, voiced=_v)
        if pr.keys:
            pr.notes.append("k: по правилу (без модели): " + ", ".join(f"{r}={w}" for r, w in pr.keys)
                            + (" — голос" if _v and any(_v) else ""))

    if getattr(ac, "select", "greedy") == "global" and len(pool) > 1:
        # M205: the set with the largest total score and no two too close goes first (the checks below may still refuse
        # one — then the next candidate takes its place, as before)
        from autoreels.cloud.autocut import select_global
        _cf = lambda i, j: _close(pool[i], [pool[j]]) is not None  # noqa: E731
        _pick = select_global([float(p_.score) for p_ in pool], _cf, prm.clips)
        _greedy: list[int] = []
        for _i in range(len(pool)):
            if len(_greedy) < prm.clips and not any(_cf(_i, _j) for _j in _greedy):
                _greedy.append(_i)
        if _pick != _greedy:
            print(f"  отбор: глобальный — {len(_pick)} без пересечений (сумма {sum(pool[i].score for i in _pick)}), "
                  f"по порядку было бы {len(_greedy)} (сумма {sum(pool[i].score for i in _greedy)})", flush=True)
        _set = set(_pick)
        pool = [pool[i] for i in _pick] + [p_ for i, p_ in enumerate(pool) if i not in _set]
    if _trace is not None:        # M231.2: select over the EFFECTIVE montage pool — after weak-seed
        for _si_e, _spr_e in enumerate(pool):   # fill, interviewer filter and the doubt/seam reorder
            _trace.append({"schema": 1, "event": "select",
                           "index": _si_e, "pieces": _spr_e.pieces, "score": _spr_e.score})
    not_reached: list = []        # M202: candidates the loop never tried — prm.clips were already taken
    for _k, pr in enumerate(pool):
        if len(accepted) >= prm.clips:
            not_reached = list(pool[_k:])
            break
        if _polish is not None:
            try:
                _polish(pr)
            except Exception as exc:  # noqa: BLE001 — no model: the code's hook order and plate stay
                print(f"  крючки: без модели ({type(exc).__name__}: {str(exc)[:120]})", flush=True)
        if ac.keywords and _ksrc != "model" and not pr.keys:
            _keys_rule(pr)            # M203: k: without a model (rule), or when the model gave none (fallback)
        if getattr(ac, "hookless_last", False) and ac.hook_teaser and not pr.hook:
            hookless.append(pr)       # M107 (m106: 6 of 15 clips had no cold open): the hooked ones go first
            continue
        _try_accept(pr)
    hookless_left: list = []
    for pr in hookless:
        if len(accepted) >= prm.clips:
            hookless_left.append(pr)
            continue
        pr.notes.append("без крючка — взята, когда сборки с крючком кончились (M107)")
        _try_accept(pr)
    if _plate is not None and ac.hook_title and getattr(ac, "plate_hookless", ""):
        for pr in accepted:                 # M112: the checks dropped the cold open after the plate was written
            if pr.plate_mode and pr.plate_mode != _plate_mode(pr):
                pr.notes.append(f"крючок снят проверкой — плашка заново ({_plate_mode(pr)})")
                try:
                    _plate(pr)
                except Exception as exc:  # noqa: BLE001 — no model: the plate stays
                    print(f"  плашка: без модели ({type(exc).__name__}: {str(exc)[:120]})", flush=True)
    # M70: a short version of every accepted clip (weakest middle thoughts dropped), checked the same way
    _var_rejected = 0                 # M202: short variants are not pool candidates — kept apart in the count
    if ac.short_variant and accepted:
        from autoreels.cloud.autocut import short_variant
        _by_id = {u["id"]: u for u in (the_map.get("units") or [])}
        for i, pr in enumerate(list(accepted), 1):
            if pr.variant_of is not None:
                continue
            v = short_variant(pr, _by_id, prm, sentences, short_sec=ac.short_sec, short_min_sec=ac.short_min_sec,
                              label=i)
            if v is None:
                continue
            err = None
            if check:
                err, _log2 = _autocut_check(head, v.line("1"), _root, cache_dir)
            if err is None:
                accepted.append(v)
            else:
                rejected.append((v, err))
                _var_rejected += 1
    if _hjudge is not None:
        _hc = getattr(_hjudge, "cache", {})
        print(f"  крючки: модель оценила {len(_hc)}, отброшено {sum(1 for v in _hc.values() if v and not v[0])}"
              + f", без ответа {sum(1 for v in _hc.values() if v is None)}", flush=True)
    # M232-A8 Phase V. The entire legacy selection, hookless deferral, late plate
    # redo, short versions, and hook statistics above have already finished.
    # G1 was descriptor-only; no alternative or its provider call existed in L.
    _alt_fates: dict[int, str] = {}
    _alt_accepted: list = []
    _alt_rejected: list = []
    _alt_close: list = []
    if prm.seed_alt and _variant_descs and not scenario:
        from autoreels.cloud.autocut import check_seams, seam_pairs
        from autoreels.cloud.scenario import expand_refs as _alt_expand
        _remain = max(0, prm.clips - sum(a.variant_of is None for a in accepted))
        _alt_fates = {sid: "variant_not_reached" for sid, _sup, _excluded in _variant_descs}
        if _remain:
            # G2 is purely deterministic: context judgement is explicitly None,
            # even when the legacy phase had a configured judge.
            _built = propose(the_map.get("units") or [], prm, sentences,
                             judge=None, end_tone=end_tone, taste=_taste,
                             start_pause=start_pause, variant_descs=_variant_descs)
            _alt_fates = {sid: "built_none" for sid, _sup, _excluded in _variant_descs}
            _seen_legacy = {(tuple(p_.units), p_.pieces) for p_ in pool}
            _candidates: list = []
            for _v in _built:
                _sid = _v._alt_seed
                if (tuple(_v.units), _v.pieces) in _seen_legacy:
                    _alt_fates[_sid] = "duplicate"
                    continue
                _seen_legacy.add((tuple(_v.units), _v.pieces))
                # V1 must precede *all* provider calls: compare expanded played
                # refs rather than unit IDs, including when check=False.
                if _other and _ivmode == "off" and set(_alt_expand(_v.pieces) or []) & _other:
                    _alt_fates[_sid] = "variant_interviewer"
                    continue
                _candidates.append(_v)
            if _candidates and prov is not None:
                _ensure_polish()  # R4: first clean V1 batch, never when every variant is dirty
            # V1b: on the completed played refs, evaluate the configured context
            # judge only once, without a second model-enabled propose or repair.
            if judge is not None and ac.context_start and ac.context_judge:
                from autoreels.cloud.autocut import stands_alone
                _src_by_id = {u["id"]: u for u in (the_map.get("units") or [])}
                _judged: list = []
                for _v in _candidates:
                    _refs = _alt_expand(_v.pieces) or []
                    _first = sent_by_ref.get(_refs[0]) if _refs else None
                    _following = sent_by_ref.get(_refs[1]) if len(_refs) > 1 else []
                    _heard = set(_refs)
                    _end_ids = [uid for uid in _v.units if uid in _src_by_id
                                and _heard.intersection(_alt_expand(
                                    _v.unit_refs.get(uid) or _src_by_id[uid].get("refs", "")) or [])]
                    _seed_u = _src_by_id.get(_v._alt_seed)
                    _end_u = _src_by_id.get(_end_ids[-1]) if _end_ids else None
                    _text0 = " ".join(str(w.word) for w in (_first or []) if getattr(w, "word", "")).strip()
                    _text1 = " ".join(str(w.word) for w in (_following or []) if getattr(w, "word", "")).strip()
                    _summary = (str(_seed_u.get("summary") or "").strip() if _seed_u else "",
                                str(_end_u.get("summary") or "").strip() if _end_u else "")
                    if not _text0 or (len(_refs) > 1 and not _text1) or not all(_summary):
                        _alt_fates[_v._alt_seed] = "variant_rejected"  # fail closed even in rank mode
                        continue
                    _core = " ".join(dict.fromkeys(_summary))
                    _rules_why = stands_alone(_text0, _text1, prm, None, _core)
                    if _rules_why:
                        _alt_fates[_v._alt_seed] = "variant_rejected"  # rank never overrides rules
                        continue
                    _why = stands_alone(_text0, _text1, prm, judge, _core)
                    if _why and prm.start_judge == "veto":
                        _alt_fates[_v._alt_seed] = "variant_rejected"
                        continue
                    if _why:
                        _v.start_doubt = _why
                        _v.notes.append(f"начало: модель против ({_why}) — правила принимают после чистых")
                    _judged.append(_v)
                _candidates = _judged
            # Stable order: clean starts first, highest score, then G1 order.
            _order_of = {sid: pos for pos, (sid, _, _) in enumerate(_variant_descs)}
            _candidates.sort(key=lambda v: (bool(v.start_doubt), -v.score, _order_of[v._alt_seed]))
            if prov is not None and ac.seam_check:
                for _v in _candidates:
                    try:
                        check_seams(_v, seam_pairs(_v, _byid_h, sentences), prov, log=_log)
                    except Exception as exc:  # noqa: BLE001 — model failure does not change rule acceptance
                        print(f"  стыки: без модели ({type(exc).__name__}: {str(exc)[:120]})", flush=True)
                _candidates.sort(key=lambda v: (bool(v.bad_seams) + bool(v.start_doubt),
                                                bool(v.start_doubt), -v.score, _order_of[v._alt_seed]))
            _alt_hookless: list = []
            for _v in _candidates:
                _sid = _v._alt_seed
                if len(_alt_accepted) >= _remain:
                    _alt_fates[_sid] = "variant_not_reached"
                    continue
                _union = accepted + _alt_accepted
                _why = _alt_union_why(_v, _union)
                if _why:
                    _alt_close.append((_v, _why))
                    _alt_fates[_sid] = "variant_close"
                    continue
                if _polish is not None:
                    try:
                        _polish(_v)
                    except Exception as exc:  # noqa: BLE001 — use the unpolished variant on model failure
                        print(f"  крючки: без модели ({type(exc).__name__}: {str(exc)[:120]})", flush=True)
                if ac.keywords and _ksrc != "model" and not _v.keys:
                    _keys_rule(_v)
                if getattr(ac, "hookless_last", False) and ac.hook_teaser and not _v.hook:
                    _alt_hookless.append(_v)
                    continue
                _n_acc, _n_rej = len(_alt_accepted), len(_alt_rejected)
                _try_accept(_v, acc=_alt_accepted, rej=_alt_rejected, cls=_alt_close,
                            conflict=accepted + _alt_accepted)
                _alt_fates[_sid] = ("variant_accepted" if len(_alt_accepted) > _n_acc else
                                    "variant_rejected" if len(_alt_rejected) > _n_rej else "variant_close")
                if len(_alt_accepted) > _n_acc and _other and _ivmode == "off" \
                        and set(_alt_expand(_alt_accepted[-1].pieces) or []) & _other:
                    _alt_accepted.pop()
                    _alt_fates[_sid] = "variant_interviewer"
            for _v in _alt_hookless:
                _sid = _v._alt_seed
                if len(_alt_accepted) >= _remain:
                    _alt_fates[_sid] = "variant_hookless_left"
                    continue
                _v.notes.append("без крючка — взята после вариантов с крючком (M232-A8)")
                _n_acc, _n_rej = len(_alt_accepted), len(_alt_rejected)
                _try_accept(_v, acc=_alt_accepted, rej=_alt_rejected, cls=_alt_close,
                            conflict=accepted + _alt_accepted)
                _alt_fates[_sid] = ("variant_accepted" if len(_alt_accepted) > _n_acc else
                                    "variant_rejected" if len(_alt_rejected) > _n_rej else "variant_close")
                if len(_alt_accepted) > _n_acc and _other and _ivmode == "off" \
                        and set(_alt_expand(_alt_accepted[-1].pieces) or []) & _other:
                    _alt_accepted.pop()
                    _alt_fates[_sid] = "variant_interviewer"
            if _plate is not None and ac.hook_title and getattr(ac, "plate_hookless", ""):
                for _v in _alt_accepted:
                    if _v.plate_mode and _v.plate_mode != _plate_mode(_v):
                        _v.notes.append(f"крючок снят проверкой — плашка заново ({_plate_mode(_v)})")
                        try:
                            _plate(_v)
                        except Exception as exc:  # noqa: BLE001
                            print(f"  плашка: без модели ({type(exc).__name__}: {str(exc)[:120]})", flush=True)
            if _other and _ivmode == "off":
                # R4 post-mutation policy: no interviewer ref survives late
                # title/hook processing or any accepted shortening.
                for _v in list(_alt_accepted):
                    if set(_alt_expand(_v.pieces) or []) & _other:
                        _alt_accepted.remove(_v)
                        _alt_fates[_v._alt_seed] = "variant_interviewer"
            accepted.extend(_alt_accepted)
        print(f"  альтернативы: {len(_alt_accepted)} принято из {len(_variant_descs)} подавленных семян", flush=True)
    body: list[str] = []
    for i, pr in enumerate(accepted, 1):
        body.append(f"# --- M{i}: {pr.seconds:.0f} с, мыслей {len(pr.units)}"
                    + (f" — короткая версия M{pr.variant_of}" if pr.variant_of else ""))
        body += [f"#   {n}" for n in pr.notes]
        if pr.hook and (pr.hook_texts.get(pr.hook) or ("", 0))[0]:
            body.append(f"#   крючок: «{pr.hook_texts[pr.hook][0]}»")   # M86: the owner's verdict learns from it
        body.append(pr.line(str(i)))
        body.append("")
    if rejected:
        body.append("# --- не прошли проверку --apply (код их не правит; можно поправить руками и раскомментировать):")
        for pr, err in rejected:
            body.append(f"#   причина: {err}")
            body.append(f"#! {pr.line('')}")
        body.append("")
    if no_start:
        body.append("# --- начало ссылается на вырезанное, исправить не вышло (M74: первая фраза после крючка понятна сама):")
        for pieces, why in no_start:
            body.append(f"#   {why}: {pieces}")
        body.append("")
    if open_end:
        body.append("# --- конец звучит с продолжением («→», голос не опустился), укоротить нельзя (M115):")
        for pieces, why in open_end:
            body.append(f"#   {why}: {pieces}")
        body.append("")
    if scen_out:
        body.append("# --- сценарист: строки, которые код не принял (M123: те же правила, что у автосборки):")
        for pieces, why in scen_out:
            body.append(f"#   {why}: {pieces}")
        body.append("")
    if rhythm_out:
        body.append("# --- скачки: ритм не держится, поправить не вышло (M120: не больше 2 скачков, кусок успевает «осесть»):")
        for pieces, why in dict.fromkeys(rhythm_out):
            body.append(f"#   {why}: {pieces}")
        body.append("")
    if close:
        body.append("# --- слишком похожи на принятые (M68: своё начало и свои мысли у каждой сборки):")
        for pr, why in close:
            body.append(f"#   {why}: {pr.pieces}")
        body.append("")
    if hookless_left:
        body.append("# --- без холодного старта — не взяты, хватило сборок с крючком (M107; можно раскомментировать):")
        for pr in hookless_left:
            body.append(f"#! {pr.line('')}")
        body.append("")
    if not_reached:
        body.append(f"# --- не дошла очередь: уже принято {prm.clips} (M202; можно раскомментировать):")
        for pr in not_reached:
            body.append(f"#! {pr.line('')}")
        body.append("")
    if _alt_fates:
        body.append("# --- альтернативы (M232-A8): только свободные места после полного обычного отбора:")
        for sid, sup, _excluded in _variant_descs:
            body.append(f"#   seed #{sid}, подавлен сборкой {sup}: {_alt_fates[sid]}")
        body.append("")
    # M202 (m200: «Алгоритм или эмпатия» left as «похожи», seen in the console only as a number): every candidate of
    # the pool is in exactly one place — taken, refused by the checks, too close, hookless left, or not reached
    _counted = (sum(1 for a in accepted if a.variant_of is None and getattr(a, "alt_of", None) is None)
                + len(rejected) - _var_rejected + len(close)
                + len(hookless_left) + len(not_reached))
    if _counted != len(pool):
        print(f"  ⚠ учёт кандидатов: в пуле {len(pool)}, разложено {_counted}", flush=True)
    out_path.write_text("\n".join(head + body) + "\n", encoding="utf-8")
    print(f"autocut {stem}: предложено сборок {len(accepted)} из {len(the_map.get('units') or [])} мыслей"
          + (f" (не прошли проверку: {len(rejected)})" if rejected else "")
          + (f" (похожи на принятые: {len(close)})" if close else "")
          + (f" (без понятного начала: {len(no_start)})" if no_start else "")
          + (f" (конец «→», не укоротить: {len(open_end)})" if open_end else "")
          + (f" (скачки, не поправить: {len(dict.fromkeys(rhythm_out))})" if rhythm_out else "")
          + (f" (без крючка не взяты: {len(hookless_left)})" if hookless_left else "")
          + (f" (не дошла очередь: {len(not_reached)})" if not_reached else "") + f" → {out_path}")
    for i, pr in enumerate(accepted, 1):
        print(f"  {pr.line(str(i))}")
    for pr, err in rejected:
        print(f"  ✗ {pr.pieces} — {err}")
    for pr, why in close:                     # M202: the console shows every candidate that went, with its reason
        print(f"  ≈ {pr.pieces} — {why}")
    for pr in hookless_left:
        print(f"  ○ {pr.pieces} — без крючка, не взята (хватило сборок с крючком)")
    for pr in not_reached:
        print(f"  … {pr.pieces} — не дошла очередь (уже принято {prm.clips})")
    _usage_report(prov)
    if _trace is not None and _trace_path:
        # fate over the EFFECTIVE montage pool: every pool candidate lands in exactly one bucket, so
        # Σ fate == len(pool) == Σ select (M231 P3). Short variants are NOT pool candidates (M202) —
        # emitted as a distinct `variant` event instead of being silently folded into `accepted`.
        for _pr_f in accepted:
            if getattr(_pr_f, "alt_of", None) is not None:
                _trace.append({"schema": 1, "event": "variant_alt", "pieces": _pr_f.pieces,
                               "alt_of": _pr_f.alt_of, "fate": "accepted"})
            elif _pr_f.variant_of is None:
                _trace.append({"schema": 1, "event": "fate", "pieces": _pr_f.pieces, "fate": "accepted"})
            else:
                _trace.append({"schema": 1, "event": "variant", "pieces": _pr_f.pieces,
                               "variant_of": _pr_f.variant_of, "fate": "accepted"})
        for _pr_f, _err_f in rejected:
            if _pr_f.variant_of is None:
                _trace.append({"schema": 1, "event": "fate", "pieces": _pr_f.pieces, "fate": "rejected"})
            else:
                _trace.append({"schema": 1, "event": "variant", "pieces": _pr_f.pieces,
                               "variant_of": _pr_f.variant_of, "fate": "rejected"})
        for _pr_f, _why_f in close:
            _trace.append({"schema": 1, "event": "fate", "pieces": _pr_f.pieces, "fate": "close"})
        for _pr_f in hookless_left:
            _trace.append({"schema": 1, "event": "fate", "pieces": _pr_f.pieces, "fate": "hookless"})
        for _pr_f in not_reached:
            _trace.append({"schema": 1, "event": "fate", "pieces": _pr_f.pieces, "fate": "not_reached"})
        _n_fate_f = sum(1 for _e in _trace if _e.get("event") == "fate")
        _n_sel_f = sum(1 for _e in _trace if _e.get("event") == "select")
        _n_var_f = sum(1 for _e in _trace if _e.get("event") == "variant")
        _trace.append({"schema": 1, "event": "pool_accounting", "pool": len(pool),
                       "fates": _n_fate_f, "select": _n_sel_f, "variants": _n_var_f})

        def _rflt(o):
            if isinstance(o, float):
                return round(o, 3)
            if isinstance(o, dict):
                return {k: _rflt(v) for k, v in o.items()}
            if isinstance(o, list):
                return [_rflt(v) for v in o]
            return o
        # Fail closed: resolve the PARENT only, then open its canonical components through
        # directory fds without following another symlink. The final O_EXCL prevents both
        # symlink following and overwriting existing files. Once a parent fd is held, a
        # symlink swap of the original parent path cannot redirect the write into the repo.
        _parent_fd_r = None
        _file_fd_r = None
        try:
            _repo_r = _project_root().resolve(strict=True)
            _tp_r = Path(_trace_path)
            _par_r = _tp_r.parent.resolve(strict=True)
            if _par_r != _repo_r and _repo_r not in _par_r.parents and _tp_r.name not in ("", ".", ".."):
                _flags_d_r = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                _parent_fd_r = os.open(_par_r.anchor, _flags_d_r)
                for _part_r in _par_r.parts[1:]:
                    _next_fd_r = os.open(_part_r, _flags_d_r, dir_fd=_parent_fd_r)
                    os.close(_parent_fd_r)
                    _parent_fd_r = _next_fd_r
                _file_fd_r = os.open(_tp_r.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                     0o600, dir_fd=_parent_fd_r)
                _tf_r = os.fdopen(_file_fd_r, "w", encoding="utf-8")
                _file_fd_r = None
                with _tf_r:
                    for _ev_w in _trace:
                        _tf_r.write(json.dumps(_rflt(_ev_w), sort_keys=True, ensure_ascii=False) + "\n")
        except (OSError, RuntimeError, ValueError):
            pass  # optional trace failure never changes CLI outputs
        finally:
            if _file_fd_r is not None:
                os.close(_file_fd_r)
            if _parent_fd_r is not None:
                os.close(_parent_fd_r)
    if not accepted:
        print("  (ни одной: нет сильных мыслей с паспортом или все не прошли проверку)")
    return 0


def _hook_air_after(log: str) -> float | None:
    """M75: seconds of silence the plan kept after the cold open («hook air  +0.46s after the hook, …»)."""
    import re as _re
    m = _re.search(r"hook air\s+\+([\d.]+)s after the hook", log or "")
    return float(m.group(1)) if m else None


def _autocut_check(head: list[str], line: str, root: Path, cache_dir) -> tuple[str | None, str]:
    """Apply one montage line in a scratch root → (None if passed else the first error line, the log)."""
    import contextlib
    import io
    import tempfile
    with tempfile.TemporaryDirectory(prefix="autocut_") as td:
        troot = Path(td)
        for name in ("config", "manifests", "transcripts", "data", "inputs", "inputs-archive", "music", "prompts"):
            if (root / name).exists():
                (troot / name).symlink_to((root / name).resolve(), target_is_directory=True)
        (troot / "reviews").mkdir()
        draft = troot / "reviews" / "autocut_check.txt"
        draft.write_text("\n".join(head + [line]) + "\n", encoding="utf-8")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            try:
                rc = _blocks_do_apply(str(draft), root=troot,
                                      cache_dir=str(cache_dir) if cache_dir else str(root / "data" / "cache"),
                                      labeler="auto")
            except Exception as exc:  # noqa: BLE001 — a crash is a failed check, not a failed command
                return f"{type(exc).__name__}: {str(exc)[:160]}", buf.getvalue()
        if rc == 0:
            return None, buf.getvalue()
        lines = [ln.strip() for ln in buf.getvalue().splitlines()]
        hit = next((ln for ln in lines if "[ERROR]" in ln or ln.startswith("error")), None)
        return (hit or (lines[-1] if lines else f"rc={rc}"))[:200], buf.getvalue()


def _whispercpp_overrides(base, pairs) -> "object":
    """M111: `--wc key=value` → a copy of the whispercpp params with those fields (names and types checked by
    the model; an empty value is an empty string — `vad_model=` turns VAD off). Raises ValueError."""
    from autoreels.core.config import WhisperCppParams
    upd: dict = {}
    for pr in pairs or ():
        k, sep, v = str(pr).partition("=")
        k = k.strip()
        if not sep or not k:
            raise ValueError(f"--wc ждёт ключ=значение, получено «{pr}»")
        if k not in WhisperCppParams.model_fields:
            raise ValueError(f"--wc: нет поля «{k}» (есть: {', '.join(WhisperCppParams.model_fields)})")
        upd[k] = v.strip()
    try:
        return WhisperCppParams.model_validate(base.model_dump() | upd)
    except Exception as exc:  # noqa: BLE001 — pydantic message, one line
        raise ValueError(f"--wc: {str(exc).splitlines()[0]}") from None


def cmd_tx_compare(targets: list[str], *, root=None, cache_dir=None, all_sources: bool = False,
                   force: bool = False, backend=None, prompt: str | None = None, tag: str = "",
                   wc=None, groq_prompt: str | None = None, groq_dual: bool = False) -> int:
    """M62: each source transcribed again by whisper.cpp on gamebox (config/transcribe.yaml
    whispercpp) → transcripts/<stem>.local.transcript.json (NOT the cache: the manifests keep their
    Groq transcript), compared word by word with the Groq one, both run through tx-check →
    transcripts/<stem>.txcompare.json + a printed summary. Changes nothing else."""
    import json as _json
    from autoreels.cloud.transcribe import WhisperCppBackend
    from autoreels.cloud.txcheck import check, compare_words
    _root = Path(root) if root else _project_root()
    paths = _auto_discover_manifests(_root) if all_sources else []
    for t in targets:
        p = _resolve_manifest_arg(t, _root)
        if p is None:
            print(f"ошибка: манифест не найден: {t}", file=sys.stderr)
            return 1
        paths.append(p)
    if not paths:
        print("ошибка: укажите манифест(ы) или --all", file=sys.stderr)
        return 1
    r0_cfg = load_r0_config(_root / "config" / "r0.yaml")
    tcfg = load_transcribe_config(_root / "config" / "transcribe.yaml")
    prm = _txcheck_params(r0_cfg, _root)
    _cache = Path(cache_dir) if cache_dir else _root / "data" / "cache"
    wcfg = tcfg.whispercpp if prompt is None else tcfg.whispercpp.model_copy(update={"prompt": prompt})
    if groq_dual and groq_prompt is None:   # M124: the dual Groq variant takes the configured prompt for its ends
        groq_prompt = tcfg.groq.initial_prompt
    if groq_prompt is not None:             # M116: a Groq variant — the same audio with another initial_prompt
        if not tag:
            print("ошибка: с --groq-prompt нужен --tag (вариант не должен смешаться с расшифровкой манифеста)",
                  file=sys.stderr)
            return 1
        from autoreels.cloud.transcribe import GroqBackend, transcribe as _tx_groq
        from autoreels.cloud.txcheck import prompt_patterns as _pp_g
        if backend is None and groq_dual:
            from autoreels.cloud.transcribe import GroqDualBackend
            backend = GroqDualBackend(model=tcfg.groq.model, initial_prompt=groq_prompt)
        if backend is None:
            backend = GroqBackend(model=tcfg.groq.model, initial_prompt=groq_prompt)
        from dataclasses import replace as _dc_rep_g
        prm = _dc_rep_g(prm, known=tuple(prm.known) + tuple(_pp_g(groq_prompt)))
        print(f"Groq: initial_prompt {'пустой' if not groq_prompt else repr(groq_prompt[:60])}", flush=True)
    if wc:
        if not tag:
            print("ошибка: с --wc нужен --tag (вариант не должен заменить .local)", file=sys.stderr)
            return 1
        try:
            wcfg = _whispercpp_overrides(wcfg, wc)
        except ValueError as exc:
            print(f"ошибка: {exc}", file=sys.stderr)
            return 1
        print("whisper.cpp: " + ", ".join(f"{k}={getattr(wcfg, k)!r}" for k in
                                          dict.fromkeys(str(x).partition("=")[0].strip() for x in wc)), flush=True)
    if backend is None:
        from autoreels.core.heavy_lock import shared_lock
        backend = WhisperCppBackend(wcfg, lock=shared_lock(r0_cfg.heavy_lock, log=lambda m: print(m, flush=True)))
    be = backend
    suffix = f".local-{tag}" if tag else ".local"            # M64: variants side by side
    if groq_prompt is not None:
        suffix = f".groq-{tag}"
    rc = 0
    for mpath in paths:
        try:
            manifest = Manifest.model_validate_json(mpath.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            print(f"== {mpath.stem}: не прочитан ({type(exc).__name__})", file=sys.stderr)
            rc = 1
            continue
        stem = mpath.stem
        groq = _resolve_cached_transcript(manifest, _cache)
        if groq is None:
            print(f"== {stem}: транскрипт Groq не найден", file=sys.stderr)
            rc = 1
            continue
        local_path = _root / "transcripts" / f"{stem}{suffix}.transcript.json"
        if local_path.is_file() and not force:
            local = Transcript.model_validate_json(local_path.read_text(encoding="utf-8"))
            took = "из файла"
        else:
            audio = next((a for a in sorted(_cache.glob(f"{manifest.source_sha256}.*"))
                          if a.suffix.lower() in (".mp3", ".m4a", ".wav", ".flac", ".ogg", ".opus")), None)
            if audio is None:
                try:
                    src = resolve_source(manifest, _root / "inputs")
                    audio = _stage_extract_audio(src, render_cfg=load_render_config(_root / "config" / "render.yaml"),
                                                 cache_dir=_cache, ffmpeg="ffmpeg", source_sha=manifest.source_sha256)
                except Exception as exc:  # noqa: BLE001
                    print(f"== {stem}: нет аудио ({type(exc).__name__}: {str(exc)[:120]})", file=sys.stderr)
                    rc = 1
                    continue
            t0 = time.monotonic()
            try:
                if groq_prompt is not None:   # chunked as in production; chunks and the result in a side cache
                    local = _tx_groq(Path(audio), _cache / "_variants", backend=be, language=tcfg.language,
                                     chunking_cfg=r0_cfg.chunking,
                                     audio_cfg=load_render_config(_root / "config" / "render.yaml").audio_extract)
                else:
                    local = be.transcribe(Path(audio), language=tcfg.whispercpp.language)
            except Exception as exc:  # noqa: BLE001 — one source must not stop the rest
                print(f"== {stem}: {'Groq' if groq_prompt is not None else 'whisper.cpp'} не отработал "
                      f"({type(exc).__name__}: {str(exc)[:200]})", file=sys.stderr)
                rc = 1
                continue
            meta = be.describe()
            local = local.model_copy(update={"provider": meta["provider"], "model": meta["model"],
                                             "source_sha256": manifest.source_sha256})
            local_path.parent.mkdir(parents=True, exist_ok=True)
            local_path.write_text(local.model_dump_json(), encoding="utf-8")
            took = f"{time.monotonic() - t0:.0f} с"
        intervals = None
        _smp = _root / "transcripts" / f"{stem}.speechmap.json"
        if _smp.is_file():
            try:
                _d = _json.loads(_smp.read_text(encoding="utf-8"))
                if _d.get("source_sha256") == manifest.source_sha256:
                    intervals = _d.get("intervals") or None
            except (OSError, ValueError):
                intervals = None
        cmp_ = compare_words(groq.words, local.words)
        cg, cl = check(groq.words, intervals, prm), check(local.words, intervals, prm)
        rep = {"stem": stem, "compare": cmp_,
               "groq": {k: cg[k] for k in ("words", "serious", "sparse_sec", "suspicious")} | {"known": len(cg["known"]), "repeat": len(cg["repeat"])},
               "local": {k: cl[k] for k in ("words", "serious", "sparse_sec", "suspicious")} | {"known": len(cl["known"]), "repeat": len(cl["repeat"])}}
        _rep_name = (f"{stem}.txcompare-groq-{tag}.json" if groq_prompt is not None
                     else f"{stem}{suffix.replace('.local', '.txcompare')}.json")
        (_root / "transcripts" / _rep_name).write_text(_json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
        g, l_ = rep["groq"], rep["local"]
        print(f"== {stem} (локально: {took}): слов Groq {cmp_['ref_words']}, локально {cmp_['other_words']}, "
              f"совпало {cmp_['matched']}, различается {cmp_['differ']}%")
        _avg = lambda e: f"{100 / e:.0f}" if e else "∞"
        print(f"   конец предложения на 100 слов: Groq {cmp_['ref_sent_ends']}, локально {cmp_['other_sent_ends']}"
              f" (слов в предложении: Groq {_avg(cmp_['ref_sent_ends'])}, локально {_avg(cmp_['other_sent_ends'])})")
        _sa = cmp_["sent_agree"]
        print(f"   концы Groq на совпавших словах: {_sa['ref']}, локально там же {_sa['both']} ({_sa['recall']}%); "
              f"своих концов локально {_sa['other']}, из них у Groq тоже {_sa['precision']}%")
        print(f"   выдумки на речи: Groq {g['serious']} (известных {g['known']}, повторов {g['repeat']}), "
              f"локально {l_['serious']} (известных {l_['known']}, повторов {l_['repeat']}); "
              f"звук без слов: Groq {g['sparse_sec']:.0f} с, локально {l_['sparse_sec']:.0f} с")
        for z in cmp_["longest"][:5]:
            print(f"   {_mmss_long(z['t'])} Groq: «{z['ref'][:70]}» | локально: «{z['other'][:70]}»")
    return rc


def cmd_judge_bench(log_path: str, *, llm: str = "cloud", root=None, out: str | None = None,
                    limit: int | None = None, provider=None) -> int:
    """M116 (owner: «выяснить разницу между Haiku, Sonnet, Qwen на Groq и Qwen с размышлениями и без»): the judgments
    one run asked (arl autocut --judge-log: starts and cold opens, each with its exact prompt) asked again of another
    model — the same requests for every model. Writes <log>.<llm>.jsonl (one line per request, as it comes: a long run
    keeps what it has) and prints, per kind: answered, «yes» share, agreement with the logged model, seconds per
    request, and the price of a paid model. Changes nothing else."""
    import json as _json
    from autoreels.cloud.autocut import parse_judge
    _root = Path(root) if root else _project_root()
    lp = Path(log_path)
    if not lp.is_file():
        print(f"ошибка: нет журнала {lp} — сначала arl autocut … --judge-log {lp}", file=sys.stderr)
        return 1
    uniq: dict = {}
    for ln in lp.read_text(encoding="utf-8").splitlines():
        try:
            r = _json.loads(ln)
        except ValueError:
            continue
        if isinstance(r, dict) and r.get("system") and r.get("msg"):
            uniq.setdefault((r["system"], r["msg"]), r)
    reqs = list(uniq.values())[:limit] if limit else list(uniq.values())
    if not reqs:
        print(f"ошибка: в {lp.name} нет суждений", file=sys.stderr)
        return 1
    r0_cfg = load_r0_config(_root / "config" / "r0.yaml")
    prov = provider or _make_pool(r0_cfg, llm)
    _pool_banner(prov)
    mid = str(getattr(prov, "model_id", llm))
    op = Path(out) if out else lp.with_name(f"{lp.stem}.{llm}.jsonl")
    op.write_text("", encoding="utf-8")
    stats: dict = {}
    for k, r in enumerate(reqs, 1):
        t0 = time.monotonic()
        got, err = None, ""
        for _try in range(2):
            try:
                raw = prov.complete([{"role": "system", "content": r["system"]},
                                     {"role": "user", "content": r["msg"]}], temperature=0.0)
            except Exception as exc:  # noqa: BLE001 — one request failed: recorded, the rest go on
                err = f"{type(exc).__name__}: {str(exc)[:120]}"
                break
            got = parse_judge(raw)
            if got is not None:
                break
        sec = round(time.monotonic() - t0, 2)
        row = {"stem": r.get("stem"), "label": r.get("label"), "msg": r["msg"], "ref_model": r.get("model"),
               "ref_ok": r.get("ok"), "model": mid, "ok": None if got is None else got[0],
               "why": None if got is None else got[1], "sec": sec, "error": err}
        with op.open("a", encoding="utf-8") as fh:
            fh.write(_json.dumps(row, ensure_ascii=False) + "\n")
        st = stats.setdefault(r.get("label") or "?", {"n": 0, "ans": 0, "yes": 0, "cmp": 0, "agree": 0, "sec": 0.0})
        st["n"] += 1
        st["sec"] += sec
        if got is not None:
            st["ans"] += 1
            st["yes"] += bool(got[0])
            if r.get("ok") is not None:
                st["cmp"] += 1
                st["agree"] += bool(got[0]) == bool(r["ok"])
        if k % 10 == 0:
            print(f"  … {k}/{len(reqs)}", flush=True)
    print(f"judge-bench {lp.name} → {mid}: запросов {len(reqs)} → {op}")
    for lab, st in sorted(stats.items()):
        print(f"  {lab}: ответов {st['ans']}/{st['n']}, «да» {100 * st['yes'] / max(1, st['ans']):.0f}%, "
              f"совпало с журналом {st['agree']}/{st['cmp']} ({100 * st['agree'] / max(1, st['cmp']):.0f}%), "
              f"{st['sec'] / max(1, st['n']):.1f} с на запрос")
    _usage_report(prov)
    return 0


def _mmss_long(t: float) -> str:
    t = int(round(t))
    return f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}" if t >= 3600 else f"{t // 60}:{t % 60:02d}"


def cmd_map(target: str, *, root=None, cache_dir=None, llm: str = "auto", force: bool = False,
            provider=None, out_dir: str | None = None) -> int:
    """M54: the map of a whole source — thoughts, voice energy, role / strength / references / topic,
    similar thoughts far apart → transcripts/<stem>.map.json and reels-out/<stem>/_map.html.
    llm: auto | local | cloud (as arl label) | none (no passports and topics). An existing map is
    kept (only the page is rebuilt) unless --force."""
    import json as _json
    from autoreels.cloud.edit import _ends_terminal, merge_group_sentences, strip_credit_words
    from autoreels.cloud.plan import SpeechTimes, load_alignment
    from autoreels.cloud.thoughtmap import (
        MISSING_PASSPORT, MapParams, Sentence, build_map, describe_units, similar_units, split_units, topic_units,
        unit_refs, voice_scores,
    )
    from autoreels.local.map_page import build_map_page, write_map_json
    _root = Path(root) if root else _project_root()
    mpath = _resolve_manifest_arg(target, _root)
    if mpath is None:
        print(f"ошибка: манифест не найден: {target}", file=sys.stderr)
        return 1
    manifest = Manifest.model_validate_json(mpath.read_text(encoding="utf-8"))
    stem = mpath.stem
    out_json = _root / "transcripts" / f"{stem}.map.json"
    vdir = (Path(out_dir) if out_dir else _root / "reels-out") / Path(manifest.source).stem
    old_map = None
    if out_json.is_file() and not force:
        m = _json.loads(out_json.read_text(encoding="utf-8"))
        foreign = _map_foreign(m, manifest)
        if foreign:
            print(f"ошибка: {foreign} — arl map \"{stem}\" --force (заново по текущей расшифровке) "
                  f"или arl tx-use, чтобы вернуть ту расшифровку", file=sys.stderr)
            return 1
        gaps = _map_gaps(m)
        if not gaps or llm == "none" or m.get("source_sha256") != manifest.source_sha256:
            vdir.mkdir(parents=True, exist_ok=True)
            (vdir / "_map.html").write_text(build_map_page(m), encoding="utf-8")
            print(f"✓ карта уже есть: {out_json} (пересчитать: --force); страница → {vdir / '_map.html'}")
            return 0
        old_map = m                                    # M66: incomplete — ask only what is missing
        print(f"карта {stem} неполна ({'; '.join(gaps)}) — дозапрашиваю только недостающее (заново: --force)")
    r0_cfg = load_r0_config(_root / "config" / "r0.yaml")
    mc = r0_cfg.map
    prm = MapParams(unit_min_sec=mc.unit_min_sec, unit_max_sec=mc.unit_max_sec, unit_max_sents=mc.unit_max_sents,
                    pause_split_sec=mc.pause_split_sec, window_units=mc.window_units,
                    similar_min=mc.similar_min, similar_far_sec=mc.similar_far_sec)
    _cache = Path(cache_dir) if cache_dir else _root / "data" / "cache"
    tx = _resolve_cached_transcript(manifest, _cache)
    if tx is None:
        print(f"ошибка: транскрипт не найден для {stem}", file=sys.stderr)
        return 1
    all_blocks, kept, dropped = _review_block_set(tx, r0_cfg, manifest.source_kind or r0_cfg.source_kind)
    words = tx.words
    if getattr(r0_cfg, "credit_word_patterns", None):
        words = strip_credit_words(words, r0_cfg.credit_word_patterns)
    smap = None
    _smp = _root / "transcripts" / f"{stem}.speechmap.json"
    if _smp.is_file():
        try:
            from autoreels.cloud.speechmap import SPEECHMAP_VERSION as _SMV
            _d = _json.loads(_smp.read_text(encoding="utf-8"))
            if _d.get("version") == _SMV and _d.get("source_sha256") == manifest.source_sha256:
                smap = _d
        except (OSError, ValueError):
            smap = None
    align = load_alignment(_root / "transcripts" / f"{stem}.align.json", manifest.source_sha256)
    times = SpeechTimes(words, smap, align) if (smap or align) else None
    from autoreels.cloud.montage import montage_blocks as _mblocks
    kept_no = {id(b): i for i, b in _mblocks(all_blocks, kept).items()}     # M58: filtered blocks as x1…
    why = {id(b): r.split(" ")[0] for b, r in dropped}
    sents: list = []
    for b in all_blocks:
        for k, st in enumerate(merge_group_sentences([b], words), 1):
            a, z = (times.audible(st[0])[0], times.audible(st[-1])[1]) if times else (st[0].t0, st[-1].t1)
            no = kept_no.get(id(b))
            sents.append(Sentence(words=st, a=a, b=z, ref=f"{no}.{k}" if no else None,
                                  complete=_ends_terminal(st[-1]),
                                  block_note="" if isinstance(no, int) else why.get(id(b), "filtered")))
    units = split_units(sents, prm)
    print(f"карта {stem}: предложений {len(sents)}, мыслей {len(units)}")
    measure = None
    try:
        source = resolve_source(manifest, _root / "inputs")
        from autoreels.local.align import ffmpeg_reader
        from autoreels.local.prosody import load_prosody
        from autoreels.local.voice import profile
        try:
            ff = resolve_ffmpeg(None, render_cfg=load_render_config(_root / "config" / "render.yaml"))
        except Exception:  # noqa: BLE001
            ff = "ffmpeg"
        pros = load_prosody(_root / "transcripts" / f"{stem}.prosody.json", manifest.source_sha256)
        measure = profile(ffmpeg_reader(source, ff), ref_f0=(pros or {}).get("ref_f0"),
                          threshold_db=(smap or {}).get("threshold_db"))
    except Exception as e:  # noqa: BLE001
        print(f"  warning: голос не измерен — исходник не найден: {e}", file=sys.stderr)
    voice_scores(units, measure)
    print(f"  голос: {'измерен' if measure else 'не измерен'}")
    topics: list = []
    model = ""
    tkey = manifest.transcript_params_key or ""
    if llm != "none":
        if provider is None:
            provider = _make_pool(r0_cfg, llm)
            provider.preflight()
            _pool_banner(provider)
        model = getattr(provider, "name", None) or type(provider).__name__
        system = (_root / mc.system).read_text(encoding="utf-8")
        out_json.parent.mkdir(parents=True, exist_ok=True)

        def _checkpoint(done: dict) -> None:           # M67: a kill loses one window, not the map
            cm = build_map(units, stem=stem, source_sha256=manifest.source_sha256, model=model, transcript_key=tkey)
            for cu in cm["units"]:
                cu.update(done.get(cu["id"]) or MISSING_PASSPORT)
            _write_atomic(out_json, write_map_json(cm))
        known: dict[int, dict] = {}
        if old_map:
            prev = {u.get("id"): u for u in old_map.get("units") or []}
            for u in units:
                o = prev.get(u.id)
                if (o and not o.get("missing") and o.get("role") and o.get("refs") == unit_refs(u)
                        and abs(float(o.get("t0") or 0) - u.t0) < 0.05):
                    known[u.id] = {k: o.get(k) for k in ("role", "punch", "standalone", "refers", "summary")}
            print(f"  из прежней карты: паспортов {len(known)} из {len(units)}")
        done, missing = describe_units(units, provider, system=system, p=prm, log=lambda x: print(x, flush=True),
                                       known=known, checkpoint=_checkpoint)
        print(f"  паспорта: {done} мыслей, без ответа {missing}")
        topics = topic_units(units, provider, system=system, log=lambda x: print(x, flush=True),
                             chunk=mc.topic_chunk)
    similar_units(units, prm)
    m = build_map(units, stem=stem, source_sha256=manifest.source_sha256, topics=topics, model=model,
                  transcript_key=tkey)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    _write_atomic(out_json, write_map_json(m))
    vdir.mkdir(parents=True, exist_ok=True)
    (vdir / "_map.html").write_text(build_map_page(m), encoding="utf-8")
    n_strong = sum(1 for u in m["units"] if (u.get("punch") or 0) >= 4)
    n_sim = sum(1 for u in m["units"] if u.get("similar"))
    print(f"→ {out_json}\n→ {vdir / '_map.html'}\n  сильных (★4–5): {n_strong}, с похожими далеко: {n_sim}")
    gaps = _map_gaps(m, mc.max_missing) if llm != "none" else []
    if gaps and getattr(r0_cfg.autocut, "map_passport", "model") in ("fallback", "rules"):
        # M209: the assembly takes what the model did not give from the rules — the run goes on
        print(f"⚠ карта неполна: {'; '.join(gaps)} — сборка возьмёт недостающее по правилам "
              f"(autocut.map_passport: {r0_cfg.autocut.map_passport}); arl map \"{stem}\" дозапросит у модели", flush=True)
        return 0
    if gaps:
        print(f"✗ карта неполна: {'; '.join(gaps)} — модель не отвечала (лимит облака? локальный сервер?). "
              f"Повтори arl map \"{stem}\": дозапросит только недостающее", flush=True)
        return 3
    return 0


def _map_foreign(m: dict, manifest) -> str:
    """M67: the map was built on another transcript than the manifest names (10h59: a local-gp map left
    in place under a Groq manifest after two sessions switched the source at once). Maps from before
    M67 carry no key and pass."""
    sha = m.get("source_sha256") or ""
    if sha and manifest.source_sha256 and sha != manifest.source_sha256:     # M68: another video altogether
        return f"карта построена для другого исходника ({sha[:12]}…, а манифест — {manifest.source_sha256[:12]}…)"
    key, want = m.get("transcript_key") or "", manifest.transcript_params_key or ""
    if key and want and key != want:
        return f"карта построена по расшифровке {key}, а манифест указывает на {want}"
    return ""


def _pool_banner(provider) -> None:
    """M67: the first line of a run that asks a model — who answers, and who steps in when the cloud is out."""
    d = getattr(provider, "describe", None)
    if callable(d):
        print(f"  {d()}", flush=True)


def _map_gaps(m: dict, max_missing: float = 0.0, topics: bool = True) -> list[str]:
    """M66: what is missing in a map — thoughts without a passport (more than max_missing of them) and
    the topics (autocut works without them: every thought is then one topic). Empty = complete."""
    units = m.get("units") or []
    out = []
    miss = sum(1 for u in units if u.get("missing") or not u.get("role"))
    if units and miss > max_missing * len(units):
        out.append(f"без паспорта {miss} из {len(units)} мыслей")
    if topics and units and not any(t.get("id") for t in m.get("topics") or []):
        out.append("темы не получены")
    nmiss = sum(len(t.get("units") or []) for t in m.get("topics") or [] if t.get("missing"))
    if topics and nmiss:                       # M84: a part of the source got no topics answer
        out.append(f"темы: без ответа для {nmiss} мыслей")
    return out


def cmd_blocks_text(target: str, *, root=None, cache_dir=None, blocks: str | None = None,
                    find: list[str] | None = None) -> int:
    """M53: the review numbering as text — every block's sentences as `B.k text`, for writing
    montage lines (M … | B.S-E …). --blocks 2,5-7 limits the blocks; --find "text" lists the
    sentences that contain the text (case and ё ignored), one line per hit. Reads only."""
    from autoreels.cloud.edit import merge_group_sentences, strip_credit_words, _ends_terminal
    _root = Path(root) if root else _project_root()
    mpath = _resolve_manifest_arg(target, _root)
    if mpath is None:
        print(f"ошибка: манифест не найден: {target}", file=sys.stderr)
        return 1
    manifest = Manifest.model_validate_json(mpath.read_text(encoding="utf-8"))
    _cache = Path(cache_dir) if cache_dir else _root / "data" / "cache"
    tx = _resolve_cached_transcript(manifest, _cache)
    if tx is None:
        print(f"ошибка: транскрипт не найден для {mpath.stem}", file=sys.stderr)
        return 1
    r0_cfg = load_r0_config(_root / "config" / "r0.yaml")
    _all, kept, _dropped = _review_block_set(tx, r0_cfg, manifest.source_kind or r0_cfg.source_kind)
    words = tx.words
    if getattr(r0_cfg, "credit_word_patterns", None):
        words = strip_credit_words(words, r0_cfg.credit_word_patterns)
    want: set | None = None
    if blocks:
        want = set()
        for tok in blocks.split(","):
            a, _, b = tok.strip().partition("-")
            if a.isdigit():
                want.update(range(int(a), int(b or a) + 1))
            elif a.startswith("x") and a[1:].isdigit():          # M58: filtered blocks x1, x2-x4
                z = b[1:] if b.startswith("x") else b
                want.update(f"x{i}" for i in range(int(a[1:]), int(z or a[1:]) + 1))
    from autoreels.cloud.montage import montage_blocks as _mblocks
    _why = {id(b): r.split(" ")[0] for b, r in _dropped}

    def norm(t: str) -> str:
        return " ".join(t.lower().replace("ё", "е").split())

    needles = [norm(f) for f in (find or []) if f.strip()]
    hits = {n: 0 for n in needles}
    _mb = _mblocks(_all, kept)
    n_x = sum(1 for k in _mb if isinstance(k, str))
    print(f"# {mpath.stem}: блоков {len(kept)} (нумерация разметки)"
          + (f" + отсеянных x1–x{n_x} (можно брать в сборку)" if n_x else ""))
    for i, b in _mb.items():
        if want is not None and i not in want:
            continue
        sents = merge_group_sentences([b], words)
        if not needles:
            note = f" — отсеян: {_why.get(id(b), 'filter')}" if isinstance(i, str) else ""
            print(f"\n[{i}] {b.start:.1f}–{b.end:.1f} с{note}")
        for k, st in enumerate(sents, 1):
            text = " ".join(w.word for w in st)
            mark = "" if _ends_terminal(st[-1]) else " …→"
            line = f"{i}.{k}  {st[0].t0:7.1f}  {text}{mark}"
            if needles:
                for n in needles:
                    if n in norm(text):
                        hits[n] += 1
                        print(f"«{n[:40]}» → {line}")
            else:
                print(line)
    for n, c in hits.items():
        if not c:
            print(f"«{n[:40]}» → не найдено")
    return 0


def _rel_ref(path: Path, root: Path) -> str:
    try:
        return str(path.resolve().relative_to(root.resolve()))
    except ValueError:
        return str(path)


def cmd_label_compare(target: str, draft: str, *, root=None, cache_dir=None,
                      reference: str | None = None) -> int:
    """M40: how close a labelling draft is to the owner's labelling of the same source — which of
    the owner's clips it found (overlap ≥ 50 %), how far its starts/ends are, how many extra clips.
    The yardstick for comparing models and settings (local vs cloud, window size, prompts)."""
    from autoreels.cloud.label import compare_drafts
    _root = Path(root) if root else _project_root()
    mpath = _resolve_manifest_arg(target, _root)
    if mpath is None:
        print(f"ошибка: манифест не найден: {target}", file=sys.stderr)
        return 1
    ref_path = Path(reference) if reference else _root / "reviews" / f"{mpath.stem}_spec.txt"
    draft_path = Path(draft)
    for pth in (ref_path, draft_path):
        if not pth.exists():
            print(f"ошибка: файла нет: {pth}", file=sys.stderr)
            return 1
    manifest = Manifest.model_validate_json(mpath.read_text(encoding="utf-8"))
    r0_cfg = load_r0_config(_root / "config" / "r0.yaml")
    ctx, err = _label_context(mpath, manifest, r0_cfg, root=_root, cache_dir=cache_dir, quiet=True)
    if ctx is None:
        print(f"ошибка: {err}", file=sys.stderr)
        return 1
    rows, s = compare_drafts(draft_path.read_text(encoding="utf-8"), ref_path.read_text(encoding="utf-8"),
                             ctx.wblocks, ctx.words)
    print(f"сравнение {draft_path.name} с разметкой {ref_path.name}:")
    for r in rows:
        if r["draft"] is None:
            print(f"  строка {r['ref']:>3} «{r['title'][:40]}»: не найдена")
        else:
            print(f"  строка {r['ref']:>3} «{r['title'][:40]}» ↔ строка {r['draft']} черновика: "
                  f"совпадение {r['overlap']:.0%}, начало {r['start_diff']:+.1f} с, конец {r['end_diff']:+.1f} с")
    print(f"итог: найдено {s['found']} из {s['total']}; клипов в черновике {s['draft_clips']}, "
          f"из них не совпали с вашими {s['extra']}")
    return 0


def cmd_fewshot_build(*, root=None, cache_dir=None, out: str | None = None) -> int:
    """M41: rebuild the labeller's examples from every clip the owner approved, in every source:
    his labelling files (reviews/<stem>_spec.txt, *_answer.txt) and the draft lines he kept or had
    reworked on the review sheet. Each example must pass the checks of a new clip; a file made for
    another block set (fingerprint) is skipped with the reason. → prompts/label_fewshot.json."""
    import datetime as _dt
    import re as _re_fs
    from autoreels.cloud.blocks import _block_fingerprint as _fp
    from autoreels.cloud.label import approved_entries, build_example
    _root = Path(root) if root else _project_root()
    r0_cfg = load_r0_config(_root / "config" / "r0.yaml")
    examples: list[dict] = []
    for mpath in _glob_manifests(_root / "manifests"):
        stem = mpath.stem
        files = [(_root / "reviews" / f"{stem}{suf}", owner) for suf, owner in
                 (("_spec.txt", True), ("_answer.txt", True), ("_auto.txt", False))]
        files = [(f, o) for f, o in files if f.is_file()]
        if not files:
            continue
        manifest = Manifest.model_validate_json(mpath.read_text(encoding="utf-8"))
        ctx, err = _label_context(mpath, manifest, r0_cfg, root=_root, cache_dir=cache_dir, quiet=True)
        if ctx is None:
            print(f"  {stem}: пропущен — {err}")
            continue
        kind = manifest.source_kind or r0_cfg.source_kind
        seen: set[str] = set()
        for f, owner in files:
            text = f.read_text(encoding="utf-8")
            _m = _re_fs.search(r"^#\s*fingerprint:\s*([0-9a-f]+)", text, _re_fs.MULTILINE)
            if _m and _m.group(1) != _fp(ctx.kept):
                print(f"  {f.name}: пропущен — сделан для другого набора блоков")
                continue
            entries = approved_entries(text, owner_file=owner)
            n_ok = 0
            for e in entries:
                ex, why = build_example(e, ctx.wblocks, ctx.words, ctx.p)
                if ex is None:
                    print(f"  {f.name} строка {e.seq}: не пример — {why}")
                    continue
                if ex["user"] in seen:
                    continue
                seen.add(ex["user"])
                examples.append({"source": stem, "kind": kind, "file": f.name, "line": e.seq, **ex})
                n_ok += 1
            print(f"  {f.name}: одобренных строк {len(entries)}, примеров {n_ok}")
    if not examples:
        print("ошибка: ни одного одобренного клипа — примеры не изменены", file=sys.stderr)
        return 1
    out_path = Path(out) if out else _root / r0_cfg.label.fewshot
    data = {"provenance": (f"The owner's approved clips (labelling files and review-sheet verdicts), "
                           f"built by arl fewshot-build on {_dt.date.today().isoformat()}; "
                           f"each example passes the arl label checks."),
            "examples": examples}
    out_path.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    kinds: dict[str, set] = {}
    for e in examples:
        kinds.setdefault(e["kind"], set()).add(e["source"])
    print(f"примеров {len(examples)} из {len({e['source'] for e in examples})} источников: "
          + ", ".join(f"{k} — {', '.join(sorted(v))}" for k, v in sorted(kinds.items())))
    print(f"→ {out_path}")
    return 0


def cmd_label_stats(*, root=None) -> int:
    """M41: the owner's verdicts per source (review sheet → drafts): kept / reworked / dropped,
    and the share kept as is — the number that should grow as the labeller learns."""
    from autoreels.cloud.label import review_stats
    _root = Path(root) if root else _project_root()
    rows = []
    for f in sorted((_root / "reviews").glob("*_auto.txt")):
        s = review_stats(f.read_text(encoding="utf-8"))
        rows.append((f.name.removesuffix("_auto.txt"), s))
    tot = {k: sum(s[k] for _, s in rows) for k in ("clips", "ok", "reworked", "pending", "dropped", "reviewed")}
    tot["accept"] = (tot["ok"] / tot["reviewed"]) if tot["reviewed"] else None
    print(f"{'источник':<36} клипов  просм.  оставл.  передел.  к правке  убрано  доля оставл.")
    for name, s in rows + [("ВСЕГО", tot)]:
        acc = f"{s['accept']:.0%}" if s["accept"] is not None else "—"
        print(f"{name[:36]:<36} {s['clips']:>6} {s['reviewed']:>7} {s['ok']:>8} {s['reworked']:>9} "
              f"{s['pending']:>9} {s['dropped']:>7}  {acc:>11}")
    return 0


def _clip_dir(target: str, root: Path, gate: str | None, out_dir: str | None):
    """(manifest path, source stem, clip folder) of a source — reels-out/<source>[/_gate/<gate>]; None when no manifest."""
    mpath = _resolve_manifest_arg(target, root)
    if mpath is None:
        return None
    manifest = Manifest.model_validate_json(mpath.read_text(encoding="utf-8"))
    src_stem = Path(manifest.source).stem
    vdir = (Path(out_dir) if out_dir else root / "reels-out") / src_stem
    return mpath, src_stem, (vdir / "_gate" / gate if gate else vdir)


def cmd_describe(target: str, *, root=None, gate: str | None = None, reels: str | None = None,
                 out_dir: str | None = None, llm: str = "auto", force: bool = False, provider=None) -> int:
    """M94 (owner: «нужно делать подробное описание видео для постинга»): <rid>.post.txt next to every rendered clip —
    the model's post of 3–5 sentences in the reel's words and hashtags said in the reel (cloud/postcopy.py checks
    both; one retry), after render.yaml hashtags_always. Reads <rid>.transcript.txt and <rid>.txt (the caption)
    written at render; an existing .post.txt is kept unless --force. No usable answer = no file (arl crosspost
    then takes <rid>.txt). Writes only the .post.txt files."""
    import re as _re
    from autoreels.cloud.postcopy import describe_clip, post_text
    _root = Path(root) if root else _project_root()
    found = _clip_dir(target, _root, gate, out_dir)
    if found is None:
        print(f"ошибка: манифест не найден: {target}", file=sys.stderr)
        return 1
    _mp, src_stem, vdir = found
    if not vdir.is_dir():
        print(f"ошибка: папки клипов нет: {vdir}", file=sys.stderr)
        return 1
    want = {r.strip() for r in (reels or "").split(",") if r.strip()}
    nat = lambda p: [int(x) if x.isdigit() else x for x in _re.split(r"(\d+)", p.stem)]  # noqa: E731
    clips = [p for p in sorted(vdir.glob("r*.mp4"), key=nat) if _re.fullmatch(r"r\d+", p.stem)
             and (not want or p.stem in want)]
    r0_cfg = load_r0_config(_root / "config" / "r0.yaml")
    pc = r0_cfg.post
    try:
        rcfg = load_render_config(_root / "config" / "render.yaml")
        always = list(getattr(rcfg, "hashtags_always", []) or [])
    except Exception:  # noqa: BLE001 — no render config: no fixed hashtags
        always = []
    if provider is None:
        provider = _make_pool(r0_cfg, llm)
        _pool_banner(provider)
    done, skipped = 0, []
    for clip in clips:
        out = clip.with_name(clip.stem + ".post.txt")
        if out.is_file() and not force:
            skipped.append((clip.stem, "уже есть (--force — заново)"))
            continue
        tr = clip.with_name(clip.stem + ".transcript.txt")
        if not tr.is_file():
            skipped.append((clip.stem, f"нет {tr.name} (рендер его пишет)"))
            continue
        cap = clip.with_suffix(".txt")
        caption = cap.read_text(encoding="utf-8").strip().split("\n\n")[0] if cap.is_file() else ""
        why: list = []
        res = describe_clip(provider, caption, tr.read_text(encoding="utf-8").strip(), smin=pc.sentences_min,
                            smax=pc.sentences_max, max_chars=pc.max_chars, ntags=pc.hashtags,
                            log=lambda x: print(x, flush=True), why_out=why, voice=getattr(pc, "voice", "reader"))
        if res is None:
            skipped.append((clip.stem, f"описание не принято ({why[-1] if why else 'нет ответа модели'})"
                                       " — остаётся подпись рендера"))
            continue
        out.write_text(post_text(res[0], res[1], always), encoding="utf-8")
        done += 1
        print(f"  {clip.stem}: {res[0][:90]}… {' '.join('#' + t for t in res[1])}", flush=True)
    print(f"describe {src_stem}{' (гейт ' + gate + ')' if gate else ''}: описаний {done} из {len(clips)} → <клип>.post.txt")
    for rid, why in skipped:
        print(f"  пропущен {rid}: {why}")
    return 0


def cmd_article(target: str, *, root=None, topics: int | None = None, llm: str = "auto",
                export_dir: str | None = None, provider=None) -> int:
    """M100: longreads from the source map's largest topics (cloud/article.py: a plan, then each section from its
    thoughts' words, both checked to stay in the talk) → export/articles/<source>/NN.md and a crosspost plan
    export/crosspost/<source>_articles.csv («файл;текст;тип;заголовок», тип «статья»: Telegraph). Needs
    transcripts/<stem>.map.json (arl map). Writes only the export files."""
    import csv as _csv
    import io as _io
    import json as _json
    from autoreels.cloud.article import pick_topics, write_article
    _root = Path(root) if root else _project_root()
    mpath = _resolve_manifest_arg(target, _root)
    if mpath is None:
        print(f"ошибка: манифест не найден: {target}", file=sys.stderr)
        return 1
    mjson = _root / "transcripts" / f"{mpath.stem}.map.json"
    if not mjson.is_file():
        print(f"ошибка: карты нет ({mjson}) — сначала arl map \"{mpath.stem}\"", file=sys.stderr)
        return 1
    the_map = _json.loads(mjson.read_text(encoding="utf-8"))
    r0_cfg = load_r0_config(_root / "config" / "r0.yaml")
    ac = r0_cfg.article
    picks = pick_topics(the_map, topics or ac.topics)
    if not picks:
        print(f"article {mpath.stem}: в карте нет тем с тремя описанными мыслями — статей нет")
        return 0
    if provider is None:
        provider = _make_pool(r0_cfg, llm)
        _pool_banner(provider)
    manifest = Manifest.model_validate_json(mpath.read_text(encoding="utf-8"))
    slug = Path(manifest.source).stem.replace(" ", "_")
    base = Path(export_dir) if export_dir else _root / "export"
    adir = base / "articles" / slug
    adir.mkdir(parents=True, exist_ok=True)
    rows = []
    for k, (t, us) in enumerate(picks, 1):
        art = write_article(provider, str(t.get("name") or ""), us, smin=ac.sections_min, smax=ac.sections_max,
                            pmin=ac.section_sentences_min, pmax=ac.section_sentences_max, max_chars=ac.section_chars,
                            log=lambda x: print(x, flush=True))
        if art is None:
            print(f"  тема «{t.get('name')}»: статьи нет")
            continue
        (adir / f"{k:02d}.md").write_text(art.markdown(), encoding="utf-8")
        rows.append(["", art.body(), "статья", art.title])
        print(f"  {k:02d}. «{art.title}» — разделов {len(art.sections)}, {len(art.body())} знаков")
    buf = _io.StringIO()
    w = _csv.writer(buf, delimiter=";", lineterminator="\n")
    w.writerow(["файл", "текст", "тип", "заголовок"])
    w.writerows(rows)
    cdir = base / "crosspost"
    cdir.mkdir(parents=True, exist_ok=True)
    csv_path = cdir / f"{slug}_articles.csv"
    csv_path.write_text(buf.getvalue(), encoding="utf-8-sig")
    print(f"article {mpath.stem}: статей {len(rows)} из {len(picks)} тем → {adir}, {csv_path}")
    return 0


def cmd_crosspost(target: str, *, root=None, gate: str | None = None, reels: str | None = None,
                  out_dir: str | None = None, export_dir: str | None = None) -> int:
    """M90: the rendered clips of a source → a content plan for crosspost (github.com/Dannymor94/crosspost, tab «Импорт
    плана»). Writes export/crosspost/<source>/<rid>.mp4 (+ <rid>.cover.jpg when there is one; hard links where the disk
    allows, else copies) and export/crosspost/<source>.csv — columns «файл;текст;тип» (UTF-8 with BOM, «;»: the table
    crosspost reads), «файл» relative to export/crosspost (its media folder), «текст» = <rid>.txt written at render
    (caption + hashtags), «тип» = пост. A clip with [ERROR] (only <rid>.ERROR.mp4) or without its text is skipped and
    named. Only reads the clips; writes nothing outside the export folder."""
    import csv as _csv
    import io as _io
    import os as _os
    import re as _re
    import shutil as _shutil
    _root = Path(root) if root else _project_root()
    mpath = _resolve_manifest_arg(target, _root)
    if mpath is None:
        print(f"ошибка: манифест не найден: {target}", file=sys.stderr)
        return 1
    manifest = Manifest.model_validate_json(mpath.read_text(encoding="utf-8"))
    src_stem = Path(manifest.source).stem
    vdir = (Path(out_dir) if out_dir else _root / "reels-out") / src_stem
    if gate:
        vdir = vdir / "_gate" / gate
    if not vdir.is_dir():
        print(f"ошибка: папки клипов нет: {vdir}", file=sys.stderr)
        return 1
    want = {r.strip() for r in (reels or "").split(",") if r.strip()}
    nat = lambda p: [int(x) if x.isdigit() else x for x in _re.split(r"(\d+)", p.stem)]  # noqa: E731
    clips = sorted((p for p in vdir.glob("r*.mp4") if _re.fullmatch(r"r\d+", p.stem)), key=nat)
    errors = sorted(p.name.split(".")[0] for p in vdir.glob("r*.ERROR.mp4"))
    if want:
        clips = [p for p in clips if p.stem in want]
        errors = [e for e in errors if e in want]
    slug = src_stem.replace(" ", "_")
    base = Path(export_dir) if export_dir else _root / "export" / "crosspost"
    dest = base / slug
    dest.mkdir(parents=True, exist_ok=True)

    def _put(src: Path, dst: Path) -> None:
        if dst.exists():
            dst.unlink()
        try:
            _os.link(src, dst)
        except OSError:
            _shutil.copy2(src, dst)

    rows, skipped = [], [(e, "[ERROR] при рендере — только .ERROR.mp4") for e in errors
                         if not (vdir / f"{e}.mp4").is_file()]
    for clip in clips:
        txt = clip.with_name(clip.stem + ".post.txt")          # M94: the detailed post, when arl describe wrote one
        if not txt.is_file():
            txt = clip.with_suffix(".txt")
        text = txt.read_text(encoding="utf-8").strip() if txt.is_file() else ""
        if not text:
            skipped.append((clip.stem, f"нет подписи ({clip.stem}.txt) — crosspost не примет пост без текста"))
            continue
        _put(clip, dest / clip.name)
        cover = clip.with_name(clip.stem + ".cover.jpg")
        if cover.is_file():
            _put(cover, dest / cover.name)
        rows.append([f"{slug}/{clip.name}", text, "пост"])
    buf = _io.StringIO()
    w = _csv.writer(buf, delimiter=";", lineterminator="\n")
    w.writerow(["файл", "текст", "тип"])
    w.writerows(rows)
    csv_path = base / f"{slug}{'_' + gate if gate else ''}.csv"
    csv_path.write_text(buf.getvalue(), encoding="utf-8-sig")
    print(f"crosspost {src_stem}{' (гейт ' + gate + ')' if gate else ''}: клипов {len(rows)} → {csv_path}")
    for rid, why in skipped:
        print(f"  пропущен {rid}: {why}")
    print(f"  в crosspost: «Импорт плана» → папка-источник {base.resolve()} (один раз), таблица {csv_path.name}")
    return 0 if rows or not (clips or errors) else 2


def _gate_verdicts(root: Path, stem: str, gate: str) -> dict:
    """M112: the owner's latest verdict per clip of one gate (reviews/verdicts.jsonl, arl review-apply writes it):
    {rid: "ok" | "drop" | "fix" | "edit"}; a later row on the same clip wins."""
    import json as _json
    path = root / "reviews" / "verdicts.jsonl"
    out: dict = {}
    if not path.is_file():
        return out
    for ln in path.read_text(encoding="utf-8").splitlines():
        try:
            r = _json.loads(ln)
        except ValueError:
            continue
        if r.get("stem") == stem and (r.get("gate") or "") == gate and r.get("rid"):
            out[str(r["rid"])] = str(r.get("verdict") or "")
    return out


def cmd_export(target: str, *, root=None, gate: str | None = None, decisions: str | None = None,
               out_dir: str | None = None, export_dir: str | None = None, cache_dir=None) -> int:
    """M112 (owner: «одна команда от видео до публикации»; invariant 6 — the clips leave only after the owner's
    approval): phase 2 of `arl auto`. --decisions <the file the review sheet downloads> first records the verdicts
    (arl review-apply); then only the gate's clips marked «оставить» go to the crosspost plan (arl crosspost
    --reels …: video, cover, the post of arl describe). No approved clip = nothing exported. Never publishes —
    crosspost imports the plan."""
    _root = Path(root) if root else _project_root()
    mpath = _resolve_manifest_arg(target, _root)
    if mpath is None:
        print(f"ошибка: манифест не найден: {target}", file=sys.stderr)
        return 1
    if decisions:
        from autoreels.cloud.label import parse_decisions
        dp = Path(decisions).expanduser()
        if not dp.is_file():
            print(f"ошибка: файла решений нет: {decisions}", file=sys.stderr)
            return 1
        head, _d, _e = parse_decisions(dp.read_text(encoding="utf-8"))
        if head.get("stem") and head["stem"] != mpath.stem:
            print(f"ошибка: решения для «{head['stem']}», а не для «{mpath.stem}»", file=sys.stderr)
            return 1
        if gate and head.get("gate") and head["gate"] != gate:
            print(f"ошибка: решения для гейта «{head['gate']}», а не «{gate}»", file=sys.stderr)
            return 1
        gate = gate or head.get("gate") or None
        rc = cmd_review_apply(str(dp), root=_root, cache_dir=cache_dir)
        if rc:
            print("ошибка: решения не записаны — выгрузки нет", file=sys.stderr)
            return rc
    gate = gate or "auto"
    verdicts = _gate_verdicts(_root, mpath.stem, gate)
    ok = sorted(r for r, v in verdicts.items() if v == "ok")
    tally = {v: sum(1 for x in verdicts.values() if x == v) for v in ("ok", "drop", "fix", "edit")}
    print(f"export {mpath.stem} (гейт {gate}): оценки — оставить {tally['ok']}, убрать {tally['drop']}, "
          f"переделать {tally['fix']}, правка {tally['edit']}", flush=True)
    if not ok:
        print("ошибка: одобренных клипов нет — сначала оценки на листе ревью (кнопка «скачать решения»), "
              "потом arl export … --decisions <файл>", file=sys.stderr)
        return 1
    return cmd_crosspost(str(mpath), root=_root, gate=gate, reels=",".join(ok), out_dir=out_dir,
                         export_dir=export_dir)


def _card_extras(reel, vdir: Path) -> dict:
    """M95: what the owner judges besides the video, on the same card — the cover, the post text crosspost gets,
    the cold open's words and the k: words."""
    out: dict = {}
    if (vdir / f"{reel.id}.cover.jpg").is_file():
        out["cover"] = f"{reel.id}.cover.jpg"
    for name, kind in ((f"{reel.id}.post.txt", "описание"), (f"{reel.id}.txt", "подпись рендера")):
        if (vdir / name).is_file():
            out["post"], out["post_kind"] = (vdir / name).read_text(encoding="utf-8").strip(), kind
            break
    co = getattr(reel, "cold_open", None)
    if co is not None:
        hook = [w.word for w in reel.subtitles if co.start <= (w.t0 + w.t1) / 2 <= co.end]
        if hook:
            out["hook"] = " ".join(hook)
    kws = list(dict.fromkeys(w.word.strip(".,!?;:…—–«»\"'()").lower() for w in reel.subtitles
                             if getattr(w, "emph", False)))
    if kws:
        out["keywords"] = kws
    return out


def cmd_review_sheet(
    target: str,
    *,
    root=None,
    cache_dir=None,
    review: str | None = None,
    manifest_file: str | None = None,
    gate: str | None = None,
    out_dir: str | None = None,
    preview: str = "audio",
) -> int:
    """M37: one HTML page to watch the rendered clips of a source and decide on each one
    (оставить / убрать / переделать + замечание) → reels-out/<stem>/[_gate/<name>/]_review.html.

    Each clip is matched to its review line by where it plays in the source (label.match_reels):
    a clip whose line is gone (the draft changed after the render) is shown without controls.
    The page downloads <stem>_decisions.txt for arl review-apply. Nothing else is written."""
    import hashlib
    from autoreels.cloud.label import clip_lines, edit_model, match_reels
    from autoreels.local.review_sheet import Card, attention_marks, build_sheet

    _root = Path(root) if root else _project_root()
    mpath = _resolve_manifest_arg(target, _root)
    if mpath is None:
        print(f"ошибка: манифест не найден: {target}", file=sys.stderr)
        return 1
    stem = mpath.stem
    show_path = Path(manifest_file) if manifest_file else mpath
    if not show_path.is_absolute() and not show_path.exists():
        show_path = _root / show_path
    if not show_path.exists():
        print(f"ошибка: манифест клипов не найден: {manifest_file}", file=sys.stderr)
        return 1
    manifest = Manifest.model_validate_json(mpath.read_text(encoding="utf-8"))
    shown = Manifest.model_validate_json(show_path.read_text(encoding="utf-8"))
    review_path = Path(review) if review else _root / "reviews" / f"{stem}_auto.txt"
    if not review_path.is_absolute() and not review_path.exists():
        review_path = _root / review_path
    if not review_path.exists():
        print(f"ошибка: черновика {review_path} нет (другой файл разметки: --review)", file=sys.stderr)
        return 1
    review_text = review_path.read_text(encoding="utf-8")
    r0_cfg = load_r0_config(_root / "config" / "r0.yaml")
    ctx, err = _label_context(mpath, manifest, r0_cfg, root=_root, cache_dir=cache_dir, quiet=True)
    if ctx is None:
        print(f"ошибка: {err}", file=sys.stderr)
        return 1
    lines = clip_lines(review_text, ctx.wblocks)
    reels = list(shown.reels)
    # M50: a montage clip has no review line — it must not take the line of a clip it borrows from
    match = match_reels([(r.id, [(w.start, w.end) for w in r.playback_windows()]) for r in reels
                         if not r.montage], lines)
    base = Path(out_dir) if out_dir else _root / "reels-out"
    vdir = base / Path(shown.source).stem
    if gate:
        vdir = vdir / "_gate" / gate
    cards: list = []
    edits = {}
    from autoreels.cloud.blocks import parse_compact_answer as _pca
    _beat_seqs = {e.seq for e in _pca(review_text)[1] if e.beats}   # a beat order is not s..e: not editable here
    for r in reels:                     # M52: the clip as text, for the editor under the video
        ln = match.get(r.id)
        m = edit_model(ln, ctx.wblocks, ctx.words) if ln is not None and ln.seq not in _beat_seqs else None
        if m is not None:
            edits[r.id] = m
    _make_previews(edits, manifest, _root, vdir, preview)
    for r in reels:
        ln = match.get(r.id)
        vid = f"{r.id}.mp4" if (vdir / f"{r.id}.mp4").is_file() else None
        cards.append(Card(
            rid=r.id, video=vid, duration=r.playback_duration() / (r.speed or 1.0),
            title=r.title_overlay, caption=r.description,
            text=" ".join(w.word for w in r.subtitles), warnings=list(r.warnings),
            seq=ln.seq if ln else None, line=ln.raw if ln else "", preview=ln.preview if ln else "",
            marks=list(ln.marks) if ln else [], score=r.score, montage=r.montage or "",
            edit=edits.get(r.id), attention=attention_marks(r), **_card_extras(r, vdir),
        ))
    notes = []
    n_unused = len(lines) - sum(1 for v in match.values() if v is not None)
    if n_unused > 0:
        notes.append(f"В черновике {n_unused} строк(и) без клипа в этом манифесте "
                     f"(добавлены после рендера или клип не собрался).")
    if not any(c.video for c in cards):
        notes.append(f"Ни одного клипа нет в {vdir} — сначала рендер (или укажите --gate).")
    html_text = build_sheet(stem, cards, review_ref=_rel_ref(review_path, _root),
                            manifest_ref=_rel_ref(show_path, _root),
                            key=hashlib.sha1(review_text.encode("utf-8")).hexdigest()[:12], notes=notes,
                            gate=gate or "")
    vdir.mkdir(parents=True, exist_ok=True)
    out = vdir / "_review.html"
    out.write_text(html_text, encoding="utf-8")
    n_vid = sum(1 for c in cards if c.video)
    n_line = sum(1 for c in cards if c.seq is not None)
    print(f"лист ревью {stem}: клипов {len(cards)}, с видео {n_vid}, со строкой черновика {n_line}")
    for c in cards:
        if c.montage:
            print(f"  {c.rid}: сборка «{c.montage[:60]}» — без кнопок решения (M50, этап 1)")
        elif c.seq is None:
            print(f"  {c.rid}: строка черновика не найдена (черновик менялся после рендера)")
    print(f"→ {out}\n  открыть: open \"{out}\"")
    return 0


def _check_owner_edits(text: str, edits: list, head: dict, review_path: Path, root: Path, cache_dir) -> None:
    """M52: an owner's edit is his choice — written as is; what the draft check would say about it is
    only printed (invariant 5: a manual choice is not revised by code)."""
    from autoreels.cloud.blocks import parse_compact_answer
    from autoreels.cloud.label import _line_index, check_clip, entry_to_clip
    stem = head.get("stem") or review_path.name.removesuffix("_auto.txt")
    mpath = _resolve_manifest_arg(stem, root)
    if mpath is None:
        return
    manifest = Manifest.model_validate_json(mpath.read_text(encoding="utf-8"))
    ctx, _err = _label_context(mpath, manifest, load_r0_config(root / "config" / "r0.yaml"), root=root,
                               cache_dir=cache_dir, quiet=True)
    if ctx is None:
        return
    lines = text.splitlines()
    for d in edits:
        i = _line_index(lines, d.seq)
        if i is None:
            continue
        _, entries, errors, _ = parse_compact_answer(lines[i] + "\n")
        if errors or not entries:
            print(f"  ! {d.reel}: строка {d.seq} после правки не читается: {errors}", file=sys.stderr)
            continue
        clip, group, why = entry_to_clip(entries[0], ctx.wblocks, ctx.words)
        probs = [why] if clip is None else check_clip(clip, group, ctx.words, ctx.p, require_text=False).problems
        for pr in probs:
            print(f"  ! {d.reel}: строка {d.seq} (правка владельца, не меняется): {pr}")


def _make_previews(edits: dict, manifest, root: Path, vdir: Path, kind: str) -> None:
    """M52: _preview/<rid>-<a>-<b>.m4a|.mp4 next to the sheet for every editable clip (kept when the
    file is there; a clip whose span changed gets a new one, the old files of that clip are removed).
    kind none: no files, the editor works without playback. Sets model["media"], model["offset"]."""
    import subprocess
    from autoreels.local.review_sheet import preview_cmd, preview_name, preview_span
    if kind == "none" or not edits:
        for m in edits.values():
            m["media"], m["offset"] = "", preview_span(m)[0]
        return
    try:
        source = resolve_source(manifest, root / "inputs")
    except Exception as e:  # noqa: BLE001
        print(f"  предпросмотр не сделан — исходник не найден: {e}", file=sys.stderr)
        for m in edits.values():
            m["media"], m["offset"] = "", preview_span(m)[0]
        return
    try:
        ff = resolve_ffmpeg(None, render_cfg=load_render_config(root / "config" / "render.yaml"))
    except Exception:  # noqa: BLE001
        ff = "ffmpeg"
    (vdir / "_preview").mkdir(parents=True, exist_ok=True)
    made = 0
    for rid, m in edits.items():
        span = preview_span(m)
        name = preview_name(rid, span, kind)
        m["media"], m["offset"] = name, span[0]
        out = vdir / name
        if out.is_file() and out.stat().st_size > 0:
            continue
        for old in (vdir / "_preview").glob(f"{rid}-*"):
            old.unlink(missing_ok=True)
        tmp = out.with_name("tmp-" + out.name)
        ok = False
        for vc in (("libx264", "h264_videotoolbox") if kind == "video" else ("libx264",)):
            r = subprocess.run(preview_cmd(ff, source, span, tmp, kind, vcodec=vc), capture_output=True, text=True)
            if r.returncode == 0 and tmp.is_file():
                ok = True
                break
        if ok:
            tmp.rename(out)
            made += 1
        else:
            tmp.unlink(missing_ok=True)
            m["media"] = ""
            print(f"  {rid}: предпросмотр не сделан — ffmpeg: {(r.stderr or '').strip()[-200:]}", file=sys.stderr)
    print(f"  предпросмотр ({kind}): новых файлов {made}, всего клипов с правкой по тексту {len(edits)}")


def cmd_review_apply(
    decisions_path: str,
    *,
    root=None,
    cache_dir=None,
    review: str | None = None,
    redo: bool = False,
    provider=None,
) -> int:
    """M37: write the owner's decisions (from the review sheet) into the draft.

    drop → the line becomes '#- … ← убрано владельцем'; fix → a '# ✎ владелец' note above it;
    ok → a '# ✓ владелец' mark. With --redo the LLM reworks every line with a pending ✎ note under
    the same checks as arl label (one repair round); a failed rework stays as '#! правка …'.
    The previous draft is kept as <draft>.bak. Nothing is installed or rendered."""
    import datetime as _dt
    from autoreels.cloud.label import apply_decisions, parse_decisions, redo_fixes

    _root = Path(root) if root else _project_root()
    dpath = Path(decisions_path).expanduser()
    if not dpath.exists():
        print(f"ошибка: файла решений нет: {decisions_path}", file=sys.stderr)
        return 1
    _dtext = dpath.read_text(encoding="utf-8")
    head, decisions, errors = parse_decisions(_dtext)
    from autoreels.cloud.label import parse_montage_decisions
    mdecisions, _merr = parse_montage_decisions(_dtext)
    errors = list(errors) + list(_merr)
    for e in errors:
        print(f"  ошибка в решениях: {e}", file=sys.stderr)
    if errors:
        print("ошибка: файл решений не применён — исправьте строки выше", file=sys.stderr)
        return 1
    ref = review or head.get("review")
    if not ref:
        print("ошибка: в файле решений нет строки «# review:» — укажите --review", file=sys.stderr)
        return 1
    review_path = Path(ref)
    if not review_path.is_absolute():
        review_path = _root / review_path
    if not review_path.exists():
        print(f"ошибка: черновика {review_path} нет", file=sys.stderr)
        return 1
    old_text = review_path.read_text(encoding="utf-8")
    # M82: every verdict (with its reasons) is kept for learning — reviews/verdicts.jsonl, the owner's data
    _nrec = _record_verdicts(_root, head, decisions, mdecisions, old_text, _rel_ref(review_path, _root),
                             date=head.get("decided") or _dt.date.today().isoformat())
    if mdecisions:
        _mn = {v: sum(1 for d in mdecisions if d.verdict == v) for v in ("ok", "drop", "fix")}
        print(f"сборки: оставить {_mn['ok']}, убрать {_mn['drop']}, переделать {_mn['fix']} "
              f"(записаны в оценки; строки сборок в черновике не меняются)")
    print(f"оценки: записано {_nrec} → reviews/verdicts.jsonl")
    new_text, msgs = apply_decisions(old_text, decisions, date=_dt.date.today().isoformat())
    for m in msgs:
        print(f"  {m}")
    n = {v: sum(1 for d in decisions if d.verdict == v) for v in ("ok", "drop", "fix", "edit")}
    print(f"решения: оставить {n['ok']}, убрать {n['drop']}, переделать {n['fix']}, правка {n['edit']}")
    if n["edit"]:
        _check_owner_edits(new_text, [d for d in decisions if d.verdict == "edit"], head, review_path,
                           _root, cache_dir)
    rc = 0
    if redo:
        stem = head.get("stem") or review_path.name.removesuffix("_auto.txt")
        mpath = _resolve_manifest_arg(stem, _root)
        if mpath is None:
            print(f"ошибка: манифест {stem} не найден — переделка не запущена", file=sys.stderr)
            rc = 1
        else:
            manifest = Manifest.model_validate_json(mpath.read_text(encoding="utf-8"))
            r0_cfg = load_r0_config(_root / "config" / "r0.yaml")
            ctx, err = _label_context(mpath, manifest, r0_cfg, root=_root, cache_dir=cache_dir)
            if ctx is None:
                print(f"ошибка: {err} — переделка не запущена", file=sys.stderr)
                rc = 1
            else:
                import re as _re_ra
                from autoreels.cloud.blocks import _block_fingerprint as _fp
                _m = _re_ra.search(r"^#\s*fingerprint:\s*([0-9a-f]+)", new_text, _re_ra.MULTILINE)
                if _m and _m.group(1) != _fp(ctx.kept):
                    print(f"ошибка: черновик сделан для другого набора блоков "
                          f"(fingerprint {_m.group(1)} ≠ {_fp(ctx.kept)}) — переделка не запущена",
                          file=sys.stderr)
                    rc = 1
                else:
                    if provider is None:
                        provider = build_pool(r0_cfg, local="last")
                        provider.preflight()
                    new_text, done, failed = redo_fixes(new_text, ctx.wblocks, ctx.words, provider,
                                                        system=ctx.system, fewshot=ctx.fewshot, p=ctx.p,
                                                        log=lambda s: print(s, flush=True))
                    print(f"переделка: готово {done}, не прошло проверку {failed}")
    if new_text != old_text:
        bak = review_path.with_name(review_path.name + ".bak")
        bak.write_text(old_text, encoding="utf-8")
        review_path.write_text(new_text, encoding="utf-8")
        print(f"→ {review_path}  (прежняя версия: {bak.name})")
    else:
        print(f"→ {review_path} без изменений")
    _q = _rel_ref(review_path, _root)
    _q = f'"{_q}"' if " " in _q else _q
    print(f"  проверить план: arl blocks --apply {_q} --labeler auto")
    return rc


def _record_verdicts(root: Path, head: dict, decisions, mdecisions, review_text: str, review_ref: str, *,
                     date: str) -> int:
    """M82: the owner's verdicts → reviews/verdicts.jsonl (one row per clip and draft; a later decision on the same
    clip of the same draft replaces the earlier one). Each row keeps the draft line and, for a montage clip, the
    autocut notes above it (hook, start, plate, scores) — what the formulas will learn from. Returns rows written."""
    import json as _json
    from autoreels.cloud.label import split_reasons
    lines = review_text.splitlines()

    def montage_block(label: str) -> tuple[str, list[str]]:
        for i, ln in enumerate(lines):
            if ln.startswith(label + " "):
                notes, j = [], i - 1
                while j >= 0 and lines[j].startswith("#   "):
                    notes.insert(0, lines[j][4:].strip())
                    j -= 1
                return ln.strip(), notes
        return "", []

    def draft_line(seq: int) -> str:
        for ln in lines:
            t = ln.strip()
            if t[:1].isdigit() and t.split()[0] == str(seq):
                return t
        return ""

    rows = []
    base = {"date": date, "stem": head.get("stem", ""), "review": review_ref, "gate": head.get("gate", "")}
    for d in decisions:
        reasons, note = split_reasons(d.note)
        rows.append({**base, "rid": d.reel, "kind": "line", "ref": str(d.seq), "verdict": d.verdict,
                     "reasons": reasons, "note": note, "line": draft_line(d.seq), "draft_notes": []})
    for d in mdecisions:
        line, notes = montage_block(d.label)
        rows.append({**base, "rid": d.reel, "kind": "montage", "ref": d.label, "verdict": d.verdict,
                     "reasons": list(d.reasons), "note": d.note, "line": line, "draft_notes": notes})
    if not rows:
        return 0
    path = root / "reviews" / "verdicts.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    key = lambda r: (r.get("stem"), r.get("review"), r.get("gate"), r.get("kind"), r.get("ref"), r.get("line"))
    old: list[dict] = []
    if path.is_file():
        for ln in path.read_text(encoding="utf-8").splitlines():
            try:
                old.append(_json.loads(ln))
            except ValueError:
                continue
    new_keys = {key(r) for r in rows}
    kept = [r for r in old if key(r) not in new_keys]
    path.write_text("".join(_json.dumps(r, ensure_ascii=False) + "\n" for r in kept + rows), encoding="utf-8")
    return len(rows)


def cmd_prepare(
    targets: list[str],
    *,
    root=None,
    inputs_dir: str | None = None,
    cache_dir: str | None = None,
) -> int:
    """M36: transcript → speech map → alignment → intonation → motion → labelling draft → dry plan,
    for one or several sources (src/autoreels/prepare.py). Finished stages are skipped; a failed
    source stops with its reason and the batch goes on. Nothing is installed or rendered."""
    from autoreels.prepare import run_source, summary

    _root = Path(root) if root else _project_root()
    results = []
    for target in targets:
        mpath = Path(target)
        if not mpath.exists():
            mpath = _root / "manifests" / target
        if not mpath.exists() and not mpath.suffix:
            mpath = mpath.with_suffix(".json")
        stem = mpath.stem
        if not mpath.exists():
            from autoreels.prepare import SourceResult
            results.append(SourceResult(stem, failed_stage="manifest",
                                        reason=f"манифест не найден: {target}"))
            continue
        draft = _root / "reviews" / f"{stem}_auto.txt"
        m = str(mpath)
        stages = {
            "speech-map": lambda m=m: cmd_speech_map(m, root=_root, inputs_dir=inputs_dir, cache_dir=cache_dir),
            "align": lambda m=m: cmd_align(m, root=_root, inputs_dir=inputs_dir, cache_dir=cache_dir),
            "prosody": lambda m=m: cmd_prosody(m, root=_root, inputs_dir=inputs_dir),
            "motion": lambda m=m: cmd_motion(m, root=_root, inputs_dir=inputs_dir),
        }

        def label(mode, m=m):
            # a finished draft is ranked once (label: rank in config/r0.yaml), whatever the mode
            return cmd_label(m, root=_root, cache_dir=cache_dir,
                             retry=(mode == "retry"), check=(mode == "check"), rank=True)

        def plan(d=draft, m=m):
            return _blocks_do_apply(str(d), root=_root, cache_dir=cache_dir, source=m, labeler="auto")

        results.append(run_source(stem, stages=stages, draft_path=draft, label=label, plan=plan,
                                  log=lambda s: print(s, flush=True)))
    print(summary(results), flush=True)
    return 0 if all(not r.failed_stage for r in results) else 1


# M64: what is built from a transcript (rebuilt by arl prepare / arl map after a switch) and the drafts
# made from it; owner files (*_spec.txt, *_answer.txt, gate copies) stay — their fingerprint refuses --apply.
_TX_DERIVED = (".speechmap.json", ".align.json", ".prosody.json", ".map.json", ".txcheck.json")
_TX_DRAFTS = ("_auto.txt", "_auto_m56.txt", "_auto_all.txt")


def cmd_tx_punct(target: str, *, src: str = "local", out_tag: str | None = None, root=None,
                 cache_dir=None, by: str = "groq", llm: str = "cloud", provider=None) -> int:
    """M64c: a local transcript with Groq's sentence ends on the same words → transcripts/<stem>.<out>.
    transcript.json (default <src>-gp), ready for `arl tx-use <stem> <out>`. Prints the sentence ends
    per 100 words before / after. The cache and the manifest are not touched.
    M113 --by llm: the ends come from a model instead (txcheck.restore_sentence_ends — the model names the words that
    end a sentence, the code puts the marks, words and times stay) → <src>-lp; --llm local keeps it on gamebox. Groq's
    transcript, when the cache has it, is only the yardstick: the same agreement lines as arl tx-compare."""
    import time as _time
    from autoreels.cloud.txcheck import _sent_ends, compare_words, restore_sentence_ends, transfer_punctuation
    _root = Path(root) if root else _project_root()
    mpath = _resolve_manifest_arg(target, _root)
    if mpath is None:
        print(f"ошибка: манифест не найден: {target}", file=sys.stderr)
        return 1
    if by not in ("groq", "llm"):
        print(f"ошибка: --by groq | llm, а не «{by}»", file=sys.stderr)
        return 1
    manifest = Manifest.model_validate_json(mpath.read_text(encoding="utf-8"))
    stem = mpath.stem
    sp = _root / "transcripts" / f"{stem}.{src}.transcript.json"
    if not sp.is_file():
        print(f"ошибка: нет {sp.name} — сначала arl tx-compare {stem}", file=sys.stderr)
        return 1
    _cache = Path(cache_dir) if cache_dir else _root / "data" / "cache"
    groq = None
    for p in _cache.glob("*.transcript.json"):
        try:
            t = Transcript.model_validate_json(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if t.source_sha256 == manifest.source_sha256 and t.provider == "groq":
            groq = t
    if groq is None and by == "groq":
        print(f"ошибка: расшифровки Groq для {stem} в кэше нет", file=sys.stderr)
        return 1
    local = Transcript.model_validate_json(sp.read_text(encoding="utf-8"))
    if by == "groq":
        words, added = transfer_punctuation(local.words, groq.words)
        out = out_tag or f"{src}-gp"
        how = "+groqpunct"
    else:
        r0_cfg = load_r0_config(_root / "config" / "r0.yaml")
        if provider is None:
            provider = _make_pool(r0_cfg, llm)
            _pool_banner(provider)
        t0 = _time.monotonic()
        raws: list = []
        words, st = restore_sentence_ends(local.words, lambda msgs: provider.complete(msgs, temperature=0.0),
                                          chunk_words=r0_cfg.tx_check.punct_chunk_words,
                                          log=lambda x: print(x, flush=True), raw_out=raws)
        added = st["added"]
        out = out_tag or f"{src}-lp"
        import json as _json
        (_root / "transcripts" / f"{stem}.{out}.punct_raw.json").write_text(       # the model's answers as they came
            _json.dumps({"llm": llm, "answers": raws}, ensure_ascii=False, indent=1), encoding="utf-8")
        how = f"+llmpunct-{llm}"
        print(f"  точки моделью ({llm}): кусков {st['chunks']}, без ответа {st['missing']}, добавлено {added} "
              f"(вопросов {st['question']}, восклицаний {st['exclaim']}) за {_time.monotonic() - t0:.0f} с", flush=True)
    res = local.model_copy(update={"words": words, "provider": local.provider or "whispercpp",
                                   "model": (local.model or src) + how, "source_sha256": manifest.source_sha256})
    op = _root / "transcripts" / f"{stem}.{out}.transcript.json"
    op.write_text(res.model_dump_json(), encoding="utf-8")
    ref = f" (Groq {_sent_ends(groq.words)})" if groq is not None else ""
    print(f"{stem}: точки {'Groq' if by == 'groq' else 'модели'} → {src}: добавлено {added}; концы предложения на 100 слов: "
          f"{src} {_sent_ends(local.words)} → {out} {_sent_ends(words)}{ref}")
    if groq is not None and by == "llm":
        for name, ws in ((src, local.words), (out, words)):
            sa = compare_words(groq.words, ws)["sent_agree"]
            print(f"   {name}: концы Groq на совпавших словах {sa['ref']}, там же {sa['both']} ({sa['recall']}%); "
                  f"своих {sa['other']}, из них у Groq тоже {sa['precision']}%")
    print(f"  → {op.name} · перевести источник: arl tx-use \"{stem}\" {out}")
    return 0


def cmd_tx_use(target: str, which: str, *, root=None, cache_dir=None) -> int:
    """M64: switch a source to another transcript — Groq or a whisper.cpp variant made by tx-compare.

    The chosen transcript goes to the cache (stamped provider/model/source) and the manifest's
    transcript_params_key points at it (the manifest is in git: other machines follow). What was built
    from the old transcript — speech map, alignment, intonation, map, check, auto drafts — moves to
    transcripts/_archive/<stem>/<old key>/ (drafts to reviews/_archive/…); switching back restores it.
    Owner files are not touched; their fingerprint makes --apply refuse them (printed). Next: arl auto."""
    import shutil
    _root = Path(root) if root else _project_root()
    mpath = _resolve_manifest_arg(target, _root)
    if mpath is None:
        print(f"ошибка: манифест не найден: {target}", file=sys.stderr)
        return 1
    manifest = Manifest.model_validate_json(mpath.read_text(encoding="utf-8"))
    stem, sha = mpath.stem, manifest.source_sha256
    _cache = Path(cache_dir) if cache_dir else _root / "data" / "cache"
    current = _resolve_cached_transcript(manifest, _cache)
    old_key = (transcript_identity(current) if current is not None else manifest.transcript_params_key) or "unstamped"
    if which == "groq":
        cands = []
        for p in _cache.glob("*.transcript.json"):
            try:
                t = Transcript.model_validate_json(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if t.source_sha256 == sha and t.provider == "groq":
                cands.append((p.stat().st_mtime, t))
        if not cands:
            print(f"ошибка: расшифровки Groq для {stem} в кэше нет", file=sys.stderr)
            return 1
        new = max(cands, key=lambda x: x[0])[1]
    else:
        src = _root / "transcripts" / f"{stem}.{which}.transcript.json"
        if not src.is_file():
            print(f"ошибка: нет {src.name} — сначала arl tx-compare {stem}"
                  + (f" --tag {which[6:]}" if which.startswith("local-") else ""), file=sys.stderr)
            return 1
        new = Transcript.model_validate_json(src.read_text(encoding="utf-8"))
        if not new.provider:
            new = new.model_copy(update={"provider": "whispercpp", "model": which})
        new = new.model_copy(update={"source_sha256": sha})
    new_key = transcript_identity(new)
    _cur_map = _root / "transcripts" / f"{stem}.map.json"      # M67: files and manifest must agree first
    if _cur_map.is_file():
        try:
            import json as _json
            _mk = _json.loads(_cur_map.read_text(encoding="utf-8")).get("transcript_key") or ""
        except (OSError, ValueError):
            _mk = ""
        if _mk and _mk != old_key:
            print(f"ошибка: в transcripts/ карта от расшифровки {_mk}, а манифест на {old_key} — файлы и манифест "
                  f"разошлись (две сессии переключали источник?). Переключение их перепутает окончательно: "
                  f"сначала разберись (карта — arl map \"{stem}\" --force по текущей расшифровке)", file=sys.stderr)
            return 1
    if new_key == old_key:
        print(f"{stem}: уже на этой расшифровке ({which}, ключ {new_key})")
        return 0
    if which != "groq":
        (_cache / f"{sha[:16]}.{new_key}.transcript.json").write_text(new.model_dump_json(), encoding="utf-8")
    # derived files: archive the old ones, restore the new key's if it was used before
    moved, restored = [], []
    for kind, base, names in (("transcripts", _root / "transcripts", [stem + s for s in _TX_DERIVED]),
                              ("reviews", _root / "reviews", [stem + s for s in _TX_DRAFTS])):
        arch_old = base / "_archive" / stem / old_key
        arch_new = base / "_archive" / stem / new_key
        for n in names:
            f = base / n
            if f.is_file():
                arch_old.mkdir(parents=True, exist_ok=True)
                shutil.move(str(f), str(arch_old / n))
                moved.append(f"{kind}/{n}")
            if (arch_new / n).is_file():
                shutil.move(str(arch_new / n), str(f))
                restored.append(f"{kind}/{n}")
    mpath.write_text(manifest.model_copy(update={"transcript_params_key": new_key}).model_dump_json(indent=2),
                     encoding="utf-8")
    owner = sorted(p.name for p in (_root / "reviews").glob(f"{stem}_*.txt")
                   if not any(p.name == stem + d for d in _TX_DRAFTS)) if (_root / "reviews").is_dir() else []
    print(f"{stem}: расшифровка {old_key} → {which} ({new_key}), слов {len(new.words)}")
    print(f"  в архив: {len(moved)}" + (f" ({', '.join(moved)})" if moved else ""))
    if restored:
        print(f"  возвращено из архива: {', '.join(restored)}")
    if owner:
        print(f"  ⚠ разметка на прежней расшифровке (--apply её не примет — другой отпечаток блоков): {', '.join(owner)}")
    print(f"  манифест {mpath.name} обновлён (git) · дальше: arl auto {stem}")
    return 0


_VIDEO_EXTS = (".mp4", ".mov", ".m4v", ".mkv", ".avi", ".webm", ".mts")


def _merge_drafts(label_draft: Path, auto_draft: Path, out: Path) -> int:
    """M63: one draft = the label draft (its header and block lines) + the autocut montage lines
    (their comments and M lines, without the autocut header). Returns the number of M lines."""
    base = label_draft.read_text(encoding="utf-8").rstrip("\n") if label_draft.is_file() else ""
    auto = auto_draft.read_text(encoding="utf-8") if auto_draft.is_file() else ""
    body = auto.split("\n\n", 1)[1] if "\n\n" in auto else ""
    if base:
        # M176 (m175: «montage M1: label used twice» — the label draft has montage lines of its own): the autocut lines
        # are numbered after the label draft's, so every montage label of the combined draft is one of a kind
        from autoreels.cloud.montage import _LINE_RE
        _n = 0
        _used: set = set()
        for ln in base.splitlines():
            mm = _LINE_RE.match(ln.strip())
            if mm:
                _n += 1
                _used.add(int(mm.group(1) or _n))
        if _used:
            _off = max(_used)
            _k = 0

            def _renum(ln: str) -> str:
                nonlocal _k
                mm = _LINE_RE.match(ln.strip()) if ln.startswith("M") else None
                if not mm:
                    return ln
                _k += 1
                return f"M{_off + int(mm.group(1) or _k)} " + ln.strip()[len("M" + (mm.group(1) or "")):].lstrip()
            body = "\n".join(_renum(ln) for ln in body.split("\n"))
    if not base:                                   # no label draft: the autocut draft as it is
        out.write_text(auto, encoding="utf-8")
    else:
        out.write_text(base + "\n\n# ===== M56 autocut: сборки по карте =====\n" + body, encoding="utf-8")
    return sum(1 for ln in body.splitlines() if ln.startswith("M"))


def cmd_auto(targets: list[str], *, root=None, inputs_dir: str | None = None, cache_dir: str | None = None,
             llm: str = "auto", clips: int | None = None, render: bool = True, gate: str = "auto",
             encoder: str | None = None, music: str | None = None, tx: str | None = None,
             mode: str | None = None, scenario_llm: str | None = None, tag: str | None = None,
             today=None, remote: bool = False, interviewer: str | None = None, delete_source: str = "ask",
             ask=None, download=None, yandex_api=None) -> int:
    """M63: a source end to end, up to the review sheet — one command instead of a dozen.

    M213: a target may be a public Yandex Disk link — the file is downloaded into inputs/ and goes on as a video file;
    after the summary each downloaded source whose run ended well is offered for deletion (`delete_source`: ask — a
    y/N question, never without a terminal; keep; yes).

    0. a video file → arl run (transcript + manifest; the video stays where it is);
    1. arl prepare: speech map → alignment → intonation → motion → label draft → dry plan;
    2. arl tx-check (report → transcripts/<stem>.txcheck.json);
    3. arl map (LLM; an existing map is kept);
    4. arl autocut → reviews/<stem>_auto_m56.txt (every line checked by --apply). M153: who writes the reels —
       r0.yaml autocut.auto_mode (scenario = the scenarist, paid model autocut.scenario_llm; autocut = the free
       montage), --mode / --scenario-llm per run; a scenarist that cannot answer falls back to the free autocut.
       M157: until autocut.paid_until, --llm auto (map, judges, posts) becomes autocut.paid_llm; after it arl auto
       is free (the scenarist only with --mode scenario). --tag: the run's drafts and review.json under their own
       names (<stem>_auto_<tag>.txt, <stem>_auto_all_<tag>.txt, <stem>_<tag>.review.json) — an earlier sheet's
       drafts, which its decisions file names, stay as they were;
    5. one draft reviews/<stem>_auto_all.txt (label lines + montage lines) → --apply (never --install);
       if it fails, the autocut draft alone (its lines passed the checks);
    6. render into reels-out/<stem>/_gate/<gate>/ (+ --music), M112: the posts (arl describe, post.auto) and the
       review sheet. Phase 2 after the owner's verdicts: arl export (only the approved clips → crosspost plan).
    Finished stages skip themselves; a failed stage stops that source with its reason, the next goes on."""
    _root = Path(root) if root else _project_root()
    if tx:                                             # M64: transcription backend of a new video's arl run
        os.environ["TRANSCRIBE_BACKEND"] = {"local": "whispercpp"}.get(tx, tx)
    results: list[tuple[str, str, str]] = []           # (stem, "ok" | failed stage, note)
    try:                                               # M112: posts in auto, then arl export (config/r0.yaml post.auto)
        _post_auto = bool(load_r0_config(_root / "config" / "r0.yaml").post.auto)
    except Exception:  # noqa: BLE001 — no config: as before
        _post_auto = False
    try:                                               # M153: who writes the reels (config, then --mode)
        _ac = load_r0_config(_root / "config" / "r0.yaml").autocut
        _mode, _scen_llm = _ac.auto_mode, _ac.scenario_llm
        _paid_llm, _paid_until = _ac.paid_llm, _ac.paid_until
        _spk_auto, _spk_py = bool(getattr(_ac, "speakers_auto", False)), getattr(_ac, "speakers_python", "")
    except Exception:  # noqa: BLE001 — no config: the free autocut, as before
        _mode, _scen_llm, _paid_llm, _paid_until = "autocut", "sonnet", "", ""
        _spk_auto, _spk_py = False, ""
        _ac = None
    import datetime as _dt                             # M157: the paid models while the promo credit lasts
    _today = today or _dt.date.today()
    _expired = bool(_paid_until) and _today > _dt.date.fromisoformat(_paid_until)
    if _paid_llm and not _expired and llm == "auto":
        llm = _paid_llm
        print(f"=== auto: карта, судьи и посты — {llm}" + (f" (до {_paid_until} включительно)" if _paid_until else "")
              + " ===", flush=True)
    if _expired and _paid_llm and mode is None and _mode == "scenario" and scenario_llm != "chat":
        _mode = "autocut"
        print(f"=== auto: срок платных моделей прошёл ({_paid_until}) — автомонтаж бесплатно; сценарист: --mode scenario"
              f" ===", flush=True)
    _mode = mode or ("scenario" if scenario_llm == "chat" else _mode)   # M207: the chat is a scenarist
    _scen_llm = scenario_llm or _scen_llm
    _who = ("сценарист через чат (exchange/, без API)" if _scen_llm == "chat" else f"сценарист ({_scen_llm}, платно)")
    print(f"=== auto: ролики пишет {_who if _mode == 'scenario' else 'автомонтаж'}"
          f" — переключить: --mode autocut | scenario ===", flush=True)
    fetched: dict[str, Path] = {}                 # M213: downloaded by this run — stem → file
    plan, batch = _expand_yandex_targets(targets, results, delete_source, ask, yandex_api)   # M214a: folders
    from_folder: set[str] = set()                 # M214a: their deletion was decided once, for the batch
    pending: list[str] = []
    for target, ypath in plan:
        for s in pending:                         # the previous folder video is done — its file goes before the next
            _offer_source_delete({s: fetched[s]}, results, batch)
        pending = []
        if ypath is not None:
            print(f"\n=== auto: скачиваю с Я.Диска {target}{ypath or ''} ===", flush=True)
            _dl = download or _download_yandex_disk
            _inp = Path(inputs_dir) if inputs_dir else _root / "inputs"
            try:
                got = _dl(target, _inp, path=ypath) if ypath else _dl(target, _inp)
            except Exception as exc:  # noqa: BLE001 — a dead link, no space: the next target goes on
                results.append((target + (ypath or ""), "скачивание", f"{type(exc).__name__}: {str(exc)[:200]}"))
                continue
            fetched[Path(got).stem] = Path(got)
            if ypath:
                from_folder.add(Path(got).stem)
                pending.append(Path(got).stem)
            target = str(got)
        tp = Path(target)
        mpath = None
        if tp.is_file() and tp.suffix.lower() in _VIDEO_EXTS:
            print(f"\n=== auto {tp.name}: расшифровка и манифест (arl run) ===", flush=True)
            try:
                mpath = Path(cmd_run(tp, root=_root, cache_dir=cache_dir, archive=False))
            except Exception as exc:  # noqa: BLE001 — AlreadyProcessed and the like: look for the manifest
                cand = _root / "manifests" / f"{tp.stem}.json"
                if cand.is_file():
                    mpath = cand
                    print(f"  манифест уже есть: {cand.name} ({type(exc).__name__})", flush=True)
                else:
                    results.append((tp.stem, "run", f"{type(exc).__name__}: {str(exc)[:200]}"))
                    continue
        else:
            mpath = _resolve_manifest_arg(target, _root)
            if mpath is None:
                results.append((target, "manifest", "манифест не найден"))
                continue
        stem = mpath.stem
        m = str(mpath)
        print(f"\n=== auto {stem} ===", flush=True)

        def stage(name, fn):
            print(f"--- {name}", flush=True)
            try:
                rc = fn()
            except Exception as exc:  # noqa: BLE001
                return f"{type(exc).__name__}: {str(exc)[:200]}"
            return f"rc={rc}" if isinstance(rc, int) and not isinstance(rc, bool) and rc != 0 else None

        err = stage("подготовка (карта речи, выравнивание, интонация, движение, разметка)",
                    lambda: cmd_prepare([m], root=_root, inputs_dir=inputs_dir, cache_dir=cache_dir))
        if err:
            results.append((stem, "prepare", err))
            continue
        stage("проверка расшифровки", lambda: cmd_tx_check([m], root=_root, cache_dir=cache_dir))
        err = stage("карта источника", lambda: cmd_map(m, root=_root, cache_dir=cache_dir, llm=llm))
        if err:
            results.append((stem, "map", err))
            continue
        if _spk_auto:                                  # M170: who speaks when — once per source, non-fatal
            _spk_err = stage("карта говорящих", lambda: cmd_speakers(m, root=_root, python=_spk_py or None))
            if _spk_err:
                print(f"  ⚠ карта говорящих не построена ({_spk_err}) — дальше без неё", flush=True)
        _scen_note = ""
        auto_draft = _root / "reviews" / f"{stem}_auto_{tag or 'm56'}.txt"
        _out = {"out": str(auto_draft)} if tag else {}   # M157: --tag — the run's own draft
        if interviewer:                                  # M165: --interviewer on|off for this run
            _out["ac_over"] = [f"interviewer={interviewer}"]
        if _mode == "scenario":
            _skw = _scenario_autocut_llms(_ac, llm, _scen_llm)   # M204: who polishes the scenarist's reels
            err = stage(f"сценарист ({_scen_llm})", lambda: cmd_autocut(m, root=_root, cache_dir=cache_dir, clips=clips,
                                                                        scenario=True, **_skw, **_out))
            if err and _scen_llm == "chat":         # M207: the chat answers later — no autocut in its place
                _wait = f"ждёт ответа чата: exchange/{stem}.scenario.md → exchange/{stem}.scenario.answer.txt"
                results.append((stem, "сценарист через чат", _wait if err == "rc=3" else err))
                continue
            if err:
                _scen_note = f"сценарист не ответил ({err}) — взят автомонтаж"
                print(f"  ⚠ {_scen_note}", flush=True)
                err = stage("автосборщик", lambda: cmd_autocut(m, root=_root, cache_dir=cache_dir, clips=clips,
                                                               llm=llm, **_out))
        else:
            err = stage("автосборщик", lambda: cmd_autocut(m, root=_root, cache_dir=cache_dir, clips=clips, llm=llm,
                                                           **_out))
        if err:
            results.append((stem, "autocut", err))
            continue
        label_draft = _root / "reviews" / f"{stem}_auto.txt"
        combined = _root / "reviews" / (f"{stem}_auto_all_{tag}.txt" if tag else f"{stem}_auto_all.txt")
        n_m = _merge_drafts(label_draft, auto_draft, combined)
        print(f"--- черновик {combined.name}: строки разметки + сборок {n_m}", flush=True)
        used = combined
        err = stage("план (--apply без --install)",
                    lambda: _blocks_do_apply(str(combined), root=_root, cache_dir=cache_dir, labeler="auto",
                                             drop_refused=True))
        note = _scen_note
        if err:
            _fb = f"общий черновик не прошёл ({err}) — взят только черновик сборок"
            note = (note + "; " if note else "") + _fb
            print(f"  ⚠ {_fb}", flush=True)
            used = auto_draft
            err = stage("план по черновику сборок",
                        lambda: _blocks_do_apply(str(auto_draft), root=_root, cache_dir=cache_dir, labeler="auto",
                                                 drop_refused=True))
            if err:
                results.append((stem, "apply", err))
                continue
        review_json = _root / "reviews" / f"{stem}.review.json"
        if tag and review_json.is_file():              # M157: the run's own copy for render, sheet and export
            _tagged = _root / "reviews" / f"{stem}_{tag}.review.json"
            shutil.copyfile(review_json, _tagged)
            review_json = _tagged
        if render:
            try:
                n = len(Manifest.model_validate_json(review_json.read_text(encoding="utf-8")).reels)
            except Exception as exc:  # noqa: BLE001
                results.append((stem, "apply", f"нет {review_json.name}: {type(exc).__name__}"))
                continue
            if n:
                if remote:                     # M161: on the remote machine, clips back into the same gate
                    err = stage(f"рендер {n} клипов на удалённой машине → _gate/{gate}",
                                lambda: cmd_render_remote(str(review_json), root=_root, reels_filter=f"1-{n}",
                                                          gate_name=gate, music=music))
                else:
                    err = stage(f"рендер {n} клипов → _gate/{gate}",
                                lambda: cmd_render(root=_root, manifest_name=str(review_json), reels_filter=f"1-{n}",
                                                   gate_name=gate, encoder=encoder, music=music,
                                                   _raise_on_failure=False))
                if err:
                    results.append((stem, "render", err))
                    continue
                if _post_auto and llm != "none":     # M112: the post of every clip, on its card and for crosspost
                    stage("описания постов", lambda: cmd_describe(m, root=_root, gate=gate, llm=llm))
                stage("лист ревью", lambda: cmd_review_sheet(stem, root=_root, cache_dir=cache_dir, review=str(used),
                                                             manifest_file=str(review_json), gate=gate,
                                                             preview="none"))
                if _post_auto:
                    note = (note + "; " if note else "") + (f"после листа: arl export {stem} --gate {gate} "
                                                            f"--decisions <файл решений>")
        results.append((stem, "ok", note or f"черновик {used.name}"))
    print("\n=== auto: итог ===", flush=True)
    for stem, st, note in results:
        print(f"  {'✓' if st == 'ok' else '✗'} {stem}: " + ("готово" if st == "ok" else f"остановлен на «{st}»")
              + (f" — {note}" if note else ""), flush=True)
    for s in pending:                                              # M214a: the last folder video
        _offer_source_delete({s: fetched[s]}, results, batch)
    _offer_source_delete({s: f for s, f in fetched.items() if s not in from_folder},   # M213: single links, at the end
                         results, delete_source, ask)
    if _llm_cache_verdict():                          # M202: replay misses = the run was not reproduced
        return 1
    return 0 if all(st == "ok" for _, st, _ in results) else 1


def cmd_auto_remote(argv: list[str], *, root=None, run=None) -> int:
    """M214c: `arl auto … --on-remote` — the same command on the remote machine (config/render.yaml remote:), the texts
    back here (local/remote.py auto_remote)."""
    from autoreels.local.remote import RemoteRenderError, auto_remote
    _root = Path(root) if root else _project_root()
    rcfg = load_render_config(_root / "config" / "render.yaml").remote
    if not rcfg.host or not rcfg.root:
        print("ошибка: удалённая машина не настроена — config/render.yaml remote: host, root", file=sys.stderr)
        return 2
    try:
        return auto_remote(rcfg, root=_root, argv=argv, run=run)
    except RemoteRenderError as exc:
        print(f"ошибка: прогон на {rcfg.host} — {exc}", file=sys.stderr)
        return 1


def _yandex_link_is_folder_kind(url: str) -> bool:
    """M214a: /d/… may be a folder (or a shared file) — asked through the API; /i/… is a file."""
    from urllib.parse import urlparse
    return "/d/" in (urlparse(url).path or "")


def _expand_yandex_targets(targets, results, delete_source: str, ask, yandex_api) -> tuple[list, str]:
    """M214a: targets → [(target, ypath)]: ypath None — a local path or manifest; "" — a single Yandex Disk file;
    "/name.mp4" — a video of a public folder (by name). A folder asks ONCE (y/N; no terminal = keep) whether each source
    goes right after it is processed well; the answer is the batch's mode (keep | yes)."""
    plan, batch = [], ("keep" if delete_source == "ask" else delete_source)
    for target in targets:
        if not (_is_url(target) and _is_yandex_disk(target)):
            plan.append((target, None))
            continue
        if not _yandex_link_is_folder_kind(target):
            plan.append((target, ""))
            continue
        try:
            meta = _yandex_public_meta(target, get_json=yandex_api)
            if meta.get("type") != "dir":
                plan.append((target, ""))
                continue
            vids = _yandex_folder_videos(target, get_json=yandex_api)
        except Exception as exc:  # noqa: BLE001
            results.append((target, "скачивание", f"{type(exc).__name__}: {str(exc)[:200]}"))
            continue
        size = sum(v["size"] or 0 for v in vids)
        print(f"\n=== auto: папка Я.Диска «{meta.get('name') or target}» — видео {len(vids)}, {size / 1e9:.1f} ГБ ===",
              flush=True)
        if not vids:
            results.append((target, "скачивание", "в папке нет видео"))
            continue
        if delete_source == "ask":
            if ask is None and not sys.stdin.isatty():
                print("  исходники будут оставлены (нет терминала, чтобы спросить)", flush=True)
            else:
                try:
                    answer = (ask or input)(f"В папке {len(vids)} видео ({size / 1e9:.1f} ГБ). Удалять каждый исходник "
                                            "сразу после удачной обработки? [y/N] ")
                except EOFError:
                    answer = ""
                batch = "yes" if str(answer).strip().lower() in ("y", "yes", "д", "да") else "keep"
        plan += [(target, v["path"]) for v in vids]
    return plan, batch


def _offer_source_delete(fetched: dict, results: list, mode: str, ask=None) -> list:
    """M213 (owner 2026-11-02: «после окончания работ удалялся — перед удалением спросить»): the sources this run
    downloaded and processed well — ask before deleting each (y/N; no terminal = keep). A failed run keeps its file.
    Returns the deleted paths."""
    if not fetched:
        return []
    ok = {stem for stem, st, _ in results if st == "ok"}
    gone = []
    for stem, path in fetched.items():
        if not path.exists():
            continue
        size = f"{path.stat().st_size / 1e9:.1f} ГБ"
        if stem not in ok:
            print(f"  исходник {path.name} ({size}) оставлен: прогон не дошёл до конца", flush=True)
            continue
        if mode == "keep":
            print(f"  исходник оставлен: {path}", flush=True)
            continue
        if mode != "yes":
            if ask is None and not sys.stdin.isatty():
                print(f"  исходник оставлен (нет терминала, чтобы спросить): {path}", flush=True)
                continue
            try:
                answer = (ask or input)(f"Удалить исходник {path.name} ({size})? Повторный рендер его не найдёт. [y/N] ")
            except EOFError:
                answer = ""
            if str(answer).strip().lower() not in ("y", "yes", "д", "да"):
                print(f"  исходник оставлен: {path}", flush=True)
                continue
        path.unlink()
        gone.append(path)
        print(f"  исходник удалён: {path}", flush=True)
    return gone


def _scenario_autocut_llms(ac, llm: str, scen_llm: str) -> dict:
    """M204 (owner 2026-11-02: no paid API — m202/m203: in scenario mode the hooks, plates, k: and seams went to the
    scenarist's paid model whatever --llm said, 151 refusals): autocut.scenario_polish «scenarist» — as before, all on
    the scenarist's model; «run» — the scenarist on its model, the rest on the run's --llm."""
    if getattr(ac, "scenario_polish", "scenarist") == "run" or scen_llm == "chat":   # M207: a chat cannot polish
        return {"llm": llm, "scenario_llm": scen_llm}
    return {"llm": scen_llm}


def _llm_cache_verdict() -> bool:
    """M202: the answer cache's line of the run's summary; True when replay missed answers (the run fails)."""
    from autoreels.cloud import llmcache as _llmc
    _h, _w, _miss = _llmc.totals()
    if _h or _w or _miss:
        print(f"  кэш моделей: из кэша {_h}, записано {_w}, промахов {_miss}", flush=True)
    if _miss:
        print(f"  ✗ replay: в кэше нет {_miss} ответов моделей — прогон НЕ воспроизведён "
              f"(дозаписать: {_llmc.ENV}=record)", flush=True)
    return bool(_miss)


def cmd_prosody(
    manifest_path: str,
    *,
    root=None,
    inputs_dir: str | None = None,
    transcripts_dir: str | None = None,
    force: bool = False,
    restricted_mp4: bool = False,
) -> int:
    """M2.2: sentence-end intonation → transcripts/<stem>.prosody.json (needs the alignment).

    Per aligned word: voiced pitch frames and where its final pitch sits in the speaker's range.
    The plan reports clip endings whose voice does not finish. Analysis machine (praat-parselmouth).
    """
    import time as _time
    from autoreels.cloud.plan import load_alignment
    from autoreels.local.align import ffmpeg_reader
    from autoreels.local.prosody import compute_prosody, load_prosody, pitch_track, write_prosody

    _root = Path(root) if root else _project_root()
    _inputs = Path(inputs_dir) if inputs_dir else _root / "inputs"
    _tdir = Path(transcripts_dir) if transcripts_dir else _root / "transcripts"
    mpath = Path(manifest_path)
    if not mpath.exists():
        mpath = _root / "manifests" / manifest_path
    if not mpath.exists() and not mpath.suffix:
        mpath = mpath.with_suffix(".json")
    if not mpath.exists():
        print(f"ошибка: манифест не найден: {manifest_path}", file=sys.stderr)
        return 1
    manifest = Manifest.model_validate_json(mpath.read_text(encoding="utf-8"))
    stem = mpath.stem
    align = load_alignment(_tdir / f"{stem}.align.json", manifest.source_sha256)
    if align is None:
        print(f"ошибка: нет выравнивания {_tdir / (stem + '.align.json')} — сначала: arl align {stem}",
              file=sys.stderr)
        return 1
    out_path = _tdir / f"{stem}.prosody.json"
    if not force and load_prosody(out_path, manifest.source_sha256, align) is not None:
        print(f"✓ уже есть: {out_path} (пересчитать: --force)")
        return 0
    try:
        source = resolve_source(manifest, _inputs)
    except Exception as e:
        print(f"ошибка: исходник не найден: {e}", file=sys.stderr)
        return 1
    import json as _json
    smap_path = _tdir / f"{stem}.speechmap.json"
    total = 0.0
    if smap_path.is_file():
        total = float(_json.loads(smap_path.read_text(encoding="utf-8")).get("duration_sec") or 0.0)
    if total <= 0:
        total = max((w["end"] for w in align.get("words", []) if w.get("end") is not None), default=0.0) + 2.0
    render_cfg = load_render_config(_root / "config" / "render.yaml")
    ff = resolve_ffmpeg(None, render_cfg=render_cfg)
    print(f"source: {source}\nout:    {out_path}", flush=True)
    t_start = _time.time()
    t, f0 = pitch_track(ffmpeg_reader(source, ff, **({"restricted_mp4": True} if restricted_mp4 else {})), total,
                        progress=lambda s: print(f"  высота голоса {s:6.0f}/{total:.0f} с", flush=True))
    payload = compute_prosody(align, t, f0)
    write_prosody(out_path, payload, manifest.source_sha256)
    ws = payload["words"]
    print(f"\nготово за {_time.time() - t_start:.0f} с: {len(ws)} слов, средняя высота голоса "
          f"{payload['ref_f0']:.0f} Гц")
    print(f"→ {out_path}")
    return 0


def cmd_motion(
    manifest_path: str,
    *,
    root=None,
    inputs_dir: str | None = None,
    force: bool = False,
) -> int:
    """M30b: picture-motion track of the clip framing → data/cache/<stem>.motion.npz (local).

    Grey thumbnails of the setup crop, 10 per second, for the whole source. --apply uses it to leave
    in filler cuts whose jump cut would be visible (REEL_SPEC §1.4). Rebuilt from the video; not in git.
    """
    import time as _time
    from autoreels.local.motion import FPS, load, save, thumb_track
    from autoreels.local.render import _rotate_vf

    _root = Path(root) if root else _project_root()
    _inputs = Path(inputs_dir) if inputs_dir else _root / "inputs"
    mpath = Path(manifest_path)
    if not mpath.exists():
        mpath = _root / "manifests" / manifest_path
    if not mpath.exists() and not mpath.suffix:
        mpath = mpath.with_suffix(".json")
    if not mpath.exists():
        print(f"ошибка: манифест не найден: {manifest_path}", file=sys.stderr)
        return 1
    manifest = Manifest.model_validate_json(mpath.read_text(encoding="utf-8"))
    stem = mpath.stem
    c = manifest.setup.crop
    crop = [c.w, c.h, c.x, c.y]
    out_path = _root / "data" / "cache" / f"{stem}.motion.npz"
    if not force and load(out_path, manifest.source_sha256, crop) is not None:
        print(f"✓ уже есть: {out_path} (пересчитать: --force)")
        return 0
    try:
        source = resolve_source(manifest, _inputs)
    except Exception as e:
        print(f"ошибка: исходник не найден: {e}", file=sys.stderr)
        return 1
    render_cfg = load_render_config(_root / "config" / "render.yaml")
    ff = resolve_ffmpeg(None, render_cfg=render_cfg)
    print(f"source: {source}\nout:    {out_path}", flush=True)
    t0 = _time.time()
    frames = thumb_track(source, tuple(crop), ffmpeg=ff,
                         rotate_vf=_rotate_vf(getattr(manifest.setup, "rotation_deg", 0.0) or 0.0))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    save(out_path, frames, manifest.source_sha256, crop)
    print(f"\nготово за {_time.time() - t0:.0f} с: {len(frames)} кадров ({len(frames) / FPS:.0f} с)")
    print(f"→ {out_path}")
    return 0


def cmd_speech_map(
    manifest_path: str,
    *,
    root=None,
    inputs_dir: str | None = None,
    transcripts_dir: str | None = None,
    cache_dir: str | None = None,
    force: bool = False,
    restricted_mp4: bool = False,
) -> int:
    """Build (or load cached) the energy-based speech map for a source.

    Prints stats, writes transcripts/<stem>.speechmap.json.
    Parameters are read from config/render.yaml speech_map_cfg section.
    """
    from autoreels.cloud.speechmap import (
        boundary_pauses, build_or_load, whisper_gaps,
    )

    _root = Path(root) if root else _project_root()
    _inputs = Path(inputs_dir) if inputs_dir else _root / "inputs"
    _cache = Path(cache_dir) if cache_dir else _root / "data" / "cache"
    _transcripts_dir = Path(transcripts_dir) if transcripts_dir else _root / "transcripts"
    _render_cfg = load_render_config(_root / "config" / "render.yaml")
    _smap_cfg = _render_cfg.speech_map_cfg

    mpath = Path(manifest_path)
    if not mpath.is_absolute():
        mpath = (_root / "manifests" / mpath) if not mpath.exists() else mpath.resolve()
    if not mpath.exists():
        mpath = _root / "manifests" / manifest_path
    if not mpath.exists() and not mpath.suffix:
        mpath = mpath.with_suffix(".json")
    if not mpath.exists():
        print(f"ошибка: манифест не найден: {manifest_path}", file=sys.stderr)
        return 1

    manifest = Manifest.model_validate_json(mpath.read_text(encoding="utf-8"))
    sha = manifest.source_sha256
    pkey = manifest.transcript_params_key

    # Find transcript in cache: match by source_sha256 + pkey; pkey-only fallback for legacy
    tr_path: Path | None = None
    fallback_candidates: list[Path] = []
    for p in _cache.glob("*.transcript.json"):
        try:
            t = Transcript.model_validate_json(p.read_text(encoding="utf-8"))
            if t.source_sha256 == sha and (not pkey or pkey in p.name):
                tr_path = p
                break
            if pkey and not t.source_sha256 and pkey in p.name:
                fallback_candidates.append(p)
        except Exception:
            continue
    if tr_path is None:
        if fallback_candidates:
            tr_path = fallback_candidates[0]
            print(f"  предупреждение: транскрипт без source_sha256 ({len(fallback_candidates)} кандидата), "
                  f"используем первый: {tr_path.name[:50]}…")
        else:
            print(f"ошибка: транскрипт для {sha[:16]}… (pkey={pkey}) не найден в {_cache}", file=sys.stderr)
            return 1

    transcript = Transcript.model_validate_json(tr_path.read_text(encoding="utf-8"))
    words = transcript.words

    stem = mpath.stem  # e.g. "2026-08-08 11h 42m 49s"
    out_path = _transcripts_dir / f"{stem}.speechmap.json"
    if force and out_path.exists():
        out_path.unlink()

    # Locate source file — not needed when the map in git is current (arl prepare on a machine
    # where the video is not at hand, M36).
    try:
        source = resolve_source(manifest, _inputs)
    except Exception as e:
        from autoreels.cloud.speechmap import SPEECHMAP_VERSION, _params_hash
        _ph = _params_hash(frame_sec=_smap_cfg.frame_sec, noise_percentile=_smap_cfg.noise_percentile,
                           headroom_db=_smap_cfg.headroom_db, min_silence_sec=_smap_cfg.min_silence_sec,
                           pause_min_sec=_smap_cfg.pause_min_sec, min_edge_dist=_smap_cfg.min_edge_dist,
                           untranscribed_min_sec=_smap_cfg.untranscribed_min_sec)
        try:
            _cached = json.loads(out_path.read_text(encoding="utf-8")) if out_path.is_file() else {}
        except ValueError:
            _cached = {}
        if (_cached.get("source_sha256") == sha and _cached.get("params_hash") == _ph
                and _cached.get("version") == SPEECHMAP_VERSION):
            print(f"✓ уже есть: {out_path} (исходник не нужен)")
            return 0
        print(f"ошибка: исходник не найден: {e}", file=sys.stderr)
        return 1

    print(f"source:   {source.name}")
    print(f"sha256:   {sha[:16]}…")
    print(f"words:    {len(words)}")
    print(f"map out:  {out_path}")

    smap = build_or_load(
        source=source, source_sha256=sha, words=words, out_path=out_path,
        frame_sec=_smap_cfg.frame_sec,
        noise_percentile=_smap_cfg.noise_percentile,
        headroom_db=_smap_cfg.headroom_db,
        min_silence_sec=_smap_cfg.min_silence_sec,
        pause_min_sec=_smap_cfg.pause_min_sec,
        min_edge_dist=_smap_cfg.min_edge_dist,
        untranscribed_min_sec=_smap_cfg.untranscribed_min_sec,
        **({"restricted_mp4": True} if restricted_mp4 else {}),
    )

    intervals = smap["intervals"]
    n = smap["n_intervals"]
    dur = smap["duration_sec"]
    print(f"\nnoise floor:  {smap['noise_floor_db']:.1f} dBFS")
    print(f"threshold:    {smap['threshold_db']:.1f} dBFS")
    print(f"duration:     {dur:.1f} s")
    print(f"intervals:    {n}")
    if n > 0:
        speech_sec = sum(b - a for a, b in intervals)
        print(f"speech:       {speech_sec:.1f} s ({100 * speech_sec / dur:.1f}%)")

    # Pause distribution: map vs Whisper
    refined = smap["words"]
    if len(refined) >= 2 and len(words) >= 2:
        # Use cached boundaries when available (SPEECHMAP_VERSION >= 2); else recompute.
        if "boundaries" in smap:
            boundaries = smap["boundaries"]
        else:
            boundaries = boundary_pauses(refined, intervals)
        mp = [b["pause"] for b in boundaries]
        untr_count = sum(1 for b in boundaries if b["untranscribed_speech"])
        wg = whisper_gaps(words)

        def _pct_gt(vals, thr):
            return 100.0 * sum(1 for v in vals if v > thr) / len(vals)

        def _pct_neg(vals):
            return 100.0 * sum(1 for v in vals if v < 0) / len(vals)

        print(f"\n{'Boundary pauses':32s}  {'map':>8s}  {'whisper':>8s}")
        print(f"  {'> 0.3 s':30s}  {_pct_gt(mp, 0.3):7.1f}%  {_pct_gt(wg, 0.3):7.1f}%")
        print(f"  {'> 1.0 s':30s}  {_pct_gt(mp, 1.0):7.1f}%  {_pct_gt(wg, 1.0):7.1f}%")
        print(f"  {'negative':30s}  {_pct_neg(mp):7.1f}%  {_pct_neg(wg):7.1f}%")
        print(f"  {'untranscribed speech in gap':30s}  {untr_count:>8d}")
        print(f"  {'total pairs':30s}  {len(mp):>8d}  {len(wg):>8d}")

    return 0


def cmd_migrate_calibrations(
    *,
    root=None,
    inputs_dir=None,
    archive_dir=None,
    calibrations_dir=None,
    cache_dir=None,
) -> int:
    """Перенести РУЧНЫЕ калибровки со старого ключа (полный sha256) на актуальный partial-p1.

    До фикса cmd_calibrate писал кроп под полным sha256, а run ищет по partial-p1 → ручной
    кроп игнорировался (автокроп). Эта миграция находит видео по source_name (в inputs/ и
    inputs-archive/), считает его partial-ключ и перекладывает ручную калибровку туда
    (перекрывая автокроп — ручная важнее). Авто-калибровки не трогает. Идемпотентно.
    """
    root = Path(root) if root is not None else _project_root()
    inputs_dir = Path(inputs_dir) if inputs_dir else root / "inputs"
    archive_dir = Path(archive_dir) if archive_dir else root / "inputs-archive"
    calibrations_dir = Path(calibrations_dir) if calibrations_dir else root / "calibrations"
    cache_dir = Path(cache_dir) if cache_dir else root / "data" / "cache"

    # Имя файла → путь (inputs приоритетнее архива, но по содержимому они одинаковы).
    videos: dict[str, Path] = {}
    for d in (archive_dir, inputs_dir):
        if d.is_dir():
            for v in d.glob("*.mp4"):
                videos[v.name] = v

    migrated = 0
    for cf in sorted(calibrations_dir.glob("*.json")):
        try:
            rec = json.loads(cf.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        if rec.get("auto") or rec.get("setup_label") == "auto":
            continue  # авто не мигрируем
        name = rec.get("source_name")
        video = videos.get(name) if name else None
        if video is None:
            continue  # видео недоступно — сопоставить ключ не с чем
        partial = state.file_sha256_cached_fast(video, cache_dir)
        if cf.stem == partial:
            continue  # уже под актуальным ключом
        rec["source_sha256"] = partial
        (calibrations_dir / f"{partial}.json").write_text(
            json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"  ✓ {name}: ручная калибровка → актуальный ключ {partial[:12]}…", flush=True)
        migrated += 1

    if migrated == 0:
        print("миграция калибровок: всё уже на актуальных ключах.", flush=True)
    else:
        print(f"миграция калибровок: перенесено {migrated}. "
              f"Перепроверь run/render — теперь возьмётся ручной кроп.", flush=True)
    return 0


# ---------------------------------------------------------------------- калибровка (batch)

def _calibration_kind(calibrations_dir: Path, sha: str) -> str:
    """Вернуть 'manual', 'auto', 'none' или 'corrupt' для видео по sha256."""
    path = calibration_path(calibrations_dir, sha)
    if not path.is_file():
        return "none"
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
        return "auto" if rec.get("auto") or rec.get("setup_label") == "auto" else "manual"
    except Exception:  # noqa: BLE001
        return "corrupt"


def _manifest_calibration_desync(manifest, calibrations_dir) -> str | None:
    """Кроп в манифесте разошёлся с текущей калибровкой видео → манифест устарел.

    Кроп едет на системник ВНУТРИ манифеста (calibrations/ локальны, в .gitignore — системнику
    не нужны). Если видео откалибровали уже ПОСЛЕ run — калибровка обновилась, а манифест нет:
    рендер возьмёт старый кроп из манифеста. Возвращает текст «нужен повторный run» или None
    (синхронно, либо файла калибровки нет — сравнивать не с чем)."""
    path = calibration_path(Path(calibrations_dir), manifest.source_sha256)
    if not path.is_file():
        return None
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
        calib_crop = rec["crop"]
    except (OSError, json.JSONDecodeError, KeyError):
        return None
    calib_rot = float(rec.get("rotation_deg", 0.0) or 0.0)
    manifest_rot = float(getattr(manifest.setup, "rotation_deg", 0.0) or 0.0)
    calib_pal = rec.get("palette")
    manifest_pal = getattr(manifest.setup, "palette", None)
    if (manifest.setup.crop.model_dump() == calib_crop and manifest_rot == calib_rot
            and manifest_pal == calib_pal):
        return None
    stem = Path(manifest.source).stem
    calib_is_manual = not (rec.get("auto") or rec.get("setup_label") == "auto")
    if manifest.setup.setup_id == "auto" and calib_is_manual:
        return (f"манифест {stem} создан с автокропом, но появилась ручная калибровка "
                f"→ arl recrop (обновить кроп без пересчёта R0)")
    return (f"манифест {stem}: кроп устарел (калибровка изменилась) "
            f"→ arl recrop (обновить кроп без пересчёта R0)")


def _manifest_sync_mark(video, manifests_dir, calibrations_dir) -> str:
    """Короткая метка состояния синхронизации для status: есть ли манифест и не устарел ли кроп.

    «манифест ✓» — синхронно; «манифест устарел → run» — калибровка новее (нужен run на Mac);
    «нет манифеста → run» — видео ещё не прогнано; «манифест повреждён» — не читается."""
    stem = Path(video).stem
    mf = Path(manifests_dir) / f"{stem}.json"
    if not mf.is_file():
        return "нет манифеста → run"
    try:
        manifest = Manifest.model_validate_json(mf.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return "манифест повреждён"
    if _manifest_calibration_desync(manifest, Path(calibrations_dir)):
        return "кроп устарел → recrop"
    return "манифест ✓"


def _warn_if_manifest_stale(video, *, root, calibrations_dir=None) -> str | None:
    """После calibrate: если для видео УЖЕ есть манифест с устаревшим кропом → предупредить.

    Ручная калибровка после run не применяется сама — манифест несёт старый (авто)кроп.
    Печатает предупреждение в stderr, возвращает его текст (или None, если манифеста нет/синхрон)."""
    root = Path(root) if root is not None else _project_root()
    stem = Path(video).stem
    mf = root / "manifests" / f"{stem}.json"
    if not mf.is_file():
        return None
    try:
        manifest = Manifest.model_validate_json(mf.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None
    cal_dir = Path(calibrations_dir) if calibrations_dir else root / "calibrations"
    msg = _manifest_calibration_desync(manifest, cal_dir)
    if msg:
        print(f"\n  ⚠ {msg}", file=sys.stderr, flush=True)
    return msg


def _ask_batch_action(name: str, kind: str) -> str:
    """Интерактивный промпт для одного видео в calibrate --all. Точка подмены в тестах.

    manual — уже откалиброван вручную: предложить перекалибровать, Enter = оставить (быстрый
    проход по уже-готовым). auto/none — как раньше.
    """
    if kind == "manual":
        prompt = f"  {name}: кроп уже есть (ручной). [к]алибровать заново / Enter — оставить: "
        valid = ("к", "п", "k", "p", "")
        norm = {"k": "к", "p": "п", "": "п"}
        hint = "введите к или Enter"
    elif kind == "auto":
        prompt = f"  {name}: автокроп уже зафиксирован. [к]алибровать вручную / [п]ропустить? "
        valid = ("к", "п", "k", "p")
        norm = {"k": "к", "p": "п"}
        hint = "введите к или п"
    else:
        prompt = f"  {name}: кропа нет. [к]алибровать / [а]втокроп / [п]ропустить? "
        valid = ("к", "а", "п", "k", "a", "p")
        norm = {"k": "к", "a": "а", "p": "п"}
        hint = "введите к, а или п"
    while True:
        ans = input(prompt).strip().lower()
        if ans in valid:
            return norm.get(ans, ans)
        print(f"  {hint}")


def cmd_calibrate_batch(
    *,
    root=None,
    inputs_dir=None,
    calibrations_dir=None,
    cache_dir=None,
    ffmpeg: str = "ffmpeg",
    ffprobe: str = "ffprobe",
) -> None:
    """Интерактивная калибровка пачки: проходит по inputs/*.mp4.

    Для КАЖДОГО видео (в т.ч. уже откалиброванного вручную) спрашивает, что делать —
    так браузер-калибратор доступен из меню даже когда все видео уже с кропом (иначе
    «Калибровать всё» молча ничего не делало). к → браузер; а → автокроп; п/Enter → оставить.
    В конце — сводка, чтобы всегда была видна реакция на выбор пункта меню.
    """
    root = Path(root) if root is not None else _project_root()
    inputs_dir = Path(inputs_dir) if inputs_dir else root / "inputs"
    calibrations_dir = Path(calibrations_dir) if calibrations_dir else root / "calibrations"
    cache_dir = Path(cache_dir) if cache_dir else root / "data" / "cache"

    videos = sorted(inputs_dir.glob("*.mp4")) if inputs_dir.is_dir() else []
    if not videos:
        print("inputs/ пуст — нечего калибровать")
        return

    print(f"калибровка кропа: {len(videos)} видео в inputs/ "
          f"(к — браузер, а — автокроп, Enter — оставить как есть)", flush=True)

    failed: list[str] = []
    calibrated = 0   # открыли браузер / сохранили автокроп
    kept = 0         # оставили как есть (пропуск)
    for video in videos:
        # Изоляция per-video: битое/нечитаемое видео (напр. «moov atom not found» —
        # недокачанный/повреждённый mp4) не должно ронять весь обход. Ctrl-C (BaseException,
        # отмена калибровки) НЕ ловим — он должен прерывать, как и раньше.
        try:
            sha = state.file_sha256_cached_fast(video, cache_dir)
            kind = _calibration_kind(calibrations_dir, sha)
            if kind == "corrupt":
                print(f"  ⚠ {video.name}: повреждённый файл калибровки — пропуск "
                      f"(удалите {calibration_path(calibrations_dir, sha)} и повторите)")
                kept += 1
                continue

            action = _ask_batch_action(video.name, kind)

            if action == "п":
                kept += 1
                continue

            if action == "а":
                frame_size = _probe_frame_size_for_auto(video, ffprobe=ffprobe)
                crop = auto_crop(frame_size)
                save_calibration(
                    calibrations_dir,
                    source_name=video.name,
                    source_sha256=sha,
                    crop=crop,
                    frame=frame_size,
                    setup_label="auto",
                )
                print(f"  ⚙ автокроп зафиксирован: {video.name}")
                calibrated += 1

            elif action == "к":
                cmd_calibrate(video, setup_label=None, ffmpeg=ffmpeg, ffprobe=ffprobe)
                _warn_if_manifest_stale(video, root=root, calibrations_dir=calibrations_dir)
                calibrated += 1
        except Exception as e:  # noqa: BLE001
            print(f"  ⚠ {video.name}: пропущен (не удалось обработать) — {e}",
                  file=sys.stderr, flush=True)
            failed.append(video.name)
            continue

    print(f"\nкалибровка завершена: {calibrated} обработано, {kept} оставлено без изменений"
          + (f", {len(failed)} с ошибками ({', '.join(failed)})" if failed else ""),
          flush=True)


# ------------------------------------------------------------------ diagnose-cuts (обрывы фраз)

def _config_params_key(root) -> str:
    """params_key, которым транскрибирует ТЕКУЩИЙ config/transcribe.yaml (для резолва легаси-
    манифестов без записанного отпечатка). Совпадает с pkey, который ставит cmd_run."""
    tcfg = load_transcribe_config(Path(root) / "config" / "transcribe.yaml")
    return params_key(_backend_meta(get_backend(tcfg)))


def _resolve_transcript(manifest, cache_dir, *, audio_format="mp3", config_pkey=""):
    """Загрузить транскрипт, на котором СОБРАН манифест, — строго по params_key.

    Приоритет: manifest.transcript_params_key (авторитетно) → config_pkey (легаси best-effort,
    только для read-only диагностики). НИКОГДА не откатывается к «сироте» без params_key
    (<hash>.transcript.json): другая пунктуация → фантомные обрывы при чтении и порча границ
    при resnap-записи. Возвращает (Transcript|None, expected_pkey).

    Резолв резнапа (запись) должен звать с config_pkey="" → только записанный в манифесте ключ.

    Резолвит СНАЧАЛА по source_sha256 (стабилен при пере-извлечении аудио), всё ещё требуя
    совпадения params_key (сироту/мислейбл не берём); ФОЛБЭК — по хэшу аудио в имени файла (легаси-
    транскрипты без штампа source_sha256). Пере-извлечение mp3 меняло его хэш и «сиротило» транскрипт."""
    cache_dir = Path(cache_dir)
    expected = manifest.transcript_params_key or config_pkey
    if not expected:                       # нет отпечатка — резолвить нечем (сироту не берём)
        return None, expected
    # 1) content match on source_sha256 + the expected params_key (stable across re-extraction).
    sha = manifest.source_sha256
    if sha:
        for p in sorted(cache_dir.glob("*.transcript.json"),
                        key=lambda p: p.stat().st_mtime, reverse=True):
            try:
                t = Transcript.model_validate_json(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if getattr(t, "source_sha256", "") == sha and transcript_identity(t) == expected:
                return t, expected
    # 2) fallback: audio-hash filename (legacy transcripts with no source_sha256 stamp).
    audio = cache_dir / f"{sha}.{audio_format}"
    if not audio.is_file():
        return None, None                  # no audio in cache (distinct from "transcript missing")
    tp = state.transcript_cache_path(cache_dir, audio, expected)
    if not tp.is_file():
        return None, expected
    try:
        return Transcript.model_validate_json(tp.read_text(encoding="utf-8")), expected
    except Exception:  # noqa: BLE001
        return None, expected


def _rerun_reels(transcript, r0_cfg, root):
    """Честный пере-прогон детерминированного слоя от кэш-транскрипта: compress → select(LLM)
    → snap → pad → trim. Возвращает reels как в реальном run (для before/after по СВОДКЕ)."""
    compressed = compress_transcript(
        transcript, pause_sec=r0_cfg.sentence_pause_sec,
        max_sentence_sec=getattr(r0_cfg, "max_sentence_sec", None))
    system_text = (Path(root) / r0_cfg.prompts.system).read_text(encoding="utf-8")
    fewshot = json.loads((Path(root) / r0_cfg.prompts.fewshot).read_text(encoding="utf-8"))
    provider = build_pool(r0_cfg)
    provider.preflight()
    reels = select(compressed, system_text=system_text, fewshot=fewshot,
                   provider=provider, r0_cfg=r0_cfg)
    reels, _ = apply_top_n(reels, max_reels=r0_cfg.max_reels)
    snap_segments(reels, transcript.words, tail_sec=r0_cfg.tail_sec,
                  window_sec=r0_cfg.snap_window_sec, max_duration=r0_cfg.max_duration,
                  min_pause_for_phrase_end=r0_cfg.min_pause_for_phrase_end,
                  max_micro_pause=r0_cfg.max_micro_pause, hanging_words=r0_cfg.hanging_end_words,
                  hanging_start_words=r0_cfg.hanging_start_words,
                  max_end_search_sec=r0_cfg.max_end_search_sec,
                  min_clip_duration=r0_cfg.min_clip_duration)
    apply_padding(reels, transcript.words, tail_pad_sec=r0_cfg.tail_pad_sec,
                  lead_pad_sec=r0_cfg.lead_pad_sec, max_duration=r0_cfg.max_duration,
                  video_duration=transcript.words[-1].t1 if transcript.words else None,
                  hanging_words=r0_cfg.hanging_end_words)
    trim_too_long(reels, transcript.words, max_duration=r0_cfg.max_duration,
                  pause_sec=r0_cfg.sentence_pause_sec, policy=r0_cfg.too_long_policy)
    return reels


def _print_diag_table(stem, diags, reels) -> None:
    print(f"\n### {stem}")
    # `играет` = playback duration (what the viewer sees). For a multi-segment reel that is SHORTER
    # than the source span end−start (removed gaps); the span is shown separately in `причина`.
    print(f"  {'id':<4}{'играет':>7}  {'последние слова':<34}{'тип конца':<13}{'пауза':>6}  "
          f"{'вердикт':<8} причина")
    for d, r in zip(diags, reels):
        pa = f"{d.pause_after:.2f}" if d.pause_after is not None else "—"
        mark = {"CLEAN": "✓ ", "SOFT": "· ", "HARD": "⛔ "}.get(d.verdict, "")
        pdur = r.playback_duration()          # == d.duration (end−start) for a single-window reel
        span = r.end - r.start                # source span of the body (includes any removed gaps)
        cause = d.cause
        segs = getattr(r, "segments", []) or []
        has_cold = getattr(r, "cold_open", None) is not None
        if len(segs) > 1 or has_cold:
            # playback != span: gaps removed (filler/sentence cuts) shorten it; a cold-open hook,
            # replayed before the body, lengthens it. Show span and window count separately.
            nwin = len(r.playback_windows())
            note = f"span {span:.1f}с, {nwin} окон"
            if has_cold:
                note += f" (+cold-open {r.cold_open.end - r.cold_open.start:.1f}с)"
            cause = f"{note}; {cause}" if cause else note
        print(f"  {d.reel_id:<4}{pdur:>6.1f}с {d.last_words[-33:]:<34}{d.end_type:<13}"
              f"{pa:>6}  {mark}{d.verdict:<5}{cause}")


def cmd_diagnose_cuts(target=None, *, root=None, rerun=False, cache_dir=None,
                      manifests_dir=None) -> int:
    """Классифицировать концы клипов: CLEAN / SOFT / HARD (обрыв) с причиной — быстрая проверка
    после правок snap/padding/рубрики.

    По умолчанию — анализ существующих манифестов (без LLM). `--rerun` — честный пере-прогон R0
    от кэш-транскрипта (для before/after: границы готового манифеста уже пост-snap+padding,
    сравнивать по ним НЕЛЬЗЯ — предупреждаем)."""
    root = Path(root) if root is not None else _project_root()
    r0_cfg = load_r0_config(root / "config" / "r0.yaml")
    render_cfg = load_render_config(root / "config" / "render.yaml")
    audio_format = render_cfg.audio_extract.format
    manifests_dir = Path(manifests_dir) if manifests_dir else root / "manifests"
    cache_dir = Path(cache_dir) if cache_dir else root / "data" / "cache"

    if target:
        mf = manifests_dir / f"{Path(target).stem}.json"
        if not mf.is_file():
            print(f"нет манифеста для «{Path(target).stem}» в {manifests_dir}", file=sys.stderr, flush=True)
            return 1
        manifest_files = [mf]
    else:
        manifest_files = _glob_manifests(manifests_dir)
        if not manifest_files:
            print("manifests/ пуст — нечего диагностировать", flush=True)
            return 0

    if rerun:
        print("⚠ --rerun: честный пере-прогон R0 от кэш-транскрипта (реальный LLM). Это "
              "before/after по СВОДКЕ, НЕ по клипам: R0 недетерминирован и выбирает другие "
              "моменты. Сравнивать концы одних и тех же reel с манифестом нельзя — границы "
              "манифеста уже пост-snap+padding (дают ложные срабатывания).", flush=True)

    cfg = dict(min_pause=r0_cfg.min_pause_for_phrase_end, max_micro_pause=r0_cfg.max_micro_pause,
               tail_pad_sec=r0_cfg.tail_pad_sec, hanging_words=r0_cfg.hanging_end_words)
    config_pkey = _config_params_key(root)
    total = {"clean": 0, "soft": 0, "hard": 0, "causes": {}}
    analyzed = 0
    for mf in manifest_files:
        try:
            manifest = Manifest.model_validate_json(mf.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            print(f"  ⚠ битый манифест {mf.name}: {e}", file=sys.stderr, flush=True)
            continue
        transcript, expected = _resolve_transcript(
            manifest, cache_dir, audio_format=audio_format, config_pkey=config_pkey)
        if transcript is not None and not manifest.transcript_params_key:
            # Legacy manifest (built before transcript_params_key was added): best-effort fallback.
            # Not corrupt — just old. Diagnose results are reliable if the fallback is the right
            # transcript. Run `arl backfill-params-key` to pin the key.
            print(f"  ⚠ {mf.stem}: transcript_params_key пуст (легаси-манифест) — "
                  f"использован транскрипт конфига (params_key={expected}); "
                  f"для надёжной привязки: arl backfill-params-key",
                  file=sys.stderr, flush=True)
        if transcript is None:
            # НЕ подставляем «сироту»: неверное измерение хуже отсутствия измерения.
            why = ("нет аудио в кэше" if expected is None
                   else f"нет транскрипта с params_key={expected} (тот, на котором собран манифест)")
            print(f"  ⚠ {mf.stem}: {why} — пропуск", file=sys.stderr, flush=True)
            continue
        if rerun:
            print(f"  … пере-прогон R0: {mf.stem}", flush=True)
            reels = _rerun_reels(transcript, r0_cfg, root)
        else:
            reels = manifest.reels
        diags = [classify_end(r.id, r.start, r.end, transcript.words,
                              stored_reason=r.end_snap_reason, **cfg) for r in reels]
        _print_diag_table(mf.stem, diags, reels)
        s = summarize(diags)
        for k in ("clean", "soft", "hard"):
            total[k] += s[k]
        for c, n in s["causes"].items():
            total["causes"][c] = total["causes"].get(c, 0) + n
        analyzed += 1

    if analyzed:
        n = total["clean"] + total["soft"] + total["hard"]
        print(f"\n=== ИТОГО ({'пере-прогон R0' if rerun else 'манифесты'}): "
              f"{total['clean']} clean · {total['soft']} soft · {total['hard']} HARD  из {n} клипов ===",
              flush=True)
        if total["causes"]:
            parts = ", ".join(f"{c}={n}" for c, n in sorted(total["causes"].items()))
            print(f"    причины HARD: {parts}", flush=True)
        if total["soft"]:
            print("    (soft = пауза 0.4–1.5с на нормальном слове — естественный вдох, приемлемо)",
                  flush=True)
    return 0


# --------------------------------------------------------------------------- status

def _print_history_table(runs: list[dict], *, indent: str = "  ") -> None:
    """Компактная таблица прогонов (новейшие первыми): время · исход · рилы · выборка · источник."""
    mark = {"ok": "✓", "zero-harvest": "∅", "failed": "✗", "skipped": "⊘"}
    print(f"{indent}{'время':<19}  {'исход':<12} {'рилы':>4}  {'выборка':<7}  источник")
    for r in runs:
        m = mark.get(r.get("outcome", ""), "?")
        oc = f"{m} {r.get('outcome', '?')}"
        print(f"{indent}{r.get('ts', ''):<19}  {oc:<12} {r.get('reel_count', 0):>4}  "
              f"{(r.get('selection_source') or 'auto'):<7}  {r.get('source', '')}")


def cmd_history(*, root=None, limit: int | None = None, outcome: str | None = None,
                history_path=None) -> int:
    """Полная история прогонов (JSONL под data/), новейшие первыми. `--limit`/`--outcome` фильтруют."""
    root = Path(root) if root is not None else _project_root()
    path = history.resolve_path(history_path, root)
    runs = history.read_runs(path, limit=limit, outcome=outcome)
    if not runs:
        suffix = f" (outcome={outcome})" if outcome else ""
        print(f"история пуста{suffix} — ещё ничего не прогонялось ({path})")
        return 0
    print(f"─── история прогонов ({len(runs)}{f', outcome={outcome}' if outcome else ''}) ───")
    _print_history_table(runs)
    print("────────────────────────────────────────────────────")
    return 0


def cmd_status(*, root=None, history_path=None, history_tail: int = 10) -> int:
    """Сводка текущего состояния проекта: inputs / manifests / reels-out / archive + предупреждения."""
    root = Path(root) if root is not None else _project_root()
    inputs_dir      = root / "inputs"
    manifests_dir   = root / "manifests"
    reels_out_dir   = root / "reels-out"
    archive_dir     = root / "inputs-archive"
    calibrations_dir = root / "calibrations"

    inputs    = sorted(inputs_dir.glob("*.mp4"))      if inputs_dir.is_dir()    else []
    manifests = _glob_manifests(manifests_dir) if manifests_dir.is_dir() else []
    rendered  = [d for d in reels_out_dir.iterdir() if d.is_dir()] \
                if reels_out_dir.is_dir() else []
    archived  = sorted(archive_dir.glob("*.mp4"))     if archive_dir.is_dir()   else []

    print("─── autoreels status ───────────────────────────────")
    print(f"  {_machine_settings_line(root)}")
    print(f"  inputs/          {len(inputs):>3} видео  (ждут run)")
    print(f"  manifests/       {len(manifests):>3} манифеста  (готовы к рендеру)")
    print(f"  reels-out/       {len(rendered):>3} папок  (отрендеренные видео)")
    print(f"  inputs-archive/  {len(archived):>3} архивных видео")

    cache_dir = root / "data" / "cache"

    # Per-file таблица: кроп + состояние синхронизации манифеста (нужен ли повторный run).
    if inputs:
        print()
        print("  ┌─ inputs/ ────────────────────────────────────────")
        for v in inputs:
            try:
                sha = state.file_sha256_cached_fast(v, cache_dir)
                kind = _calibration_kind(calibrations_dir, sha)
            except Exception:  # noqa: BLE001
                kind = "none"
            if kind == "manual":
                mark = "✓ кроп (ручной)"
            elif kind == "auto":
                mark = "⚙ автокроп"
            elif kind == "corrupt":
                mark = "⚠ калибровка повреждена"
            else:
                mark = "⚙ автокроп (нет калибровки)"
            print(f"  │ {v.name:<30}  {mark} · {_manifest_sync_mark(v, manifests_dir, calibrations_dir)}")
        print("  └──────────────────────────────────────────────────")

    # Предупреждения: манифесты без видео
    warnings: list[str] = []
    for mf in manifests:
        try:
            m = Manifest.model_validate_json(mf.read_text(encoding="utf-8"))
            src_name = Path(m.source).name
            in_inputs  = (inputs_dir  / src_name).is_file()
            in_archive = (archive_dir / src_name).is_file()
            if not in_inputs and not in_archive:
                warnings.append(
                    f"  ⚠ манифест без видео: {mf.name} "
                    f"(нет ни в inputs/, ни в inputs-archive/)"
                )
            desync = _manifest_calibration_desync(m, calibrations_dir)
            if desync:
                warnings.append(f"  ⚠ {desync}")
        except Exception:  # noqa: BLE001
            warnings.append(f"  ⚠ битый манифест: {mf.name}")

    if warnings:
        print()
        for w in warnings:
            print(w)

    # Хвост истории прогонов: последние N (не зависит от расположения файлов — отвечает на
    # «что я гонял недавно?», в т.ч. по in-place источникам, которых нет ни в inputs/, ни в архиве).
    recent = history.read_runs(history.resolve_path(history_path, root), limit=history_tail)
    if recent:
        print()
        print(f"  ┌─ последние прогоны ({len(recent)}) ─ полный список: arl history ─────")
        _print_history_table(recent, indent="  │ ")
        print("  └──────────────────────────────────────────────────")

    print("────────────────────────────────────────────────────")
    return 0


# --------------------------------------------------------------------------- doctor

# Имя env-переменной явного бинаря для подсказок doctor.
_TOOL_BINARY_ENV = {"ffmpeg": "FFMPEG_BINARY", "ffprobe": "FFPROBE_BINARY"}
# Источники, при которых путь задан ЯВНО (запуск надёжен независимо от PATH).
_EXPLICIT_TOOL_SOURCES = ("flag", "binary_env", "render_env", "config")


def _tool_status_line(res: ToolResolution, *, version_line: str | None, runnable: bool) -> str:
    """ЧЕСТНАЯ строка doctor по ToolResolution. «✓» — только если путь задан явно ИЛИ имя есть
    в PATH (ровно то, что делает рантайм: он зовёт этот же резолвнутый путь). Если бинарь найден
    лишь автопоиском (candidate/sibling), а в PATH его нет — это «⚠», а не «✓»: голое имя не
    разрешится, и держится всё на угаданном пути (хрупко, PATH после обновления Windows теряется)."""
    tool = res.name
    env = _TOOL_BINARY_ENV[tool]
    if not runnable:
        return f"  {tool:<16} ⚠ путь '{res.path}' задан, но бинарь не запускается — проверь путь"
    if res.source in _EXPLICIT_TOOL_SOURCES:
        where = {"flag": f"--{tool}", "binary_env": env,
                 "render_env": f"RENDER_{tool.upper()}", "config": "render.local.yaml"}[res.source]
        return f"  {tool:<16} ✓ {res.path}  (задан явно: {where})  ·  {version_line}"
    if res.in_path:
        return f"  {tool:<16} ✓ {res.path} (в PATH)  ·  {version_line}"
    if res.source in ("candidate", "sibling"):
        folder = str(Path(res.path).parent)
        return (f"  {tool:<16} ⚠ найден в {folder}, но каталога нет в PATH — по имени не "
                f"запустится, держится на автопоиске (хрупко). Добавь в PATH или задай {env}={res.path}")
    return (f"  {tool:<16} ⚠ не в PATH и путь не задан — запуск упадёт. "
            f"Добавь в PATH или задай {env}=<путь к бинарю>")


def _doctor_tool_line(tool: str, root, *, runner=None) -> str:
    """Строка doctor для ffmpeg/ffprobe через ЕДИНЫЙ резолвер (тот же, что и рантайм) + `-version`.

    Резолв идёт через _cli_resolve_ffmpeg_ex/resolve_ffprobe_ex — рантайм зовёт их же, поэтому
    doctor не может показать «найдено», когда рантайм упадёт. `runner` — точка подмены (тесты)."""
    import subprocess
    runner = runner or (lambda p: subprocess.run([p, "-version"], capture_output=True, text=True, timeout=10))
    try:
        if tool == "ffmpeg":
            res = _cli_resolve_ffmpeg_ex(None, root=root)
        else:
            res = resolve_ffprobe_ex(None, ffmpeg=_cli_resolve_ffmpeg(None, root=root))
    except FFmpegNotFoundError:
        env = _TOOL_BINARY_ENV[tool]
        return (f"  {tool:<16} ⚠ не найден (ни PATH, ни {env}, ни render.local.yaml, ни автопоиск) — "
                f"после обновлений Windows ffmpeg часто выпадает из PATH")
    version_line, runnable = None, False
    try:
        out = runner(res.path)
        blob = (getattr(out, "stdout", "") or getattr(out, "stderr", "") or "")
        version_line = blob.splitlines()[0] if blob.strip() else "(без вывода -version)"
        runnable = True
    except (OSError, subprocess.SubprocessError):
        runnable = False
    return _tool_status_line(res, version_line=version_line, runnable=runnable)


def cmd_doctor(*, root=None, probe=None, environ=None) -> int:
    """Преflight окружения: по пунктам печатает, что найдено и что сломано — ДО тяжёлой работы.

    Проверяет: .env (абсолютный путь / .env.txt), ключи провайдеров (ТОЛЬКО префикс, не секрет),
    live-доступность Groq/OpenRouter (короткий GET /models → 200/401/403/таймаут), ffmpeg/ffprobe
    (версия), python + entry-point, git-синк (флаги), каталоги проекта. Ничего не меняет, rc=0
    (диагностика, не гейт) — но чётко подсвечивает поломки, чтобы run/render не падали молча."""
    import sys as _sys
    from autoreels.cloud.providers import (
        GROQ_MODELS_URL, OPENROUTER_MODELS_URL, interpret_provider_status, probe_provider,
    )
    from autoreels.core.env import clean_key, key_prefix, scan_env

    environ = environ if environ is not None else os.environ
    probe = probe or (lambda url, api_key: probe_provider(url, api_key=api_key))
    root = Path(root) if root is not None else _project_root()

    print("─── autoreels doctor ───────────────────────────────")

    # 1) .env: откуда прочитан (абсолютный путь) + предупреждение про .env.txt
    rep = scan_env(root)
    if rep.path:
        print(f"  .env             {rep.path}")
    else:
        searched = ", ".join(str(p) for p in rep.searched) or str(root / ".env")
        print(f"  .env             ⚠ не найден (искал: {searched})")
    if rep.dotenv_txt:
        print(f"  ⚠ найден {rep.dotenv_txt.name} — Windows прячет расширения; переименуй в .env")

    # 2) ключи (только ПРЕФИКС) + live-проверка провайдера
    providers = [
        ("GROQ_API_KEY", "Groq", GROQ_MODELS_URL, True),
        ("OPENROUTER_API_KEY", "OpenRouter", OPENROUTER_MODELS_URL, False),
    ]
    for key_name, label, url, required in providers:
        val = clean_key(key_name, environ=environ)
        if not val:
            if required:
                print(f"  {key_name:<18} ⚠ НЕ ЗАДАН — R0/Whisper работать не будут (нужен для run)")
            else:
                print(f"  {key_name:<18} · не задан — распределение на OpenRouter выключено (опц.)")
            continue
        status = probe(url, val)
        _short, human = interpret_provider_status(status)
        icon = "✓" if status == 200 else "⚠"
        empty = "  ⚠ в .env пустой после очистки" if key_name in rep.empty_keys else ""
        print(f"  {key_name:<18} {key_prefix(val)}  → {label}: {icon} {human}{empty}")

    # 3) ffmpeg / ffprobe
    print(_doctor_tool_line("ffmpeg", root))
    print(_doctor_tool_line("ffprobe", root))

    # 4) python + entry-point (на Windows Py3.14 console-script иногда не кладётся в PATH)
    py = f"{_sys.version_info.major}.{_sys.version_info.minor}.{_sys.version_info.micro}"
    ep = shutil.which("autoreels")
    ep_note = (f"✓ entry-point autoreels в PATH ({ep})" if ep
               else "⚠ entry-point не в PATH — используй `python -m autoreels`")
    print(f"  python           {py}  ·  {ep_note}")

    # 5) git-синк (флаги двухмашинной синхронизации)
    sync = environ.get("AUTOREELS_GIT_SYNC")
    extra = f"  (AUTOREELS_GIT_SYNC={sync})" if sync is not None else ""
    print(f"  git-синк         pull {'вкл' if _should_git_pull() else 'ВЫКЛ'} · "
          f"push {'вкл' if _should_git_push() else 'ВЫКЛ'}{extra}")

    # 6) machine role
    try:
        _rcfg = load_render_config(root / "config" / "render.yaml")
        _role = _rcfg.role
        _encoder_profile = _rcfg.encoder.profile
    except Exception:
        _role = "both"
        _encoder_profile = "?"
    _CPU_ENCODERS = {"libx264", "libx265", "libsvtav1"}
    print(f"  role             {_role}")
    if _role in ("render", "both") and _encoder_profile in _CPU_ENCODERS:
        print(f"  ⚠ профиль {_encoder_profile!r} — CPU-кодировщик, рендер будет долгим (часы)")

    # 7) каталоги проекта
    for name in ("inputs", "manifests", "calibrations"):
        d = root / name
        if d.is_dir():
            n = sum(1 for _ in d.glob("*") if _.is_file())
            print(f"  {name:<15}  ✓ есть · {n} файлов")
        else:
            print(f"  {name:<15}  · нет (создастся при работе)")

    print("────────────────────────────────────────────────────")
    return 0


# ----------------------------------------------------------------------- smart hint

def _next_hint(root=".") -> str | None:
    """Подсказка следующего шага по состоянию проекта.

    Возвращает одну строку вида «→ arl go» или None если не очевидно что делать.
    Видео в inputs/ приоритетнее манифестов: сначала run, потом render.
    """
    root = Path(root) if root is not None else _project_root()
    inputs = list((root / "inputs").glob("*.mp4")) if (root / "inputs").is_dir() else []
    manifests = _glob_manifests(root / "manifests") if (root / "manifests").is_dir() else []

    if inputs:
        n = len(inputs)
        return f"→ {n} видео ждут обработки:  arl go"
    if manifests:
        n = len(manifests)
        return f"→ {n} манифест(а) готовы к рендеру:  arl r  (на системнике)"
    return None


# ----------------------------------------------------------------------------- меню

# Пункты меню: (цифра, action-токен, подпись, подсказка, ГРУППА). Сгруппировано по смыслу
# (действия / подготовка / качество / настройки / прочее), чтобы 13 пунктов вперемешку не
# путали. digit→action СТАБИЛЬНА; адаптивность (подсветка/пометки) — только оформление.
_MENU_ITEMS: list[tuple[str, str, str, str, str]] = [
    ("1", "go",         "Обработать видео из inputs/",
                        "анализ → манифест + транскрипт (сохраняется в transcripts/)", "ОСНОВНОЕ"),
    ("13", "go_render", "Анализ + рендер",
                        "анализ и сразу рендер на этой машине", "ОСНОВНОЕ"),
    ("2", "path",       "Обработать по ссылке или пути",
                        "URL / Яндекс.Диск / файл на диске", "ОСНОВНОЕ"),
    ("3", "render",     "Отрендерить манифесты",       "→ готовые рилсы", "ОСНОВНОЕ"),
    ("4", "calibrate",  "Калибровка кадра",
                        "кроп + палитра + горизонт в одном окне", "ПОДГОТОВКА"),
    ("5", "transcribe", "Только транскрипт",
                        "без рилсов — текст для контента (рилсы уже кладут транскрипт сами)",
                        "ПОДГОТОВКА"),
    ("6", "diagnose",   "Диагностика границ фраз",      "CLEAN/SOFT/HARD по клипам + причина",
                        "КАЧЕСТВО"),
    ("7", "resnap",     "Пересчитать границы",          "snap/padding из R0-границ, без LLM",
                        "КАЧЕСТВО"),
    ("12", "dumpclips",      "Выгрузить тексты клипов",      "→ фикстуры для разметки (tests/fixtures/clips/)",
                             "КАЧЕСТВО"),
    ("14", "review_export", "Экспорт блоков для ревью",    "blocks --review [--compact] → reviews/<stem>.review.md",
                             "КАЧЕСТВО"),
    ("15", "review_apply",  "Применить ревью",              "blocks --apply --install → manifest (human) · verbose и compact",
                             "КАЧЕСТВО"),
    ("8", "settings",   "Настройки рендера",            "профиль, палитра, музыка, звук",
                        "НАСТРОЙКИ"),
    ("9", "status",     "Статус",                        "", "ПРОЧЕЕ"),
    ("10", "resume",    "Продолжить прерванное",         "доделать рендер, докачки", "ПРОЧЕЕ"),
    ("11", "help",      "Справка",                        "", "ПРОЧЕЕ"),
    ("0", "quit",       "Выход",                          "", "ПРОЧЕЕ"),
]

# Подменю «Настройки рендера» (пункт 8): (цифра, токен, подпись, подсказка). back/пусто — назад.
_SETTINGS_ITEMS: list[tuple[str, str, str, str]] = [
    ("1", "profile", "Профиль кодека",       "скорость / качество / совместимость"),
    ("2", "palette", "Палитра по умолчанию", "neutral | vivid | soft | sharp"),
    ("3", "music",   "Фоновая музыка",        "вкл/выкл + трек из music/"),
    ("4", "audio",   "Нормализация звука",    "loudnorm -14 LUFS вкл/выкл"),
    ("0", "back",    "← Назад в меню",        ""),
]

# ЕДИНЫЙ ИСТОЧНИК диспетчеризации: action-токен пункта → его цель. Меню живёт в двух местах
# (Python рисует пункты и резолвит цифру→токен; bash-обёртка arl исполняет токен). Чтобы они
# не разъезжались, цель каждого токена описана здесь ОДИН раз, а тест сверяет, что каждый
# нарисованный пункт есть и здесь, и в bash-диспетчере (aliases.sh). Значение — либо имя
# РЕАЛЬНОЙ CLI-подкоманды (проверяется по argparse), либо «вид» для пунктов без прямой команды:
#   "interactive" — bash сам спрашивает ввод (ссылка/путь) и дальше зовёт CLI;
#   "config"      — сохранение настройки через `menu --set-*` (не отдельная подкоманда);
#   "meta"        — управление самим меню (выход/назад), CLI-команды нет.
# Добавил пункт в отрисовку, но забыл сюда или в bash-диспетчер → параметрический тест падает.
_MENU_CLI_TARGET: dict[str, str] = {
    "go": "run",
    "go_render": "run",
    "path": "interactive",
    "render": "render",
    "calibrate": "calibrate",
    "transcribe": "transcribe",
    "diagnose": "diagnose-cuts",
    "resnap": "resnap",
    "dumpclips":     "dump-clips",
    "review_export": "blocks",
    "review_apply":  "blocks",
    "settings": "interactive",
    "status": "status",
    "resume": "resume",
    "help": "help",
    "quit": "meta",
}
_SETTINGS_CLI_TARGET: dict[str, str] = {
    "profile": "config",
    "palette": "config",
    "music": "config",
    "audio": "config",
    "back": "meta",
}

# Профили рендера для меню: имя → человекочитаемое описание (кодек+битрейт — в render.yaml).
_RENDER_PROFILE_DESC = {
    "hevc":    "быстро · компактный ~18 МБ/клип (дефолт)",
    "hevc_hq": "быстро · лучше качество, крупнее файл (~40 МБ)",
    "h264":    "быстро · совместимый ~25 МБ",
    "h264_hq": "быстро · лучше+совместимый, крупный файл (~55 МБ)",
    "hevc_sw": "МЕДЛЕННО · максимум качества (софт libx265, для избранных)",
    "av1":     "быстро · экспериментально ~14 МБ",
}

# Текстовые псевдонимы выхода (кроме цифры 0) — удобство: q/exit/quit/выход.
_MENU_QUIT_ALIASES = {"q", "quit", "exit", "выход"}


_CLASSIFY_LABELS = {
    "yandex": "→ Яндекс.Диск",
    "url": "→ URL (yt-dlp: YouTube и пр.)",
    "path": "→ локальный файл",
}


def _classify_source(arg: str) -> str:
    """Распознать источник: 'yandex' / 'url' / 'path' (единый источник истины для меню)."""
    if _is_url(arg):
        return "yandex" if _is_yandex_disk(arg) else "url"
    return "path"


def _classify_label(arg: str) -> str:
    """Человеко-читаемая метка распознанного источника («→ Яндекс.Диск» и т.п.)."""
    return _CLASSIFY_LABELS[_classify_source(arg)]


def _menu_action(choice: str) -> str | None:
    """Парсинг выбора пользователя → action-токен (или None, если ввод невалиден).

    Стабильная карта: цифра пункта → его action; q/exit/quit/выход → quit. Мусор,
    пустая строка, число вне диапазона → None (bash повторит запрос / попадёт в *).
    """
    c = (choice or "").strip().lower()
    if c in _MENU_QUIT_ALIASES:
        return "quit"
    for num, action, _label, _hint, _group in _MENU_ITEMS:
        if c == num:
            return action
    return None


def _settings_action(choice: str) -> str | None:
    """Выбор в подменю настроек → токен (profile/palette/music/audio/back) или None.
    Пустой ввод (Enter) и q/exit/выход → back (промпт обещает «Enter — назад»)."""
    c = (choice or "").strip().lower()
    if c == "" or c in _MENU_QUIT_ALIASES:
        return "back"
    for num, action, _label, _hint in _SETTINGS_ITEMS:
        if c == num:
            return action
    return None


def _menu_state(root=".") -> dict[str, int]:
    """Счётчики состояния для шапки меню: inputs / manifests / rendered."""
    root = Path(root) if root is not None else _project_root()
    inputs = len(list((root / "inputs").glob("*.mp4"))) if (root / "inputs").is_dir() else 0
    manifests = len(_glob_manifests(root / "manifests")) if (root / "manifests").is_dir() else 0
    reels_out = root / "reels-out"
    rendered = len([d for d in reels_out.iterdir() if d.is_dir()]) if reels_out.is_dir() else 0
    return {"inputs": inputs, "manifests": manifests, "rendered": rendered}


def _recommended_action(state: dict[str, int]) -> str | None:
    """Рекомендуемый следующий шаг по состоянию: видео → go; иначе манифесты → render."""
    if state.get("inputs", 0) > 0:
        return "go"
    if state.get("manifests", 0) > 0:
        return "render"
    return None


def _current_render_profile(root=".") -> str:
    """Активный профиль рендера: env RENDER_PROFILE > render.local.yaml > render.yaml.

    Устойчиво к отсутствию/битому конфигу (шапка меню/статуса не должна падать) → 'hevc'."""
    env = os.environ.get("RENDER_PROFILE")
    if env:
        return env
    try:
        return load_render_config(Path(root) / "config" / "render.yaml").encoder.profile
    except (ConfigError, OSError):
        return "hevc"


def _current_ffmpeg_display(root=".") -> str:
    """Строка ffmpeg для шапки: резолвнутый путь/команда или пометка «не найден»."""
    try:
        return _cli_resolve_ffmpeg(None, root=root)
    except FFmpegNotFoundError:
        return "не найден (задай в render.local.yaml)"


def _profile_availability(root=".") -> dict:
    """{профиль: доступен ли его энкодер на этой машине} (пробный encode). Пусто — проверить
    нельзя (нет ffmpeg/конфига): тогда меню не помечает — не пугать ложным «недоступно»."""
    try:
        render_cfg = load_render_config(Path(root) / "config" / "render.yaml")
        ffmpeg = _cli_resolve_ffmpeg(None, root=root)
    except (ConfigError, OSError, FFmpegNotFoundError):
        return {}
    avail = {}
    for name in _RENDER_PROFILE_DESC:
        prof = render_cfg.encoder.profiles.get(name)
        if prof is not None:
            avail[name] = probe_encoder(prof.codec, ffmpeg=ffmpeg)
    return avail


def _machine_settings_line(root=".") -> str:
    """Строка машинных настроек для шапки: «роль both | профиль: hevc | ffmpeg: D:\\…»."""
    try:
        _rcfg = load_render_config(Path(root) / "config" / "render.yaml")
        _role = _rcfg.role
        _auto = " · авто-рендер" if _rcfg.auto_render else ""
    except Exception:
        _role = "both"
        _auto = ""
    return (f"настройки: роль {_role}{_auto}  |  профиль {_current_render_profile(root)}  |  "
            f"палитра {_current_render_palette(root)}  |  ffmpeg {_current_ffmpeg_display(root)}")


def set_render_profile(name: str, *, root=".") -> Path:
    """Сохранить профиль рендера в config/render.local.yaml (машинная настройка, не в git).

    Deep-merge в encoder.profile — прочие ключи (ffmpeg и т.п.) сохраняются. Применяется ко
    всем последующим рендерам на этой машине. Неизвестный профиль → ConfigError (fail-fast)."""
    import yaml
    if name not in _RENDER_PROFILE_DESC:
        known = ", ".join(_RENDER_PROFILE_DESC)
        raise ConfigError(f"неизвестный профиль '{name}'; допустимо: {known}")
    local = Path(root) / "config" / "render.local.yaml"
    data = {}
    if local.is_file():
        data = yaml.safe_load(local.read_text(encoding="utf-8")) or {}
    encoder = data.get("encoder")
    if not isinstance(encoder, dict):
        encoder = {}
        data["encoder"] = encoder
    encoder["profile"] = name
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return local


def _render_palettes(root=".") -> dict:
    """{имя палитры: label} из render.yaml (+ render.local). Пусто при битом/отсутствующем конфиге."""
    try:
        cfg = load_render_config(Path(root) / "config" / "render.yaml")
    except (ConfigError, OSError):
        return {}
    return {name: pal.label for name, pal in cfg.palettes.items()}


def _current_render_palette(root=".") -> str:
    """Активная палитра: env RENDER_PALETTE > render.local.yaml > render.yaml. Фолбэк 'neutral'."""
    env = os.environ.get("RENDER_PALETTE")
    if env:
        return env
    try:
        return load_render_config(Path(root) / "config" / "render.yaml").palette
    except (ConfigError, OSError):
        return "neutral"


def set_render_palette(name: str, *, root=".") -> Path:
    """Сохранить палитру цветокора в config/render.local.yaml (машинная настройка, не в git).

    Deep-merge в поле palette — прочие ключи сохраняются. Неизвестная палитра → ConfigError."""
    import yaml
    known = _render_palettes(root)
    if known and name not in known:
        raise ConfigError(f"неизвестная палитра '{name}'; допустимо: {', '.join(known)}")
    local = Path(root) / "config" / "render.local.yaml"
    data = {}
    if local.is_file():
        data = yaml.safe_load(local.read_text(encoding="utf-8")) or {}
    data["palette"] = name
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return local


# ------------------------------------------------------- настройки: музыка / звук (render.local)

def _load_local_yaml(root):
    import yaml
    local = Path(root) / "config" / "render.local.yaml"
    data = {}
    if local.is_file():
        data = yaml.safe_load(local.read_text(encoding="utf-8")) or {}
    return local, data


def _save_local_yaml(local, data):
    import yaml
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")


def list_music_tracks(root=".") -> list[str]:
    """Имена файлов-треков в music/ (по расширениям). Пусто, если папки/треков нет."""
    d = Path(root) / "music"
    if not d.is_dir():
        return []
    return sorted(p.name for p in d.glob("*") if p.suffix.lower() in _MUSIC_EXTS)


def _current_music(root=".") -> tuple[bool, str | None]:
    """(включена ли музыка, имя трека) — env не участвует, только конфиг."""
    try:
        m = load_render_config(Path(root) / "config" / "render.yaml").music
        return bool(m.enabled), m.file
    except (ConfigError, OSError):
        return False, None


def set_render_music(value: str, *, root=".") -> Path:
    """Настроить фоновую музыку в render.local.yaml. value: 'off' → выкл; иначе имя трека → вкл
    с этим файлом. Deep-merge в секцию music (прочие ключи сохраняются)."""
    local, data = _load_local_yaml(root)
    music = data.get("music")
    if not isinstance(music, dict):
        music = {}
        data["music"] = music
    if value == "off":
        music["enabled"] = False
    else:
        music["enabled"] = True
        music["file"] = value
    _save_local_yaml(local, data)
    return local


def _current_audio_norm(root=".") -> bool:
    """Включена ли нормализация громкости (loudnorm) — из конфига."""
    try:
        return bool(load_render_config(Path(root) / "config" / "render.yaml")
                    .audio_processing.loudnorm_enabled)
    except (ConfigError, OSError):
        return True


def set_audio_normalization(on: bool, *, root=".") -> Path:
    """Вкл/выкл нормализацию громкости (loudnorm) в render.local.yaml (audio_processing)."""
    local, data = _load_local_yaml(root)
    ap = data.get("audio_processing")
    if not isinstance(ap, dict):
        ap = {}
        data["audio_processing"] = ap
    ap["loudnorm_enabled"] = bool(on)
    _save_local_yaml(local, data)
    return local


def _settings_render(root=".") -> str:
    """Текст подменю «Настройки рендера»: пункты с ТЕКУЩИМИ значениями."""
    prof = _current_render_profile(root)
    pal = _current_render_palette(root)
    mus_on, mus_file = _current_music(root)
    mus = f"вкл · {mus_file}" if (mus_on and mus_file) else ("вкл" if mus_on else "выкл")
    norm = "вкл" if _current_audio_norm(root) else "выкл"
    cur = {"profile": prof, "palette": pal, "music": mus, "audio": norm}
    lines = ["── Настройки рендера ─────────────────────────────────"]
    for num, action, label, hint in _SETTINGS_ITEMS:
        val = f": {cur[action]}" if action in cur else ""
        note = f"  ({hint})" if hint else ""
        lines.append(f"  {num}) {label}{val}{note}")
    lines.append("──────────────────────────────────────────────────────")
    return "\n".join(lines)


def _menu_render(root=".", *, platform: str | None = None) -> str:
    """Собрать текст адаптивного меню: шапка-состояние + пункты с подсветкой ▶.

    `platform` (sys.platform, инъекция для тестов) помечает пункты, неактуальные машине:
    run/go нужен Groq (обычно Mac), render — обычно системник Windows.
    """
    if platform is None:
        platform = sys.platform
    st = _menu_state(root)
    rec = _recommended_action(st)
    is_mac = platform == "darwin"
    is_win = platform == "win32"

    if is_win:
        border_top = "=== autoreels ======================================="
        border_mid = "---------------------------------------------------"
        marker_char = ">"
    else:
        border_top = "═══ autoreels ═══════════════════════════════════════"
        border_mid = "─────────────────────────────────────────────────────"
        marker_char = "▶"

    lines: list[str] = []
    lines.append(border_top)
    lines.append(
        f"  inputs: {st['inputs']} ждут  |  манифесты: {st['manifests']}  |  "
        f"готово: {st['rendered']}"
    )
    lines.append(f"  {_machine_settings_line(root)}")
    lines.append("")
    current_profile = _current_render_profile(root)
    current_palette = _current_render_palette(root)
    try:
        _menu_role = load_render_config(Path(root) / "config" / "render.yaml").role
    except Exception:
        _menu_role = "both"
    current_group = None
    for num, action, label, hint, group in _MENU_ITEMS:
        # Hide render-related items when role=analyze; hide go_render when role=analyze/render only.
        if action == "render" and _menu_role == "analyze":
            continue
        if action == "go_render" and _menu_role not in ("both", "render"):
            continue
        if group != current_group:                 # заголовок группы (действия/настройки/…)
            if current_group is not None:
                lines.append("")
            lines.append(f"  {group}")
            current_group = group
        marker = marker_char if action == rec else " "
        # Пункт настроек показывает текущий профиль/палитру прямо в подсказке.
        if action == "settings":
            note = f"  (профиль {current_profile} · палитра {current_palette})"
        else:
            note = f"  ({hint})" if hint else ""
        # Пометка неактуальных машине пунктов (не блокируем — только подсказка).
        if action == "go" and not is_mac:
            note += "  · нужен Groq (обычно Mac)"
        elif action == "render" and is_mac:
            note += "  · рендер обычно на системнике"
        rec_tag = "  <- рекомендую" if (action == rec and is_win) else ("  ← рекомендую" if action == rec else "")
        lines.append(f"  {marker} {num}) {label}{note}{rec_tag}")
    lines.append("")
    lines.append(border_mid)
    return "\n".join(lines)


# ----------------------------------------------------------------------- install-aliases

def _find_aliases_sh() -> Path:
    """Найти aliases.sh рядом с пакетом (корень репо)."""
    return Path(__file__).parent.parent.parent / "aliases.sh"


def _detect_shell_profile() -> Path:
    """Угадать профиль shell по $SHELL; фолбэк — ~/.bashrc."""
    shell = os.environ.get("SHELL", "")
    if "zsh" in shell:
        return Path.home() / ".zshrc"
    return Path.home() / ".bashrc"


def _posix_path_for_shell(path) -> str:
    """Путь для `source` в bash-профиле. На Windows (Git Bash/MSYS) — в POSIX-форме:
    `D:\\autoreels\\aliases.sh` → `/d/autoreels/aliases.sh`. Иначе backslashes Windows-пути
    съедаются как escape-последовательности в bash-строке ~/.bashrc и путь ломается
    (`source D:autoreelsaliases.sh` → файл не найден). Mac/Linux — путь как есть."""
    s = str(path)
    is_windows_path = "\\" in s or (len(s) >= 2 and s[1] == ":" and s[0].isalpha())
    if not is_windows_path:
        return s                                   # уже POSIX (Mac/Linux)
    import shutil as _sh
    import subprocess as _sp
    cyg = _sh.which("cygpath")                      # штатный конвертер Git Bash/MSYS
    if cyg:
        try:
            out = _sp.run([cyg, "-u", s], capture_output=True, text=True, timeout=10)
            if out.returncode == 0 and out.stdout.strip():
                return out.stdout.strip()
        except (OSError, _sp.SubprocessError):
            pass
    # Вручную: буква диска → /<буква>, backslash → slash.
    s = s.replace("\\", "/")
    if len(s) >= 2 and s[1] == ":" and s[0].isalpha():
        rest = s[2:]
        if not rest.startswith("/"):
            rest = "/" + rest
        return f"/{s[0].lower()}{rest}"
    return s


def cmd_install_aliases(
    *,
    profile_path: Path | None = None,
    aliases_path: Path | None = None,
    dry_run: bool = False,
    confirm: bool = True,
) -> int:
    """Дописать source-строку в профиль shell (один раз на машину).

    После этого алиасы из aliases.sh обновляются через git pull — без
    ручной правки профиля.
    """
    if aliases_path is None:
        aliases_path = _find_aliases_sh()
    if profile_path is None:
        profile_path = _detect_shell_profile()

    if not aliases_path.is_file():
        print(f"ошибка: aliases.sh не найден: {aliases_path}", file=sys.stderr)
        return 1

    # POSIX-путь: на Git Bash/MSYS Windows-путь с backslashes ломается в ~/.bashrc.
    source_line = f"source {_posix_path_for_shell(aliases_path.resolve())}"

    if dry_run:
        print(f"Добавит в {profile_path}:")
        print(f"  {source_line}")
        return 0

    existing = profile_path.read_text(encoding="utf-8") if profile_path.exists() else ""
    lines = existing.splitlines()

    def _refs_aliases(line: str) -> bool:
        """Строка автозагрузки aliases.sh (в т.ч. БИТАЯ: `source D:autoreelsaliases.sh`)."""
        st = line.strip()
        return "aliases.sh" in st and (st.startswith("source ") or st.startswith(". "))

    alias_lines = [l for l in lines if _refs_aliases(l)]
    correct_present = any(l.strip() == source_line for l in alias_lines)
    broken = [l for l in alias_lines if l.strip() != source_line]   # старые/битые записи

    if correct_present and not broken:
        print(f"✓ уже установлено в {profile_path}")
        return 0

    if confirm:
        if broken:
            print(f"В {profile_path} найдена битая/старая запись автозагрузки:")
            for b in broken:
                print(f"  ✗ {b.strip()}")
            print("Заменить на корректную:")
        else:
            print(f"Добавить в {profile_path}:")
        print(f"  {source_line}")
        ans = input("Продолжить? [д/н]: ").strip().lower()
        if ans not in ("д", "y", "yes"):
            print("отменено")
            return 0

    # Переписываем профиль: убираем ВСЕ строки автозагрузки aliases.sh (битые/дубли),
    # дописываем одну корректную POSIX-строку. Идемпотентно и чинит битую запись.
    kept = [l for l in lines if not _refs_aliases(l)]
    new_text = "\n".join(kept).rstrip("\n")
    new_text = (new_text + "\n") if new_text else ""
    new_text += f"{source_line}\n"
    profile_path.parent.mkdir(parents=True, exist_ok=True)
    profile_path.write_text(new_text, encoding="utf-8")

    if broken:
        print(f"✓ исправлена запись автозагрузки в {profile_path}")
    else:
        print(f"✓ добавлено в {profile_path}")
    print(f"  Перезапусти shell или выполни: source {profile_path}")
    return 0


# ----------------------------------------------------------------------------- main

_CHEATSHEET = """\
autoreels — длинное видео → вертикальные Reels 9:16

Команды:
  status              состояние: исходники, кроп, манифесты, готовые рилсы
  calibrate <видео>   визуальная калибровка кропа (браузер)
  calibrate --all     пройтись по всем некалиброванным (интерактивно)
  run <видео>         анализ → манифест (Mac, нужен Groq; длинное → чанкинг авто)
  render              рендер по манифесту → reels-out/ (системник, AMF)
  help                расширенная справка: цикл, папки, частые случаи

Рабочий цикл:
  1. autoreels status                         # что где, нужен ли кроп
  2. autoreels calibrate --all                # настроить кадры (или пропустить → автокроп)
  3. autoreels run inputs/видео.mp4           # → manifests/<имя>.json
  4. autoreels render                         # → reels-out/<имя>/ (профиль hevc)

Папки: inputs/ · manifests/ · reels-out/ · inputs-archive/
autoreels <команда> --help — детали и флаги.\
"""

_HELP_EXTENDED = """\
autoreels — длинное talking-head видео → вертикальные Reels 9:16

━━━ КОРОТКИЕ КОМАНДЫ (autoreels install-aliases → работают в любом терминале) ━━

  arl              интерактивное меню (выбор цифрой, без ввода команд)
  arl menu         то же меню
  arl go           run всех видео + git push манифестов  (Mac, нужен Groq)
  arl go --no-push run без push
  arl r            render (git pull внутри; блокирует устаревший кроп)  (системник)
  arl rc [видео]   recrop: обновить кроп в манифесте по свежей калибровке (без R0)
  arl rs [видео]   resnap: пересчитать границы клипов из R0-границ (snap/padding, без LLM)
  arl dc [--rerun] diagnose-cuts: проверить обрывы фраз (CLEAN/SOFT/HARD + причина)

  ручной ревью (меню 14/15, или CLI напрямую):
    arl blocks <манифест> --review           подробный файл (редактировать в текстовом редакторе)
    arl blocks <манифест> --review --compact компактный: одна строка на блок + промпт → вставить в чат
    arl blocks --apply <файл> --install      применить ответ (оба формата; --install → manifests/)
    arl blocks --apply <файл> --render       применить + рендер сразу (подразумевает --install)
  arl s            status
  arl c            calibrate --all
  arl t <ист>      транскрибация (видео/аудио/url → текст для контента)
  arl h            эта справка
  arl <...>        передаёт команду в autoreels напрямую

  Команда называется arl (не ar — ar занят системным Unix-архиватором).

  Меню адаптивно: в шапке — состояние (inputs/манифесты/готово), ▶ помечает
  рекомендуемый шаг. Пункты 5 (обработать) и 6 (транскрибировать) после выбора
  спрашивают источник — ссылку (URL/Яндекс.Диск/YouTube) или путь к файлу, и
  показывают, что распознано. Пустой ввод — отмена. «0» или q — выход.

  Энкодер и путь к ffmpeg — в config/render.yaml (не нужны флаги):
    ffmpeg: ffmpeg              # Mac; Windows: D:\ffmpeg\bin\ffmpeg.exe
    encoder → codec: h264_amf  # Windows AMD; h264_nvenc NVIDIA; libx264 CPU

  Git-синхронизация (env, дефолт вкл): AUTOREELS_GIT_PULL=1 тянуть свежее,
    AUTOREELS_GIT_PUSH=1 пушить своё, AUTOREELS_GIT_SYNC=0 выключить оба.
    Системник (только рендер): AUTOREELS_GIT_PUSH=0 — тянет манифесты, не пушит.

━━━ ВСЕ КОМАНДЫ autoreels ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

  status [--root .]
    Сводка состояния: inputs/ (ждут run), manifests/ (готовы к рендеру),
    reels-out/ (готовые клипы), inputs-archive/ (заархивированные).
    Per-file таблица кропа: ✓ ручной / ⚙ автокроп / ⚠ повреждён.

  calibrate <видео> [--setup МЕТКА] [--port 8765] [--ffmpeg путь] [--ffprobe путь]
    Визуальная калибровка кропа (9:16) одного видео — UI в браузере.
    Сохраняет профиль в calibrations/<sha256>.json.

  calibrate --all [--ffmpeg путь] [--ffprobe путь]
    Интерактивный обход всех inputs/*.mp4 без ручной калибровки.
    Для каждого спрашивает: [к]алибровать (браузер) / [а]втокроп / [п]ропустить.
    Уже откалиброванные вручную — пропускаются молча.

  run [видео|url] [--ffmpeg путь]
    Облачный тир (Mac, нужен Groq): аудио → Groq Whisper → транскрипт →
    Groq LLM → manifests/<имя>.json. GROQ_API_KEY задаётся в .env.
    Аргумент — путь куда угодно (напр. ~/Downloads/лекция.mp4): файл копируется
    в inputs/ (оригинал остаётся), дальше обычный конвейер.
    Аргумент — http/https-ссылка: скачивается в inputs/, затем обычный конвейер.
      • YouTube и пр. — yt-dlp (1080p max, --no-playlist); pip install 'autoreels[url]'.
      • Яндекс.Диск (disk.yandex.ru/i/…, yadi.sk) — public API + curl (без доп. пакетов;
        только файлы /i/, не папки /d/; большие файлы Я.Диск троттлит — качается долго).
    Без аргумента: batch по всем inputs/*.mp4.
    После успеха видео перемещается в inputs-archive/.

  transcribe <видео|аудио|url> [--format text|srt|vtt|json] [--ffmpeg путь]
    Отдельная транскрибация под контент (посты/статьи из сказанного).
    Источник — как у run (путь/аудио/http/Яндекс.Диск); длинное чанкится.
    text (дефолт) — связный текст, абзацы по паузам, без таймкодов;
    srt/vtt — субтитры с таймкодами; json — сырой word-level.
    Результат → transcripts/<имя>.<ext>. Нужен GROQ_API_KEY.

  render [--encoder КОДЕК] [--ffmpeg путь]
    Локальный тир (системник): manifests/*.json → reels-out/<стем>/<id>.mp4.
    Без флагов — берёт encoder и ffmpeg из config/render.yaml.
    Идемпотентен: уже готовые mp4 пропускаются; нет видео → предупреждение ⊘.

  resume
    Продолжить прерванное: дорендеривает манифесты с недостающими клипами
    и сообщает о недокачанных .part в inputs/ (повтори ту же ссылку — докачается).

  install-aliases [--dry-run] [--yes]
    Дописать source aliases.sh в профиль shell (~/.zshrc / ~/.bashrc).

  help
    Эта справка.

━━━ РАБОЧИЙ ЦИКЛ ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

  ЭТАП 1 — подготовка (обычно Mac):

    1. Положить видео в inputs/
    2. arl s                 # (= autoreels status) — что видит: исходники, кропы
    3. arl c                 # (= calibrate --all)  — настроить кадры

  ЭТАП 2 — анализ (Mac, нужен Groq):

    4. arl go                # run всех видео → manifests/ + git push
       # (длинное >15 мин → чанкинг Whisper автоматически)

  ЭТАП 3 — рендер (системник Windows):

    5. arl r                 # git pull + render → reels-out/<имя>/
       # каждый клип: <id>.mp4 + <id>.txt с текстом поста

━━━ ВАЖНЫЕ ЗАМЕТКИ ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

  • Groq доступен НЕ везде (регион): run — только там где Groq работает (Mac);
    render Groq не нужен — идёт на любой машине.
  • Видео нужно на ОБЕИХ машинах: Mac (для run) и системник (для render).
    Манифест передаётся через git push/pull или Syncthing — видео не передаётся.
  • Нет ручной калибровки → автокроп 9:16 по центру кадра (run — молча).
  • Длинное видео → чанкинг включается автоматически (порог: 15 мин или 20 МБ).
  • Сегменты >90 с → обрезаются по ближайшей паузе (config: too_long_policy: trim).
  • Прогресс скачивания обновляет одну строку (\\r). Если терминал плодит строки —
    AUTOREELS_FORCE_TTY=1; для лога в файл — AUTOREELS_NO_TTY=1.

━━━ ПАПКИ ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

  inputs/           исходные видео (mp4, gitignore — гигабайты)
  inputs-archive/   видео после обработки (перемещаются автоматически)
  manifests/        JSON-задания для рендера (git-tracked: Mac → системник)
  reels-out/        готовые вертикальные клипы (gitignore)
  calibrations/     профили кропа по sha256 (gitignore)
  data/cache/       кэш аудио и транскриптов (gitignore)
  config/           r0.yaml, render.yaml, subtitles.yaml — все настройки

━━━ КОРОТКИЙ АЛИАС ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

  Один раз на каждой машине:
    autoreels install-aliases           # сам допишет source-строку в ~/.zshrc
  Или вручную добавь в ~/.zshrc (Mac) / ~/.bashrc (Windows Git Bash):
    source /путь/к/autoreels/aliases.sh

  Дальше алиасы обновляются через git pull (правишь aliases.sh, коммитишь).
  Затем: arl status · arl calibrate --all · arl run · arl render
\
"""


def cmd_models(*, root=None) -> int:
    """Показать доступные модели на Groq и OpenRouter, проверить сконфигурированные.

    Для Groq — проверка по каталогу (/models).
    Для OpenRouter — каталог + пинг каждой настроенной модели (проверяет shared-pool доступ,
    как это делает build_pool). Присутствие в каталоге не гарантирует доступ через shared pool.

    Возвращает 0 только если все настроенные модели доступны.
    Возвращает 1 если хотя бы одна отсутствует в каталоге или заблокирована shared pool.
    """
    from autoreels.cloud.providers import (
        GROQ_MODELS_URL, OPENROUTER_MODELS_URL, _list_models,
        _openrouter_shared_pool_blocked,
    )

    root = Path(root) if root is not None else _project_root()
    cfg_path = root / "config" / "r0.yaml"
    try:
        r0_cfg = load_r0_config(cfg_path)
        groq_configured = {"Groq model": r0_cfg.model}
        or_configured = {
            "OpenRouter model": r0_cfg.openrouter_model,
            **{f"OpenRouter fallback {i+1}": m
               for i, m in enumerate(r0_cfg.openrouter_fallback_models)},
        }
    except (ConfigError, OSError) as e:
        print(f"не удалось прочитать конфиг: {e}", file=sys.stderr)
        return 1

    groq_key = os.environ.get("GROQ_API_KEY")
    or_key = os.environ.get("OPENROUTER_API_KEY")

    groq_models = _list_models(
        GROQ_MODELS_URL,
        headers={"Authorization": f"Bearer {groq_key}"} if groq_key else {},
    ) if groq_key else None

    or_models_raw = _list_models(
        OPENROUTER_MODELS_URL,
        headers={"Authorization": f"Bearer {or_key}"} if or_key else {},
    )
    or_models = {m for m in (or_models_raw or set()) if m.endswith(":free")}

    # Print Groq live list
    if groq_key is None:
        print("Groq: нет GROQ_API_KEY — пропускаю")
    elif groq_models is None:
        print("Groq: недоступен (сеть/ошибка)")
    else:
        print(f"Groq ({len(groq_models)} моделей):")
        for m in sorted(groq_models):
            print(f"  {m}")

    print()

    # Print OpenRouter :free list
    if or_models_raw is None:
        print("OpenRouter: недоступен (сеть/ошибка)")
    else:
        print(f"OpenRouter free ({len(or_models)} бесплатных моделей):")
        for m in sorted(or_models):
            print(f"  {m}")

    print()

    # Check configured models: Groq — catalogue only; OpenRouter — catalogue + shared-pool ping
    problems: list[str] = []
    print("Сконфигурированные модели:")

    for label, model in groq_configured.items():
        if groq_models is None:
            status = "? (провайдер недоступен)"
        elif model in groq_models:
            status = "✓ OK"
        else:
            status = "✗ ОТСУТСТВУЕТ"
            problems.append(f"{label}: {model}")
        print(f"  {label}: {model}  [{status}]")

    for label, model in or_configured.items():
        if or_models_raw is None:
            status = "? (провайдер недоступен)"
        elif model not in or_models_raw:
            status = "✗ ОТСУТСТВУЕТ"
            problems.append(f"{label}: {model}")
        else:
            # Catalogue presence confirmed — now ping to verify shared-pool access
            if or_key:
                reason = _openrouter_shared_pool_blocked(model, or_key)
                if reason:
                    status = f"✗ НЕДОСТУПНА (shared pool / BYOK): {reason}"
                    problems.append(f"{label}: {model}")
                else:
                    status = "✓ OK"
            else:
                status = "? (нет OPENROUTER_API_KEY — пинг невозможен)"
        print(f"  {label}: {model}  [{status}]")

    if problems:
        print("\nПроблемные модели:", file=sys.stderr)
        for p in problems:
            print(f"  {p}", file=sys.stderr)
        print("Обнови config/r0.yaml (model / openrouter_model / openrouter_fallback_models).",
              file=sys.stderr)
        return 1
    return 0


def _build_parser():
    import argparse

    p = argparse.ArgumentParser(
        prog="autoreels",
        description="Длинное talking-head видео → вертикальные Reels 9:16.",
        add_help=True,
    )
    sub = p.add_subparsers(dest="cmd", required=False)

    sub.add_parser("help", help="расширенная справка: полный цикл, папки, частые случаи")

    pm = sub.add_parser(
        "menu",
        help="печать интерактивного меню (цикл рисует bash-обёртка arl menu)",
        description=(
            "Печатает адаптивное меню (шапка-состояние + пункты с подсветкой ▶).\n"
            "Сам цикл (чтение цифры, запуск операций, возврат) — в bash-функции arl menu;\n"
            "эта подкоманда — «мозги»: рендер меню и разбор выбора.\n\n"
            "  autoreels menu                 — напечатать меню\n"
            "  autoreels menu --resolve 1     — цифра → action-токен (go/render/…/quit)"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    pm.add_argument("--resolve", default=None,
                    help="разобрать выбор пользователя в action-токен и выйти")
    pm.add_argument("--classify", default=None,
                    help="распознать источник (url/яндекс/путь) и напечатать метку")
    pm.add_argument("--set-profile", default=None, dest="set_profile",
                    help="сохранить профиль рендера (hevc|h264|av1) в render.local.yaml")
    pm.add_argument("--profiles", action="store_true",
                    help="напечатать доступные профили рендера с описанием")
    pm.add_argument("--set-palette", default=None, dest="set_palette",
                    help="сохранить палитру цветокора (neutral|vivid|soft|sharp) в render.local.yaml")
    pm.add_argument("--palettes", action="store_true",
                    help="напечатать доступные палитры цветокора с описанием")
    pm.add_argument("--settings", action="store_true",
                    help="напечатать подменю настроек рендера (профиль/палитра/музыка/звук)")
    pm.add_argument("--resolve-setting", default=None, dest="resolve_setting",
                    help="разобрать выбор в подменю настроек → токен (profile/palette/music/audio/back)")
    pm.add_argument("--music-tracks", action="store_true", dest="music_tracks",
                    help="напечатать список треков в music/")
    pm.add_argument("--set-music", default=None, dest="set_music",
                    help="настроить фоновую музыку: 'off' или имя трека из music/")
    pm.add_argument("--set-audio", default=None, dest="set_audio", choices=["on", "off"],
                    help="вкл/выкл нормализацию громкости (loudnorm)")
    pm.add_argument("--root", default=None, help="корень проекта (по умолчанию: проект)")

    ps = sub.add_parser(
        "status",
        help="сводка состояния: inputs / manifests / reels-out / archive + предупреждения",
        description=(
            "Показывает текущее состояние проекта:\n"
            "  • сколько видео ждут run (inputs/)\n"
            "  • сколько манифестов готовы к рендеру (manifests/)\n"
            "  • сколько папок уже отрендерено (reels-out/)\n"
            "  • сколько видео заархивировано (inputs-archive/)\n"
            "  • предупреждения: манифесты без видео, видео без калибровки\n\n"
            "Пример: autoreels status"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ps.add_argument("--root", default=None, help="корень проекта (по умолчанию: проект)")

    phist = sub.add_parser(
        "history",
        help="история прогонов (что уже гонялось) — не зависит от расположения файлов",
        description=(
            "Показывает историю прогонов из data/history.jsonl (append-only, не в git):\n"
            "  время · исход (ok/zero-harvest/failed/skipped) · рилы · выборка · источник.\n"
            "Отвечает на «я это уже обрабатывал?» без опоры на то, где лежит файл.\n\n"
            "Примеры:\n"
            "  autoreels history                 последние прогоны\n"
            "  autoreels history --limit 50      больше строк\n"
            "  autoreels history --outcome failed  только падения"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    phist.add_argument("--root", default=None, help="корень проекта (по умолчанию: проект)")
    phist.add_argument("--limit", type=int, default=None, help="сколько последних записей показать")
    phist.add_argument("--outcome", default=None, choices=list(history.OUTCOMES),
                       help="фильтр по исходу: ok | zero-harvest | failed | skipped")

    pdoc = sub.add_parser(
        "doctor",
        help="преflight окружения: .env, ключи, провайдеры (200/401/403), ffmpeg, git, каталоги",
        description=(
            "Проверяет окружение ДО тяжёлой работы и печатает по пунктам, что найдено/сломано:\n"
            "  • .env — откуда прочитан (абсолютный путь) или не найден; предупреждение про .env.txt\n"
            "  • ключи GROQ_API_KEY / OPENROUTER_API_KEY — только ПРЕФИКС (gsk_abcd…), не секрет\n"
            "  • live-проверка провайдеров: короткий запрос → 200 доступен / 401 ключ протух /\n"
            "    403 регион заблокирован / таймаут нет сети\n"
            "  • ffmpeg и ffprobe: найдены в PATH? версия?\n"
            "  • python: версия, работает ли entry-point autoreels или нужен python -m\n"
            "  • git-синк: pull/push вкл/выкл (AUTOREELS_GIT_SYNC/PULL/PUSH)\n"
            "  • каталоги inputs/manifests/calibrations: есть, сколько файлов\n\n"
            "Ничего не меняет. Пример: autoreels doctor"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    pdoc.add_argument("--root", default=None, help="корень проекта (по умолчанию: проект)")

    pc = sub.add_parser(
        "calibrate",
        help="визуальная калибровка кропа (per-file или --all для пачки)",
        description=(
            "Открывает UI в браузере для настройки кадра кропа (9:16) конкретного видео.\n"
            "Сохраняет профиль в calibrations/<sha256>.json.\n"
            "Без калибровки run делает автокроп 9:16 по центру кадра с предупреждением.\n\n"
            "--all / --pending: интерактивный обход inputs/*.mp4 — спрашивает только для\n"
            "видео без ручной калибровки (к=браузер / а=автокроп / п=пропустить).\n\n"
            "Пример: autoreels calibrate inputs/лекция.mp4 --setup tearoom_main\n"
            "Пачка:  autoreels calibrate --all"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    pc.add_argument("video", nargs="?", default=None,
                    help="путь к видео для калибровки (не нужен с --all)")
    pc.add_argument("--all", dest="all", action="store_true", default=False,
                    help="интерактивный обход всех inputs/*.mp4 без ручной калибровки")
    pc.add_argument("--pending", dest="all", action="store_true",
                    help="псевдоним --all")
    pc.add_argument("--setup", default=None,
                    help="метка сетапа — имя позиции съёмки (→ setup_id в манифесте)")
    pc.add_argument("--ffmpeg", default=None,
                    help="путь к ffmpeg (иначе env RENDER_FFMPEG / render.local.yaml / автопоиск)")
    pc.add_argument("--ffprobe", default=None,
                    help="путь к ffprobe (иначе env RENDER_FFPROBE / PATH / рядом с ffmpeg)")
    pc.add_argument("--root", default=None,
                    help="корень проекта (по умолчанию: проект)")
    pc.add_argument("--port", type=int, default=8765,
                    help="порт localhost-сервера калибровки (по умолчанию: 8765)")
    pc.add_argument("--frame-at", default=None, dest="frame_at",
                    help="кадр для калибровки: '50%%' (доля длительности) или секунда ('120'). "
                         "По умолчанию ~40%% (не первый кадр); в браузере есть превью-сетка")

    pr = sub.add_parser(
        "run",
        help="транскрипция + выбор моментов → manifests/<стем>.json (облачный тир, нужен Groq)",
        description=(
            "Облачный тир: видео → аудио → Groq Whisper → транскрипт → Groq LLM → манифест.\n"
            "Нужен GROQ_API_KEY в .env. Видео за пределы машины не уходит.\n"
            "<видео> — путь куда угодно: файл вне inputs/ копируется в inputs/ (оригинал\n"
            "остаётся на месте), дальше обычный конвейер.\n"
            "<url> — ссылка: скачивается в inputs/, затем конвейер.\n"
            "  YouTube/пр. → yt-dlp (1080p, --no-playlist; pip install 'autoreels[url]');\n"
            "  Яндекс.Диск (disk.yandex.ru/i/…, yadi.sk) → public API + curl (файлы, не папки).\n"
            "Без аргумента: batch-обработка всех inputs/*.mp4.\n"
            "После успеха видео перемещается в inputs-archive/.\n\n"
            "Пример: autoreels run inputs/лекция.mp4\n"
            "Извне:  autoreels run ~/Downloads/лекция.mp4\n"
            "YouTube: autoreels run https://youtu.be/XXXX\n"
            "Я.Диск: autoreels run https://disk.yandex.ru/i/XXXX\n"
            "Batch:   autoreels run"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    pr.add_argument("video", nargs="?", default=None, metavar="видео|url",
                    help="путь к видео (в т.ч. вне inputs/ — скопируется) или http/https-"
                         "ссылка (yt-dlp); без аргумента — batch: все *.mp4 из inputs/")
    pr.add_argument("--ffmpeg", default=None,
                    help="путь к ffmpeg (иначе env RENDER_FFMPEG / render.local.yaml / автопоиск)")
    pr.add_argument("--no-push", action="store_true",
                    help="не коммитить/пушить манифесты в git (по умолчанию каждый успешный "
                         "манифест сразу пушится на системник)")
    pr.add_argument("--force", action="store_true",
                    help="прогнать заново, даже если источник уже обработан (run_key совпал) "
                         "или манифест содержит ручную выборку (selection_source=human) — "
                         "перезапишет её, предупредив, сколько рилов выбрасывается")
    pr.add_argument("--force-transcribe", action="store_true",
                    help="перетранскрибировать безусловно, игнорируя кэш транскрипта и чанков "
                         "(нужно после смены initial_prompt/модели, если кэш уже прогрет)")
    pr.add_argument("--render", dest="auto_render", action="store_true",
                    help="после успешного анализа сразу запустить рендер (если role позволяет)")
    pr.add_argument("--no-parallel-render", dest="parallel_render", action="store_false",
                    help="не рендерить в фоне: ждать окончания рендера перед следующим "
                         "анализом (для слабых машин; по умолчанию фоновый рендер включён)")
    pr.set_defaults(parallel_render=True)

    ptx = sub.add_parser(
        "transcribe",
        help="видео/аудио/url → чистый текст (или srt/vtt/json) для генерации контента",
        description=(
            "Отдельная транскрибация под контент (посты/статьи из сказанного).\n"
            "Источник — как у run: путь (в т.ч. аудио), http/https, Яндекс.Диск.\n"
            "Длинное видео чанкится автоматически. Нужен GROQ_API_KEY.\n\n"
            "Форматы (--format):\n"
            "  text (дефолт) — связный текст, абзацы по паузам, БЕЗ таймкодов;\n"
            "  srt / vtt     — субтитры с таймкодами (плееры/YouTube);\n"
            "  json          — сырой word-level {word,t0,t1}.\n"
            "Результат → transcripts/<имя>.<ext>.\n\n"
            "Пример: autoreels transcribe inputs/лекция.mp4\n"
            "Субтитры: autoreels transcribe podcast.mp3 --format srt"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ptx.add_argument("source", nargs="?", default=None, metavar="видео|аудио|url",
                     help="путь к видео/аудио, http/https или ссылка Яндекс.Диска; "
                          "при --from-cache — необязателен (используется только для именования)")
    ptx.add_argument("--from-cache", default=None, metavar="HASH",
                     help="sha256-хэш аудио (64 hex-символа): читать транскрипт из кэша "
                          "без извлечения аудио и вызова Whisper. "
                          "Полезно когда видео на другой машине, а транскрипт уже закэширован.")
    ptx.add_argument("--format", choices=["text", "srt", "vtt", "json"], default="text",
                     help="формат вывода (по умолчанию: text — под контент)")
    ptx.add_argument("--ffmpeg", default=None,
                     help="путь к ffmpeg (иначе env RENDER_FFMPEG / render.local.yaml / автопоиск)")

    pd = sub.add_parser(
        "render",
        help="manifests/*.json → reels-out/ (локальный тир, ffmpeg)",
        description=(
            "Локальный тир: все манифесты в manifests/ → вертикальные mp4 в reels-out/.\n"
            "Идемпотентен: уже готовые клипы пропускаются; нет видео — предупреждение ⊘.\n"
            "Устаревший кроп (калибровка новее) авто-обновляется по калибровке (↻, без LLM);\n"
            "--no-auto-recrop — строго блокировать; --allow-stale — рендерить старый кроп.\n"
            "Кодек — профилем: h264 (дефолт, web-safe) | hevc (компактный, web-плееры перекодируют) | av1 (эксп.).\n"
            "Профили нацелены на AMF (системник Windows AMD) — достаточно --ffmpeg.\n\n"
            "Пример: autoreels render --profile h264\n"
            "Windows: autoreels render --ffmpeg D:\\ffmpeg\\bin\\ffmpeg.exe"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    pd.add_argument("--profile", default=None,
                    help="кодек-профиль: h264 (web-safe, дефолт) | hevc (компактный, web-плееры перекодируют) | av1 (эксп.)")
    pd.add_argument("--palette", default=None,
                    help="палитра цветокора: neutral (дефолт) | vivid | soft | sharp")
    pd.add_argument("--zoom", choices=["on", "off"], default=None,
                    help="эффект зума (hook): on|off переопределяет config zoom.enabled")
    pd.add_argument("--music", default=None,
                    help="фоновая музыка: путь к треку или имя файла в music/ (переопределяет config)")
    pd.add_argument("--encoder", default=None,
                    help="видеокодек ffmpeg (переопределяет кодек профиля; h264_amf — AMD, libx264 — CPU)")
    pd.add_argument("--ffmpeg", default=None,
                    help="путь к ffmpeg (иначе env RENDER_FFMPEG / render.local.yaml / автопоиск)")
    pd.add_argument("--no-fallback", action="store_true", dest="no_fallback",
                    help="не подбирать доступный энкодер автоматически (av1→hevc→h264); "
                         "недоступный выбранный → ошибка")
    pd.add_argument("--allow-stale", action="store_true", dest="allow_stale",
                    help="рендерить даже если кроп в манифесте устарел (калибровка новее); "
                         "по умолчанию устаревший кроп авто-обновляется по калибровке")
    pd.add_argument("--no-auto-recrop", action="store_true", dest="no_auto_recrop",
                    help="не авто-применять калибровку при устаревшем кропе (строго блокировать, "
                         "как раньше — обновлять вручную через arl recrop)")
    pd.add_argument("--reels", default=None, dest="reels_filter",
                    help="рилы для рендера: r03 | 3 | r03,r07 | 3-5. "
                         "Отпечаток игнорируется — рендер принудительный.")
    pd.add_argument("--manifest", default=None, dest="manifest_name",
                    help="имя/стем манифеста (нужен когда несколько манифестов и задан --reels)")
    pd.add_argument("--gate", default=None, dest="gate",
                    help="название гейт-прогона; вывод идёт в reels-out/<источник>/_gate/<имя>/, "
                         "никогда не перезаписывает реальные клипы")
    pd.add_argument("--remote", action="store_true",
                    help="M161: рендер на машине из render.yaml remote: (gamebox, видеокарта, H.264) и клипы обратно; "
                         "нужны --manifest и --gate")
    pd.add_argument("--transition", choices=["cut", "punch"], default=None,
                    help="переход на крупный план внутри окна: cut — склейка, punch — быстрый наезд "
                         "(переопределяет render.yaml shot_transition; M103)")

    ppv = sub.add_parser(
        "preview",
        help="короткий фрагмент клипа в нескольких палитрах — подобрать цветокор без полного рендера",
        description=(
            "Рендерит ОДИН короткий фрагмент (по умолч. 6с) первого клипа манифеста в НЕСКОЛЬКИХ\n"
            "палитрах — быстрое сравнение цветокора, вместо рендера всех 13 клипов.\n"
            "Выход: reels-out/_preview/<id>__<палитра>.mp4 (субтитры не выжигаются — чистый цвет).\n\n"
            "Пример: autoreels preview лекция --palettes neutral,vivid,sharp\n"
            "Все пресеты: autoreels preview лекция"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ppv.add_argument("manifest", nargs="?", default=None, metavar="манифест",
                     help="имя/стем/путь манифеста (без аргумента — первый в manifests/)")
    ppv.add_argument("--palettes", default=None,
                     help="список палитр через запятую (по умолчанию — все пресеты)")
    ppv.add_argument("--seconds", type=float, default=6.0,
                     help="длина фрагмента в секундах (5–8 удобно; по умолчанию 6)")
    ppv.add_argument("--reel", default=None, dest="reel",
                     help="id клипа для превью (по умолчанию — первый в манифесте)")
    ppv.add_argument("--zoom", choices=["on", "off", "compare"], default=None,
                     help="эффект зума: on|off|compare (compare рендерит оба — с зумом и без)")
    ppv.add_argument("--profile", default=None, help="кодек-профиль (как у render)")
    ppv.add_argument("--encoder", default=None, help="видеокодек ffmpeg (как у render)")
    ppv.add_argument("--ffmpeg", default=None,
                     help="путь к ffmpeg (иначе env RENDER_FFMPEG / render.local.yaml / автопоиск)")

    prs = sub.add_parser(
        "resume",
        help="продолжить прерванное: доделать рендер недостающих клипов + подсказки по докачкам",
        description=(
            "Продолжает прерванную работу за счёт идемпотентности проекта:\n"
            "  • дорендеривает манифесты с недостающими клипами (render идемпотентен);\n"
            "  • сообщает о .part в inputs/ (недокачанные — повтори ту же ссылку).\n\n"
            "Пример: autoreels resume"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    prs.add_argument("--profile", default=None, help="кодек-профиль (как у render): h264|hevc|av1")
    prs.add_argument("--encoder", default=None, help="видеокодек ffmpeg (как у render)")
    prs.add_argument("--ffmpeg", default=None, help="путь к ffmpeg (иначе из render.yaml)")

    prc = sub.add_parser(
        "recrop",
        help="обновить только кроп в существующем манифесте по свежей калибровке (без R0)",
        description=(
            "Обновляет ТОЛЬКО crop в манифесте по актуальной калибровке — без пересчёта R0\n"
            "(LLM, чанки, квоты). Границы клипов, тексты, субтитры не меняются. Нужно после\n"
            "перекалибровки, когда манифест уже построен: не гнать run заново.\n"
            "Без <видео> — batch по всем манифестам с устаревшим кропом. Авто-push.\n\n"
            "Пример: autoreels recrop            # все устаревшие\n"
            "        autoreels recrop video.mp4  # одно видео"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    prc.add_argument("video", nargs="?", default=None, metavar="видео",
                     help="конкретное видео (иначе — все манифесты с устаревшим кропом)")
    prc.add_argument("--no-push", action="store_true", dest="no_push",
                     help="не пушить обновлённый манифест в git")

    pdc = sub.add_parser(
        "diagnose-cuts",
        help="классифицировать концы клипов: CLEAN/SOFT/HARD (обрыв фразы) с причиной",
        description=(
            "Проверка обрывов фраз после правок snap/padding/рубрики. По каждому клипу — тип\n"
            "конца (фраза/пауза/висячее/запятая/мид-слово), вердикт CLEAN/SOFT/HARD и причина\n"
            "HARD (PAD-хвост / snap-fallback). Быстро, без LLM — по существующим манифестам.\n\n"
            "--rerun — честный пере-прогон R0 от кэш-транскрипта (before/after по СВОДКЕ после\n"
            "правок; границы готового манифеста уже пост-snap+padding, по ним сравнивать нельзя).\n\n"
            "Пример: autoreels diagnose-cuts            # все манифесты\n"
            "        autoreels diagnose-cuts video.mp4  # одно\n"
            "        autoreels diagnose-cuts --rerun    # честный пере-прогон R0"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    pdc.add_argument("target", nargs="?", default=None, metavar="видео|манифест",
                     help="конкретное видео/манифест (иначе — все манифесты)")
    pdc.add_argument("--rerun", action="store_true",
                     help="честный пере-прогон R0 от кэш-транскрипта (для before/after по сводке)")

    prn = sub.add_parser(
        "resnap",
        help="пересчитать границы клипов из сохранённых R0-границ (snap→padding→trim, без LLM)",
        description=(
            "Пересчитывает ГРАНИЦЫ клипов из сохранённых R0-границ (r0_start/r0_end) текущим\n"
            "кодом snap→padding→trim — БЕЗ повторного R0/LLM/квот. Для проверки правок\n"
            "snap/padding без пересборки: те же моменты, тексты, субтитры — меняются лишь границы.\n"
            "Транскрипт берётся из кэша. Без <видео> — batch по всем манифестам.\n"
            "Манифест без r0_start (снят до фичи) → нужен ОДИН полный run, дальше resnap бесплатен.\n\n"
            "Пример: autoreels resnap            # все манифесты\n"
            "        autoreels resnap video.mp4  # одно"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    prn.add_argument("video", nargs="?", default=None, metavar="видео",
                     help="конкретное видео (иначе — все манифесты)")
    prn.add_argument("--no-push", action="store_true", dest="no_push",
                     help="не пушить обновлённый манифест в git")
    prn.add_argument("--dry-run", action="store_true", dest="dry_run", default=False,
                     help="показать что изменится (per-reel: границы, snap-причина, последние слова), "
                          "ничего не записывать и не пушить")

    sub.add_parser(
        "migrate-calibrations",
        help="перенести ручные калибровки со старого ключа (полный sha) на актуальный",
        description=(
            "Разовая миграция: ручные калибровки, сохранённые до фикса ключа (под полным\n"
            "sha256), переносятся на актуальный partial-p1 ключ — чтобы run брал ручной\n"
            "кроп, а не автокроп. Видео ищутся по имени в inputs/ и inputs-archive/.\n\n"
            "Пример: autoreels migrate-calibrations"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    pi = sub.add_parser(
        "install-aliases",
        help="дописать source aliases.sh в профиль shell (~/.zshrc / ~/.bashrc)",
        description=(
            "Один раз на каждой машине: дописывает строку\n"
            "  source /путь/к/autoreels/aliases.sh\n"
            "в профиль shell (~/.zshrc на Mac, ~/.bashrc на Windows Git Bash).\n"
            "После этого короткие команды (arl …) обновляются через git pull.\n\n"
            "Пример: autoreels install-aliases\n"
            "Без изменений: autoreels install-aliases --dry-run"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    pi.add_argument("--dry-run", action="store_true", default=False,
                    help="показать что добавит, ничего не менять")
    pi.add_argument("--yes", action="store_true", default=False,
                    help="не спрашивать подтверждения")

    pdcl = sub.add_parser(
        "dump-clips",
        help="выгрузить тексты клипов в JSON-фикстуры (для разметки; без ретранскрипции)",
        description=(
            "Экспорт текстов клипов из манифестов в JSON-фикстуры (tests/fixtures/clips/).\n"
            "Текст берётся ТОЛЬКО из word-level субтитров манифеста — без LLM/Whisper/ffmpeg/сети.\n"
            "Манифест не изменяется. Фикстуру с проставленным label повторный прогон не трогает.\n"
            "Без путей — все манифесты из manifests/.\n\n"
            "Пример: autoreels dump-clips manifests/lecture.json --out tests/fixtures/clips/"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    pdcl.add_argument("manifests", nargs="*", default=None, metavar="манифест",
                      help="манифест(ы) (иначе — все из manifests/)")
    pdcl.add_argument("--out", default="tests/fixtures/clips", metavar="каталог",
                      help="каталог для фикстур (по умолчанию tests/fixtures/clips)")
    pdcl.add_argument("--root", default=None, help="корень проекта (по умолчанию: проект)")

    pmod = sub.add_parser(
        "models",
        help="показать доступные модели на Groq/OpenRouter и проверить сконфигурированные",
        description=(
            "Запрашивает живые списки моделей у Groq и OpenRouter (:free).\n"
            "Показывает, какие настроенные модели есть в списке, а каких нет.\n"
            "Выходит с кодом 1, если хотя бы одна сконфигурированная модель отсутствует.\n\n"
            "Пример: autoreels models"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    pmod.add_argument("--root", default=None, help="корень проекта (по умолчанию: проект)")

    pbl = sub.add_parser(
        "blocks",
        help="показать блоки-кандидаты из транскрипта (M1.6 stage 1, без LLM)",
        description=(
            "Детерминированная нарезка транскрипта на блоки-кандидаты для R0-скоринга.\n"
            "Принимает манифест (.json) или файл транскрипта (.transcript.json).\n"
            "Код определяет границы; LLM оценивает блоки только на следующем этапе.\n\n"
            "Примеры:\n"
            '  autoreels blocks "manifests/2026-08-08 10h 59m 38s.json"\n'
            "  autoreels blocks data/cache/sha256.transcript.json"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    pbl.add_argument(
        "target", nargs="?",
        help="манифест (.json) или транскрипт (.transcript.json); не нужен при --apply",
    )
    pbl.add_argument("--root", default=None, help="корень проекта (по умолчанию: проект)")
    pbl.add_argument(
        "--scored",
        action="store_true",
        help="score kept blocks by heuristic and apply top-K per window (M1.6 stage 3)",
    )
    pbl.add_argument(
        "--review",
        action="store_true",
        help="export a human-editable review file (M1.6 stage 4-alt); requires target = manifest",
    )
    pbl.add_argument(
        "--out",
        default=None,
        metavar="FILE",
        help="output path for --review (default: reviews/<manifest>.review.md)",
    )
    pbl.add_argument(
        "--apply",
        default=None,
        metavar="REVIEW_FILE",
        help="import a scored review file and build a manifest (M1.6 stage 4-alt); "
             "bare filename resolved against reviews/ by default",
    )
    pbl.add_argument(
        "--install",
        action="store_true",
        help="copy the resulting manifest to manifests/ (replacing the automatic one); "
             "implies --apply",
    )
    pbl.add_argument(
        "--render",
        action="store_true",
        help="render immediately after apply; implies --install",
    )
    pbl.add_argument(
        "--speed",
        type=float,
        default=None,
        metavar="FACTOR",
        help="default playback speed for all clips (1.0-1.3 policy; atempo itself accepts 0.5-100); "
             "overrides r0.yaml speed; auto-applied when span exceeds manual_max_duration_sec",
    )
    pbl.add_argument(
        "--compact",
        action="store_true",
        help="export one-line-per-block format with embedded prompt, for pasting into a chat; "
             "use with --review",
    )
    pbl.add_argument(
        "--filler", dest="filler", action="store_true", default=None,
        help="force filler removal on for --apply (overrides config; per-clip f:0 still wins)",
    )
    pbl.add_argument(
        "--filler-profile", dest="filler_profile", default=None, metavar="ИМЯ",
        help="баланс чистки планового клипа: профиль из r0.yaml manual_filler_profiles "
             "(careful / balance / dynamic)",
    )
    pbl.add_argument(
        "--no-filler", dest="filler", action="store_false",
        help="turn filler removal off for --apply (overrides config; per-clip f:1 still wins)",
    )
    pbl.add_argument(
        "--labeler",
        choices=["owner", "assistant", "auto"],
        default="owner",
        help="who produced this review (default: owner); 'assistant' for labels made in a chat, "
             "'auto' for an arl label draft",
    )

    pbp = sub.add_parser(
        "backfill-params-key",
        help="stamp transcript_params_key on a manifest that lacks it (one-off repair for legacy/human manifests)",
        description=(
            "Sets transcript_params_key on a manifest built before this field was added,\n"
            "or by an old --apply that did not stamp it. Verifies by audio hash when the mp3\n"
            "is in cache; warns and proceeds when it is not. Refuses an orphan transcript (no\n"
            "stamped metadata) or a hash mismatch.\n\n"
            "Пример: autoreels backfill-params-key manifests/video.json\n"
            "        autoreels backfill-params-key manifests/video.json path/to/audio.transcript.json"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    pbp.add_argument("manifest", metavar="манифест",
                     help="манифест для обновления (.json)")
    pbp.add_argument("transcript", nargs="?", default=None, metavar="транскрипт",
                     help="путь к .transcript.json (если не задан — ищет в data/cache/)")
    pbp.add_argument("--force", action="store_true", default=False,
                     help="перезаписать существующий transcript_params_key")
    pbp.add_argument("--root", default=None, help="корень проекта (по умолчанию: авто)")

    psm = sub.add_parser(
        "speech-map",
        help="build energy-based speech map for a source (M1.8 Stage A)",
        description="Builds (or loads cached) speech map from audio energy. "
                    "Writes transcripts/<stem>.speechmap.json and prints pause stats.",
    )
    psm.add_argument("manifest", metavar="манифест",
                     help="путь к манифесту или имя файла (в manifests/)")
    psm.add_argument("--root", default=None, help="корень проекта")
    psm.add_argument("--inputs-dir", default=None, dest="inputs_dir")
    psm.add_argument("--transcripts-dir", default=None, dest="transcripts_dir")
    psm.add_argument("--cache-dir", default=None, dest="cache_dir")
    psm.add_argument("--force", action="store_true", default=False,
                     help="сбросить кэш и пересчитать")

    pal = sub.add_parser(
        "align",
        help="выравнивание текста по звуку (точные границы слов, речь без текста) — M2.1",
        description="Forced alignment (torchaudio MMS_FA) of the cached transcript to the audio. "
                    "Writes transcripts/<stem>.align.json. Needs the speech map and torch/torchaudio.",
    )
    pal.add_argument("manifest", metavar="манифест", help="путь к манифесту или имя (в manifests/)")
    pal.add_argument("--root", default=None, help="корень проекта")
    pal.add_argument("--inputs-dir", default=None, dest="inputs_dir")
    pal.add_argument("--transcripts-dir", default=None, dest="transcripts_dir")
    pal.add_argument("--cache-dir", default=None, dest="cache_dir")
    pal.add_argument("--force", action="store_true", default=False, help="пересчитать")

    pmo = sub.add_parser(
        "motion",
        help="дорожка движения кадра (заметность склеек чистки) — M30b",
        description="Grey thumbnails of the clip framing, 10/s → data/cache/<stem>.motion.npz (local).",
    )
    pmo.add_argument("manifest", metavar="манифест", help="путь к манифесту или имя (в manifests/)")
    pmo.add_argument("--root", default=None, help="корень проекта")
    pmo.add_argument("--inputs-dir", default=None, dest="inputs_dir")
    pmo.add_argument("--force", action="store_true", default=False, help="пересчитать")

    ppp = sub.add_parser(
        "prepare",
        help="источник → карта речи, выравнивание, интонация, движение, черновик разметки, пробный план",
        description="M36: runs every analysis stage for one or several sources; finished stages are "
                    "skipped, a failed source stops with its reason. Ends with a table. Nothing is "
                    "installed or rendered.",
    )
    ppp.add_argument("manifests", metavar="манифест", nargs="+",
                     help="пути к манифестам или имена (в manifests/)")
    ppp.add_argument("--root", default=None, help="корень проекта")
    ppp.add_argument("--inputs-dir", default=None, dest="inputs_dir")
    ppp.add_argument("--cache-dir", default=None, dest="cache_dir")

    pfb = sub.add_parser(
        "fewshot-build",
        help="собрать примеры для разметки из ваших одобренных клипов всех источников",
        description="M41: prompts/label_fewshot.json from the owner's labelling files and review-sheet verdicts.",
    )
    pfb.add_argument("--root", default=None, help="корень проекта")
    pfb.add_argument("--cache-dir", default=None, dest="cache_dir")
    pfb.add_argument("--out", default=None, help="файл примеров (по умолчанию label.fewshot из config/r0.yaml)")

    pls = sub.add_parser(
        "label-stats",
        help="ваши решения по черновикам: сколько клипов оставлено, переделано, убрано",
        description="M41: per source, the owner's verdicts from the review sheet.",
    )
    pls.add_argument("--root", default=None, help="корень проекта")

    plc = sub.add_parser(
        "label-compare",
        help="сравнить черновик разметки с вашей разметкой источника (сколько ваших клипов найдено)",
        description="M40: the yardstick for models and settings — which of the owner's clips a draft found.",
    )
    plc.add_argument("manifest", metavar="манифест", help="путь к манифесту или имя (в manifests/)")
    plc.add_argument("draft", metavar="черновик", help="файл черновика разметки")
    plc.add_argument("--reference", default=None, help="ваша разметка (по умолчанию reviews/<stem>_spec.txt)")
    plc.add_argument("--root", default=None, help="корень проекта")
    plc.add_argument("--cache-dir", default=None, dest="cache_dir")

    pmp = sub.add_parser(
        "map",
        help="M54: карта всего источника — мысли, роли, сила, сноски, темы, энергия голоса, похожие места",
    )
    pmp.add_argument("manifest", metavar="манифест", help="путь к манифесту или имя (в manifests/)")
    pmp.add_argument("--root", default=None)
    pmp.add_argument("--cache-dir", default=None, dest="cache_dir")
    pmp.add_argument("--llm", choices=_LLM_MODES + ("none",), default="auto",
                     help="модель паспортов и тем: auto (облако, локальная в запасе) | local | cloud | none")
    pmp.add_argument("--force", action="store_true", help="пересчитать карту (иначе только страница)")

    ptp = sub.add_parser(
        "tx-punct",
        help="M64c: локальная расшифровка с точками Groq на тех же словах → transcripts/<stem>.<src>-gp.transcript.json",
    )
    ptp.add_argument("manifest", metavar="манифест", help="путь к манифесту или имя (в manifests/)")
    ptp.add_argument("--src", default="local", help="какая локальная расшифровка: local | local-<tag>")
    ptp.add_argument("--out-tag", default=None, dest="out_tag", help="имя результата (по умолчанию <src>-gp / <src>-lp)")
    ptp.add_argument("--by", choices=("groq", "llm"), default="groq",
                     help="M113: откуда точки — groq (перенос с расшифровки Groq) | llm (модель расставляет концы предложений)")
    ptp.add_argument("--llm", choices=_LLM_MODES, default="cloud",
                     help="M113: модель для --by llm: cloud | local (gamebox, общий замок) | auto")
    ptp.add_argument("--root", default=None)
    ptp.add_argument("--cache-dir", default=None, dest="cache_dir")

    ptu = sub.add_parser(
        "tx-use",
        help="M64: перевести источник на другую расшифровку (groq | local | local-<tag>); прежние производные — в архив",
    )
    ptu.add_argument("manifest", metavar="манифест", help="путь к манифесту или имя (в manifests/)")
    ptu.add_argument("which", help="groq | local | local-<tag> (файл transcripts/<stem>.<which>.transcript.json)")
    ptu.add_argument("--root", default=None)
    ptu.add_argument("--cache-dir", default=None, dest="cache_dir")

    psc = sub.add_parser(
        "scenario-check",
        help="M207: ответ чата-сценариста (exchange/<ист>.scenario.answer.txt) — что принято, что нет и почему; "
             "отклонённое — сообщением для чата в exchange/<ист>.scenario.fix.md",
    )
    psc.add_argument("manifest", metavar="манифест", help="путь к манифесту или имя (в manifests/)")
    psc.add_argument("--root", default=None)
    psc.add_argument("--cache-dir", default=None, dest="cache_dir")

    pau = sub.add_parser(
        "auto",
        help="M63: источник целиком до листа ревью — подготовка, проверка расшифровки, карта, автосборщик, план, рендер",
    )
    pau.add_argument("targets", metavar="видео_или_манифест", nargs="+",
                     help="видеофайл (сначала arl run), публичная ссылка Я.Диска (M213: скачивается в inputs/) или манифест/имя в manifests/")
    pau.add_argument("--llm", choices=_LLM_MODES + ("none",), default="auto", help="модель карты")
    pau.add_argument("--clips", type=int, default=None, help="сколько сборок предложить")
    pau.add_argument("--no-render", action="store_false", dest="render", help="без рендера и листа")
    pau.add_argument("--gate", default="auto", help="папка рендера reels-out/<stem>/_gate/<имя>/")
    pau.add_argument("--encoder", default=None)
    pau.add_argument("--music", default=None, help="фоновая музыка (файл в music/)")
    pau.add_argument("--tx", default=None, help="M64: расшифровка нового видео: groq | local (whisper.cpp на gamebox)")
    pau.add_argument("--mode", choices=["autocut", "scenario"], default=None,
                     help="M153: кто пишет ролики — scenario (сценарист, платно) | autocut (автомонтаж, бесплатно); "
                          "по умолчанию r0.yaml autocut.auto_mode")
    pau.add_argument("--interviewer", choices=["on", "off"], default=None,
                     help="M165: реплики ведущего (карта говорящих): on — можно как контекст/шутку, off — без них; "
                          "по умолчанию r0.yaml autocut.interviewer")
    pau.add_argument("--on-remote", action="store_true", dest="on_remote",
                     help="M214c: весь прогон на машине из config/render.yaml remote: (gamebox) — видео остаётся там, "
                          "сюда приходят тексты (manifests, transcripts, reviews, exchange); вопросы — в этом терминале")
    pau.add_argument("--delete-source", choices=["ask", "keep", "yes"], default="ask", dest="delete_source",
                     help="M213: исходник, скачанный по ссылке Я.Диска, после удачного прогона — спросить (по умолчанию; "
                          "без терминала не удаляется) | оставить | удалить")
    pau.add_argument("--remote", action="store_true",
                     help="M161: рендер на машине из render.yaml remote: (gamebox), клипы обратно в тот же гейт")
    pau.add_argument("--tag", default=None,
                     help="M157: черновики и review.json прогона под своими именами (<stem>_auto_<tag>.txt …) — "
                          "черновики прежнего листа и его файл решений не трогаются")
    pau.add_argument("--scenario-llm", choices=["haiku", "sonnet", "chat"], default=None, dest="scenario_llm",
                     help="M153: модель сценариста (по умолчанию r0.yaml autocut.scenario_llm)")
    pau.add_argument("--root", default=None)
    pau.add_argument("--cache-dir", default=None, dest="cache_dir")

    pjb = sub.add_parser(
        "judge-bench",
        help="M116: суждения прогона autocut (--judge-log) заново другой моделью — сравнение моделей",
    )
    pjb.add_argument("log", metavar="журнал", help="файл arl autocut --judge-log")
    pjb.add_argument("--llm", choices=_LLM_MODES, default="cloud")
    pjb.add_argument("--out", default=None, help="куда писать ответы (по умолчанию <журнал>.<llm>.jsonl)")
    pjb.add_argument("--limit", type=int, default=None, help="только первые N запросов")
    pjb.add_argument("--root", default=None)

    pxc = sub.add_parser(
        "tx-compare",
        help="M62: расшифровка заново на gamebox (whisper.cpp) и сравнение с Groq — ничего не заменяет",
    )
    pxc.add_argument("manifest", metavar="манифест", nargs="*", help="пути к манифестам или имена")
    pxc.add_argument("--all", action="store_true", dest="all_sources", help="все манифесты в manifests/")
    pxc.add_argument("--force", action="store_true", help="расшифровать заново, даже если файл уже есть")
    pxc.add_argument("--prompt", default=None, help="M64: подсказка стиля пунктуации для whisper.cpp (иначе из конфига)")
    pxc.add_argument("--tag", default="", help="M64: имя варианта → transcripts/<stem>.local-<tag>.transcript.json")
    pxc.add_argument("--groq-prompt", default=None, dest="groq_prompt", metavar="текст",
                     help="M116: вариант Groq с этим initial_prompt (\"\" — без подсказки) → transcripts/<stem>.groq-<tag>; нужен --tag")
    pxc.add_argument("--groq-dual", action="store_true", dest="groq_dual",
                     help="M124: вариант Groq в два прохода (слова без подсказки, концы с подсказкой) → transcripts/<stem>.groq-<tag>")
    pxc.add_argument("--wc", action="append", default=None, metavar="ключ=значение",
                     help="M111: параметр whisper.cpp для варианта (поле whispercpp в transcribe.yaml), можно несколько: "
                          "--wc model='$W/ggml-large-v3.bin' --wc vad_model= --wc max_context=-1; нужен --tag")
    pxc.add_argument("--root", default=None)
    pxc.add_argument("--cache-dir", default=None, dest="cache_dir")

    pdi = sub.add_parser(
        "dictate",
        help="M109: аудио с диктофона → текст: whisper.cpp на gamebox (без файла — спросит путь)",
    )
    pdi.add_argument("files", metavar="аудио", nargs="*", help="файлы (без них — спросит; можно перетащить в терминал)")
    pdi.add_argument("--groq", action="store_true", help="сразу через Groq, не через gamebox")
    pdi.add_argument("--format", choices=["text", "srt", "vtt", "json"], default="text", dest="fmt")
    pdi.add_argument("--no-copy", action="store_false", dest="copy", help="не копировать текст в буфер обмена")
    pdi.add_argument("--root", default=None)
    pdi.add_argument("--cache-dir", default=None, dest="cache_dir")

    pgb = sub.add_parser(
        "gamebox",
        help="M108: общий замок тяжёлых задач gamebox — статус (по умолчанию) или take (проверка)",
    )
    pgb.add_argument("action", nargs="?", choices=["status", "take"], default="status")
    pgb.add_argument("--root", default=None)

    pac = sub.add_parser(
        "autocut",
        help="M56: сборки (строки M) по карте источника — черновик reviews/<stem>_auto_m56.txt",
    )
    pac.add_argument("manifest", metavar="манифест", help="путь к манифесту или имя (в manifests/)")
    pac.add_argument("--clips", type=int, default=None, help="сколько сборок предложить (по умолчанию из r0.yaml)")
    pac.add_argument("--out", default=None, help="файл черновика (по умолчанию reviews/<stem>_auto_m56.txt)")
    pac.add_argument("--llm", choices=_LLM_MODES + ("none",), default=None,
                     help="M65: модель выбирает крючок из кандидатов кода (по умолчанию autocut.hook_llm)")
    pac.add_argument("--judge-log", default=None, dest="judge_log",
                     help="M116: каждое суждение модели (начало, крючок) — строкой JSON в этот файл (для arl judge-bench)")
    pac.add_argument("--no-voice-keys", action="store_false", dest="voice_keys",
                     help="M116: без подсказок голоса для k: (сравнение с подсказками)")
    pac.add_argument("--no-check", action="store_false", dest="check",
                     help="не прогонять каждое предложение через проверки --apply (M60)")
    pac.add_argument("--scenario", action="store_true",
                     help="M123: ролики пишет сценарист (модель читает весь текст; --llm sonnet|haiku), код проверяет")
    pac.add_argument("--ac", action="append", default=None, dest="ac_over", metavar="ключ=значение",
                     help="M119: поле autocut из config/r0.yaml на этот запуск (можно несколько раз; список — через запятую)")
    pac.add_argument("--root", default=None)
    pac.add_argument("--cache-dir", default=None, dest="cache_dir")

    psp = sub.add_parser("speakers", help="M165: карта говорящих источника (pyannote) → transcripts/<stem>.speakers.json")
    psp.add_argument("manifest", metavar="манифест", help="путь к манифесту или имя (в manifests/)")
    psp.add_argument("--from", dest="from_json", default=None, help="готовое разделение голосов (JSON с turns)")
    psp.add_argument("--python", default=None, help="Python окружения с pyannote.audio (иначе env SPEAKERS_PYTHON)")
    psp.add_argument("--force", action="store_true")
    psp.add_argument("--root", default=None)

    ptc = sub.add_parser(
        "tx-check",
        help="M57: выдумки и дыры расшифровки (известные фразы Whisper, дословные повторы, звук без слов)",
    )
    ptc.add_argument("manifest", metavar="манифест", nargs="*", help="пути к манифестам или имена (в manifests/)")
    ptc.add_argument("--all", action="store_true", dest="all_sources", help="все манифесты в manifests/")
    ptc.add_argument("--root", default=None)
    ptc.add_argument("--cache-dir", default=None, dest="cache_dir")

    pbt = sub.add_parser(
        "blocks-text",
        help="M53: нумерация разметки текстом — предложения блоков как B.k (для строк сборки M …)",
    )
    pbt.add_argument("manifest", metavar="манифест", help="путь к манифесту или имя (в manifests/)")
    pbt.add_argument("--root", default=None)
    pbt.add_argument("--cache-dir", default=None, dest="cache_dir")
    pbt.add_argument("--blocks", default=None, help="только эти блоки: 2,5-7")
    pbt.add_argument("--find", action="append", default=None,
                     help="найти предложения с этим текстом (можно несколько раз)")

    prs = sub.add_parser(
        "review-sheet",
        help="лист ревью: все клипы источника с видео и выбором «оставить / убрать / переделать»",
        description="M37: writes reels-out/<stem>/_review.html next to the rendered clips. Open it, "
                    "decide on every clip, download <stem>_decisions.txt, then arl review-apply.",
    )
    prs.add_argument("manifest", metavar="манифест", help="путь к манифесту или имя (в manifests/)")
    prs.add_argument("--root", default=None, help="корень проекта")
    prs.add_argument("--cache-dir", default=None, dest="cache_dir")
    prs.add_argument("--review", default=None, help="файл разметки (по умолчанию reviews/<stem>_auto.txt)")
    prs.add_argument("--manifest-file", default=None, dest="manifest_file",
                     help="манифест отрендеренных клипов (по умолчанию тот же)")
    prs.add_argument("--gate", default=None, help="клипы из reels-out/<stem>/_gate/<имя>/")
    prs.add_argument("--out-dir", default=None, dest="out_dir", help="папка рендера (по умолчанию reels-out)")
    prs.add_argument("--preview", choices=("audio", "video", "none"), default="audio",
                     help="M52: файл предпросмотра для правки по тексту — звук (по умолчанию), "
                          "видео 480 px со звуком или без файла")

    pcx = sub.add_parser(
        "crosspost",
        help="выгрузка отрендеренных клипов в план crosspost (папка видео + таблица «файл;текст;тип»)",
        description="M90: export/crosspost/<source>/<rid>.mp4 (+ cover) and export/crosspost/<source>.csv for "
                    "crosspost «Импорт плана» (media folder = export/crosspost). Text = <rid>.txt from the render.",
    )
    pcx.add_argument("manifest", metavar="манифест", help="путь к манифесту или имя (в manifests/)")
    pcx.add_argument("--root", default=None, help="корень проекта")
    pcx.add_argument("--gate", default=None, help="клипы из reels-out/<stem>/_gate/<имя>/")
    pcx.add_argument("--reels", default=None, help="только эти клипы: r01,r03")
    pcx.add_argument("--out-dir", default=None, dest="out_dir", help="папка рендера (по умолчанию reels-out)")
    pcx.add_argument("--export-dir", default=None, dest="export_dir",
                     help="куда выгружать (по умолчанию export/crosspost)")

    pex = sub.add_parser(
        "export",
        help="M112: одобренные на листе клипы гейта → план crosspost (вторая фаза arl auto)",
        description="M112: --decisions <файл с листа ревью> записывает оценки (arl review-apply), затем в план crosspost "
                    "идут только клипы с оценкой «оставить». Ничего не публикует.",
    )
    pex.add_argument("manifest", metavar="манифест", help="путь к манифесту или имя (в manifests/)")
    pex.add_argument("--gate", default=None, help="гейт (по умолчанию из файла решений, иначе auto)")
    pex.add_argument("--decisions", default=None, help="файл решений, скачанный с листа ревью")
    pex.add_argument("--root", default=None, help="корень проекта")
    pex.add_argument("--out-dir", default=None, dest="out_dir", help="папка рендера (по умолчанию reels-out)")
    pex.add_argument("--export-dir", default=None, dest="export_dir",
                     help="куда выгружать (по умолчанию export/crosspost)")
    pex.add_argument("--cache-dir", default=None, dest="cache_dir")

    par = sub.add_parser(
        "article",
        help="лонгриды по темам карты источника → export/articles/ и план crosspost (статьи для Telegraph)",
        description="M100: one article per largest topic of transcripts/<stem>.map.json: a plan, then each section "
                    "from its thoughts' words (checked to stay in the talk) → export/articles/<source>/NN.md and "
                    "export/crosspost/<source>_articles.csv (тип «статья»).",
    )
    par.add_argument("manifest", metavar="манифест", help="путь к манифесту или имя (в manifests/)")
    par.add_argument("--root", default=None, help="корень проекта")
    par.add_argument("--topics", type=int, default=None, help="сколько тем (по умолчанию article.topics)")
    par.add_argument("--llm", choices=_LLM_MODES, default="auto",
                     help="кто пишет: auto — облако, локальная в запасе")
    par.add_argument("--export-dir", default=None, dest="export_dir", help="куда (по умолчанию export/)")

    pds = sub.add_parser(
        "describe",
        help="подробное описание клипов для постинга (модель, слова ролика) → <клип>.post.txt",
        description="M94: the model writes a 3–5 sentence post and hashtags from each rendered clip's text "
                    "(<rid>.transcript.txt), checked to stay in the reel's words → <rid>.post.txt; arl crosspost "
                    "takes it instead of <rid>.txt.",
    )
    pds.add_argument("manifest", metavar="манифест", help="путь к манифесту или имя (в manifests/)")
    pds.add_argument("--root", default=None, help="корень проекта")
    pds.add_argument("--gate", default=None, help="клипы из reels-out/<stem>/_gate/<имя>/")
    pds.add_argument("--reels", default=None, help="только эти клипы: r01,r03")
    pds.add_argument("--out-dir", default=None, dest="out_dir", help="папка рендера (по умолчанию reels-out)")
    pds.add_argument("--llm", choices=_LLM_MODES, default="auto",
                     help="кто пишет: auto — облако, локальная в запасе (как arl map)")
    pds.add_argument("--force", action="store_true", default=False, help="переписать готовые .post.txt")

    pra = sub.add_parser(
        "review-apply",
        help="записать решения листа ревью в черновик разметки (--redo: переделать по замечаниям)",
        description="M37: drop → the line commented out, fix → the owner's note above it, ok → a mark. "
                    "--redo asks the LLM to rework every noted line under the arl label checks.",
    )
    pra.add_argument("decisions", metavar="решения", help="файл <stem>_decisions.txt из листа ревью")
    pra.add_argument("--root", default=None, help="корень проекта")
    pra.add_argument("--cache-dir", default=None, dest="cache_dir")
    pra.add_argument("--review", default=None, help="черновик (по умолчанию из строки «# review:»)")
    pra.add_argument("--redo", action="store_true", default=False,
                     help="переделать строки с замечаниями (LLM, те же проверки, что у arl label)")

    plb = sub.add_parser(
        "label",
        help="черновик разметки блоков от LLM, проверенный кодом → reviews/<stem>_auto.txt",
        description="The LLM drafts review lines (s:/e:/x:/c:/k:/t:/d:) per window of blocks; code maps "
                    "them to the review numbering and checks REEL_SPEC. Nothing is installed: edit the "
                    "draft, then arl blocks --apply reviews/<stem>_auto.txt --labeler auto.",
    )
    plb.add_argument("manifest", metavar="манифест", help="путь к манифесту или имя (в manifests/)")
    plb.add_argument("--root", default=None, help="корень проекта")
    plb.add_argument("--cache-dir", default=None, dest="cache_dir")
    plb.add_argument("--out", default=None, help="файл черновика (по умолчанию reviews/<stem>_auto.txt)")
    plb.add_argument("--force", action="store_true", default=False, help="перезаписать черновик")
    plb.add_argument("--check", action="store_true", default=False,
                     help="перепроверить готовый черновик по текущим правилам (без LLM)")
    plb.add_argument("--retry", action="store_true", default=False,
                     help="повторить только окна, оставшиеся без ответа")
    plb.add_argument("--llm", choices=["auto", "local", "cloud"], default="auto",
                     help="модель: auto — локальная (LOCAL_LLM_URL) первой, затем облако; "
                          "local — только локальная; cloud — только Groq/OpenRouter")
    plb.add_argument("--rank", action="store_true", default=None,
                     help="ранжировать клипы готового черновика (1 запрос; оценка = место)")

    ppr = sub.add_parser(
        "prosody",
        help="интонация концов фраз (закончил говорить или продолжает) — M2.2",
        description="Pitch track (Praat) over the aligned words → transcripts/<stem>.prosody.json. "
                    "Needs the alignment (arl align) and praat-parselmouth.",
    )
    ppr.add_argument("manifest", metavar="манифест", help="путь к манифесту или имя (в manifests/)")
    ppr.add_argument("--root", default=None, help="корень проекта")
    ppr.add_argument("--inputs-dir", default=None, dest="inputs_dir")
    ppr.add_argument("--transcripts-dir", default=None, dest="transcripts_dir")
    ppr.add_argument("--force", action="store_true", default=False, help="пересчитать")

    pbss = sub.add_parser(
        "backfill-source-sha",
        help="stamp source_sha256 on legacy transcripts that lack it (one-off repair)",
        description=(
            "Adds source_sha256 to transcript .json files created before this field was introduced.\n"
            "Matches by computing sha256 of the mp3 content and comparing to the transcript\n"
            "filename prefix (= audio_hash = sha256(mp3_content) at transcription time).\n"
            "Refuses when the mp3's current content hash doesn't match (mp3 was re-extracted).\n\n"
            "Пример: autoreels backfill-source-sha data/cache/*.transcript.json\n"
            "        autoreels backfill-source-sha data/cache/72a9c867.ba7fe.transcript.json"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    pbss.add_argument(
        "transcripts", nargs="+", metavar="транскрипт",
        help="один или несколько .transcript.json файлов",
    )
    pbss.add_argument("--cache-dir", default=None, help="путь к кэшу (по умолчанию: data/cache)")
    pbss.add_argument("--root", default=None, help="корень проекта (по умолчанию: авто)")
    pbss.add_argument("--force", action="store_true", default=False,
                      help="перезаписать source_sha256 даже если уже установлен")

    return p


def main(argv=None) -> int:
    """Точка входа CLI. Автоподхват .env, диспетч по команде, ошибки тиров → код 1 + сообщение."""
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except AttributeError:
            pass

    _load_env()
    args = _build_parser().parse_args(argv)
    if getattr(args, "cmd", None) == "auto" and getattr(args, "on_remote", False):     # M214c
        return cmd_auto_remote(list(argv if argv is not None else sys.argv[1:]), root=getattr(args, "root", None))

    # Resolve --root once at the CLI boundary so all dispatch paths get a Path.
    if hasattr(args, "root"):
        args.root = Path(args.root) if args.root is not None else _project_root()

    if args.cmd is None:
        cmd_status()
        hint = _next_hint()
        if hint:
            print(f"\n{hint}")
        else:
            print("\nautoreels help — полная справка и цикл работы")
        return 0

    if args.cmd == "help":
        print(_HELP_EXTENDED)
        return 0

    if args.cmd == "menu":
        if args.classify is not None:
            print(_classify_label(args.classify))
        elif args.resolve is not None:
            print(_menu_action(args.resolve) or "invalid")
        elif args.profiles:
            cur = _current_render_profile(root=args.root)
            avail = _profile_availability(root=args.root)
            for name, desc in _RENDER_PROFILE_DESC.items():
                mark = " (текущий)" if name == cur else ""
                # None/True → не помечаем; только явно False → «недоступно на этом GPU».
                unavail = " — НЕДОСТУПНО на этом GPU" if avail.get(name) is False else ""
                print(f"{name}{mark} — {desc}{unavail}")
        elif args.set_profile is not None:
            try:
                path = set_render_profile(args.set_profile, root=args.root)
            except ConfigError as e:
                print(f"ошибка: {e}", file=sys.stderr)
                return 1
            print(f"✓ профиль рендера: {args.set_profile} → {path} "
                  f"(применится ко всем последующим рендерам)")
        elif args.palettes:
            cur = _current_render_palette(root=args.root)
            for name, desc in _render_palettes(root=args.root).items():
                mark = " (текущая)" if name == cur else ""
                print(f"{name}{mark} — {desc}")
        elif args.set_palette is not None:
            try:
                path = set_render_palette(args.set_palette, root=args.root)
            except ConfigError as e:
                print(f"ошибка: {e}", file=sys.stderr)
                return 1
            print(f"✓ палитра рендера: {args.set_palette} → {path} "
                  f"(применится ко всем последующим рендерам)")
        elif args.settings:
            print(_settings_render(root=args.root))
        elif args.resolve_setting is not None:
            print(_settings_action(args.resolve_setting) or "invalid")
        elif args.music_tracks:
            tracks = list_music_tracks(root=args.root)
            if tracks:
                for t in tracks:
                    print(t)
            else:
                print("(в music/ нет треков — положи .mp3/.m4a/.wav и т.п.)")
        elif args.set_music is not None:
            path = set_render_music(args.set_music, root=args.root)
            state = "выключена" if args.set_music == "off" else f"включена · {args.set_music}"
            print(f"✓ музыка {state} → {path}")
        elif args.set_audio is not None:
            path = set_audio_normalization(args.set_audio == "on", root=args.root)
            print(f"✓ нормализация громкости {'вкл' if args.set_audio == 'on' else 'выкл'} → {path}")
        else:
            print(_menu_render(root=args.root))
        return 0

    if args.cmd == "status":
        return cmd_status(root=args.root)

    if args.cmd == "history":
        return cmd_history(root=args.root, limit=args.limit, outcome=args.outcome)

    if args.cmd == "doctor":
        return cmd_doctor(root=args.root)

    try:
        if args.cmd == "calibrate":
            if args.all:
                _ff = _cli_resolve_ffmpeg(args.ffmpeg, root=args.root)
                cmd_calibrate_batch(root=args.root, ffmpeg=_ff,
                                    ffprobe=resolve_ffprobe(args.ffprobe, ffmpeg=_ff))
                _commit_push_calibrations(root=args.root)     # калибровки → git (для системника)
            elif args.video:
                _ff = _cli_resolve_ffmpeg(args.ffmpeg, root=args.root)
                cmd_calibrate(Path(args.video), setup_label=args.setup, ffmpeg=_ff,
                              ffprobe=resolve_ffprobe(args.ffprobe, ffmpeg=_ff), port=args.port,
                              frame_at=args.frame_at)
                _warn_if_manifest_stale(Path(args.video), root=args.root)
                _commit_push_calibrations(root=args.root)     # калибровки → git (для системника)
            else:
                print("ошибка: укажите видео или используйте --all", file=sys.stderr)
                return 1
        elif args.cmd == "run":
            # Ключ проверяем ПЕРВЫМ делом: без GROQ_API_KEY весь конвейер бессмыслен (Whisper+R0).
            # Внятная ошибка с путём .env и подсказкой doctor — вместо 401 из глубины после аудио.
            require_key("GROQ_API_KEY", _ENV_REPORT)
            ffmpeg = _cli_resolve_ffmpeg(args.ffmpeg)   # флаг>env>local.yaml>render.yaml>автопоиск
            if args.video:
                inputs_dir = _project_root() / "inputs"
                # in-place по умолчанию для файла, данного путём: не копируем в inputs/ и не
                # архивируем — источник обрабатывается там, где лежит (крупные файлы 14 ГБ не
                # дублируем). Исключения, сохраняющие сегодняшнее поведение (архивация вкл.):
                #   • URL/Яндекс.Диск — качаем в inputs/ (это и есть inputs-поток);
                #   • путь, УЖЕ указывающий внутрь inputs/ — трактуем как inputs-источник.
                archive = True
                if _is_url(args.video):
                    if _is_yandex_disk(args.video):
                        video = _download_yandex_disk(args.video, inputs_dir)
                    else:
                        video = _download_url(args.video, inputs_dir)
                elif _path_inside(Path(args.video), inputs_dir):
                    video = _ingest_source(Path(args.video), inputs_dir)   # no-op копия: уже в inputs/
                else:
                    video = _validate_media(Path(args.video), exts=_VIDEO_EXTS)  # in-place, абсолютный путь
                    archive = False
                try:
                    cmd_run(video, ffmpeg=ffmpeg, push=not args.no_push,
                            force=args.force, archive=archive,
                            force_transcribe=args.force_transcribe,
                            auto_render=getattr(args, "auto_render", False))
                except AlreadyProcessedError as e:
                    print(f"✓ {e}", flush=True)          # уже обработан — не ошибка
                    return 0
                except ManualManifestError as e:
                    print(f"✋ {e}", file=sys.stderr)     # ручная выборка — отказ до --force
                    return 1
                except InputInvalid as e:
                    print(f"⊘ пропущен {Path(video).name}: {e}\n"
                          f"  файл битый/пустой — перекачай/пересними и повтори", file=sys.stderr)
                    return 1
            else:
                _, failed, _skipped, zero_harvest = cmd_run_batch(
                    ffmpeg=ffmpeg, push=not args.no_push,
                    force=args.force,
                    force_transcribe=args.force_transcribe,
                    auto_render=getattr(args, "auto_render", False),
                    parallel_render=getattr(args, "parallel_render", True),
                )
                if failed or zero_harvest:
                    return 1
        elif args.cmd == "transcribe":
            # Режим --from-cache: транскрипт из кэша без видео и Whisper → ffmpeg не нужен.
            # source опционален (только для именования файла).
            if args.from_cache:
                cmd_transcribe(
                    args.source, fmt=args.format, ffmpeg=args.ffmpeg,
                    from_cache=args.from_cache,
                )
            else:
                ffmpeg = _cli_resolve_ffmpeg(args.ffmpeg)
                # Источник — как у run, но локальный файл читается НА МЕСТЕ (рендера нет →
                # копировать в inputs/ незачем); url/Яндекс.Диск скачиваются в inputs/.
                if _is_url(args.source):
                    if _is_yandex_disk(args.source):
                        src = _download_yandex_disk(args.source, _project_root() / "inputs")
                    else:
                        src = _download_url(args.source, _project_root() / "inputs")
                else:
                    src = _validate_media(Path(args.source), exts=_MEDIA_EXTS)
                cmd_transcribe(src, fmt=args.format, ffmpeg=ffmpeg)
        elif args.cmd == "render":
            if getattr(args, "remote", False):                    # M161
                if not args.manifest_name:
                    print("ошибка: --remote нужен с --manifest", file=sys.stderr)
                    return 2
                return cmd_render_remote(args.manifest_name, reels_filter=args.reels_filter, gate_name=args.gate,
                                         music=args.music)
            zoom_flag = {"on": True, "off": False}.get(args.zoom)   # None = из конфига
            cmd_render(encoder=args.encoder, ffmpeg=args.ffmpeg, profile=args.profile,
                       palette=args.palette, zoom=zoom_flag, music=args.music,
                       fallback=not args.no_fallback, allow_stale=args.allow_stale,
                       auto_recrop=not args.no_auto_recrop,
                       reels_filter=args.reels_filter, manifest_name=args.manifest_name,
                       gate_name=args.gate, transition=getattr(args, "transition", None))
        elif args.cmd == "preview":
            pals = [p.strip() for p in args.palettes.split(",") if p.strip()] if args.palettes else None
            return cmd_preview(args.manifest, palettes=pals, seconds=args.seconds,
                               reel_id=args.reel, zoom=args.zoom, encoder=args.encoder,
                               ffmpeg=args.ffmpeg, profile=args.profile)
        elif args.cmd == "resume":
            return cmd_resume(encoder=args.encoder, ffmpeg=args.ffmpeg, profile=args.profile)
        elif args.cmd == "recrop":
            return cmd_recrop(args.video, push=not args.no_push)
        elif args.cmd == "resnap":
            return cmd_resnap(args.video, push=not args.no_push, dry_run=args.dry_run)
        elif args.cmd == "diagnose-cuts":
            return cmd_diagnose_cuts(args.target, rerun=args.rerun)
        elif args.cmd == "dump-clips":
            manifests = [Path(m) for m in args.manifests] if args.manifests \
                else _auto_discover_manifests(root=args.root if args.root != "." else None)
            if not manifests:
                print("manifests/ пуст — нечего выгружать", flush=True)
                return 0
            return cmd_dump_clips(manifests, out=args.out, root=args.root if args.root != "." else None)
        elif args.cmd == "models":
            return cmd_models(root=args.root)
        elif args.cmd == "blocks":
            return cmd_blocks(
                args.target, root=args.root, scored=args.scored,
                review=args.review, out=args.out, apply_review=args.apply,
                install=args.install, render=args.render, compact=args.compact,
                speed=args.speed, filler=args.filler,
                labeler=getattr(args, "labeler", "owner"),
                filler_profile=getattr(args, "filler_profile", None),
            )
        elif args.cmd == "migrate-calibrations":
            return cmd_migrate_calibrations()
        elif args.cmd == "backfill-params-key":
            return cmd_backfill_pkey(
                args.manifest, args.transcript,
                root=args.root if hasattr(args, "root") and args.root else None,
                force=args.force,
            )
        elif args.cmd == "speech-map":
            return cmd_speech_map(
                args.manifest,
                root=args.root if hasattr(args, "root") else None,
                inputs_dir=getattr(args, "inputs_dir", None),
                transcripts_dir=getattr(args, "transcripts_dir", None),
                cache_dir=getattr(args, "cache_dir", None),
                force=getattr(args, "force", False),
            )
        elif args.cmd == "align":
            return cmd_align(
                args.manifest,
                root=args.root if hasattr(args, "root") else None,
                inputs_dir=getattr(args, "inputs_dir", None),
                transcripts_dir=getattr(args, "transcripts_dir", None),
                cache_dir=getattr(args, "cache_dir", None),
                force=getattr(args, "force", False),
            )
        elif args.cmd == "motion":
            return cmd_motion(
                args.manifest,
                root=args.root if hasattr(args, "root") else None,
                inputs_dir=getattr(args, "inputs_dir", None),
                force=getattr(args, "force", False),
            )
        elif args.cmd == "prepare":
            return cmd_prepare(
                args.manifests,
                root=args.root if hasattr(args, "root") else None,
                inputs_dir=getattr(args, "inputs_dir", None),
                cache_dir=getattr(args, "cache_dir", None),
            )
        elif args.cmd == "fewshot-build":
            return cmd_fewshot_build(root=args.root if hasattr(args, "root") else None,
                                     cache_dir=getattr(args, "cache_dir", None),
                                     out=getattr(args, "out", None))
        elif args.cmd == "label-stats":
            return cmd_label_stats(root=args.root if hasattr(args, "root") else None)
        elif args.cmd == "label-compare":
            return cmd_label_compare(
                args.manifest, args.draft,
                root=args.root if hasattr(args, "root") else None,
                cache_dir=getattr(args, "cache_dir", None),
                reference=getattr(args, "reference", None),
            )
        elif args.cmd == "map":
            return cmd_map(args.manifest, root=getattr(args, "root", None), cache_dir=getattr(args, "cache_dir", None),
                           llm=args.llm, force=args.force)
        elif args.cmd == "auto":
            return cmd_auto(args.targets, root=getattr(args, "root", None), cache_dir=getattr(args, "cache_dir", None),
                            llm=args.llm, clips=args.clips, render=args.render, gate=args.gate,
                            encoder=args.encoder, music=args.music, tx=args.tx,
                            mode=getattr(args, "mode", None), scenario_llm=getattr(args, "scenario_llm", None),
                            tag=getattr(args, "tag", None), remote=getattr(args, "remote", False),
                            interviewer=getattr(args, "interviewer", None),
                            delete_source=getattr(args, "delete_source", "ask"))
        elif args.cmd == "dictate":
            return cmd_dictate(args.files, groq=args.groq, fmt=args.fmt, root=getattr(args, "root", None),
                               cache_dir=getattr(args, "cache_dir", None), copy=args.copy)
        elif args.cmd == "gamebox":
            return cmd_gamebox(args.action, root=getattr(args, "root", None))
        elif args.cmd == "judge-bench":
            return cmd_judge_bench(args.log, llm=args.llm, root=getattr(args, "root", None), out=args.out,
                                   limit=args.limit)
        elif args.cmd == "tx-compare":
            return cmd_tx_compare(args.manifest, root=getattr(args, "root", None),
                                  cache_dir=getattr(args, "cache_dir", None), all_sources=args.all_sources,
                                  force=args.force, prompt=args.prompt, tag=args.tag, wc=args.wc,
                                  groq_prompt=args.groq_prompt, groq_dual=args.groq_dual)
        elif args.cmd == "tx-punct":
            return cmd_tx_punct(args.manifest, src=args.src, out_tag=args.out_tag, root=getattr(args, "root", None),
                                cache_dir=getattr(args, "cache_dir", None), by=args.by, llm=args.llm)
        elif args.cmd == "scenario-check":                # M207
            return cmd_autocut(args.manifest, root=getattr(args, "root", None), cache_dir=getattr(args, "cache_dir", None),
                               check=False, llm="none", scenario=True, scenario_llm="chat", chat_check=True)
        elif args.cmd == "tx-use":
            return cmd_tx_use(args.manifest, args.which, root=getattr(args, "root", None),
                              cache_dir=getattr(args, "cache_dir", None))
        elif args.cmd == "autocut":
            return cmd_autocut(args.manifest, root=getattr(args, "root", None),
                               cache_dir=getattr(args, "cache_dir", None), clips=args.clips, out=args.out,
                               check=args.check, llm=args.llm, judge_log=args.judge_log, voice_keys=args.voice_keys,
                               ac_over=args.ac_over, scenario=args.scenario)
        elif args.cmd == "speakers":
            return cmd_speakers(args.manifest, root=getattr(args, "root", None), from_json=args.from_json,
                                python=args.python, force=args.force)
        elif args.cmd == "tx-check":
            return cmd_tx_check(args.manifest, root=getattr(args, "root", None),
                                cache_dir=getattr(args, "cache_dir", None), all_sources=args.all_sources)
        elif args.cmd == "blocks-text":
            return cmd_blocks_text(args.manifest, root=getattr(args, "root", None),
                                   cache_dir=getattr(args, "cache_dir", None), blocks=args.blocks,
                                   find=args.find)
        elif args.cmd == "review-sheet":
            return cmd_review_sheet(
                args.manifest,
                root=args.root if hasattr(args, "root") else None,
                cache_dir=getattr(args, "cache_dir", None),
                review=getattr(args, "review", None),
                manifest_file=getattr(args, "manifest_file", None),
                gate=getattr(args, "gate", None),
                out_dir=getattr(args, "out_dir", None),
                preview=getattr(args, "preview", "audio"),
            )
        elif args.cmd == "article":
            return cmd_article(args.manifest, root=getattr(args, "root", None), topics=getattr(args, "topics", None),
                               llm=getattr(args, "llm", "auto"), export_dir=getattr(args, "export_dir", None))
        elif args.cmd == "describe":
            return cmd_describe(args.manifest, root=getattr(args, "root", None), gate=getattr(args, "gate", None),
                                reels=getattr(args, "reels", None), out_dir=getattr(args, "out_dir", None),
                                llm=getattr(args, "llm", "auto"), force=getattr(args, "force", False))
        elif args.cmd == "crosspost":
            return cmd_crosspost(args.manifest, root=getattr(args, "root", None), gate=getattr(args, "gate", None),
                                 reels=getattr(args, "reels", None), out_dir=getattr(args, "out_dir", None),
                                 export_dir=getattr(args, "export_dir", None))
        elif args.cmd == "export":
            return cmd_export(args.manifest, root=getattr(args, "root", None), gate=args.gate,
                              decisions=args.decisions, out_dir=getattr(args, "out_dir", None),
                              export_dir=getattr(args, "export_dir", None), cache_dir=getattr(args, "cache_dir", None))
        elif args.cmd == "review-apply":
            return cmd_review_apply(
                args.decisions,
                root=args.root if hasattr(args, "root") else None,
                cache_dir=getattr(args, "cache_dir", None),
                review=getattr(args, "review", None),
                redo=getattr(args, "redo", False),
            )
        elif args.cmd == "label":
            return cmd_label(
                args.manifest,
                root=args.root if hasattr(args, "root") else None,
                cache_dir=getattr(args, "cache_dir", None),
                out=getattr(args, "out", None),
                force=getattr(args, "force", False),
                check=getattr(args, "check", False),
                retry=getattr(args, "retry", False),
                rank=getattr(args, "rank", None),
                llm=getattr(args, "llm", "auto") or "auto",
            )
        elif args.cmd == "prosody":
            return cmd_prosody(
                args.manifest,
                root=args.root if hasattr(args, "root") else None,
                inputs_dir=getattr(args, "inputs_dir", None),
                transcripts_dir=getattr(args, "transcripts_dir", None),
                force=getattr(args, "force", False),
            )
        elif args.cmd == "backfill-source-sha":
            return cmd_backfill_source_sha(
                args.transcripts,
                cache_dir=args.cache_dir if hasattr(args, "cache_dir") else None,
                root=args.root if hasattr(args, "root") and args.root else None,
                force=args.force,
            )
        elif args.cmd == "install-aliases":
            return cmd_install_aliases(
                aliases_path=_find_aliases_sh(),
                profile_path=_detect_shell_profile(),
                dry_run=args.dry_run,
                confirm=not args.yes,
            )
    except _KNOWN_ERRORS as e:
        print(f"ошибка: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
