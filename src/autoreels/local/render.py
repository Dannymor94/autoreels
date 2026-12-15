r"""R1a — нарезка без кропа: manifest → reels-out/<id>_raw.mp4 (горизонтальный, как есть).

Локальный тир. Исходник живёт ЛОКАЛЬНО (на машине рендера), в облако не уходит; манифест
приходит через Syncthing. Кроп (R1b) и субтитры (R3) — отдельные шаги, здесь изолирован рез.

Несущие решения:
- **Идентичность по содержимому, не по пути.** `manifest.source` — Mac-путь с машины облака,
  на машине рендера невалиден. Исходник ищется в локальной `inputs/` по `source_sha256`
  (имя из `source` — лишь подсказка для быстрого поиска). Нет файла с таким хэшем → ошибка.
- **Энкодер — рантайм-параметр, не хардкод.** Кодек берётся из env `RENDER_ENCODER`, иначе
  из `render.yaml` (дефолт libx264; на Windows — h264_amf). Тонкая настройка rate-control
  под аппаратные энкодеры (AMF/VAAPI) — шаг 6; здесь покрыт дефолтный libx264-путь.
- **Кроссплатформенность.** Все локальные пути — через `pathlib`, без строк с `/` или `\`.
  Путь к ffmpeg-бинарю конфигурируем (Windows: `D:\ffmpeg\bin\ffmpeg.exe` или из PATH).
- **fail-fast.** Нет inputs/ / нет исходника / нет ffmpeg / ffmpeg упал → RenderError с
  внятным сообщением, без голого traceback и без битого частичного выхода.
"""
from __future__ import annotations

import hashlib
import math
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Callable, NamedTuple, Sequence

from pydantic import ValidationError

from autoreels.core import state
from autoreels.core.media_input import input_args, probe_input_args, require_bound_source
from autoreels.core.config import (
    AudioProcessing, Music, Palette, RenderConfig, SubtitlesConfig, Zoom, validate_profile,
)
from autoreels.core.progress import is_tty, render_bar
from autoreels.core.calibration import face_close_crop
from autoreels.core.models import Crop, GraphicLayer, Manifest, Segment, SetupProfile
from autoreels.core.playback_timing import build_window_timing
from autoreels.local.subtitles import build_ass, remap_to_output, caption_preset
from autoreels.local.assets import resolve_audio_asset, resolve_image_asset, resolve_video_asset
from autoreels.local.fx import output_time as fx_output_time, plate_start, punch_point, punch_times, push_vf
from autoreels.local.fx import timeline as fx_timeline
from autoreels.local.fx import whoosh_cmd, whoosh_wav_cmd

# Имя файла манифеста в папке manifests/ (приходит по Syncthing с машины облака).
_MANIFEST_NAME = "manifest.json"

# Минимальная длительность клипа, ниже которой рендер пропускает с предупреждением.
# Защита от схлопнутых границ, прошедших в манифест (основная фильтрация — пост-snap в run).
_MIN_CLIP_RENDER_SEC = 2.0

# Кодеки, для которых -preset — родной параметр (софтверные x26x). Для аппаратных
# энкодеров (h264_amf/hevc_amf/av1_amf/nvenc) -preset невалиден (у AMF свой пресет).
_SOFTWARE_X26X = {"libx264", "libx265"}

# M156: VAAPI encoders (Linux, AMD/Intel GPU via Mesa: gamebox RX 580 → hevc_vaapi / h264_vaapi). The encoder takes
# GPU surfaces: every command whose -c:v is *_vaapi gets the device, an upload at the end of its video filter and no
# output -pix_fmt (_hw_argv). Any other encoder: the command is returned unchanged (invariant 8).
_VAAPI_DEVICE_ENV = "RENDER_VAAPI_DEVICE"
_VAAPI_DEVICE_DEFAULT = "/dev/dri/renderD128"
_VAAPI_UPLOAD = "format=nv12,hwupload"


def _first_word_reference(reel, map_onset: float) -> float:
    """M166: where the render checks the first word starts — a planned reel by the plan's own span of the word (the
    alignment first; m163 11h42 r02: the map onset 125.180 was glued to the word before, the alignment 125.381, and a
    prerolled start between them was refused); any other reel by the speech map."""
    if getattr(reel, "planned", False) and getattr(reel, "head_first_word_start", None) is not None:
        return float(reel.head_first_word_start)
    return map_onset


def _is_vaapi(codec: str) -> bool:
    return codec.endswith("_vaapi")


def _hw_argv(cmd: list[str]) -> list[str]:
    """M156: an ffmpeg command for a VAAPI encoder — `-vaapi_device` first, the frames uploaded to the GPU at the end of
    the video filter (`-filter_complex` with `-map [v]` → a `[v]…[vhw]` chain; `-vf` → appended; none → added) and
    the output `-pix_fmt` dropped (the surface format is nv12). Not a VAAPI command → the same list."""
    try:
        i = cmd.index("-c:v")
    except ValueError:
        return cmd
    if i + 1 >= len(cmd) or not _is_vaapi(str(cmd[i + 1])):
        return cmd
    dev = os.environ.get(_VAAPI_DEVICE_ENV) or _VAAPI_DEVICE_DEFAULT
    last_in = max((k for k, a in enumerate(cmd) if a == "-i"), default=0)
    out = list(cmd[: last_in + 1])
    k = last_in + 1
    while k < len(cmd):
        if cmd[k] == "-pix_fmt" and k + 1 < len(cmd):
            k += 2
            continue
        out.append(cmd[k])
        k += 1
    if "-filter_complex" in out:
        f = out.index("-filter_complex")
        m = next((j for j in range(len(out) - 1) if out[j] == "-map" and out[j + 1] == "[v]"), None)
        if m is None:
            raise RenderError("VAAPI: в -filter_complex нет выхода [v] — некуда добавить загрузку в GPU")
        out[f + 1] = f"{out[f + 1]};[v]{_VAAPI_UPLOAD}[vhw]"
        out[m + 1] = "[vhw]"
    elif "-vf" in out:
        f = out.index("-vf")
        out[f + 1] = f"{out[f + 1]},{_VAAPI_UPLOAD}"
    else:
        c = out.index("-c:v")
        out[c:c] = ["-vf", _VAAPI_UPLOAD]
    return [out[0], "-vaapi_device", dev] + out[1:]


def probe_encoder(codec: str, *, ffmpeg: str = "ffmpeg", run=None) -> bool:
    """True, если энкодер РЕАЛЬНО работает на этой машине (пробный encode 1 кадра).

    `ffmpeg -encoders` показывает СКОМПИЛИРОВАННЫЕ энкодеры, но не факт поддержки GPU:
    av1_amf есть в сборке, а на AMD RX 6000 инициализация AMF падает («CreateComponent
    (AMFVideoEncoderHW_AV1) failed error 11»). Поэтому — настоящий тестовый encode: 1 кадр
    lavfi → энкодер → null. rc 0 → доступен; ошибка/таймаут/нет ffmpeg → недоступен.
    `run` — точка подмены в тестах (не гоняем реальный ffmpeg)."""
    ffmpeg_bin = shutil.which(ffmpeg) or ffmpeg
    cmd = [
        ffmpeg_bin, "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "color=c=black:s=320x240:d=0.1",
        "-frames:v", "1", "-c:v", codec, "-pix_fmt", "yuv420p",
        "-f", "null", "-",
    ]
    runner = run or (lambda c: subprocess.run(c, capture_output=True, text=True, timeout=30))
    try:
        return runner(_hw_argv(cmd)).returncode == 0
    except (OSError, subprocess.SubprocessError, RenderError):
        return False

# env-переопределение энкодера/профиля (рантайм-конфиг машины рендера поверх render.yaml).
_ENCODER_ENV = "RENDER_ENCODER"
_PROFILE_ENV = "RENDER_PROFILE"


def _is_hevc(codec: str) -> bool:
    """HEVC-семейство (по любому бэкенду): нужен тег hvc1 для совместимости соцсетей/Apple."""
    c = codec.lower()
    return "hevc" in c or "265" in c


def _fmt_time(sec: float) -> str:
    """Секунды → M:SS или H:MM:SS для прогресс-строки."""
    m, s = divmod(int(sec), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _run_ffmpeg_with_progress(
    cmd: list[str],
    *,
    reel_id: str,
    idx: int,
    total: int,
    duration_sec: float,
    cwd: str | None = None,
    batch_encoded_secs: float = 0.0,
    batch_total_secs: float = 0.0,
    batch_wall_sec: float = 0.0,
    background: bool = False,
) -> tuple[int, str]:
    """Запустить ffmpeg с отображением прогресса.

    TTY: перезаписываемая строка с баром, elapsed, ETA.
    Non-TTY / background: одна строка старт + одна строка финиш на клип (нет \\r).
    Возвращает (returncode, stderr_text).
    """
    _CLEAR_EOL = "\033[K"
    _SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
    cmd = _hw_argv(cmd)                      # M156: VAAPI encoder → device + GPU upload; any other → unchanged

    header = f"клип {idx}/{total}: {reel_id} ({_fmt_time(duration_sec)})"
    tty = is_tty() and not background

    if not tty:
        # Non-TTY / background: plain subprocess, one start line, one done line.
        print(f"\n{header}…", flush=True)
        stderr_chunks: list[str] = []
        proc = subprocess.Popen(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", cwd=cwd,
        )
        for line in proc.stderr:
            stderr_chunks.append(line)
        proc.wait()
        wall = time.time()  # approx; no clip_start in this path
        print(f"  ✓ {header} готово", flush=True)
        return proc.returncode, "".join(stderr_chunks)

    # TTY: -progress pipe:1 for live updates.
    prog_cmd = [cmd[0], "-progress", "pipe:1"] + cmd[1:]
    stderr_chunks = []

    proc = subprocess.Popen(
        prog_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", cwd=cwd,
    )

    def _drain_stderr() -> None:
        for line in proc.stderr:
            stderr_chunks.append(line)

    t = threading.Thread(target=_drain_stderr, daemon=True)
    t.start()

    clip_start_wall = time.time()
    tick = 0
    print(f"\n{header}…", flush=True)
    for line in proc.stdout:
        key, _, val = line.strip().partition("=")
        if key == "out_time_ms":
            try:
                clip_elapsed = max(0.0, int(val) / 1_000_000)
                clip_pct = min(100, int(clip_elapsed / duration_sec * 100)) if duration_sec > 0 else 0
                total_encoded = batch_encoded_secs + clip_elapsed
                total_wall = batch_wall_sec + (time.time() - clip_start_wall)
                vps = total_encoded / total_wall if total_wall > 0 else 0.0
                remaining = max(0.0, batch_total_secs - total_encoded)
                eta = remaining / vps if vps > 0 else 0.0
                bar = render_bar(clip_pct)
                spin = _SPINNER[tick % len(_SPINNER)]
                tick += 1
                eta_str = f"  ETA ~{_fmt_time(eta)}" if eta > 1 else ""
                msg = (
                    f"  {bar} {clip_pct:3d}%  "
                    f"{_fmt_time(clip_elapsed)}/{_fmt_time(duration_sec)}"
                    f"  ел {_fmt_time(total_wall)}{eta_str}  {spin}"
                )
                width = shutil.get_terminal_size(fallback=(120, 24)).columns
                if len(msg) > width:
                    msg = msg[:width - 1] + "…"
                sys.stdout.write(f"\r{_CLEAR_EOL}{msg}")
                sys.stdout.flush()
            except (ValueError, ZeroDivisionError):
                pass
        elif key == "progress" and val.strip() == "end":
            bar = render_bar(100)
            total_wall = batch_wall_sec + (time.time() - clip_start_wall)
            sys.stdout.write(
                f"\r{_CLEAR_EOL}  {bar} 100%  "
                f"{_fmt_time(duration_sec)}/{_fmt_time(duration_sec)}"
                f"  ел {_fmt_time(total_wall)}"
            )
            sys.stdout.flush()

    proc.wait()
    t.join(timeout=2)
    print(flush=True)
    return proc.returncode, "".join(stderr_chunks)


class RenderError(Exception):
    """Рендер не удался (нет исходника/inputs/, нет ffmpeg, ffmpeg вернул ошибку)."""


class SourceNotFoundError(RenderError):
    """Исходник для манифеста не найден в inputs/ — видео заархивировано или удалено.

    Отдельный тип: cmd_render перехватывает его до общего RenderError и пропускает
    манифест с предупреждением, а не считает его ошибкой рендера.
    """


def load_manifest(manifests_dir: str | Path, *, name: str = _MANIFEST_NAME) -> Manifest:
    """Прочитать и провалидировать manifest.json из папки `manifests/`.

    Манифест — единственный контракт ОБЛАКО→ЛОКАЛЬ; приходит по Syncthing. Битый/неполный
    файл или нарушение схемы → RenderError на загрузке (fail-fast), без голого traceback.
    """
    path = Path(manifests_dir) / name
    if not path.is_file():
        raise RenderError(f"манифест не найден: {path}")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as e:
        raise RenderError(f"не удалось прочитать манифест {path}: {e}") from e
    try:
        return Manifest.model_validate_json(text)
    except ValidationError as e:
        raise RenderError(f"невалидный манифест {path}:\n{e}") from e


def _ts(seconds: float) -> str:
    """Таймкод для ffmpeg в секундах с миллисекундной точностью."""
    return f"{seconds:.3f}"


def _ts_dur(seconds: float) -> str:
    """Duration for a ffmpeg -t flag: floor to milliseconds so we never include the frame
    that falls exactly on the segment boundary (PTS = duration → not inside [0, duration))."""
    return f"{math.floor(seconds * 1000) / 1000:.3f}"


def _basename_hint(source: str) -> str:
    """Имя файла из `source` независимо от ОС-происхождения строки (POSIX или Windows).

    Это лишь подсказка для быстрого поиска в inputs/; идентичность исходника всё равно
    проверяется по sha256, не по имени.
    """
    win = PureWindowsPath(source).name      # режет и по '\', и по '/'
    posix = PurePosixPath(source).name
    # Берём более короткий результат: тот разделитель «сработал» и отрезал каталоги.
    return win if len(win) <= len(posix) else posix


def _sibling_ffprobe(ffmpeg_bin: str) -> str:
    """ffprobe рядом с резолвнутым ffmpeg (если есть), иначе 'ffprobe' из PATH."""
    sibling = Path(ffmpeg_bin).with_name("ffprobe" + Path(ffmpeg_bin).suffix)
    return str(sibling) if sibling.exists() else "ffprobe"


def _diagnose_crop_space(source: Path, manifest: Manifest, ffmpeg_bin: str) -> None:
    """Диагностика перед рендером: в каком пространстве применяется crop и его размеры ДО
    фильтра. crop-фильтр работает в ОТОБРАЖАЕМОМ кадре (autorotate до -vf). Если реальные
    отображаемые размеры разошлись с записанными в калибровке — предупреждаем (виден разъезд)."""
    from autoreels.core.calibration import _probe_frame_size_for_auto, frame_orientation
    c = manifest.setup.crop
    mf = tuple(manifest.setup.frame)
    head = f"рендер: crop {c.w}×{c.h}@{c.x},{c.y} в отображаемом кадре"
    try:
        disp = _probe_frame_size_for_auto(source, ffprobe=_sibling_ffprobe(ffmpeg_bin))
    except Exception:
        print(f"{head} {mf[0]}×{mf[1]} (по калибровке; ffprobe недоступен)", flush=True)
        return
    print(f"{head} {disp[0]}×{disp[1]} ({frame_orientation(*disp)}, autorotate→crop)", flush=True)
    if disp != mf:
        print(f"  ⚠ отображаемый кадр рендера {disp[0]}×{disp[1]} ≠ калибровки {mf[0]}×{mf[1]} — "
              f"кроп может разъехаться (перекалибруй это видео)", flush=True)


def resolve_source(manifest: Manifest, inputs_dir: str | Path) -> Path:
    """Найти исходник по `manifest.source_sha256` (идентичность по содержимому, не по пути).

    Порядок разрешения:
      1. `manifest.source_path` — абсолютный путь, откуда файл читали при анализе (in-place
         источник лежит там же). Быстрый путь: если файл на месте И хэш совпал — берём его.
      2. `inputs_dir` — сперва по имени-подсказке, затем скан по хэшу (inputs-поток).
      3. `<inputs_dir>-archive/` — то же (заархивированный inputs-источник).
    Совпадение — только по хэшу. Если записанный путь исчез или содержимое изменилось,
    (1) молча пропускается и файл ищется по хэшу в (2)/(3). Ничего не нашли → SourceNotFoundError.
    """
    want = manifest.source_sha256
    if not want:
        raise RenderError("в манифесте нет source_sha256 — нечем идентифицировать исходник")

    scheme = getattr(manifest, "source_hash_scheme", "full")
    hash_fn = state.file_sha256_partial if scheme == "partial-p1" else state.file_sha256

    # 1. Записанный абсолютный путь (in-place — реальное место файла).
    rec = getattr(manifest, "source_path", "")
    if rec:
        rp = Path(rec)
        if rp.is_file() and hash_fn(rp) == want:
            return rp

    # 2+3. inputs/ затем архив (inputs-archive/ рядом): по имени-подсказке, затем скан.
    inputs_dir = Path(inputs_dir)
    archive_dir = inputs_dir.parent / f"{inputs_dir.name}-archive"
    hint = _basename_hint(manifest.source)
    for d in (inputs_dir, archive_dir):
        if not d.is_dir():
            continue
        by_name = d / hint
        ordered: list[Path] = [by_name] if by_name.is_file() else []
        ordered += [p for p in sorted(d.iterdir()) if p.is_file() and p != by_name]
        for p in ordered:
            if hash_fn(p) == want:
                return p

    raise SourceNotFoundError(
        f"исходник не найден по sha256={want[:12]}…: ни по записанному пути "
        f"({rec or '—'}), ни в {inputs_dir}, ни в {archive_dir} "
        f"(имя-подсказка: {hint!r})"
    )


def _bitrate_to_bps(bitrate: str) -> int:
    """'7M'→7_000_000, '128k'→128_000, '900'→900. Для оценки размера и VBV-буфера."""
    s = bitrate.strip()
    mult = 1
    if s and s[-1] in "kK":
        mult, s = 1_000, s[:-1]
    elif s and s[-1] in "mM":
        mult, s = 1_000_000, s[:-1]
    return int(float(s) * mult)


def _bufsize(video_bitrate: str) -> str:
    """VBV-буфер = 2× целевого битрейта ('7M'→'14M'): потолок пиков без раздувания размера."""
    return f"{_bitrate_to_bps(video_bitrate) * 2 // 1_000_000}M"


def estimate_size_mb(*, video_bitrate: str, audio_bitrate: str, duration_sec: float) -> float:
    """Оценка размера выходного mp4 (МБ) = (видео+аудио битрейт) × длительность / 8.

    Быстрая прикидка для отчётов/логов «клип 30с ≈ 26 МБ». Реальный размер ±10-15%
    (контейнер, VBV-колебания), но порядок величины точный — этого хватает.
    """
    total_bps = _bitrate_to_bps(video_bitrate) + _bitrate_to_bps(audio_bitrate)
    return total_bps * duration_sec / 8 / (1024 * 1024)


def _is_amf(codec: str) -> bool:
    return codec.endswith("_amf")


def _is_h264(codec: str) -> bool:
    c = codec.lower()
    return "264" in c


def _web_safe_out_args(faststart: bool) -> list[str]:
    """Container flags for web-safe delivery (go just before the output file).

    - `-movflags +faststart`: moov atom at the front so streaming players can start
      before the whole file arrives (social networks / Yandex Disk web player require it).

    NB: `-avoid_negative_ts make_zero` is deliberately NOT added.  Measured on IMG_6848:
    the AAC encoder emits one priming frame at t=-0.021333 s (normal, handled by a tiny edit
    list); make_zero shifts the whole timeline by that amount to zero the audio minimum, which
    pushes the VIDEO stream to start_time=+0.021 s and inflates audio duration.  That fights the
    priming edit list (which the owner asked to leave alone) and breaks the "both streams start
    at 0" goal.  faststart + the filter-graph PTS reset (setpts/asetpts) already give start=0 on
    every path, as PART 1 confirmed across all six existing sources.
    """
    args: list[str] = []
    if faststart:
        args += ["-movflags", "+faststart"]
    return args


def _video_quality_args(codec: str, preset: str, video_bitrate: str, pix_fmt: str, *,
                        quality: str | None = None, rate_control: str | None = None,
                        qp: int | None = None) -> list[str]:
    """Аргументы rate-control/качества/пиксформата видеоэнкодера.

    По умолчанию — целевой битрейт (`-b:v` + VBV `-maxrate`/`-bufsize`): предсказуемый размер
    одним проходом (важно для соцсетей и для AMF, который без rate-control раздувал файл).
    `-preset` — только у софтверных x26x (у AMF свой).

    Качество AMF (только *_amf): `-quality quality` — режим кодера (часто важнее битрейта);
    `rate_control='cqp'` → `-rc cqp -qp_i qp -qp_p qp+2` ВМЕСТО битрейта (лучше качество,
    размер непредсказуем). Диагностика: softness — от AMF, а не от 5 Мбит/с.
    """
    args: list[str] = []
    if codec in _SOFTWARE_X26X:
        # -g 30: ~1 s keyframe interval at 30 fps — suits streaming; libx264/x265 default (250) is
        # too sparse for cloud-streaming players that need a keyframe to seek/start quickly.
        args += ["-preset", preset, "-g", "30"]
    if _is_amf(codec) and quality:
        args += ["-quality", quality]
    if _is_vaapi(codec):
        # M158: VAAPI without a rate-control mode picks its own (RX 580: constant QP) and ignores -b:v / -maxrate —
        # m156 clips came out at 7.0 Mbit/s against 4.9 from videotoolbox at the same profile.
        args += ["-rc_mode", "VBR"]
    if _is_amf(codec) and rate_control == "cqp" and qp is not None:
        # Постоянный QP: качество приоритетно, размер плавает (для hevc_hq).
        args += ["-rc", "cqp", "-qp_i", str(qp), "-qp_p", str(qp + 2), "-pix_fmt", pix_fmt]
    else:
        args += [
            "-b:v", video_bitrate,
            "-maxrate", video_bitrate,
            "-bufsize", _bufsize(video_bitrate),
            "-pix_fmt", pix_fmt,
        ]
    # HEVC в mp4 без тега hvc1 муксится как hev1 — Apple/Safari/часть соцсетей не проигрывают.
    if _is_hevc(codec):
        args += ["-tag:v", "hvc1"]
    # H.264 High profile: универсально совместимый delivery-профиль (libx264 с yuv420p и так High,
    # у videotoolbox/amf профиль по умолчанию Main — задаём High явно).
    if _is_h264(codec):
        args += ["-profile:v", "high"]
    return args


def build_cut_cmd(
    ffmpeg: str,
    source: str | Path,
    start: float,
    end: float,
    out: str | Path,
    *,
    codec: str,
    preset: str,
    cq: int = 23,
    video_bitrate: str = "7M",
    pix_fmt: str = "yuv420p",
    faststart: bool = True,
    audio_codec: str,
    audio_bitrate: str,
    vf: str | None = None,
    af: str | None = None,
    music_path: str | Path | None = None,
    filter_complex: str | None = None,
    quality: str | None = None,
    rate_control: str | None = None,
    qp: int | None = None,
    pre_roll: float = 0.0,
) -> list[str]:
    """Собрать команду ffmpeg: вырезать окно start→end из `source`.

    Без `vf` — рез КАК ЕСТЬ (R1a, горизонтальный <id>_raw.mp4). С `vf` — добавляется
    видеофильтр (R1b: `crop=…,scale=…` → вертикальный <id>.mp4). Чистая функция (без ФС) —
    единица, которую проверяют тесты сборки команды. Seek по входу (`-ss` до `-i`) +
    `-t` (длительность) — быстрый рез с перекодированием.

    Rate-control — целевой битрейт (`video_bitrate`) под соцсети: компактный файл сразу,
    без второго прохода. `faststart` кладёт moov-atom в начало (совместимость соцсетей).
    `cq` больше не влияет на команду (битрейт-режим), оставлен для совместимости вызовов.

    `pre_roll` — seek this many seconds before `start` so the decoder crosses a keyframe
    boundary and has settled by the time the first content frame arrives. trim=start={start}
    (video) / atrim=start={start} (audio) remove the pre-roll from the encoded output.
    Not applied to the filter_complex (music) path — timing offsets in that graph are relative
    to the source start and would need separate adjustments.
    """
    duration = round(end - start, 3)
    quality_args = _video_quality_args(codec, preset, video_bitrate, pix_fmt,
                                       quality=quality, rate_control=rate_control, qp=qp)
    if filter_complex and music_path:
        # Микс с музыкой: второй вход (`-stream_loop -1` — зациклить трек), filter_complex вместо
        # -vf/-af, явные -map выходов графа ([v]/[a]). Длину задаёт `-t` + amix duration=first.
        return [
            str(ffmpeg), "-y", "-loglevel", "error",
            "-ss", _ts(start),
            *input_args(source),
            "-stream_loop", "-1", "-i", str(music_path),
            "-t", _ts(duration),
            "-filter_complex", filter_complex,
            "-map", "[v]", "-map", "[a]",
            "-c:v", codec, *quality_args,
            "-c:a", audio_codec, "-b:a", audio_bitrate, "-ar", "48000",
            *_web_safe_out_args(faststart),
            str(out),
        ]
    if filter_complex:
        # Single-window overlay (two-shot within window, no music). Pre-roll baked into the
        # filter_complex as trim=start={pr}; input seeked to start-pr.
        pr = min(pre_roll, start) if pre_roll > 0 else 0.0
        return [
            str(ffmpeg), "-y", "-loglevel", "error",
            "-ss", _ts(start - pr),
            *input_args(source),
            "-t", _ts(duration),
            "-filter_complex", filter_complex,
            "-map", "[v]", "-map", "[a]",
            "-c:v", codec, *quality_args,
            "-c:a", audio_codec, "-b:a", audio_bitrate, "-ar", "48000",
            *_web_safe_out_args(faststart),
            str(out),
        ]
    # Decoder warm-up: seek pre_roll seconds before start; after input-side seek, ffmpeg resets
    # frame PTS to 0, so trim uses the relative offset (pr), not the source-absolute start time.
    # pr = 0 → identical to the old path.
    pr = min(pre_roll, start) if pre_roll > 0 else 0.0
    vf_trim = f"trim=start={_num(pr)},setpts=PTS-STARTPTS"
    af_trim = f"atrim=start={_num(pr)},asetpts=PTS-STARTPTS"
    vf_full = f"{vf_trim},{vf}" if (pr > 0 and vf) else (vf_trim if pr > 0 else vf)
    af_full = f"{af_trim},{af}" if (pr > 0 and af) else (af_trim if pr > 0 else af)
    return [
        str(ffmpeg), "-y", "-loglevel", "error",
        # autorotate (ПО УМОЛЧАНИЮ, без -noautorotate): rotation-метаданные применяются ДО
        # -vf, поэтому crop-фильтр видит кадр в ОТОБРАЖАЕМОМ пространстве — том же, что и
        # калибратор (тоже autorotate). Кадр НЕ поворачиваем сами (никакого transpose):
        # вертикальность рилса даёт кроп внутри отображаемого кадра.
        "-ss", _ts(start - pr),
        *(["-t", _ts_dur(pr + duration)] if pr > 0 else []),  # input-side limit
        *input_args(source),
        "-t", _ts(duration),
        *(["-vf", vf_full] if vf_full else []),
        *(["-af", af_full] if af_full else []),
        "-c:v", codec,
        *quality_args,
        "-c:a", audio_codec,
        "-b:a", audio_bitrate, "-ar", "48000",
        *_web_safe_out_args(faststart),
        str(out),
    ]


_FPS_FALLBACK = 30.0
_FPS_MAX_PLAUSIBLE = 1000.0  # rejects container timebases like 90000/1
# Decoder warm-up: seek this far before each window start so the decoder has settled before
# the first content frame arrives. Covers the ~1 s keyframe interval of typical phone footage
# with a 1 s safety margin. build_cut_cmd and build_concat_cmd both honour this.
_PRE_ROLL_SEC = 2.0


def _parse_fps_token(token: str) -> float:
    """Parse 'num/den' or 'num' fps token; returns 0.0 if unparseable or implausible."""
    token = token.strip().rstrip(",;")
    num, _, den = token.partition("/")
    try:
        fps = float(num) / float(den or "1")
    except (ValueError, ZeroDivisionError):
        return 0.0
    return fps if 0 < fps <= _FPS_MAX_PLAUSIBLE else 0.0


_STANDARD_FPS = (23.976, 24.0, 25.0, 29.97, 30.0, 48.0, 50.0, 59.94, 60.0, 90.0, 120.0)
_VFR_GAP = 0.05          # avg_frame_rate this far (share) from r_frame_rate = a variable-rate file
_VFR_SNAP = 0.03         # a cadence this close to a standard rate is that rate
_VFR_PROBE_SEC = 60      # how much of the file the cadence is read from


def _probe_source_fps(source, ffprobe: str) -> float:
    """Source video frame rate (frames/sec) via ffprobe.

    The fields are read BY KEY: ffprobe prints r_frame_rate before avg_frame_rate whatever order
    -show_entries names them, and a positional csv read took the first one (M47).
      * constant rate (avg within _VFR_GAP of r): r_frame_rate, as before — no change for such
        sources; avg when r is missing;
      * variable rate (they differ more): neither is a rate anyone recorded at. A Pixel phone file
        says r=120/1, avg≈27.05 (33 ms frames with runs of 37 ms ones); rendering it at 120 fps made
        every frame-based tolerance 4× too tight (Pxl 1129: all clips failed the a/v check, r07 the
        duration invariant). The rate is the median frame interval of the first _VFR_PROBE_SEC s,
        snapped to a standard rate within _VFR_SNAP (→ 30).
    Implausible values (container timebase 90000/1) are rejected; on failure a warning and
    _FPS_FALLBACK, so a probe quirk never aborts a render.
    """
    r, avg, out = _probe_rate_fields(source, ffprobe)
    fps = r or avg
    if _is_vfr(r, avg):
        cadence = _vfr_cadence_fps(source, ffprobe)
        if cadence > 0:
            fps = cadence

    if not fps > 0:
        import sys as _sys
        print(
            f"warning: could not determine frame rate for {Path(source).name!r} "
            f"(raw: {out!r}); using fallback {_FPS_FALLBACK} fps",
            file=_sys.stderr,
        )
        return _FPS_FALLBACK
    return fps


def _probe_rate_fields(source, ffprobe: str) -> tuple[float, float, str]:
    """(r_frame_rate, avg_frame_rate, raw ffprobe output) of the first video stream, read by key;
    an unparseable or implausible field is 0.0."""
    out = subprocess.run(
        [ffprobe, "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=avg_frame_rate,r_frame_rate",
         "-of", "default=noprint_wrappers=1", *probe_input_args(source)],
        capture_output=True, text=True, check=False,
    ).stdout.strip()
    vals: dict[str, float] = {}
    for line in out.splitlines():
        key, sep, val = line.partition("=")
        if sep:
            vals[key.strip()] = _parse_fps_token(val)
    return vals.get("r_frame_rate", 0.0), vals.get("avg_frame_rate", 0.0), out


def _is_vfr(r: float, avg: float) -> bool:
    return avg > 0 and r > 0 and abs(r - avg) > _VFR_GAP * max(r, avg)


def _probe_source_vfr(source, ffprobe: str) -> bool:
    """True for a variable-frame-rate source (avg_frame_rate more than _VFR_GAP off r_frame_rate)."""
    r, avg, _ = _probe_rate_fields(source, ffprobe)
    return _is_vfr(r, avg)


def _cfr_chain(fps: float, frames: int) -> str:
    """Video filters that make one input of a variable-rate source exactly `frames` frames at `fps`
    (M48): `fps` re-times to a constant rate, `tpad` clones the last frame so there are enough,
    `trim` cuts to the count. Without it a window of a phone file (33/37 ms frames) came out up to a
    frame short; over a clip's windows the video ran 41–66 ms shorter than the audio (Pxl 1129:
    web-safe a/v check failed on 16 of 18 clips) and lip sync drifted window by window."""
    return (f",fps={_num(fps)},tpad=stop_mode=clone:stop=3,trim=end_frame={int(frames)},"
            f"setpts=PTS-STARTPTS")


def _vfr_cadence_fps(source, ffprobe: str) -> float:
    """Frame rate of a variable-rate file from its real frame intervals (median of the first
    _VFR_PROBE_SEC s of packet timestamps, sorted — B-frames come out of order), snapped to a
    standard rate within _VFR_SNAP. 0.0 when it cannot be read."""
    out = subprocess.run(
        [ffprobe, "-v", "error", "-select_streams", "v:0", "-read_intervals", f"%+{_VFR_PROBE_SEC}",
         "-show_entries", "packet=pts_time", "-of", "csv=p=0", *probe_input_args(source)],
        capture_output=True, text=True, check=False,
    ).stdout
    pts = []
    for tok in out.split():
        try:
            pts.append(float(tok.strip(",")))
        except ValueError:
            continue
    pts.sort()
    deltas = sorted(b - a for a, b in zip(pts, pts[1:]) if b - a > 1e-4)
    if len(deltas) < 10:
        return 0.0
    fps = 1.0 / deltas[len(deltas) // 2]
    best = min(_STANDARD_FPS, key=lambda f: abs(f - fps))
    if abs(best - fps) <= _VFR_SNAP * best:
        fps = best
    return fps if 0 < fps <= _FPS_MAX_PLAUSIBLE else 0.0


def _probe_duration_sec(path, ffprobe: str) -> float | None:
    """Video-stream duration (seconds) of a rendered file, or None if it can't be read.

    Uses the video stream duration (not format/container duration) so that AAC encoder priming
    delay in the concat step does not inflate the measured value and trip the invariant.

    Used only by the post-render playback-duration invariant — a read failure must not mask a
    real render, so it degrades to None (skip the check) rather than raising.
    """
    out = subprocess.run(
        [ffprobe, "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=duration", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, check=False,
    ).stdout.strip()
    try:
        return float(out)
    except ValueError:
        return None


def _check_synth_tail_seam(
    path: Path, cut_out_sec: float, fps: float, ffmpeg_bin: str
) -> str | None:
    """SSIM between last body frame and first tail frame. Returns error string if < 0.85."""
    import re as _re
    half_f = 0.5 / max(fps, 1.0)
    t0 = max(0.0, cut_out_sec - half_f)
    t1 = cut_out_sec + half_f
    try:
        result = subprocess.run(
            [ffmpeg_bin,
             "-ss", _ts(t0), "-frames:v", "1", "-i", str(path),
             "-ss", _ts(t1), "-frames:v", "1", "-i", str(path),
             "-filter_complex", "[0:v][1:v]ssim",
             "-f", "null", "-"],
            capture_output=True, text=True, check=False, timeout=20,
        )
        m = _re.search(r'All:([\d.]+)', result.stderr + result.stdout)
        if m:
            ssim = float(m.group(1))
            if ssim < 0.85:
                return f"tail-seam SSIM {ssim:.3f} < 0.85 — tail may bypass body crop"
            return None
        # M135: a check that could not measure says so instead of passing silently
        return f"tail-seam SSIM not measured (ffmpeg printed no value, rc {result.returncode})"
    except Exception as e:  # noqa: BLE001
        return f"tail-seam SSIM not measured ({e})"


def _check_freezedetect(path: Path, ffmpeg_bin: str) -> list[tuple[float, float, float]]:
    """Run freezedetect on a rendered clip; return (start, end, dur) tuples for each frozen span.

    Uses d=1.0 so only freezes >= 1 s are returned — anything shorter is not a render defect.
    Returns [] when the clip cannot be read (degraded, not raised — same contract as _probe_duration_sec).
    """
    result = subprocess.run(
        [ffmpeg_bin, "-i", str(path), "-vf", "freezedetect=n=-60dB:d=1.0",
         "-map", "0:v", "-f", "null", "-"],
        capture_output=True, text=True, check=False,
    )
    freezes: list[tuple[float, float, float]] = []
    start: float | None = None
    for line in result.stderr.splitlines():
        if "freeze_start:" in line:
            try:
                start = float(line.split("freeze_start:")[-1].strip())
            except ValueError:
                pass
        elif "freeze_duration:" in line and start is not None:
            try:
                dur = float(line.split("freeze_duration:")[-1].strip())
                end = start + dur
                freezes.append((start, end, dur))
                start = None
            except ValueError:
                pass
    return freezes


def _try_lock_dir(out_dir: Path):
    """Non-blocking exclusive lock on out_dir/.render.lock. Returns file handle or None if busy."""
    lock_path = out_dir / ".render.lock"
    try:
        fd = open(lock_path, "w")  # noqa: SIM115 — intentional manual lifecycle
    except OSError:
        return None
    try:
        import fcntl  # POSIX only; ImportError = Windows (skip locking)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except ImportError:
        pass
    except OSError:
        fd.close()
        return None
    return fd


def _unlock_dir(fd) -> None:
    if fd is None:
        return
    try:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_UN)
    except (ImportError, OSError):
        pass
    try:
        fd.close()
    except OSError:
        pass


_ERROR_FILES = ("ERROR.mp4", "error.txt", "integrity.txt")


def _write_error_note(out_dir: Path, rid: str, errors: Sequence[str], codec: str) -> None:
    """M212c (m212: r01.ERROR.mp4 of prew_isaev_danny with no reason anywhere — it went to the console only): the reasons
    of a failed clip beside its .ERROR.mp4, with when, where and with which codec it was rendered."""
    import datetime as _dt
    import socket as _socket
    head = f"# {_dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {_socket.gethostname()} {codec}"
    try:
        (out_dir / f"{rid}.error.txt").write_text(
            head + "\n" + "\n".join(e.strip() for e in errors) + "\n", encoding="utf-8")
    except OSError:
        pass


def _park_stale_errors(out_dir: Path, rid: str) -> list[Path]:
    """M212c (m212: r03.integrity.txt of an h264 render on gamebox lay beside a clean hevc r03.mp4 rendered on the Mac
    18 minutes later; the failing file itself was deleted, so it could not be probed — M180's aim lost): a clip that
    renders clean moves its previous error files (<rid>.ERROR.mp4, .error.txt, .integrity.txt) to _errors/ with the
    time of the failed render, so the gate folder describes the current clip and the evidence stays."""
    import datetime as _dt
    found = [out_dir / f"{rid}.{suffix}" for suffix in _ERROR_FILES if (out_dir / f"{rid}.{suffix}").exists()]
    if not found:
        return []
    stamp = _dt.datetime.fromtimestamp(min(f.stat().st_mtime for f in found)).strftime("%Y%m%d-%H%M%S")
    dest = out_dir / "_errors"
    moved = []
    try:
        dest.mkdir(exist_ok=True)
        for f in found:
            target = dest / f"{rid}.{stamp}.{f.name[len(rid) + 1:]}"
            f.replace(target)
            moved.append(target)
    except OSError:
        pass
    return moved


def _check_integrity(path: Path, ffmpeg_bin: str) -> str:
    """Run ffmpeg container-level check on `path`. Returns stderr text or '' if clean.
    Uses -codec copy to skip decode: VideoToolbox HEVC + concat filtergraph produces benign
    null-muxer DTS warnings during full decode (1/600 tb rounding artifact) that do not
    reflect actual container or playback issues.
    """
    result = subprocess.run(
        [ffmpeg_bin, "-v", "error", "-i", str(path), "-codec", "copy", "-f", "null", "-"],
        capture_output=True, text=True, check=False,
    )
    return result.stderr.strip()


def _moov_before_mdat(path: Path) -> bool | None:
    """True if the top-level `moov` atom precedes `mdat` (faststart — streaming players can
    start before the whole file arrives).  None if neither atom is found (unreadable)."""
    import struct
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        return None
    i, n = 0, len(data)
    moov_at = mdat_at = None
    while i + 8 <= n:
        sz = struct.unpack(">I", data[i:i + 4])[0]
        typ = data[i + 4:i + 8]
        hdr = 8
        if sz == 1:
            if i + 16 > n:
                break
            sz = struct.unpack(">Q", data[i + 8:i + 16])[0]
        elif sz == 0:
            sz = n - i
        if typ == b"moov" and moov_at is None:
            moov_at = i
        elif typ == b"mdat" and mdat_at is None:
            mdat_at = i
        if moov_at is not None and mdat_at is not None:
            break
        if sz < hdr:
            break
        i += sz
    if moov_at is None or mdat_at is None:
        return None
    return moov_at < mdat_at


def _volumedetect_mean_db(path: Path, ffmpeg_bin: str, *, duration: float,
                          ignore_editlist: bool = False) -> float | None:
    """Mean volume (dB) over the first `duration` seconds, normal or edit-list-ignoring decode.
    None if volumedetect produced no reading (e.g. no audio)."""
    pre = ["-ignore_editlist", "1"] if ignore_editlist else []
    result = subprocess.run(
        [ffmpeg_bin, "-nostats", "-hide_banner", *pre, "-i", str(path),
         "-t", f"{duration:.3f}", "-af", "volumedetect", "-f", "null", "-"],
        capture_output=True, text=True, check=False,
    )
    for line in result.stderr.splitlines():
        if "mean_volume" in line:
            try:
                return float(line.split(":")[1].strip().replace(" dB", ""))
            except (ValueError, IndexError):
                return None
    return None


def _audio_packet_irregularities(path: Path, ffprobe: str) -> tuple[int, float] | None:
    """(number of audio packets whose duration is not the codec frame, longest packet in s).

    The frame duration is the most common packet duration; the first packet (encoder priming,
    negative pts) and the last packet (stream tail) are exempt. None if ffprobe gives nothing."""
    r = subprocess.run([ffprobe, "-v", "error", "-select_streams", "a:0", "-show_entries",
                        "packet=duration_time", "-of", "csv=p=0", str(path)],
                       capture_output=True, text=True, check=False)
    durs = []
    for line in r.stdout.split():
        try:
            durs.append(float(line.strip(",")))
        except ValueError:
            continue
    if len(durs) < 3:
        return None
    from collections import Counter
    frame = Counter(round(d, 6) for d in durs).most_common(1)[0][0]
    body = durs[1:-1]
    bad = [d for d in body if abs(d - frame) > 1e-4]
    return len(bad), max(durs[1:-1] or [0.0])


def _check_web_safe(path: Path, ffmpeg_bin: str, *, require_h264: bool,
                    fps: float = 30.0) -> list[str]:
    """Permanent web-safe delivery check for a rendered clip (Yandex Disk / social web players).

    Targets the real risks that make a web player drop the opening seconds or refuse the file:
      - delivery codec: video H.264 (when the delivery profile is h264) and audio AAC-LC;
      - moov atom at the front (faststart) so the player can start streaming;
      - both stream start_time == 0 (no delayed stream start);
      - |audio − video duration| < 1 frame (streams stay in sync to the end);
      - first 3 s audio not silent, and normal-decode vs -ignore_editlist decode agree within
        3 dB (a player that ignores the edit list must still hear the same opening audio — this
        is the exact mechanism behind the reported 3 s of missing sound).
      - every audio packet lasts one codec frame (except priming and the last packet): irregular
        packet durations are broken timestamps — players that follow them drift the sound against
        the picture, Yandex Disk garbles the opening (M27).

    `require_h264`: True for the default h264 delivery (non-H.264 video → [ERROR]); False when the
    operator deliberately rendered a non-web-safe codec (hevc/av1) — then codec is a warning only.
    Returns a list of "[ERROR] ..." strings (empty = web-safe).  Warnings are printed directly.
    """
    ffprobe = _sibling_ffprobe(ffmpeg_bin)
    errors: list[str] = []

    # Stream codecs + start_time + duration, one ffprobe call.
    probe = subprocess.run(
        [ffprobe, "-v", "error", "-show_entries",
         "stream=codec_type,codec_name,profile,start_time,duration",
         "-of", "json", str(path)],
        capture_output=True, text=True, check=False,
    )
    import json as _json
    try:
        streams = _json.loads(probe.stdout).get("streams", [])
    except _json.JSONDecodeError:
        return ["[ERROR] web-safe: ffprobe could not read streams"]

    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if v is None:
        errors.append("[ERROR] web-safe: no video stream")
    if a is None:
        errors.append("[ERROR] web-safe: no audio stream")

    # Codec family.
    if v is not None:
        vcodec = (v.get("codec_name") or "").lower()
        if vcodec != "h264":
            msg = f"video codec is {vcodec or '?'}, not h264"
            if require_h264:
                errors.append(f"[ERROR] web-safe: {msg}")
            else:
                print(f"  warning: web-safe: {msg} — web players may transcode and drop audio",
                      flush=True)
    if a is not None:
        acodec = (a.get("codec_name") or "").lower()
        if acodec != "aac":
            errors.append(f"[ERROR] web-safe: audio codec is {acodec or '?'}, not aac(-LC)")

    # Stream start_time == 0 (both).
    for s, label in ((v, "video"), (a, "audio")):
        if s is None:
            continue
        try:
            st = float(s.get("start_time", "0"))
        except (ValueError, TypeError):
            st = 0.0
        if abs(st) > 1e-3:
            errors.append(f"[ERROR] web-safe: {label} stream start_time={st:.3f}s (must be 0)")

    # |audio − video duration| < 1 frame.
    try:
        vdur = float(v.get("duration")) if v and v.get("duration") else None
        adur = float(a.get("duration")) if a and a.get("duration") else None
    except (ValueError, TypeError):
        vdur = adur = None
    if vdur is not None and adur is not None:
        frame = 1.0 / fps if fps > 0 else 1.0 / 30.0
        if abs(adur - vdur) >= frame:
            errors.append(
                f"[ERROR] web-safe: audio/video duration differ by {abs(adur - vdur) * 1000:.0f} ms "
                f"(a={adur:.3f}s v={vdur:.3f}s, >= 1 frame)"
            )

    # Audio timeline: every AAC packet lasts one frame (1024 samples) except the priming packet
    # and the last one. Irregular durations = broken timestamps (M27: 1-sample packets + one
    # 2.36 s packet) → A/V drift in players that follow timestamps, garbled start on web players.
    if a is not None:
        irr = _audio_packet_irregularities(path, ffprobe)
        if irr is not None and irr[0] > 0:
            errors.append(
                f"[ERROR] web-safe: audio timestamps irregular — {irr[0]} packet(s) with a non-frame "
                f"duration, longest {irr[1]:.3f}s (audio drifts against video; web players garble the start)"
            )

    # moov before mdat (faststart).
    moov_ok = _moov_before_mdat(path)
    if moov_ok is False:
        errors.append("[ERROR] web-safe: moov atom after mdat (not faststart) — streaming players stall")

    # First 3 s audio: not silent, and normal vs ignore-editlist within 3 dB.
    if a is not None:
        normal = _volumedetect_mean_db(path, ffmpeg_bin, duration=3.0)
        ignore = _volumedetect_mean_db(path, ffmpeg_bin, duration=3.0, ignore_editlist=True)
        if normal is None:
            errors.append("[ERROR] web-safe: no audio in first 3 s (volumedetect read nothing)")
        else:
            if normal <= -45.0:
                errors.append(f"[ERROR] web-safe: first 3 s silent ({normal:.1f} dB)")
            if ignore is not None and abs(normal - ignore) > 3.0:
                errors.append(
                    f"[ERROR] web-safe: first 3 s audio differs with/without edit list "
                    f"({normal:.1f} vs {ignore:.1f} dB, >3 dB) — web player would lose opening sound"
                )
    return errors


def _snap_windows_to_frames(segments, fps: float):
    """Quantise each playback window's start/end onto the source frame grid (1/fps).

    Why: ffmpeg cuts video to whole frames but audio to the sample. A window whose length is not
    an integer number of frames therefore renders with up to one frame of audio-vs-video mismatch;
    concatenated windows accumulate that mismatch (measured: r11 drifted 0→−30→−33→−60 ms across
    three segments), then `-shortest` hides it by clamping only the TOTAL at the end — equal totals,
    desynced middle. Snapping every boundary onto the frame grid makes each window a whole number of
    frames, so its audio and video are the same length and nothing accumulates (measured: 0 ms at
    every boundary after the fix). Applied only on the multi-window path; a single window keeps the
    byte-identical fast -ss/-t cut.
    """
    return [s.model_copy(update={"start": round(s.start * fps) / fps,
                                 "end":   round(s.end   * fps) / fps})
            for s in segments]


def _planned_end_on_grid(segs, last_ae: float | None, next_onset: float | None, fps: float):
    """The final end of a planned reel on the frame grid (REEL_SPEC §4.2), after _snap_windows_to_frames.

    * Nearest-frame rounding must never cut the last word: an end that fell before the word's audible end
      goes UP to the next frame — unless that frame is past the next speech.
    * M80 (PXL_20260729_copy r02, local transcript: «регулярно.» ends at 220.471 exactly where the next word
      starts; at 29.97 fps the plan's end rounded UP to 220.487 — 16 ms of the next word in the clip, render
      [ERROR] «next speech before clip end»): nearest-frame rounding must never cross the next speech either —
      such an end goes DOWN to the last frame at least 10 ms before it (at most one frame of the fading tail).
    * M83b (IMG_6848 r02/r05 at 60 fps: the last word ends exactly where the next speech starts; the 10 ms
      margin plus the frame floor cut 20–22 ms of the word — render [ERROR] «last word cut», which allows one
      frame): when the margin would cut more than one frame of the last word, the end is the last frame not
      after the next speech instead (the next-speech checks allow 10 ms; the word loses at most one frame).
    """
    if not segs:
        return segs
    end = segs[-1].end
    if last_ae is not None and end < last_ae - 1e-6:
        up = math.ceil(last_ae * fps - 1e-6) / fps
        if next_onset is None or up <= next_onset:
            end = up
    if next_onset is not None and end > next_onset - 0.01 + 1e-9:
        down = math.floor((next_onset - 0.01) * fps + 1e-6) / fps
        if last_ae is not None and down < last_ae - 1.0 / fps - 1e-6:
            down = math.floor(next_onset * fps + 1e-6) / fps     # M83b: words touch — never more than a frame of the word
        end = max(down, segs[-1].start + 1.0 / fps)
    if end == segs[-1].end:
        return segs
    return list(segs[:-1]) + [segs[-1].model_copy(update={"end": end})]


def _expected_output_duration(windows, *, xfade_sec: float = 0.0, speed: float = 1.0,
                              seam_xfades=None) -> float:
    """Length ffmpeg emits for these playback windows — the single source of truth shared by the
    concat graph's xfade offsets (`_concat_segments_graph`) and the post-render duration invariant.

    Plain concat (xfade_sec=0 or a single window): bare sum of window durations.

    Xfade path: each xfade seam subtracts its duration from the running total.
    seam_xfades (list[float] of length N-1): per-seam override; takes precedence over xfade_sec.
    """
    if not windows:
        return 0.0
    out_len = windows[0].end - windows[0].start
    for k, w in enumerate(windows[1:]):
        out_len += w.end - w.start
        xf = seam_xfades[k] if seam_xfades is not None else xfade_sec
        if xf > 0:
            out_len -= xf
    return out_len / speed if speed else out_len


def _compute_word_end_out(word_end: float, segs, speed: float,
                          seam_xfades=None, xfade_sec: float = 0.0) -> float:
    """Convert audio-detected word_end (source time, within the last segment) to output timeline.

    Mirrors _expected_output_duration: sums previous segment durations (minus seam xfades) then
    adds the within-last-segment offset, divided by speed.
    """
    out_acc = 0.0
    for i, s in enumerate(segs[:-1]):
        out_acc += s.end - s.start
        xf = seam_xfades[i] if seam_xfades is not None else xfade_sec
        out_acc -= xf
    out_acc += word_end - segs[-1].start
    return out_acc / speed if speed else out_acc


def _duration_within_tolerance(actual: float, expected: float, fps: float) -> bool:
    """True when a rendered clip's length matches the expected length closely enough.

    Tolerance is 2.5 frames at the OUTPUT fps (caller passes 30.0):
    - 1 frame: xfade boundary (offset + xf = left_input_duration at exact frame boundary;
      hevc_videotoolbox with VFR source can include one extra frame at the transition).
    - 1 frame: encoder artifact (hevc_videotoolbox sometimes writes the last frame with duration
      2/fps instead of 1/fps, inflating the container duration by one frame period).
    - 0.5 frame: rounding headroom so a 2-frame deviation never fails on floating-point dust.
    Smallest defect still caught: >2.5 frames = 83 ms at 30 fps — well below a lost tail (≥1.5 s)
    or any dropped-crossfade accumulation. Scales with fps.
    """
    return abs(actual - expected) <= 2.5 / fps + 1e-6


def _assert_windows_frame_aligned(windows, fps: float) -> None:
    """Sync invariant: every playback window spans a whole number of source frames.

    A frame-aligned window has equal audio and video length (video cut to whole frames, audio to
    the sample land on the same boundary), so per-segment audio and video match within one audio
    sample and no lip-sync drift can accumulate across the concat. This replaces the old end-of-file
    total-duration check, which `-shortest` made vacuous: it is verified on the exact windows handed
    to ffmpeg, so a boundary that is not frame-aligned fails the render instead of drifting silently.
    """
    for i, (_st, dur) in enumerate(windows):
        frames = dur * fps
        off = abs(frames - round(frames))
        if off > 1e-4:
            raise RenderError(
                f"segment {i}: {dur:.4f}s at {fps:.3f} fps = {frames:.4f} frames — not frame-aligned; "
                f"audio and video would differ by {off / fps * 1000:.1f} ms (lip-sync drift)"
            )


def _input_groups(segments, seam_xfades=None, video_xfade_sec: float = 0.0) -> list[list[int]]:
    """Segment indices that share one ffmpeg input: a run of filler-cut pieces of one planned window
    (Segment.window_cut, REEL_SPEC §1.4) joined by hard cuts. Every other segment is its own input
    (the pre-§1.4 graph, unchanged)."""
    groups: list[list[int]] = []
    for i, s in enumerate(segments):
        hard = (seam_xfades[i - 1] <= 0) if (seam_xfades is not None and i > 0) else video_xfade_sec <= 0
        if (i > 0 and getattr(s, "window_cut", False) and hard
                and s.start >= segments[i - 1].end - 1e-6):
            groups[-1].append(i)
        else:
            groups.append([i])
    return groups


def _group_shot_filter(idx: list[int], segments, segment_vfs, segment_overlays, offsets) -> tuple | None:
    """(kind, a, b): how one shared input is framed after its cut stretches are dropped —
    ("vf", vf, None) for one framing throughout, ("overlay", (wide_vf, close_vf), enable) when the
    close shot is on for parts of it (enable in the run's output time). None = cannot tell."""
    wide = close = None
    spans: list[tuple[float, float]] = []
    vfs = set()
    for j, i in enumerate(idx):
        s = segments[i]
        ovl = segment_overlays[i] if segment_overlays else None
        svf = segment_vfs[i] if segment_vfs else None
        dur = s.end - s.start
        if ovl:
            wide, close = ovl[0], ovl[1]
            for c0, c1 in s.close_intervals:
                spans.append((offsets[j] + c0, offsets[j] + c1))
            vfs.add(None)
        else:
            vfs.add(svf)
            if s.shot == "close":
                close = svf if close is None else close
                spans.append((offsets[j], offsets[j] + dur))
            else:
                wide = svf if wide is None else wide
    if not spans:
        return ("vf", next(iter(vfs)), None) if len(vfs) == 1 else None
    if wide is None or close is None:
        if len(vfs) == 1 and None not in vfs and all(segments[i].shot == "close" for i in idx):
            return ("vf", next(iter(vfs)), None)
        return None
    enable = "+".join(f"between(t,{_num(a)},{_num(b)})" for a, b in spans)
    return ("overlay", (wide, close), enable)


def _concat_segments_graph(segments, edge_fade_sec: float, *,
                           video_xfade_sec: float = 0.0,
                           pre_roll: float = 0.0,
                           segment_vfs: list[str] | None = None,
                           seam_xfades: list[float] | None = None,
                           seam_xfade_visual_durations: list[float] | None = None,
                           segment_overlays: "list[tuple[str, str, str] | None] | None" = None,
                           cfr: "tuple[float, list[int]] | None" = None,
                           window_rates: list[float] | None = None,
                           rate_fps: float | None = None,
                           seam_dip_ms: int | None = None,
                           ) -> tuple[str, str, str]:
    """Filtergraph prefix that joins N pre-seeked inputs (one per window) in playback order.

    Each window is a SEPARATE ffmpeg input, opened with its own input-side `-ss`/`-t` (see
    build_concat_cmd), so input i already carries exactly window i's frames: here we only reset the
    PTS (`setpts=PTS-STARTPTS`) and concat. Nothing is trimmed from a shared decode, so a cold-open
    hook that sits LATER in the source than the body no longer forces ffmpeg to buffer every frame
    between them — that unbounded buffering was the OOM on long cold opens.

    `pre_roll > 0`: build_concat_cmd has seeked each input up to `pre_roll` seconds before the
    window start so the decoder settles before the content frame arrives. After input-side seek,
    ffmpeg resets frame PTS to 0, so the pre-roll is stripped with `trim=start={pr}` (relative),
    where `pr = min(pre_roll, s.start)`, then `setpts=PTS-STARTPTS` resets the output to PTS=0.

    Video: when `video_xfade_sec > 0`, joins with a chain of xfade filters (one per seam) so the
    pose change is masked by a short dissolve; the output is shorter than the segment sum by
    (N−1)×video_xfade_sec. When 0, plain hard concat — byte-identical to the pre-xfade path.

    Audio is joined with plain concat (no crossfade) after micro edge fades (`edge_fade_sec`, default
    10 ms). Unlike a crossfade, edge fades do not overlap the sides → audio length = video sum (not
    the shorter xfade-adjusted length); -shortest in build_concat_cmd trims it to the video.
    `cfr` (M48, variable-frame-rate sources only): (fps, frames of each input) — every input is made
    exactly that many frames at that rate (_cfr_chain). None = the graph as before.
    Returns (prefix, [vseg], [aseg]).
    """
    n = len(segments)
    f = edge_fade_sec
    parts: list[str] = []
    groups = _input_groups(segments, seam_xfades, video_xfade_sec)
    timing = None
    if window_rates is not None:
        if (len(groups) != n or video_xfade_sec or any(seam_xfades or [])
                or any(segment_overlays or []) or not rate_fps):
            raise RenderError("variable speed requires independent hard-cut windows")
        timing = build_window_timing(segments, window_rates)
        for w in timing:
            frames = (w.output_end - w.output_start) * rate_fps
            if abs(frames - round(frames)) > 1e-5 or round(frames) < 1:
                raise RenderError("variable speed requires whole output frames")
    if seam_dip_ms is not None:
        if (seam_dip_ms not in (100, 200, 300) or n < 2 or len(groups) != n
                or video_xfade_sec or any(seam_xfades or [])
                or any(seam_xfade_visual_durations or []) or any(segment_overlays or [])):
            raise RenderError("seam dip requires independent hard cuts")
        dip = seam_dip_ms / 1000
        lengths = [w.output_end - w.output_start for w in timing] if timing is not None else [
            s.end - s.start for s in segments]
        if any(length <= 2 * dip for length in lengths):
            raise RenderError("window too short for seam dip")
    else:
        dip, lengths = 0.0, []
    if len(groups) < n:
        return _concat_grouped_graph(segments, groups, f, pre_roll=pre_roll, segment_vfs=segment_vfs,
                                     segment_overlays=segment_overlays, seam_xfades=seam_xfades,
                                     seam_xfade_visual_durations=seam_xfade_visual_durations, cfr=cfr)
    for i, s in enumerate(segments):
        pr = min(pre_roll, s.start) if pre_roll > 0 else 0.0
        svf = segment_vfs[i] if segment_vfs else None
        ovl = segment_overlays[i] if segment_overlays else None
        if pr > 0:
            # Input-side seek resets PTS to 0; trim relative pre-roll seconds, then reset.
            vtrim = f"trim=start={_num(pr)},setpts=PTS-STARTPTS"
            achain = f"[{i}:a]atrim=start={_num(pr)},asetpts=PTS-STARTPTS"
        else:
            vtrim = "setpts=PTS-STARTPTS"
            achain = f"[{i}:a]asetpts=PTS-STARTPTS"
        if cfr is not None:
            vtrim += _cfr_chain(cfr[0], cfr[1][i])
        if ovl:
            # Overlay: split → wide+close branches → overlay with enable expression.
            wide_vf_o, close_vf_o, enable_o = ovl
            parts.append(f"[{i}:v]{vtrim}[raw{i}]")
            parts.append(f"[raw{i}]split=2[wi{i}][ci{i}]")
            parts.append(f"[wi{i}]{wide_vf_o}[wo{i}]")
            parts.append(f"[ci{i}]{close_vf_o}[co{i}]")
            parts.append(f"[wo{i}][co{i}]overlay=enable='{enable_o}',settb=expr=1/90000[v{i}]")
        else:
            vchain = f"[{i}:v]{vtrim}"
            if svf:
                vchain += f",{svf}"
            if timing is not None:
                w = timing[i]
                frames = round((w.output_end - w.output_start) * rate_fps)
                vchain += f",setpts=PTS/{w.rate:.12g}" + _cfr_chain(rate_fps, frames)
            if dip:
                # Visual only, after any per-window rate change. No overlap,
                # no audio retiming, no change to subtitle time mapping.
                if i > 0:
                    vchain += f",fade=t=in:st=0:d={_num(dip)}:color=black"
                if i < n - 1:
                    vchain += f",fade=t=out:st={_num(lengths[i]-dip)}:d={_num(dip)}:color=black"
            vchain += ",settb=expr=1/90000"
            parts.append(f"{vchain}[v{i}]")
        if f > 0:
            out_st = max(0.0, (s.end - s.start) - f)
            achain += f",afade=t=in:st=0:d={_num(f)},afade=t=out:st={_num(out_st)}:d={_num(f)}"
        if timing is not None:
            w = timing[i]
            length = w.output_end - w.output_start
            achain += (f",atempo={w.rate:.12g},apad=pad_dur=0.1,"
                       f"atrim=duration={length:.12g},asetpts=N/SR/TB")
        parts.append(f"{achain}[a{i}]")
    # Video: seam_xfades (per-seam), uniform video_xfade_sec, or plain hard concat.
    # seam_xfades takes precedence when provided; 0.0 = hard cut, >0 = xfade.
    _use_seam_xf = seam_xfades is not None and n > 1
    _use_uniform_xf = not _use_seam_xf and video_xfade_sec > 0 and n > 1
    if _use_uniform_xf:
        # All-xfade chain (existing logic).
        out_len = segments[0].end - segments[0].start
        for k in range(n - 1):
            left = f"t{k - 1}" if k > 0 else "v0"
            right = f"v{k + 1}"
            label = "vseg" if k == n - 2 else f"t{k}"
            xf_offset = round(out_len - video_xfade_sec, 9)
            parts.append(
                f"[{left}][{right}]xfade=transition=fade"
                f":duration={_num(video_xfade_sec)}:offset={_num(xf_offset)}[{label}]"
            )
            out_len = xf_offset + (segments[k + 1].end - segments[k + 1].start)
    elif _use_seam_xf:
        # Per-seam: xfade where seam_xfades[k] > 0, hard cut where 0.0.
        # seam_xfade_visual_durations[k], when provided, overrides duration= in the filter while
        # keeping seam_xfades[k] for offset computation (preserves clip duration vs baseline).
        out_len = segments[0].end - segments[0].start
        prev = "v0"
        for k in range(n - 1):
            xf = seam_xfades[k]  # type: ignore[index]
            xf_vis = (seam_xfade_visual_durations[k]  # type: ignore[index]
                      if seam_xfade_visual_durations is not None else xf)
            right = f"v{k + 1}"
            label = "vseg" if k == n - 2 else f"t{k}"
            if xf > 0:
                xf_offset = round(out_len - xf, 9)
                parts.append(
                    f"[{prev}][{right}]xfade=transition=fade"
                    f":duration={_num(xf_vis)}:offset={_num(xf_offset)}[{label}]"
                )
                out_len = xf_offset + (segments[k + 1].end - segments[k + 1].start)
            else:
                # setsar=1 sets timebase to 1/1000000; normalize back so xfade seams
                # that follow see matching timebases on both inputs (main vs right stream).
                parts.append(f"[{prev}][{right}]concat=n=2:v=1:a=0,settb=expr=1/90000[{label}]")
                out_len += segments[k + 1].end - segments[k + 1].start
            prev = label
    else:
        parts.append("".join(f"[v{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=0[vseg]")
    parts.append("".join(f"[a{i}]" for i in range(n)) + f"concat=n={n}:v=0:a=1[aseg]")
    return ";".join(parts), "[vseg]", "[aseg]"


def _concat_grouped_graph(segments, groups, edge_fade_sec: float, *, pre_roll: float, segment_vfs,
                          segment_overlays, seam_xfades, seam_xfade_visual_durations, cfr=None):
    """_concat_segments_graph for runs of filler-cut pieces (REEL_SPEC §1.4): input g = one run.

    Video: the run is decoded once; `select` keeps the frames of its pieces (frame-grid windows,
    tolerance) and `setpts` shifts later frames back by each cut gap (source frame times kept —
    variable frame rate safe); the shot is applied on
    the run's output time. Audio: the run's audio is split per piece (audio only — cheap to
    buffer) and each piece trimmed exactly and edge-faded like any window. Seams between runs keep
    their per-seam xfade/hard cut. Output order and every piece's duration equal the plain graph,
    so subtitles, fades and the duration invariant read the same segment list."""
    f = edge_fade_sec
    parts: list[str] = []
    for g, idx in enumerate(groups):
        g0 = segments[idx[0]]
        pr = min(pre_roll, g0.start) if pre_roll > 0 else 0.0
        vtrim = f"trim=start={_num(pr)},setpts=PTS-STARTPTS" if pr > 0 else "setpts=PTS-STARTPTS"
        atrim = f"[{g}:a]atrim=start={_num(pr)},asetpts=PTS-STARTPTS" if pr > 0 else f"[{g}:a]asetpts=PTS-STARTPTS"
        offsets, acc = [], 0.0
        for i in idx:
            offsets.append(acc)
            acc += segments[i].end - segments[i].start
        if len(idx) == 1:
            i = idx[0]
            svf = segment_vfs[i] if segment_vfs else None
            ovl = segment_overlays[i] if segment_overlays else None
            shot = ("overlay", (ovl[0], ovl[1]), ovl[2]) if ovl else ("vf", svf, None)
            vsel = vtrim
        else:
            shot = _group_shot_filter(idx, segments, segment_vfs, segment_overlays, offsets)
            if shot is None:
                raise ValueError("filler-cut run with mixed framing the graph cannot express")
            eps = 0.001
            keep = "+".join(
                f"between(t,{_num(segments[i].start - g0.start - eps)},{_num(segments[i].end - g0.start - eps * 2)})"
                for i in idx)
            # Close each cut gap by shifting the later frames back by the gap — source frame times
            # (variable frame rate, dropped frames) are kept, so every piece lasts exactly its source
            # span, as the plan, subtitles and the duration invariant assume.
            shift = "+".join(
                f"gte(T,{_num(segments[i].start - g0.start - eps)})*{_num(segments[i].start - segments[idx[k - 1]].end)}"
                for k, i in enumerate(idx) if k > 0)
            vsel = f"{vtrim},select='{keep}',setpts='PTS-({shift})/TB'"
        if cfr is not None:
            vsel += _cfr_chain(cfr[0], cfr[1][g])
        if shot[0] == "overlay":
            wide_vf, close_vf = shot[1]
            parts.append(f"[{g}:v]{vsel}[raw{g}]")
            parts.append(f"[raw{g}]split=2[wi{g}][ci{g}]")
            parts.append(f"[wi{g}]{wide_vf}[wo{g}]")
            parts.append(f"[ci{g}]{close_vf}[co{g}]")
            parts.append(f"[wo{g}][co{g}]overlay=enable='{shot[2]}',settb=expr=1/90000[v{g}]")
        else:
            parts.append(f"[{g}:v]{vsel}" + (f",{shot[1]}" if shot[1] else "") + f",settb=expr=1/90000[v{g}]")
        # audio per piece
        if len(idx) == 1:
            achains = [(idx[0], atrim)]
        else:
            labels = "".join(f"[s{g}_{j}]" for j in range(len(idx)))
            parts.append(f"{atrim},asplit={len(idx)}{labels}")
            achains = []
            for j, i in enumerate(idx):
                a0 = segments[i].start - g0.start
                a1 = segments[i].end - g0.start
                achains.append((i, f"[s{g}_{j}]atrim=start={_num(a0)}:end={_num(a1)},asetpts=PTS-STARTPTS"))
        for i, ach in achains:
            if f > 0:
                out_st = max(0.0, (segments[i].end - segments[i].start) - f)
                ach += f",afade=t=in:st=0:d={_num(f)},afade=t=out:st={_num(out_st)}:d={_num(f)}"
            parts.append(f"{ach}[a{i}]")
    ng = len(groups)
    gdur = [sum(segments[i].end - segments[i].start for i in idx) for idx in groups]
    if ng == 1:
        parts.append("[v0]null[vseg]")
    elif seam_xfades is not None:
        out_len = gdur[0]
        prev = "v0"
        for k in range(ng - 1):
            last = groups[k][-1]
            xf = seam_xfades[last]
            xf_vis = seam_xfade_visual_durations[last] if seam_xfade_visual_durations is not None else xf
            right = f"v{k + 1}"
            label = "vseg" if k == ng - 2 else f"t{k}"
            if xf > 0:
                xf_offset = round(out_len - xf, 9)
                parts.append(f"[{prev}][{right}]xfade=transition=fade:duration={_num(xf_vis)}"
                             f":offset={_num(xf_offset)}[{label}]")
                out_len = xf_offset + gdur[k + 1]
            else:
                parts.append(f"[{prev}][{right}]concat=n=2:v=1:a=0,settb=expr=1/90000[{label}]")
                out_len += gdur[k + 1]
            prev = label
    else:
        parts.append("".join(f"[v{g}]" for g in range(ng)) + f"concat=n={ng}:v=1:a=0[vseg]")
    n = len(segments)
    parts.append("".join(f"[a{i}]" for i in range(n)) + f"concat=n={n}:v=0:a=1[aseg]")
    return ";".join(parts), "[vseg]", "[aseg]"


def build_concat_cmd(
    ffmpeg: str,
    source: str | Path,
    out: str | Path,
    *,
    windows: list[tuple[float, float]],
    filter_complex: str,
    codec: str,
    preset: str,
    video_bitrate: str = "7M",
    pix_fmt: str = "yuv420p",
    faststart: bool = True,
    audio_codec: str,
    audio_bitrate: str,
    music_path: str | Path | None = None,
    quality: str | None = None,
    rate_control: str | None = None,
    qp: int | None = None,
    xfade_fps: float = 0.0,
    duration_sec: float | None = None,
    pre_roll: float = 0.0,
    extra_inputs: "list[tuple[str | Path, float, float]] | None" = None,
    bf_zero: bool = False,
) -> list[str]:
    """ffmpeg-команда для многосегментного клипа: КАЖДОЕ окно — отдельный вход с собственным
    input-side seek (`-ss start -t dur -i source`), а `filter_complex` только сбрасывает PTS и
    склеивает их в один проход энкодера. Раздельные входы декодируются независимо: холодный старт,
    чей хук лежит в исходнике ПОЗЖЕ тела, больше не заставляет ffmpeg буферизовать все кадры между
    ними (это была причина OOM). `windows` — список (start, duration) в порядке воспроизведения;
    input-side seek так же точен, как в build_cut_cmd (одиночное окно). С музыкой добавляется
    зациклённый вход после всех окон (его индекс = len(windows))."""
    quality_args = _video_quality_args(codec, preset, video_bitrate, pix_fmt,
                                       quality=quality, rate_control=rate_control, qp=qp)
    cmd = [str(ffmpeg), "-y", "-loglevel", "error"]
    n_win = len(windows)
    for i, (st, dur) in enumerate(windows):
        # When xfade is active, pad every non-last window by 1 frame so the xfade offset
        # lands strictly inside the left input for each seam: offset + xf < left_duration.
        # Padding propagates through the xfade chain (each [tN] output is 1 frame longer),
        # so every subsequent seam's left input also has 1 extra frame.  The last window is
        # never a left input — it goes straight to the final xfade as the right stream — so
        # padding it would leak into the output and lengthen the reel by 1 frame per seam.
        pad = 1 / xfade_fps if xfade_fps > 0 and n_win > 1 and i < n_win - 1 else 0.0
        # Decoder warm-up: seek pre_roll seconds before window start; _concat_segments_graph
        # strips the pre-roll via trim=start={pr} (relative, because input-side seek resets PTS).
        pr = min(pre_roll, st) if pre_roll > 0 else 0.0
        cmd += ["-ss", _ts(st - pr), "-t", _ts_dur(pr + dur + pad), *input_args(source)]
    if music_path:
        cmd += ["-stream_loop", "-1", "-i", str(music_path)]
    if extra_inputs:
        for _ei_src, _ei_st, _ei_dur in extra_inputs:
            cmd += ["-accurate_seek", "-ss", _ts(_ei_st), "-t", _ts_dur(_ei_dur), *input_args(_ei_src)]
    cmd += [
        "-filter_complex", filter_complex,
        "-map", "[v]", "-map", "[a]",
        "-c:v", codec, *quality_args,
        *(["-bf", "0"] if bf_zero else []),
        "-c:a", audio_codec, "-b:a", audio_bitrate, "-ar", "48000",
        # Video is the authoritative timeline (subtitles map onto it); -shortest clamps the audio
        # to it so the two stream durations are equal. The edge-fade concat already makes the audio
        # the segment-sum length; this trims only loudnorm's trailing tail / the sub-frame remainder.
        "-shortest",
        # Trim to expected duration: hardware encoders (hevc_videotoolbox, hevc_amf) add 1 extra
        # frame per xfade seam; for N windows that is N-1 frames over the 2.5-frame invariant limit.
        *(["-t", _ts_dur(duration_sec)] if duration_sec else []),
        *_web_safe_out_args(faststart),
        str(out),
    ]
    return cmd


def _rotate_vf(rotation_deg: float) -> str:
    """Фильтр выравнивания горизонта: `rotate=<рад>` (+ = по часовой, как CSS-превью калибратора),
    билинейная интерполяция (дефолт ffmpeg), чёрная заливка углов. Угол 0 → пустая строка (фильтр
    НЕ добавляем — не тратим обработку). Поворот ставится ПЕРЕД кропом: кроп берёт заполненную
    область повёрнутого кадра, а не пустые треугольники по углам."""
    if not rotation_deg:
        return ""
    rad = math.radians(rotation_deg)
    return f"rotate={rad:.6f}"


def _loudnorm_str(ap: AudioProcessing) -> str:
    """Строка loudnorm по конфигу (нормализация к target_lufs) + новая шкала времени звука.

    loudnorm (однопроходный, динамический) выдаёт кадры с испорченными метками времени, когда на
    вход приходят кадры разного размера (склейка окон concat'ом, atrim): в начале клипа метки
    отстают от числа сэмплов (в MP4 — пакеты длиной 1 сэмпл), потом прыгают вперёд (один пакет
    длиной 113498 сэмплов = 2.36 с). Плеер, который верит меткам, играет звук до 2.3 с раньше
    картинки («видео отстаёт от звука»); веб-перекодировщик (Яндекс Диск) теряет и «прожёвывает»
    первые секунды. Замер M27: так были испорчены все многооконные клипы IMG_6848; пересборка
    меток по числу сэмплов (asetpts=N/SR/TB) на Яндекс Диске дала чистый старт.
    Звук после склейки непрерывен по построению, поэтому его время = номер сэмпла / частота.
    """
    g = getattr(ap, "static_gain_db", None)
    if getattr(ap, "loudnorm_mode", "dynamic") == "source" and g is not None:
        # M147: one gain for the whole source + a true-peak limiter (latency compensated) — nothing settles at the start
        return (f"volume={_num(round(g, 2))}dB,alimiter=limit={10 ** (ap.true_peak / 20):.4f}:level=disabled:latency=1,"
                f"aresample=48000,asetpts=N/SR/TB")
    return (f"loudnorm=I={_num(ap.target_lufs)}:TP={_num(ap.true_peak)}:LRA={_num(ap.loudness_range)},"
            f"aresample=48000,asetpts=N/SR/TB")


def _parse_loudnorm_json(text: str) -> dict | None:
    """The JSON block ffmpeg's loudnorm prints with print_format=json (the last {...} of stderr)."""
    import json as _json
    i, j = text.rfind("{"), text.rfind("}")
    if i < 0 or j < i:
        return None
    try:
        return _json.loads(text[i:j + 1])
    except ValueError:
        return None


_SOURCE_GAIN: dict[str, float] = {}


def _source_gain(source: Path, ffmpeg_bin: str, ap: AudioProcessing) -> float:
    """M147: the gain that brings the whole source to target_lufs (loudnorm measuring pass over its audio, once per
    source per process). Raises RenderError when ffmpeg prints no measurement — never a silent default."""
    key = str(source)
    if key not in _SOURCE_GAIN:
        r = subprocess.run([ffmpeg_bin, "-hide_banner", "-nostats", *input_args(source), "-vn", "-af",
                            f"loudnorm=I={_num(ap.target_lufs)}:TP={_num(ap.true_peak)}:LRA={_num(ap.loudness_range)}"
                            f":print_format=json", "-f", "null", "-"], capture_output=True, text=True, check=False)
        m = _parse_loudnorm_json(r.stderr)
        if not m or "input_i" not in m:
            raise RenderError(f"loudness of {source.name} not measured (loudnorm_mode: source): rc {r.returncode}")
        _SOURCE_GAIN[key] = float(ap.target_lufs) - float(m["input_i"])
        print(f"  громкость источника: {float(m['input_i']):.1f} LUFS → усиление {_SOURCE_GAIN[key]:+.1f} dB "
              f"(пик {float(m.get('input_tp', 0)):.1f} dBTP, ограничитель {ap.true_peak:g})", flush=True)
    return _SOURCE_GAIN[key]


def _audio_denoise_norm(ap: AudioProcessing) -> list[str]:
    """Речевая часть: шумоподавление (если вкл) → нормализация громкости (если вкл). Без фейда."""
    parts: list[str] = []
    if ap.denoise_enabled:
        parts.append(f"afftdn=nr={_num(ap.denoise_strength)}")
    if ap.loudnorm_enabled:
        parts.append(_loudnorm_str(ap))
    return parts


def _start_fade_in(ap: AudioProcessing, planned: bool) -> str:
    """M146: a planned clip's sound fades in over start_fade_in_sec — the pre-rolled tail of the word before its first
    word (r0.yaml start_preroll_sec) is not heard as a word. "" = off (the chain as before)."""
    d = float(getattr(ap, "start_fade_in_sec", 0.0) or 0.0)
    return f"afade=t=in:st=0:d={_num(d)}" if d > 0 and planned else ""


def _audio_fade_parts(ap: AudioProcessing, clip_duration: float) -> list[str]:
    """afade in/out (если фейд вкл). Хвост fade-out ложится на padding-«воздух» конца клипа."""
    if not (ap.fade_enabled and ap.fade_duration > 0):
        return []
    d = ap.fade_duration
    out_st = max(0.0, round(clip_duration - d, 3))
    return [f"afade=t=in:st=0:d={_num(d)}", f"afade=t=out:st={_num(out_st)}:d={_num(d)}"]


def _smap_word_lookup(smap: dict) -> dict[int, tuple[int, dict]]:
    """Build t0-keyed lookup: round(t0*1000) → (word_idx, word_entry).

    Integer keys avoid float precision issues — 1ms resolution is sufficient
    for Whisper timestamps (which are quantised at ~10ms).
    """
    return {round(w["t0"] * 1000): (i, w) for i, w in enumerate(smap["words"])}


_NO_PLAN = object()


def _check_foreign_tail_word_render(
    reel_id: str,
    last_sub,
    clip_end: float,
    smap: dict,
    lookup: dict,
    *,
    plan_onset=_NO_PLAN,
) -> list[str]:
    """[ERROR] when next speech onset after the last subtitle word starts before clip_end.

    Uses audible_start (not Whisper t0) to avoid false positives when the clip end falls
    between t0 and audible_start of the next word — a gap of 10–30 ms that is normal.

    plan_onset (M49, planned reels): the next speech onset the plan cut the clip by
    (reel.tail_next_word_start: forced alignment + speech map, the last word's ORIGINAL Whisper
    times; None = no speech follows). The clip is checked against it, as the end-air and silence
    checks use the plan's last-word end. Recomputing it here from the subtitle word went wrong:
    the plan keeps subtitle times inside their window (t1 clamped to the window end), and with the
    shorter t1 a Whisper duplicate of the last word counted as "next speech" (10h59 r03, r08;
    Pxl 1129 r10: «transcribed word after final subtitle» on clips that end in silence).
    """
    if plan_onset is not _NO_PLAN:
        if plan_onset is not None and plan_onset < clip_end - 0.01:
            return [
                f"  [ERROR] {reel_id}: transcribed word after final subtitle '{last_sub.word}' "
                f"(t0={last_sub.t0:.3f}s): next speech at {plan_onset:.3f}s starts before clip end "
                f"{clip_end:.3f}s"
            ]
        return []
    _nso = _next_speech_onset_after(last_sub.t0, smap, lookup, last_t1=getattr(last_sub, "t1", None))
    if _nso is None or _nso.onset is None:
        return []
    if _nso.onset < clip_end - 0.01:
        return [
            f"  [ERROR] {reel_id}: transcribed word after final subtitle '{last_sub.word}' "
            f"(t0={last_sub.t0:.3f}s) starts before clip end {clip_end:.3f}s"
        ]
    return []


def _check_end_air(
    reel_id: str,
    last_word,
    clip_end: float,
    smap: dict,
    lookup: dict,
    end_air_sec: float,
    fps: float,
    last_ae: float | None = None,
) -> list[str]:
    """Invariant: clip_end − last subtitle word audible_end ≤ end_air_sec + 1 frame.

    Fires as [ERROR] when the gap is wider than allowed: the clip ends much later than
    the last audible word, meaning too much air crept in (e.g. the start-fix bug that
    stretched cold_open.start back into body time).
    Only runs when dynamic_ending is on (end_air_sec in config).

    last_ae: the last word's audible end as the plan resolved it (planned reels:
    reel.tail_last_word_end — the aligned end, tail absorbed). A planned clip is cut at
    last_ae + end_air_sec, so it is checked against that same end, not the speech map's
    (which can be earlier: IMG_6848 r04 «человеком.» map 1097.260, aligned 1097.310).
    """
    if last_ae is not None:
        ae: float = last_ae
    else:
        key = round(last_word.t0 * 1000)
        if key not in lookup:
            return []
        _, entry = lookup[key]
        ae = entry.get("audible_end", last_word.t0)
        if ae < last_word.t0:
            return []
    tolerance = end_air_sec + 1.0 / fps
    air = clip_end - ae
    if air > tolerance + 1e-4:
        return [
            f"  [ERROR] {reel_id}: end air {air:.3f}s > allowed {tolerance:.3f}s "
            f"(end={clip_end:.3f}, ae={ae:.3f}, end_air_sec={end_air_sec:.2f})"
        ]
    return []


def _check_silence_at_clip_end(
    reel_id: str,
    last_word,
    clip_end: float,
    smap: dict,
    lookup: dict,
    last_ae: float | None = None,
    *,
    plan_onset=None,
    planned: bool = False,
) -> list[str]:
    """Audio invariant: no speech starts between the last word's audible end and clip_end.

    planned (M49c): a planned clip's next speech is the plan's (reel.tail_next_word_start —
    alignment for an aligned next word, the map for untranscribed speech), checked here against
    the clip end instead of every map word: the map can put an aligned next word tens of ms
    earlier than the alignment does (Pxl 1129 r15: «…по-другому.», next word at 2208.320 by the
    map, after the clip end by the alignment the plan cut by).

    'Speech' = any smap word whose audible_start falls in (last_word_ae, clip_end).
    Untranscribed_speech intervals in boundaries are also checked.
    Returns a list of [ERROR] strings (empty = clean).

    last_ae: the last word's audible end as the caller's plan resolved it (planned reels:
    reel.tail_last_word_end from cloud.plan — map spans with neighbour overlaps resolved by the
    energy track). When given it is used as is, so a planned clip is checked against the same
    word end it was cut by (and no tail recomputation runs).
    """
    if planned:
        if plan_onset is not None and last_ae is not None and last_ae < plan_onset < clip_end - 0.01:
            return [f"  [ERROR] {reel_id}: speech between last-word ae={last_ae:.3f}s and "
                    f"clip_end={clip_end:.3f}s (last='{last_word.word}' t0={last_word.t0:.3f}): "
                    f"next speech at {plan_onset:.3f}s by the plan"]
        return []
    key = round(last_word.t0 * 1000)
    if key not in lookup:
        return []
    _, entry = lookup[key]
    raw_ae: float = entry["audible_end"]
    if last_ae is not None:
        last_word_ae: float = last_ae
    else:
        # Own-tail filter: the acoustic decay of the last word may extend into the first
        # untranscribed interval when t1 falls inside it.  _tail_from_smap_full applies this
        # filter and returns the post-absorption audible_end (B).  Use B as the lower bound so
        # we don't flag the absorbed interval as "speech after last word".
        _last_t1 = getattr(last_word, "t1", None)
        _full = _tail_from_smap_full(last_word.t0, clip_end, smap, lookup, last_t1=_last_t1)
        last_word_ae = _full.audible_end if _full is not None else raw_ae

    words = smap["words"]
    boundaries = smap.get("boundaries", [])
    violations: list[str] = []

    for w in words:
        as_ = w["audible_start"]
        if as_ > last_word_ae and as_ < clip_end:
            violations.append(f"word t0={w['t0']:.3f} audible_start={as_:.3f}")

    # Check untranscribed speech intervals in boundaries
    for bnd in boundaries:
        untr = bnd.get("untranscribed_speech") or []
        for onset, offset in (untr if isinstance(untr, list) else []):
            if onset > last_word_ae and onset < clip_end:
                violations.append(f"untranscribed_speech onset={onset:.3f}")

    if not violations:
        return []
    return [
        f"  [ERROR] {reel_id}: speech between last-word ae={last_word_ae:.3f}s "
        f"and clip_end={clip_end:.3f}s (last='{last_word.word}' t0={last_word.t0:.3f}): "
        + "; ".join(violations[:5]) + ("…" if len(violations) > 5 else "")
    ]


class _TailFull(NamedTuple):
    """Extended _tail_from_smap result exposing B and N for downstream consumers."""
    end: float
    fade_start: float
    fade_len: float
    audible_end: float   # B after own-tail filter
    N: float | None      # raw next speech onset before onset_margin subtraction


class _NextSpeechOnset(NamedTuple):
    onset: float | None   # audible_start of next word (or untr onset), after own-tail filter
    audible_end: float    # last-word audible_end after dedup and own-tail absorption


def _next_speech_onset_after(
    last_t0: float,
    smap: dict,
    lookup: dict,
    *,
    last_t1: float | None = None,
    own_tail_short_sec: float = 0.25,
    own_tail_gap_min_sec: float = 0.10,
    own_tail_t1_margin_sec: float = 0.15,
    own_tail_window_sec: float = 0.30,
) -> "_NextSpeechOnset | None":
    """Next speech audible onset after the last subtitle word.

    Applies overlapping-duplicate removal and own-tail untranscribed-speech filtering —
    the same logic used by _tail_from_smap_full.  Returns None when last_t0 is not in
    the lookup; returns _NextSpeechOnset with onset=None when no speech follows.
    """
    key = round(last_t0 * 1000)
    if key not in lookup:
        return None

    word_idx, word_entry = lookup[key]
    audible_end: float = word_entry["audible_end"]
    words = smap["words"]
    boundaries = smap.get("boundaries", [])

    if last_t1 is not None:
        while word_idx + 1 < len(words):
            nxt = words[word_idx + 1]
            if not (nxt["t0"] <= last_t1 and nxt.get("audible_start", nxt["t0"]) < audible_end + 0.04):
                break
            word_idx += 1
            audible_end = max(audible_end, words[word_idx]["audible_end"])

    untr_offset = 0
    if word_idx < len(boundaries):
        untr_list = boundaries[word_idx].get("untranscribed_speech") or []
        if untr_list:
            iv_s, iv_e = untr_list[0][0], untr_list[0][1]
            iv_dur = iv_e - iv_s
            gap_after = float("inf")
            if word_idx + 1 < len(words):
                gap_after = words[word_idx + 1]["audible_start"] - iv_e
            word_t1 = words[word_idx]["t1"]
            duration_rule = iv_dur < own_tail_short_sec and gap_after >= own_tail_gap_min_sec
            t1_hint = (iv_s <= word_t1 <= iv_e) or (iv_e <= word_t1 + own_tail_t1_margin_sec)
            if iv_s - audible_end <= own_tail_window_sec and (duration_rule or t1_hint):
                audible_end = iv_e
                untr_offset = 1

    onset: float | None = None
    if word_idx < len(boundaries):
        untr = (boundaries[word_idx].get("untranscribed_speech") or [])[untr_offset:]
        if untr:
            onset = untr[0][0]
    if word_idx + 1 < len(words):
        next_as = words[word_idx + 1]["audible_start"]
        if onset is None or next_as < onset:
            onset = next_as

    return _NextSpeechOnset(onset=onset, audible_end=audible_end)


def _tail_from_smap_full(
    last_t0: float,
    seg_end: float,
    smap: dict,
    lookup: dict,
    *,
    last_t1: float | None = None,
    tail_pad_sec: float = 1.50,
    onset_margin_sec: float = 0.06,
    fade_keep_sec: float = 0.20,
    tail_fade_sec: float = 0.35,
    fps: float = 30.0,
    own_tail_window_sec: float = 0.30,
    own_tail_short_sec: float = 0.25,
    own_tail_gap_min_sec: float = 0.10,
    own_tail_t1_margin_sec: float = 0.15,
    cut_pause_min_sec: float = 0.35,
    margin: float = 0.2,
) -> "_TailFull | None":
    """Full computation returning (end, fade_start, fade_len, audible_end, N).

    Same logic as _tail_from_smap; exposes B (audible_end after own-tail filter) and
    N (raw next-speech onset) for the synthetic-tail consumer.
    """
    key = round(last_t0 * 1000)
    if key not in lookup:
        return None
    _, word_entry = lookup[key]

    _nso = _next_speech_onset_after(
        last_t0, smap, lookup, last_t1=last_t1,
        own_tail_short_sec=own_tail_short_sec,
        own_tail_gap_min_sec=own_tail_gap_min_sec,
        own_tail_t1_margin_sec=own_tail_t1_margin_sec,
        own_tail_window_sec=own_tail_window_sec,
    )
    assert _nso is not None  # key is in lookup — guaranteed
    audible_end = _nso.audible_end

    N: float | None = (
        _nso.onset
        if _nso.onset is not None and _nso.onset - audible_end <= tail_pad_sec + 1e-9
        else None
    )

    if N is not None:
        end = min(N - onset_margin_sec, audible_end + tail_pad_sec)
    else:
        end = audible_end + tail_pad_sec

    _t0_floor = word_entry["t0"] + 0.04
    end = max(end, _t0_floor)
    if N is not None:
        end = min(end, N - onset_margin_sec)
        if end < audible_end and audible_end - end > 1.0 / fps:
            print(
                f"  [ERROR] last word overlaps next speech: "
                f"ae={audible_end:.3f} > N-margin={N - onset_margin_sec:.3f} "
                f"(N={N:.3f})",
                flush=True,
            )

    two_frames = 2.0 / fps
    room = end - audible_end
    fade_len = max(two_frames, min(tail_fade_sec, room - fade_keep_sec))
    fade_start = end - fade_len

    return _TailFull(end, fade_start, fade_len, audible_end, N)


def _tail_from_smap(
    last_t0: float,
    seg_end: float,
    smap: dict,
    lookup: dict,
    *,
    last_t1: float | None = None,
    tail_pad_sec: float = 1.50,
    onset_margin_sec: float = 0.06,
    fade_keep_sec: float = 0.20,
    tail_fade_sec: float = 0.35,
    fps: float = 30.0,
    # own-tail filter: short untranscribed interval right after the word that is
    # the word's own acoustic decay, not the next speech onset
    own_tail_window_sec: float = 0.30,
    own_tail_short_sec: float = 0.25,
    own_tail_gap_min_sec: float = 0.10,
    own_tail_t1_margin_sec: float = 0.15,
    # kept for callers that still pass the old parameter — no longer used
    cut_pause_min_sec: float = 0.35,
    margin: float = 0.2,
) -> tuple[float, float, float] | None:
    """Compute tail end and audio/video fade from speech map data.

    Returns (end, fade_start, fade_len) in source time, or None when last_t0 not found.
    Delegates to _tail_from_smap_full; kept for backward-compatible callers.
    """
    r = _tail_from_smap_full(
        last_t0, seg_end, smap, lookup,
        last_t1=last_t1, tail_pad_sec=tail_pad_sec, onset_margin_sec=onset_margin_sec,
        fade_keep_sec=fade_keep_sec, tail_fade_sec=tail_fade_sec, fps=fps,
        own_tail_window_sec=own_tail_window_sec, own_tail_short_sec=own_tail_short_sec,
        own_tail_gap_min_sec=own_tail_gap_min_sec, own_tail_t1_margin_sec=own_tail_t1_margin_sec,
        cut_pause_min_sec=cut_pause_min_sec, margin=margin,
    )
    return None if r is None else (r.end, r.fade_start, r.fade_len)


def _find_room_tone(
    smap: dict,
    near_t: float,
    window_sec: float = 60.0,
    margin_sec: float = 0.3,
) -> tuple[float, float] | None:
    """Find the longest silence within ±window_sec of near_t using smap speech intervals.

    Silences are gaps between consecutive smap intervals. Returns (start, end) of the
    selected gap where start is already offset by margin_sec away from speech, or None
    when no suitable gap is found.

    margin_sec: minimum distance from any speech on both sides. The returned start is
        gap_s + margin_sec. Gaps shorter than 2 * margin_sec are skipped.
    """
    intervals = smap.get("intervals", [])
    if len(intervals) < 2:
        return None
    lo, hi = near_t - window_sec, near_t + window_sec
    best: tuple[float, float] | None = None
    best_dur = 0.0
    for i in range(len(intervals) - 1):
        gap_s = float(intervals[i][1])
        gap_e = float(intervals[i + 1][0])
        if gap_e < lo or gap_s > hi:
            continue
        if gap_e - gap_s < 2 * margin_sec:
            continue  # too narrow — margin would overlap speech on either side
        # Measure duration clipped to window (for ranking), but return full gap for use.
        dur = min(gap_e, hi) - max(gap_s, lo)
        if dur > best_dur:
            best_dur = dur
            best = (gap_s, gap_e)
    if best is None:
        return None
    return (best[0] + margin_sec, best[1])


def _synth_tail_params(
    audible_end: float,
    N: float | None,
    end: float,
    *,
    onset_margin_sec: float = 0.06,
    min_room_sec: float = 0.60,
    keep_sec: float = 0.15,
    tail_sec: float = 1.0,
) -> dict | None:
    """Return synthetic tail params if room < threshold, else None.

    Returns dict with keys: cut_point, bridge_start, bridge_dur, use_freeze,
    slow_factor, tail_sec, room.
    """
    room = end - audible_end
    if room >= min_room_sec:
        return None
    cut_point = min(N - onset_margin_sec, audible_end + keep_sec) if N is not None else audible_end + keep_sec
    # Video bridge: frames from B to B+min(gap/2, 0.25)
    bridge_dur = min((N - audible_end) / 2.0, 0.25) if N is not None else 0.25
    use_freeze = True  # always: single frame frozen for tail_sec (no slow-mo)
    slow_factor = 1.0
    return {
        "cut_point": cut_point,
        "bridge_start": audible_end,
        "bridge_dur": bridge_dur,
        "use_freeze": use_freeze,
        "slow_factor": slow_factor,
        "tail_sec": tail_sec,
        "room": room,
    }


def _build_synth_tail_cmd(
    ffmpeg_bin: str,
    source: "Path",
    room_start: float,
    tmp_out: "Path",
    *,
    seg_start: float,
    cut_point: float,
    audible_end: float,
    bridge_dur: float,
    slow_factor: float,
    use_freeze: bool,
    tail_sec: float,
    fade_sec: float,
    fps: float,
    output_w: int,
    output_h: int,
    vf_no_tail: "str | None",
    af_no_tail: "str | None",
    codec: str,
    quality_args: list,
    audio_codec: str,
    audio_bitrate: str,
    faststart: bool = True,
    pre_roll: float = 2.0,
    push: bool = False,
    synth_crop_vf: "str | None" = None,
) -> list:
    """Build ffmpeg command for a clip with a synthetic room-tone tail appended.

    Input 0: source seeked to seg_start-pr (real content + bridge frames).
    Input 1: same source seeked to room_start (room tone audio).
    filter_complex: real video+audio concat with slowed/frozen video and room-tone audio.
    synth_crop_vf: crop+scale+setsar for tail frames — must match the last segment's active
        crop rectangle (wide or close shot). Defaults to plain scale when None (legacy).
    """
    pr = min(pre_roll, seg_start)
    cut_dur = cut_point - seg_start
    b_off = audible_end - seg_start  # offset of B relative to seg_start

    # synth_crop_vf carries crop+scale+setsar matching the last body segment.
    # Fallback keeps old behaviour (scale only, no crop) for callers that omit it.
    scale_part = synth_crop_vf if synth_crop_vf else f"scale={output_w}:{output_h}:flags=bicubic"
    fade_st_num = _num(tail_sec - fade_sec)
    fade_sec_num = _num(fade_sec)

    # Real video: trim to cut_point, apply existing filter chain (crop/scale/subs/etc.)
    # fps normalizes VFR body to CFR; settb=1/90000 matches v_synth so concat sees
    # uniform timebases and produces deterministic frame durations at the seam.
    real_vtrim = f"trim=start={_num(pr)}:end={_num(pr + cut_dur)},setpts=PTS-STARTPTS"
    _fps_tb = f"fps={_num(fps)},settb=expr=1/90000"
    real_vchain = (f"{real_vtrim},{vf_no_tail},{_fps_tb}" if vf_no_tail
                   else f"{real_vtrim},{_fps_tb}")

    # Synthetic video: one frame at cut point, held for tail_sec, then fade to black
    synth_vchain = (
        f"trim=start={_num(pr + b_off)}:end={_num(pr + b_off + 1.0 / fps)},"
        f"setpts=PTS-STARTPTS,"
        f"loop=loop=-1:size=1,"
        f"trim=end={_num(tail_sec)},setpts=PTS-STARTPTS,"
        f"{scale_part},"
        f"fade=t=out:st={fade_st_num}:d={fade_sec_num}:color=black"
    )
    if push:
        # Slow push-in zoom: 1.0 → 1.05 over the first half, hold 1.05
        n_push = max(1, int(fps * tail_sec))
        synth_vchain += (
            f",zoompan=z='min(1.05,1+0.05*on/{n_push})':d={n_push}:"
            f"s={output_w}x{output_h}"
        )

    # Real audio: trim to cut_point, apply existing loudnorm/fade chain
    real_atrim = f"atrim=start={_num(pr)}:end={_num(pr + cut_dur)},asetpts=PTS-STARTPTS"
    real_achain = f"{real_atrim},{af_no_tail}" if af_no_tail else real_atrim

    # Synthetic audio: room tone from input 1 with fade-out.
    # Trim to exactly tail_sec (not +0.2) so audio doesn't outlast video in concat.
    synth_achain = (
        f"atrim=0:{_num(tail_sec)},asetpts=PTS-STARTPTS,"
        f"afade=t=out:st={fade_st_num}:d={fade_sec_num}"
    )

    # Single av-concat avoids DTS discontinuity from separate v/a concat chains.
    fc = ";".join([
        f"[0:v]{real_vchain}[v_real]",
        f"[0:v]{synth_vchain}[v_synth]",
        f"[0:a]{real_achain}[a_real]",
        f"[1:a]{synth_achain}[a_synth]",
        "[v_real][a_real][v_synth][a_synth]concat=n=2:v=1:a=1[v][a]",
    ])

    return [
        str(ffmpeg_bin), "-y", "-loglevel", "error",
        # Input 0: real content + enough for bridge frames
        "-ss", _ts(seg_start - pr),
        "-t", _ts_dur(pr + cut_dur + bridge_dur + 1.0),
        *input_args(source),
        # Input 1: room tone audio source
        "-ss", _ts(room_start),
        "-t", _ts_dur(tail_sec + 1.0),
        *input_args(source),
        "-filter_complex", fc,
        "-map", "[v]", "-map", "[a]",
        "-c:v", codec, *quality_args, "-bf", "0",
        "-c:a", audio_codec, "-b:a", audio_bitrate, "-ar", "48000",
        *_web_safe_out_args(faststart),
        str(tmp_out),
    ]


def _build_synth_tail_clip(
    ffmpeg_bin: str,
    source: "Path | str",
    *,
    bridge_start: float,
    bridge_dur: float,
    use_freeze: bool,
    slow_factor: float,
    room_start: float,
    tail_sec: float,
    fade_sec: float,
    fps: float,
    output_w: int,
    output_h: int,
    codec: str,
    quality_args: list,
    audio_codec: str,
    audio_bitrate: str,
    push: bool,
    tmp_path: "Path",
    synth_crop_vf: "str | None" = None,
) -> None:
    """Render the synthetic tail segment as a standalone clip (source only, no rendered clip)."""
    scale_part = synth_crop_vf if synth_crop_vf else f"scale={output_w}:{output_h}:flags=bicubic,setsar=1"
    fade_st = _num(tail_sec - fade_sec)
    fade_d = _num(fade_sec)

    # One frame at cut point, held for tail_sec, then fade to black
    vchain = (
        f"[0:v]trim=0:{_num(1.0 / fps)},setpts=PTS-STARTPTS,"
        f"loop=loop=-1:size=1,"
        f"trim=end={_num(tail_sec)},setpts=PTS-STARTPTS,"
        f"{scale_part},"
        f"fade=t=out:st={fade_st}:d={fade_d}:color=black[v]"
    )
    if push:
        n_push = max(1, int(fps * tail_sec))
        vchain = vchain.replace(
            "[v]",
            f",zoompan=z='min(1.05,1+0.05*on/{n_push})':d={n_push}:s={output_w}x{output_h}[v]",
        )
    achain = (
        f"[1:a]atrim=0:{_num(tail_sec + 0.2)},asetpts=PTS-STARTPTS,"
        f"afade=t=out:st={fade_st}:d={fade_d}[a]"
    )
    fc = f"{vchain};{achain}"
    cmd = [
        str(ffmpeg_bin), "-y", "-loglevel", "error",
        "-accurate_seek", "-ss", _ts(bridge_start), "-t", _ts_dur(bridge_dur + 1.0), *input_args(source),
        "-accurate_seek", "-ss", _ts(room_start), "-t", _ts_dur(tail_sec + 1.0), *input_args(source),
        "-filter_complex", fc,
        "-map", "[v]", "-map", "[a]",
        "-t", _ts_dur(tail_sec),
        "-c:v", codec, *quality_args, "-bf", "0",
        "-c:a", audio_codec, "-b:a", audio_bitrate, "-ar", "48000",
        str(tmp_path),
    ]
    result = subprocess.run(_hw_argv(cmd), capture_output=True, text=True)
    if result.returncode != 0:
        raise RenderError(f"synth tail clip render failed (exit {result.returncode})\n{result.stderr[:600]}")


def _append_synth_tail_to_rendered(
    ffmpeg_bin: str,
    clip_path: "Path",
    source: "Path | str",
    room_start: float,
    bridge_start: float,
    bridge_dur: float,
    use_freeze: bool,
    slow_factor: float,
    tail_sec: float,
    fade_sec: float,
    fps: float,
    output_w: int,
    output_h: int,
    codec: str,
    quality_args: list,
    audio_codec: str,
    audio_bitrate: str,
    faststart: bool,
    push: bool,
    tmp_path: "Path",
    synth_crop_vf: "str | None" = None,
) -> None:
    """Append synthetic room-tone tail to an already-rendered clip (multi-seg path).

    Two-step: render tail as a separate clip, then concat via demuxer (-c copy).
    Avoids h264 VUI SAR mismatch that breaks filter-graph concat on reinit.
    """
    tail_file = tmp_path.with_suffix(".synth_tail_clip.mp4")
    try:
        _build_synth_tail_clip(
            ffmpeg_bin, source,
            bridge_start=bridge_start, bridge_dur=bridge_dur,
            use_freeze=use_freeze, slow_factor=slow_factor,
            room_start=room_start, tail_sec=tail_sec, fade_sec=fade_sec,
            fps=fps, output_w=output_w, output_h=output_h,
            codec=codec, quality_args=quality_args,
            audio_codec=audio_codec, audio_bitrate=audio_bitrate,
            push=push, tmp_path=tail_file, synth_crop_vf=synth_crop_vf,
        )
        # filter_complex concat (not concat demuxer + copy): VideoToolbox encoders produce MP4
        # where the last video packet DTS equals the container duration, so concat-demuxer seam
        # ends up with identical DTS values ("1124 >= 1124"). Decoding + re-encoding resets
        # timestamps cleanly. -bf 0 prevents the same DTS collision in the output file.
        cmd = [
            str(ffmpeg_bin), "-y", "-loglevel", "error",
            "-i", str(clip_path),
            "-i", str(tail_file),
            "-filter_complex", "[0:v][0:a][1:v][1:a]concat=n=2:v=1:a=1[v][a]",
            "-map", "[v]", "-map", "[a]",
            "-c:v", codec, *quality_args, "-bf", "0",
            "-c:a", audio_codec, "-b:a", audio_bitrate, "-ar", "48000",
            *_web_safe_out_args(faststart),
            str(tmp_path),
        ]
        result = subprocess.run(_hw_argv(cmd), capture_output=True, text=True)
        if result.returncode != 0:
            raise RenderError(f"synthetic tail append failed (exit {result.returncode})\n{result.stderr[:600]}")
    finally:
        tail_file.unlink(missing_ok=True)


def _ending_flags(render_cfg, reel, planned: bool) -> tuple[bool, bool]:
    """M151: (extend, loop) of a clip's ending. loop — a planned clip with a cold open and ending_loop: no fade to
    black; extend — a planned clip with end_freeze_sec or end_sting_path (not a looping one): no fade to black in the
    main pass, the held frame / the sting are appended after it (_extend_ending)."""
    if not planned:
        return False, False
    loop = bool(getattr(render_cfg, "ending_loop", False)) and getattr(reel, "cold_open", None) is not None
    extend = (float(getattr(render_cfg, "end_freeze_sec", 0.0) or 0.0) > 0
              or bool(str(getattr(render_cfg, "end_sting_path", "") or "").strip()))
    return extend and not loop, loop


def _extend_ending(ffmpeg_bin: str, clip: Path, *, freeze_sec: float, sting_path: str, sting_volume: float,
                   fade_sec: float, codec: str, quality_args: list, audio_codec: str, audio_bitrate: str,
                   faststart: bool) -> float:
    """M151: hold the clip's last frame for max(freeze_sec, the sting's length) seconds — silence under it, or the
    sting (from the clip's end) — then fade to black. Re-encodes the clip in place; returns the seconds added."""
    ffprobe = _sibling_ffprobe(ffmpeg_bin)
    dur = _probe_duration_sec(clip, ffprobe)
    if dur is None:
        raise RenderError(f"ending: duration of {clip.name} not read")
    sting = Path(sting_path).expanduser() if str(sting_path or "").strip() else None
    if sting is not None and not sting.is_file():
        raise RenderError(f"ending: end_sting_path not found: {sting}")
    sdur = 0.0
    if sting is not None:
        _o = subprocess.run([ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(sting)],
                            capture_output=True, text=True, check=False).stdout.strip()
        try:
            sdur = float(_o)
        except ValueError:
            raise RenderError(f"ending: length of the sting {sting.name} not read") from None
    ext = max(float(freeze_sec or 0.0), sdur)
    if ext <= 0:
        return 0.0
    fade = min(float(fade_sec or 0.25), ext)
    st = max(0.0, dur + ext - fade)
    fc = (f"[0:v]tpad=stop_mode=clone:stop_duration={_num(round(ext, 3))},"
          f"fade=t=out:st={_num(round(st, 3))}:d={_num(round(fade, 3))}[v];"
          f"[0:a]apad=pad_dur={_num(round(ext, 3))}[a0];")
    if sting is not None:
        fc += (f"[1:a]volume={_num(sting_volume)},adelay={int(round(dur * 1000))}:all=1[s];"
               f"[a0][s]amix=inputs=2:duration=first:normalize=0[a]")
    else:
        fc += "[a0]anull[a]"
    tmp = clip.with_suffix(".ending.mp4")
    cmd = [str(ffmpeg_bin), "-y", "-loglevel", "error", "-i", str(clip)] + (["-i", str(sting)] if sting else []) + [
        "-filter_complex", fc, "-map", "[v]", "-map", "[a]",
        "-c:v", codec, *quality_args, "-bf", "0",
        "-c:a", audio_codec, "-b:a", audio_bitrate, "-ar", "48000",
        *_web_safe_out_args(faststart), str(tmp)]
    r = subprocess.run(_hw_argv(cmd), capture_output=True, text=True)
    if r.returncode != 0 or not tmp.exists():
        tmp.unlink(missing_ok=True)
        raise RenderError(f"ending pass failed (exit {r.returncode})\n{r.stderr[:600]}")
    tmp.replace(clip)
    return ext


_BEAT_CAP_MARGIN = 0.04    # gap left before next speech onset when capping beat end
_ADJACENT_MAX_GAP = 2.0   # source gap (s) at or below which consecutive beats are adjacent


def _beat_segs_from_smap(
    segs: "list",
    smap: dict,
    *,
    beat_gap_sec: float,
) -> "list":
    """Refine beat segment ends using speech map.

    Adjacent join (next beat starts within _ADJACENT_MAX_GAP seconds of this
    beat's end, going forward in source time): extend seg.end to next_seg.start
    so the natural source pause is preserved.

    Non-adjacent join (backward jump or large forward gap — reordered beats):
    clamp to audible_end + (seg.end - word.t1), capped before next source speech.

    The last segment in a beat reel is always treated as non-adjacent.
    Returns a new list; segments with no matching smap word (non-adjacent path)
    are unchanged.
    """
    import bisect
    words = smap["words"]
    boundaries = smap["boundaries"]
    t0s = [w["t0"] for w in words]
    result = []
    for i, seg in enumerate(segs):
        # Adjacent: next beat follows immediately in source time (natural pause kept)
        next_seg = segs[i + 1] if i + 1 < len(segs) else None
        if next_seg is not None:
            src_gap = next_seg.start - seg.end
            if 0.0 <= src_gap <= _ADJACENT_MAX_GAP:
                new_end = next_seg.start
                if abs(new_end - seg.end) > 1e-4:
                    result.append(seg.model_copy(update={"end": new_end}))
                else:
                    result.append(seg)
                continue

        # Non-adjacent (or last segment): clamp to audible_end of last word
        idx = bisect.bisect_left(t0s, seg.end) - 1
        if idx < 0:
            result.append(seg)
            continue
        word = words[idx]
        audible_end: float = word["audible_end"]
        delta = max(0.0, seg.end - word["t1"])
        new_end = audible_end + delta
        # Cap at next source speech onset (next word audible_start or untranscribed_speech)
        if idx < len(boundaries):
            bnd = boundaries[idx]
            untr = bnd.get("untranscribed_speech", [])
            next_onset: float | None = untr[0][0] if untr else None
            if idx + 1 < len(words):
                nw_as: float = words[idx + 1]["audible_start"]
                if next_onset is None or nw_as < next_onset:
                    next_onset = nw_as
            if next_onset is not None:
                new_end = min(new_end, next_onset - _BEAT_CAP_MARGIN)
        new_end = max(new_end, audible_end + 0.01)
        if abs(new_end - seg.end) > 1e-4:
            result.append(seg.model_copy(update={"end": new_end}))
        else:
            result.append(seg)
    return result


def _assert_end_covers_last_word(reel, segs, fps: float = 30.0) -> None:
    """Invariant: clip end must include the last subtitle word.

    Uses t0 + 1 frame as the minimum: Whisper t1 can overshoot when timestamps
    overlap (next word t0 < this word t1), so t1 is not a reliable lower bound in
    those cases.  t0 is reliable — as long as the clip reaches the word's start
    the word is audible.  A genuine truncation (hundreds of ms) still fails.
    """
    if not getattr(reel, "subtitles", None):
        return
    last = reel.subtitles[-1]
    tolerance = 1.0 / fps
    # Must cover at least the start of the last word (+ one frame grace for snap).
    if segs[-1].end < last.t0 - tolerance:
        raise RuntimeError(
            f"{getattr(reel, 'id', '?')}: clip end {segs[-1].end:.4f}s precedes "
            f"last subtitle word start {last.t0:.4f}s"
        )


def _audio_tail_fade_parts(ap: AudioProcessing, out_duration: float,
                           tail_fade: tuple[float, float] | None = None,
                           word_end_out: float | None = None) -> list[str]:
    """Always-on audio-only fade-out. Separate from `_audio_fade_parts` (the optional symmetric
    in/out, off by default) and from the 10 ms segment edge fades. NO video fade — audio only.

    With `tail_fade=(start, dur)` (intruded tail from _tail_speech_fade): fade from `start` to
    `start+dur` so the intruder plays entirely under silence. Otherwise (clean tail): fade starts
    at word_end_out (audio-detected word end) for a natural handoff; duration is at least
    tail_fade_sec (minimum) and extends to cover any tail air beyond the minimum.
    `out_duration` is the FINAL (post-speed) clip length. Placed last in the audio chain."""
    if tail_fade is not None:
        st, d = tail_fade
        return [f"afade=t=out:st={_num(max(0.0, round(st, 3)))}:d={_num(round(d, 3))}"] if d > 0 else []
    # Dynamic ending: audio fades out over end_audio_fade_sec; last word stays fully audible.
    if getattr(ap, "dynamic_ending", False):
        _afs = getattr(ap, "end_audio_fade_sec", None)
        d = _afs if _afs is not None else max(0.0, getattr(ap, "end_audio_fade_ms", 40) / 1000.0)
        if d <= 0:
            return []
        out_st = max(0.0, round(out_duration - d, 3))
        return [f"afade=t=out:st={_num(out_st)}:d={_num(round(d, 3))}"]
    tf = getattr(ap, "tail_fade_sec", 0.25)
    if tf <= 0:
        return []
    if word_end_out is not None:
        d = max(tf, round(out_duration - word_end_out, 6))
    else:
        d = tf
    out_st = max(0.0, round(out_duration - d, 3))
    return [f"afade=t=out:st={_num(out_st)}:d={_num(round(d, 3))}"]


def _audio_filter_chain(ap: AudioProcessing, clip_duration: float, *, out_duration: float | None = None,
                        tail_fade: tuple[float, float] | None = None,
                        word_end_out: float | None = None) -> str:
    """Аудиофильтры клипа (БЕЗ музыки). Порядок: шумоподавление → нормализация → фейд → tail-фейд.
    tail-фейд считается по ФИНАЛЬной длине (`out_duration`, по умолчанию = clip_duration); `tail_fade`
    (start, dur) заглушает слово следующей фразы, попавшее в хвост. Пусто только если всё выключено И
    tail-фейд отключён."""
    out_dur = clip_duration if out_duration is None else out_duration
    return ",".join(_audio_denoise_norm(ap) + _audio_fade_parts(ap, clip_duration)
                    + _audio_tail_fade_parts(ap, out_dur, tail_fade, word_end_out=word_end_out))


def _music_filter_complex(video_vf: str, ap: AudioProcessing, music: Music,
                          clip_duration: float, *, speed: float = 1.0,
                          vin: str = "[0:v]", ain: str = "[0:a]", music_in: str = "[1:a]",
                          tail_fade: tuple[float, float] | None = None,
                          word_end_out: float | None = None) -> str:
    """filter_complex для микса речи с фоновой музыкой. Второй вход (`-i` музыки) зациклен на
    уровне демуксера (`-stream_loop -1`); длина берётся по речи (`amix duration=first`) — короткий
    трек играет по кругу, длинный обрезается. Порядок аудио: речь(шумоподавление→нормализация) →
    микс с музыкой(громкость+фейд[+ducking]) → финальная нормализация(анти-клиппинг) → фейд клипа.

    Выходы графа: `[v]` (видео = `video_vf`) и `[a]` (готовый звук). Музыка заметно тише голоса
    (`volume`); ducking (sidechaincompress) приглушает музыку, когда звучит речь. `vin`/`ain`/
    `music_in` — входные лейблы: по умолчанию сырой источник (`[0:v]`/`[0:a]`, музыка `[1:a]`),
    но многосегментный клип подаёт сюда уже склеенные `[vseg]`/`[aseg]`."""
    parts: list[str] = []
    parts.append(f"{vin}{video_vf}[v]" if video_vf else f"{vin}null[v]")

    speech = _audio_denoise_norm(ap)              # шумоподавление → нормализация речи
    _tempo_prefix = f"atempo={speed:.4g}," if speed != 1.0 else ""
    _src = ain                                    # входной лейбл речи ([0:a] или склейка [aseg])
    speech_prefix = _tempo_prefix + ((",".join(speech) + ",") if speech else "")

    # Музыка: громкость + фейд в начале/конце (fade-out ложится в конец по длине клипа).
    mfade = ""
    if music.fade_seconds > 0:
        f = music.fade_seconds
        # the music runs on the output (post-speed) timeline: its fade-out ends with the clip
        out_st = max(0.0, round((clip_duration / speed if speed else clip_duration) - f, 3))
        mfade = f",afade=t=in:st=0:d={_num(f)},afade=t=out:st={_num(out_st)}:d={_num(f)}"
    music_chain = f"volume={_num(music.volume)}{mfade}"

    if music.ducking:
        # Речь используется дважды (в микс и как сайдчейн-триггер) → split.
        parts.append(f"{_src}{speech_prefix}asplit=2[spmix][spsc]")
        parts.append(f"{music_in}{music_chain}[mu0]")
        parts.append("[mu0][spsc]sidechaincompress=threshold=0.03:ratio=8"
                     ":attack=20:release=250[mu]")
        mix_in = "[spmix][mu]"
    else:
        parts.append(f"{_src}{speech_prefix}anull[sp]" if speech_prefix else f"{_src}anull[sp]")
        parts.append(f"{music_in}{music_chain}[mu]")
        mix_in = "[sp][mu]"

    # Микс: normalize=0 — речь остаётся на полном уровне, музыка на своей громкости.
    tail = [f"{mix_in}amix=inputs=2:duration=first:dropout_transition=0:normalize=0"]
    post: list[str] = []
    if music.final_normalize:
        post.append(_loudnorm_str(ap))     # финальная нормализация микса (анти-клиппинг)
    post += _audio_fade_parts(ap, clip_duration)
    # Always-on audio tail fade, on the FINAL (post-speed) length of the mixed track.
    post += _audio_tail_fade_parts(ap, clip_duration / speed if speed else clip_duration, tail_fade,
                                   word_end_out=word_end_out)
    mix_str = tail[0] + ("".join("," + p for p in post))
    parts.append(f"{mix_str}[a]")
    return ";".join(parts)


def _video_fade_filter(ap: AudioProcessing, clip_duration: float) -> str:
    """Видео-фейд из/в чёрное (in+out) той же длины, что аудиофейд. Пусто, если фейд выключен.
    Ставится ПОСЛЕДНИМ в видеоцепочке (после субтитров) — фейдит уже готовый кадр целиком."""
    if not (ap.fade_enabled and ap.fade_duration > 0):
        return ""
    d = ap.fade_duration
    out_st = max(0.0, round(clip_duration - d, 3))
    return f"fade=t=in:st=0:d={_num(d)},fade=t=out:st={_num(out_st)}:d={_num(d)}"


def _tail_video_fade_filter(ap: AudioProcessing, out_duration: float,
                             word_end_out: float | None = None,
                             fps_out: float = 30.0,
                             min_sec_floor: float | None = None,
                             force: bool = False) -> str:
    """Video fade to black starting at the audible end of the last word.

    Only active when ap.tail_video_fade is True (or force=True for smap path).
    Fade covers from word_end_out to the last frame of the clip, minimum tail_video_fade_min_sec.
    Setting st+d = last_frame_pts ensures the last encoded frame is fully black (gain=0).

    Frame n is included iff (n+1)/fps ≤ out_duration, so last frame index =
    floor(out_duration * fps) - 1, and last_pts = (floor(out_duration * fps) - 1) / fps.
    This is exact even when out_duration is not an integer multiple of 1/fps, unlike
    out_duration - 1/fps which overshoots by up to 1/fps.

    word_end_out: output-timeline position of the audio-detected last-word end.
        None → defaults to minimum fade at clip end (backwards-compatible behaviour).
    fps_out: OUTPUT frame rate; 30 is safe for any ≤60fps social media output.
    """
    if not force and not getattr(ap, "tail_video_fade", False):
        return ""
    import math as _math
    min_sec = getattr(ap, "tail_video_fade_min_sec", 0.25)
    # Use N-2 (second-to-last output frame PTS) rather than N-1.  VFR sources accumulate a
    # timing offset between filtergraph PTS (what the fade filter sees) and output file PTS
    # (what ffprobe reports).  For a 40-second 30fps clip the jitter is ~6.5 ms — enough to
    # leave gain > 0 at the last frame when st+d = N-1 PTS.  N-2 gives ~33 ms margin which
    # covers the jitter range for clips up to a few minutes.
    last_pts = (_math.floor(out_duration * fps_out) - 2) / fps_out
    if word_end_out is None:
        word_end_out = last_pts - min_sec
    _floor = min_sec_floor if min_sec_floor is not None else min_sec
    fade_dur = max(_floor, round(last_pts - word_end_out, 6))
    fade_st = max(0.0, round(last_pts - fade_dur, 3))
    return f"fade=t=out:st={_num(fade_st)}:d={_num(round(fade_dur, 3))}"


def _zoom_vf(scale, zoom: Zoom, fps: float = 30.0, offset_sec: float = 0.0) -> str:
    """zoompan hook-зума ВМЕСТО статичного scale. Качество: сэмплит уже вырезанный ПОЛНОРАЗМЕРНЫЙ
    регион (вход фильтра) и выводит SW×SH — динамический кроп меньшей области, НЕ апскейл готового
    кадра. z(t) — трапеция по времени `ot`: наезд за duration → удержание → плавный возврат к 1 в
    пределах hook_seconds, дальше базовый кадр. Пусто, если зум выключен/scheme=none → обычный scale.

    fps: source frame rate — zoompan output fps must match source to prevent A/V drift.
    offset_sec: time in output clip (seconds) where the zoom gesture starts; 0 = clip start (hook).
    Запятые внутри выражения экранированы (`\\,`), чтобы filtergraph не разбил zoompan на фильтры.
    """
    if not zoom.enabled or zoom.scheme == "none" or zoom.percent <= 0:
        return ""
    sw, sh = scale
    p = zoom.percent / 100.0
    d = zoom.duration
    h = zoom.hook_seconds
    o = offset_sec
    if o == 0.0:
        # hook at clip start: compact form preserves backward compat in tests and logs
        z = f"1+{_num(p)}*max(0\\,min(ot/{_num(d)}\\,min(({_num(h)}-ot)/{_num(d)}\\,1)))"
    else:
        # z:N offset: trapezoid shifted by o seconds
        z = (f"1+{_num(p)}*max(0\\,"
             f"min((ot-{_num(o)})/{_num(d)}\\,"
             f"min(({_num(o + h)}-ot)/{_num(d)}\\,1)))")
    return (f"zoompan=z='{z}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
            f":d=1:s={sw}x{sh}:fps={_num(fps)}")


def _crop_vf(setup: SetupProfile, zoom: Zoom | None = None, fps: float = 30.0,
             offset_sec: float = 0.0) -> str:
    """Видеофильтр выравнивания+кропа+скейла из профиля сетапа: `[rotate=…,]crop=w:h:x:y,scale=SW:SH`.

    Числа — данные манифеста (`setup.crop` + `setup.scale` + `setup.rotation_deg`), НЕ хардкод.
    Порядок: rotate → crop → scale. При включённом `zoom` статичный scale заменяется на zoompan
    (зум ИЗ полноразмерного региона, без апскейла готового кадра). Кроп один на все клипы.
    fps: source frame rate passed to zoompan; ignored when zoom is None/disabled.
    offset_sec: output-time start of zoom gesture (0 = hook at clip start).
    """
    c = setup.crop
    sw, sh = setup.scale
    rot = _rotate_vf(getattr(setup, "rotation_deg", 0.0) or 0.0)
    zoom_vf = _zoom_vf(setup.scale, zoom, fps, offset_sec) if zoom is not None else ""
    tail = zoom_vf if zoom_vf else f"scale={sw}:{sh},setsar=1"
    crop_scale = f"crop={c.w}:{c.h}:{c.x}:{c.y},{tail}"
    return f"{rot},{crop_scale}" if rot else crop_scale



def _face_model(render_cfg):
    """M129: the YuNet model file of render.yaml face_model (relative to the project), or None — the Haar cascade."""
    name = getattr(render_cfg, "face_model", "") or ""
    if not name:
        return None
    p = Path(name)
    return p if p.is_absolute() else Path(__file__).resolve().parents[3] / p


def _source_face(setup: SetupProfile, source: Path, ffmpeg: str, render_cfg):
    """M127 (owner on Pxl 20260621 112938952 m125: «фокус взят на чайник, кроме 15, 14, 6 и 4 — человек левее»; the
    frontal-face finder sees this speaker in about half the frames, so 12 of 16 reels found no face of their own
    and kept the source's frame — the middle, on the shelves): where the face is in the WHOLE source —
    framing_source_samples frames spread over it, the dominant place (dominant_faces) when seen in at least
    framing_source_min_faces of them. A reel without its own face is framed on it. None = not found."""
    from autoreels.core.calibration import _median, dominant_faces
    from autoreels.local.autocrop import _duration, reel_faces
    n = int(getattr(render_cfg, "framing_source_samples", 40))
    try:
        dur = _duration(Path(source), "ffprobe")
    except Exception:  # noqa: BLE001 — no duration: no source face
        return None
    found = reel_faces(source, [dur * (i + 0.5) / n for i in range(n)], (int(setup.frame[0]), int(setup.frame[1])),
                       ffmpeg=ffmpeg, pre_vf=_rotate_vf(getattr(setup, "rotation_deg", 0.0) or 0.0),
                       model=_face_model(render_cfg))
    if not found:
        return None
    dom = dominant_faces(found[0], setup.crop.w / 2)
    if len(dom) < int(getattr(render_cfg, "framing_source_min_faces", 4)):
        return None
    return tuple(round(_median([float(f[i]) for f in dom]), 1) for i in range(4)) + (len(dom), n)


def _reel_framing(setup: SetupProfile, reel, segs, source: Path, ffmpeg: str, render_cfg, source_face=None):
    """M102 (owner: «чтобы кадры подбирались автоматически… динамика кадра для удержания»): where the face is in
    THIS reel — framing_samples frames spread over its body (the cold open, a teaser from its end, left out), the
    source rotated as render rotates it — and the reel's frame from it (core/calibration.reel_crop, when
    reel_framing). Returns (setup for this reel, face or None, a line for the log). Static within the reel: one
    rectangle for the wide shot, one for the close shot — no tracking. No OpenCV / no face: the source's frame."""
    from autoreels.core.calibration import reel_crop, reel_face, reel_face_span
    from autoreels.local.autocrop import cover_candidates, reel_faces
    n = int(getattr(render_cfg, "framing_samples", 7))
    times = cover_candidates(segs, getattr(reel, "cold_open", None) is not None, n=n)
    found = reel_faces(source, times, (int(setup.frame[0]), int(setup.frame[1])), ffmpeg=ffmpeg,
                       pre_vf=_rotate_vf(getattr(setup, "rotation_deg", 0.0) or 0.0),
                       model=_face_model(render_cfg),
                       near_x=float(source_face[0]) if source_face is not None else None) if times else None
    if found is None:
        return setup, None, "лицо не искалось (нет OpenCV или кадров) — рамка источника"
    faces, looked = found
    face = reel_face(faces, looked, setup.crop.w / 2, min_share=float(getattr(render_cfg, "framing_min_share", 0.4)))
    if face is None and source_face is not None:
        face = tuple(source_face[:4])     # M127: the speaker's place in the whole source
        note = (f"лицо в {len(faces)} из {looked} кадров ролика — по лицу источника ({source_face[4]} из "
                f"{source_face[5]} кадров, x {face[0]:g}, высота {face[3]:g})")
    elif face is None:
        return setup, None, f"лицо в {len(faces)} из {looked} кадров — рамка источника, крупный план по центру"
    else:
        note = f"лицо в {len(faces)} из {looked} кадров (x {face[0]:g}, высота {face[3]:g})"
        span = reel_face_span(faces, setup.crop.w / 2)
        if span is not None:              # M130: how far the face goes in this reel — the frames keep all of it
            face = tuple(face[:4]) + span
            note += f", лицо ходит по x {span[0]:g}…{span[1]:g}"
    if not getattr(render_cfg, "reel_framing", False):
        return setup, face, note
    zone = float(getattr(render_cfg, "framing_center_zone", 0.15))
    crop = reel_crop(setup.crop, (int(setup.frame[0]), int(setup.frame[1])), face, center_zone=zone)
    if crop == setup.crop:
        centred = abs(float(face[0]) - (setup.crop.x + setup.crop.w / 2)) <= zone * setup.crop.w
        return setup, face, note + (" — в центре рамки" if centred else " — рамка уже у края кадра") + \
            ", рамка источника"
    return (setup.model_copy(update={"crop": crop}), face,
            note + f" — рамка x {setup.crop.x} → {crop.x}")


def _close_crop(setup: SetupProfile, scale: float = 1.25, anchor_y: float = 0.35) -> Crop:
    """Close-shot crop rectangle: tighter by `scale`, horizontally centred, vertically anchored.

    anchor_y: the point at anchor_y × wide_height stays at anchor_y × close_height (head stays in
    frame). scale < 1.0 → clamped to 1.0 with a warning. Dimensions even; rectangle inside frame.
    """
    import sys as _sys
    if scale < 1.0:
        print(f"warning: close_shot_scale {scale} < 1.0 — clamped to 1.0", file=_sys.stderr)
        scale = 1.0
    c = setup.crop
    frame_w, frame_h = setup.frame
    ch = max(2, int(c.h / scale)) & ~1
    cw = max(2, round(ch * c.w / c.h / 2) * 2)
    cx = c.x + (c.w - cw) // 2
    cy = c.y + int(anchor_y * (c.h - ch))
    cx = max(0, min(cx, frame_w - cw))
    cy = max(0, min(cy, frame_h - ch))
    cw = min(cw, frame_w - cx) & ~1
    ch = min(ch, frame_h - cy) & ~1
    return Crop(x=cx, y=cy, w=max(2, cw), h=max(2, ch))


def _crop_vf_for_crop(setup: SetupProfile, crop: Crop) -> str:
    """Video filter for an arbitrary crop rectangle: [rotate,]crop=W:H:X:Y,scale=SW:SH."""
    sw, sh = setup.scale
    rot = _rotate_vf(getattr(setup, "rotation_deg", 0.0) or 0.0)
    crop_scale = f"crop={crop.w}:{crop.h}:{crop.x}:{crop.y},scale={sw}:{sh},setsar=1"
    return f"{rot},{crop_scale}" if rot else crop_scale


def _close_intervals_enable(intervals: list[list[float]]) -> str:
    """between(t,t0,t1)+... for ffmpeg overlay enable=; times are segment-relative (post-PTS-reset)."""
    return "+".join(f"between(t,{_num(t0)},{_num(t1)})" for t0, t1 in intervals)


def _two_shot_seam_xfades(
    segs: "list[Segment]",
    fps: float,
    xfade_actual: float,
    ts_xf: bool,
    dissolve_sec: float = 0.0,
) -> "list[float]":
    """Per-seam xfade durations for two-shot multi-window reels.

    shot-change seam: ts_xf ? xfade_actual : 0.0 (hard cut when two_shot_xfade=False)
    same-shot seam:  dissolve_sec if dissolve_sec > 0 else xfade_actual
    """
    half_f = 0.5 / fps
    return [
        (xfade_actual if ts_xf else 0.0)
        if _seg_ends_close(segs[k], half_f) != _seg_starts_close(segs[k + 1], half_f)
        else (dissolve_sec if dissolve_sec > 0 else xfade_actual)
        for k in range(len(segs) - 1)
    ]


def assign_close_shots(segs: list[Segment], close_ranges: list[tuple[float, float]]) -> list[Segment]:
    """Mark each segment as wide/close or set close_intervals for partial coverage.

    close_ranges: source-time (start, end) pairs for the close shot.
    Segments wholly inside a close range get shot='close'.
    Segments partially overlapping get close_intervals set (segment-relative times).
    No segment is split.
    """
    if not close_ranges:
        return segs
    result = []
    for seg in segs:
        seg_dur = seg.end - seg.start
        intervals: list[list[float]] = []
        for r_start, r_end in close_ranges:
            overlap_start = max(seg.start, r_start)
            overlap_end = min(seg.end, r_end)
            if overlap_end <= overlap_start:
                continue
            rel_start = overlap_start - seg.start
            rel_end = overlap_end - seg.start
            intervals.append([round(rel_start, 6), round(rel_end, 6)])
        if not intervals:
            result.append(seg)
        elif len(intervals) == 1 and intervals[0][0] <= 0 and intervals[0][1] >= seg_dur - 1e-6:
            result.append(seg.model_copy(update={"shot": "close", "close_intervals": []}))
        else:
            result.append(seg.model_copy(update={"shot": "wide", "close_intervals": intervals}))
    return result


def _snap_close_intervals(segs: list[Segment], fps: float) -> list[Segment]:
    """Snap each segment's close_intervals boundaries to the source frame grid (1/fps).

    Same grid as _snap_windows_to_frames so overlay enable= expressions align with decoded frames.
    After snapping: a pre-ci window shorter than 10 frames is also snapped to 0 to prevent
    a visible flash where the previous segment ended on a different shot.
    """
    result = []
    for seg in segs:
        ci = getattr(seg, "close_intervals", [])
        if not ci:
            result.append(seg)
        else:
            snapped = [[round(t0 * fps) / fps, round(t1 * fps) / fps] for t0, t1 in ci]
            # A pre-ci window shorter than 10 frames creates a visible flash when the preceding
            # segment ends on the other shot.  Snap to 0 so the overlay covers the full segment.
            if snapped[0][0] * fps < 10:
                snapped[0][0] = 0.0
            # Adjacent ci intervals with a gap < 2 frames produce a visible wide flash.
            merged = [snapped[0]]
            for nxt in snapped[1:]:
                if nxt[0] - merged[-1][1] < 2.0 / fps:
                    merged[-1][1] = nxt[1]
                else:
                    merged.append(nxt)
            result.append(seg.model_copy(update={"close_intervals": merged}))
    return result


def _seg_starts_close(seg: Segment, half_frame: float = 0.05) -> bool:
    """True if segment's visual opens as close: shot=close, or close_intervals[0][0] ≈ 0."""
    if seg.shot == "close":
        return True
    ci = seg.close_intervals
    return bool(ci) and ci[0][0] < half_frame


def _seg_ends_close(seg: Segment, half_frame: float = 0.05) -> bool:
    """True if segment's visual closes as close: shot=close, or close_intervals[-1][1] ≈ duration."""
    if seg.shot == "close":
        return True
    ci = seg.close_intervals
    if not ci:
        return False
    return ci[-1][1] > (seg.end - seg.start) - half_frame


def _num(x: float) -> str:
    """Короткая запись числа для ffmpeg: 1.0→'1', 1.15→'1.15' (без хвостовых нулей)."""
    return f"{x:g}"


# Точки кривой для теней/светов. Концы (0/0, 1/1) НЕ трогаем — крайние значения не выбивают
# детали в чёрном/белом. Двигаем узлы четвертьтона (0.25) и three-quarter (0.75).
_CURVE_LOW_X = 0.25
_CURVE_HIGH_X = 0.75
_CURVE_MAX_SHIFT = 0.15    # макс. сдвиг узла при |значении|=100 — мягко, без клиппинга


def _curve_point(x: float, value: int) -> str:
    """Узел кривой `x/y`: y = x + (value/100)·MAX_SHIFT, зажат в [0,1] (страховка от клиппинга)."""
    y = x + (value / 100.0) * _CURVE_MAX_SHIFT
    y = max(0.0, min(1.0, y))
    return f"{_num(round(x, 4))}/{_num(round(y, 4))}"


def curves_filter(curves) -> str:
    """`curves` (тени/света) → ffmpeg curves. Шкала снаружи -100..+100, внутри — точки кривой.

    shadows +N поднимает узел четвертьтона (x=0.25) — вытягивает тени; highlights -N прибирает
    узел three-quarter (x=0.75) — приглушает света. Концы 0/0 и 1/1 ФИКСИРОВАНЫ (без клиппинга
    в чёрном/белом). 0/0 по обоим → пустая строка (curves не добавляется, нейтрально)."""
    s = int(getattr(curves, "shadows", 0) or 0)
    h = int(getattr(curves, "highlights", 0) or 0)
    if s == 0 and h == 0:
        return ""
    pts = ["0/0"]
    if s != 0:
        pts.append(_curve_point(_CURVE_LOW_X, s))
    if h != 0:
        pts.append(_curve_point(_CURVE_HIGH_X, h))
    pts.append("1/1")
    return "curves=all='" + " ".join(pts) + "'"


def palette_filter(palette: Palette) -> str:
    """Строка ffmpeg-фильтров цветокоррекции пресета: `curves→eq→colortemperature→unsharp`.

    Порядок ФИКСИРОВАН: сначала тональный диапазон (curves), потом общая коррекция (eq) и
    температура, резкость (unsharp) — ПОСЛЕДНЕЙ (по финальной картинке). Нейтральные значения
    (дефолты) опускаются; neutral-пресет даёт пустую строку — команда рендера не меняется.
    Вся цепочка встаёт ПОСЛЕ crop/scale и ДО ass-субтитров (субтитры цветокором не затрагиваются).
    """
    parts: list[str] = []
    curves = curves_filter(palette.curves)
    if curves:
        parts.append(curves)
    eq = palette.eq
    eq_terms: list[str] = []
    if eq.contrast != 1.0:
        eq_terms.append(f"contrast={_num(eq.contrast)}")
    if eq.brightness != 0.0:
        eq_terms.append(f"brightness={_num(eq.brightness)}")
    if eq.saturation != 1.0:
        eq_terms.append(f"saturation={_num(eq.saturation)}")
    if eq.gamma != 1.0:
        eq_terms.append(f"gamma={_num(eq.gamma)}")
    if eq_terms:
        parts.append("eq=" + ":".join(eq_terms))
    if palette.colortemperature is not None:
        parts.append(f"colortemperature=temperature={palette.colortemperature}")
    u = palette.unsharp
    if u.enabled:                      # unsharp ПОСЛЕДНИМ — резкость по финальной картинке
        parts.append(
            f"unsharp=luma_msize_x={u.luma_msize_x}:luma_msize_y={u.luma_msize_y}"
            f":luma_amount={_num(u.luma_amount)}"
        )
    return ",".join(parts)


def _graphic_layer_filter(layer: GraphicLayer) -> str:
    """Trusted typed rectangle; no caller-supplied FFmpeg expressions."""
    return (
        f"drawbox=x=iw*{layer.x_pct}/100:y=ih*{layer.y_pct}/100:"
        f"w=iw*{layer.width_pct}/100:h=ih*{layer.height_pct}/100:"
        f"color={layer.color}:t=fill:"
        f"enable='gte(t,{layer.start_ms/1000:.3f})*lt(t,{layer.end_ms/1000:.3f})'"
    )


def _image_layer_filter(layer: GraphicLayer, size, filename: str, index: int = 0, fps: float = 30.0) -> str:
    """Compose the trusted local still, keeping aspect ratio inside the box."""
    sw, sh = size
    x, y = sw*layer.x_pct//100, sh*layer.y_pct//100
    w, h = sw*layer.width_pct//100, sh*layer.height_pct//100
    if w < 2 or h < 2:
        raise RenderError("image box too small for output frame")
    # Filename is generated internally in a private temporary directory.
    demux = "mov" if layer.video is not None else "image2"
    shift = f",setpts=PTS-STARTPTS+{layer.start_ms/1000:.3f}/TB" if layer.video is not None else ""
    eof = "pass:repeatlast=0" if layer.video is not None else "repeat"
    # Both keyframes use the existing final-frame output clock.
    x_expr, y_expr = str(x), str(y)
    if layer.motion is not None:
        end_x = sw*layer.motion.end_x_pct//100
        end_y = sh*layer.motion.end_y_pct//100
        progress = f"clip((t-{layer.start_ms/1000:.3f})/{(layer.end_ms-layer.start_ms)/1000:.3f},0,1)"
        if layer.motion.easing == "smoothstep":
            progress = f"({progress}*{progress}*(3-2*{progress}))"
        x_expr = f"'{x}+({end_x-x})*{progress}'"
        y_expr = f"'{y}+({end_y-y})*{progress}'"
    # Keep the existing fixed-size filter byte-for-byte when scale is unchanged.
    resize = ""
    if layer.motion is not None and layer.motion.end_scale_pct != 100:
        factor = layer.motion.end_scale_pct
        if min(w, h, w*factor//100, h*factor//100) < 2:
            raise RenderError("animated image box too small for output frame")
        duration = (layer.end_ms-layer.start_ms)/1000
        # The secondary stream uses a local clock, then shifts onto output time.
        # Repeat only the still frame and bound it to the layer interval.
        rate = f"{fps:.6f}"
        if layer.video is None:
            resize = f",loop=loop=-1:size=1:start=0,settb=AVTB,setpts=N/({rate}*TB)"
        else:
            resize = f",setpts=PTS-STARTPTS,fps={rate},settb=AVTB"
        p = f"clip(t/{duration:.3f},0,1)"
        if layer.motion.easing == "smoothstep":
            p = f"({p}*{p}*(3-2*{p}))"
        ratio = f"(1+({factor-100}/100)*{p})"
        resize += (f",trim=duration={duration:.3f},"
                   f"scale=w='2*trunc({w}*{ratio}/2)':h='2*trunc({h}*{ratio}/2)':eval=frame,setsar=1")
        shift = f",setpts=PTS-STARTPTS+{layer.start_ms/1000:.3f}/TB"
        eof = "pass:repeatlast=0"
    return (
        f"[graphicbase{index}];movie=filename={filename}:format_name={demux}:dec_threads=1,"
        f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
        f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1{resize}{shift}[graphicimage{index}];"
        f"[graphicbase{index}][graphicimage{index}]overlay=x={x_expr}:y={y_expr}:eof_action={eof}:"
        f"enable='gte(t,{layer.start_ms/1000:.3f})*lt(t,{layer.end_ms/1000:.3f})'"
    )


def _stage_graphic_image(ffmpeg_bin: str, source: Path, layer: GraphicLayer, destination: Path) -> None:
    # Trusted synthetic assets only, verify the copied bytes before decoding.
    raw = source.read_bytes()
    if hashlib.sha256(raw).hexdigest() != layer.image.sha256:
        raise RenderError("graphic image changed during staging")
    with destination.open("xb") as handle:
        handle.write(raw)
    try:
        subprocess.run([ffmpeg_bin,"-v","error","-xerror","-nostdin",
                        "-f","image2","-c:v","png","-threads","1","-i",str(destination),
                        "-frames:v","1","-f","null","-"],
                       check=True,capture_output=True,timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RenderError("graphic image decode failed") from exc


def _stage_graphic_video(ffmpeg_bin: str, source: Path, layer: GraphicLayer, destination: Path) -> None:
    import json
    asset = layer.video
    raw = source.read_bytes()
    if hashlib.sha256(raw).hexdigest() != asset.sha256:
        raise RenderError("B-roll changed during staging")
    with destination.open("xb") as handle:
        handle.write(raw)
    try:
        probe = subprocess.run([_sibling_ffprobe(ffmpeg_bin),"-v","error","-f","mov",
                                "-show_streams","-of","json",str(destination)],
                               check=True,capture_output=True,timeout=10)
        streams = json.loads(probe.stdout)["streams"]
        if len(streams) != 1:
            raise ValueError("synthetic B-roll must contain one video stream only")
        stream = streams[0]
        if (stream["codec_type"] != "video" or stream["codec_name"] != "h264"
                or stream["pix_fmt"] != "yuv420p"
                or (stream["width"],stream["height"]) != (asset.width,asset.height)
                or stream["avg_frame_rate"] != "30/1" or stream["r_frame_rate"] != "30/1"
                or abs(float(stream["start_time"])) > 1e-6
                or abs(float(stream["duration"])*1000-asset.duration_ms) > 1
                or int(stream["nb_frames"]) != asset.duration_ms*asset.fps//1000):
            raise ValueError("synthetic B-roll metadata mismatch")
        subprocess.run([ffmpeg_bin,"-v","error","-xerror","-nostdin",
                        "-f","mov","-threads","1","-i",str(destination),
                        "-map","0:v:0","-f","null","-"],
                       check=True,capture_output=True,timeout=20)
    except (OSError,ValueError,KeyError,TypeError,subprocess.SubprocessError) as exc:
        raise RenderError("synthetic B-roll validation failed") from exc


def _render_segments(
    manifest: Manifest,
    *,
    inputs_dir: str | Path,
    out_dir: str | Path,
    render_cfg: RenderConfig,
    ffmpeg: str,
    encoder: str | None,
    vf: str | None,
    suffix: str,
    palette_vf: str = "",
    music_path: str | Path | None = None,
    assets_dir: Path | None = None,
    smap: "dict | None" = None,
    profile: str | None = None,
    progress: Callable[[str], None] | None = None,
    emit_text: bool = False,
    subtitles_cfg: SubtitlesConfig | None = None,
    background: bool = False,
    zoom_cfg: "Zoom | None" = None,
    _allow_short_synthetic: bool = False,
) -> list[Path]:
    """Общий цикл резки сегментов. `vf` — видеофильтр (None=рез как есть, R1a),
    `suffix` — хвост имени выхода (`_raw` для горизонтального, `` для вертикального).
    `profile` — кодек-профиль (h264|hevc|av1), переопределяет активный из конфига.
    `progress` — колбэк, вызывается с id reel перед его рендером (видимый прогресс CLI).
    `emit_text` — класть рядом с клипом <id>.txt (title/description для публикации)."""
    # Абсолютные пути обязательны: при cwd=tmp_ass_dir (ass-фильтр) ffmpeg резолвит
    # относительные пути от tmp_ass_dir, а не от рабочей директории autoreels.
    # Narrow internal fixture opt-in only. Ordinary render calls keep the
    # established 2-second anti-collapse guard.
    if _allow_short_synthetic and (
            manifest.run_key != "synthetic-cut-v1" or manifest.source != "SYNTHETIC_CUT.mp4"
            or manifest.source_path or len(manifest.reels) != 1
            or manifest.reels[0].id != "r01" or not manifest.reels[0].planned
            or manifest.setup is None or manifest.setup.frame != [96,160]):
        raise RenderError("short render override requires the isolated synthetic cut fixture")
    min_render_sec = 0.5 if _allow_short_synthetic else _MIN_CLIP_RENDER_SEC
    # Do not let a legacy effect consumer silently ignore an independent rate.
    legacy_music_path = music_path
    bound_music = {}
    for reel in manifest.reels:
        track = reel.background_track
        if track is not None:
            if assets_dir is None:
                raise RenderError("explicit local asset directory required for soundtrack")
            try:
                bound_music[reel.id] = resolve_audio_asset(assets_dir, track.asset)
            except ValueError as exc:
                raise RenderError(str(exc)) from exc
    graphics = [r for r in manifest.reels if r.graphic_layer is not None or r.graphic_layers is not None]
    bound_images = {}
    for reel in graphics:
        for index,layer in enumerate(reel.visual_layers()):
            image, video = layer.image, layer.video
            if image is not None or video is not None:
                asset = image if image is not None else video
                if assets_dir is None or asset.rights != "synthetic":
                    raise RenderError("media layer requires an explicitly staged synthetic asset")
                try:
                    bound_images[(reel.id,index)] = (resolve_image_asset(assets_dir,image) if image is not None
                                                     else resolve_video_asset(assets_dir,video))
                except ValueError as exc:
                    raise RenderError(str(exc)) from exc
    if graphics and (vf is None or suffix):
        raise RenderError("graphic layers require final-frame crop rendering")
    special = [r for r in manifest.reels if r.window_rates is not None
               or r.seam_dip_ms is not None or r.graphic_layer is not None
               or r.graphic_layers is not None]
    for reel in special:
        try:
            reel.check_segments()
        except ValueError as exc:
            raise RenderError(str(exc)) from exc
    if special:
        ap = render_cfg.audio_processing
        if ((legacy_music_path and any(r.background_track is None for r in special))
                or getattr(ap, "video_xfade_sec", 0)
                or getattr(render_cfg, "two_shot_xfade", False)
                or getattr(render_cfg, "same_shot_dissolve_frames", 0)
                or getattr(ap, "dynamic_ending", False)
                or getattr(render_cfg, "end_freeze_sec", 0)
                or getattr(render_cfg, "end_sting_path", "")
                or getattr(render_cfg, "ending_loop", False)
                or getattr(render_cfg, "reel_framing", False)
                or getattr(render_cfg, "close_from_face", False)
                or (zoom_cfg is not None and zoom_cfg.enabled)):
            raise RenderError("variable speed, seam dip or graphic layer requires explicit hard-cut settings without automatic effects")
    source = resolve_source(manifest, inputs_dir).resolve()
    require_bound_source(source)

    ffmpeg_bin = shutil.which(ffmpeg)
    if ffmpeg_bin is None:
        raise RenderError(
            f"ffmpeg не найден (искали '{ffmpeg}'); укажите путь к бинарю "
            f"(Windows: D:\\ffmpeg\\bin\\ffmpeg.exe) или добавьте его в PATH"
        )

    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    _lock_fd = _try_lock_dir(out_dir)
    if _lock_fd is None:
        raise RenderError(
            f"Rendering directory is already locked by another process: {out_dir}\n"
            f"(Lock is advisory — it clears automatically when that process exits. "
            f"Remove {out_dir / '.render.lock'} only if that process is gone.)"
        )

    enc = render_cfg.encoder
    aud = render_cfg.audio
    ap = render_cfg.audio_processing
    if ap.loudnorm_enabled and getattr(ap, "loudnorm_mode", "dynamic") == "source":
        ap = ap.model_copy(update={"static_gain_db": _source_gain(source, ffmpeg_bin, ap)})
    legacy_music = render_cfg.music
    # Профиль: явный аргумент > env RENDER_PROFILE > активный из конфига. Кодек+битрейт —
    # из профиля; но явный encoder (флаг/env) может переопределить только кодек (Mac-дев:
    # AMF-кодека нет → подменяем на libx26x, битрейт профиля сохраняется).
    profile_name = profile or os.environ.get(_PROFILE_ENV) or enc.profile
    validate_profile(profile_name, enc.profiles, where=f"{_PROFILE_ENV}/--profile")
    active = enc.profiles[profile_name]
    codec = encoder or os.environ.get(_ENCODER_ENV) or active.codec
    video_bitrate = active.bitrate

    if vf:                                   # только при кропе (R1b); сырой рез (R1a) без crop
        _diagnose_crop_space(source, manifest, ffmpeg_bin)

    # .ass живут в tempdir: после ffmpeg убираются автоматически, в out_dir не остаются.
    _fps_holder: list[float] = []   # source fps probed once, only if a multi-window reel needs it
    def _fps() -> float:
        if not _fps_holder:
            _fps_holder.append(_probe_source_fps(source, _sibling_ffprobe(ffmpeg_bin)))
        return _fps_holder[0]

    _vfr_holder: list[bool] = []    # M48: variable-frame-rate source → windows made constant-rate
    def _vfr() -> bool:
        if not _vfr_holder:
            _vfr_holder.append(_probe_source_vfr(source, _sibling_ffprobe(ffmpeg_bin)))
        return _vfr_holder[0]


    with tempfile.TemporaryDirectory(prefix="autoreels_ass_") as _tmp_ass:
        tmp_ass_dir = Path(_tmp_ass)
        outputs: list[Path] = []
        total = len(manifest.reels)
        batch_total_secs = sum(
            r.playback_duration() for r in manifest.reels
            if r.playback_duration() >= _MIN_CLIP_RENDER_SEC
        )
        batch_encoded_secs = 0.0
        batch_start_wall = time.time()
        _vf_base = vf          # M102: a reel may get its own frame (vf, setup) — reset for every reel
        _src_face_cache: dict = {}   # M127: the speaker's place in the whole source, looked for once
        for idx, reel in enumerate(manifest.reels, 1):
            track = reel.background_track
            music_path = bound_music[reel.id] if track is not None else legacy_music_path
            music = (Music(enabled=True, volume=track.volume, fade_seconds=track.fade_seconds,
                           ducking=track.ducking, final_normalize=track.final_normalize)
                     if track is not None else legacy_music)
            vf = _vf_base
            _reel_setup = manifest.setup
            _reel_face = None
            try:
                reel.check_segments()   # never render a reel whose segments desynced from its bounds
            except ValueError as e:
                raise RenderError(str(e)) from e
            segs = reel.playback_windows()   # cold-open hook (if any) + body windows
            rates = reel.window_rates
            if rates is not None:
                # The first renderer slice uses exact frame-grid boundaries.
                # Reject rather than move a hand-edited cut or a cue.
                fps = _fps()
                if any(abs(t * fps - round(t * fps)) > 1e-5
                       for seg in segs for t in (seg.start, seg.end)):
                    raise RenderError("variable speed requires frame-aligned source boundaries")
                try:
                    timing = build_window_timing(segs, rates)
                    if any(abs((w.output_end-w.output_start)*fps -
                               round((w.output_end-w.output_start)*fps)) > 1e-5
                           for w in timing):
                        raise ValueError("variable speed requires whole output frames")
                    remap_to_output(reel.subtitles, segs, window_rates=rates)
                except ValueError as exc:
                    raise RenderError(str(exc)) from exc
            else:
                timing = None
            if len(segs) > 1 and rates is None:
                # Frame-align every window so its audio and video have identical length — otherwise
                # the per-window sub-frame mismatch accumulates into lip-sync drift across the concat
                # (see _snap_windows_to_frames). Single-window reels keep the byte-identical -ss/-t cut.
                segs = _snap_windows_to_frames(segs, _fps())
                if getattr(reel, "planned", False):
                    segs = _planned_end_on_grid(segs, getattr(reel, "tail_last_word_end", None),
                                                getattr(reel, "tail_next_word_start", None), _fps())
            # Snap close_intervals to the same frame grid so overlay enable= expressions land on
            # decoded frames. Done for both multi-window and single-window close paths.
            if any(getattr(s, "close_intervals", []) for s in segs):
                segs = _snap_close_intervals(segs, _fps())
            clip_dur = sum(s.end - s.start for s in segs)   # == playback_duration() for single-window
            # Snap video_xfade to frame grid for multi-window reels (fps already probed above).
            # Single-window reels never use the multi-window path, so xfade is always 0 there.
            _xfade_actual = 0.0
            if len(segs) > 1:
                _x = getattr(ap, "video_xfade_sec", 0.0)
                if _x > 0:
                    _xfade_actual = round(_x * _fps()) / _fps()

            # --- M1.8 Stage B consumer 2: beat segment ends from speech map ---
            if (smap is not None and getattr(render_cfg, "speech_map", False)
                    and reel.beat_gap_sec is not None):
                _smap_cfg2 = getattr(render_cfg, "speech_map_cfg", None)
                _gap = reel.beat_gap_sec
                segs = _beat_segs_from_smap(segs, smap, beat_gap_sec=_gap)
                segs = _snap_windows_to_frames(segs, _fps())
                clip_dur = sum(s.end - s.start for s in segs)

            # --- Start fix: never clip the first subtitle word's acoustic onset ---
            # When Whisper overlapping timestamps cause snap to pick a duplicate word
            # whose t0 is later than its acoustic onset (audible_start per smap), the clip
            # would start mid-word.  Pull segs[0].start back to the word's audible_start.
            _first_sub_as: float | None = None
            if smap is not None and reel.subtitles:
                _fsub_lk = _smap_word_lookup(smap)
                _fse = _fsub_lk.get(round(reel.subtitles[0].t0 * 1000))
                if _fse is not None:
                    _first_sub_as = _first_word_reference(reel, _fse[1].get("audible_start", reel.subtitles[0].t0))
                    # Skip when segs[0] is the cold-open hook: its start is in hook time,
                    # not body time; the first subtitle word lives in the body (segs[1]+).
                    _is_cold_open_first = reel.cold_open is not None and len(segs) > 1
                    if (segs and not _is_cold_open_first and not getattr(reel, "planned", False)
                            and segs[0].start > _first_sub_as + 1e-4):
                        _old_s0_start = segs[0].start
                        segs = [segs[0].model_copy(update={"start": _first_sub_as})] + list(segs[1:])
                        segs = _snap_windows_to_frames(segs, _fps())
                        # close_intervals are segment-relative; the segment is now longer by delta
                        # at the start, so each interval needs to shift forward by that delta so
                        # it still covers the same source content.  Without this the close_interval
                        # ends before the segment ends → brief wide frames → flash.
                        _ci_delta = _old_s0_start - segs[0].start
                        _ci0 = getattr(segs[0], "close_intervals", [])
                        if _ci0 and _ci_delta > 1e-6:
                            _ci_shifted = [[t0 + _ci_delta, t1 + _ci_delta] for t0, t1 in _ci0]
                            segs = [segs[0].model_copy(update={"close_intervals": _ci_shifted})] + list(segs[1:])
                            segs = _snap_close_intervals(segs, _fps())
                        clip_dur = sum(s.end - s.start for s in segs)

            # --- M102: the reel's own frame and close shot from the face in its body (static, no tracking) ---
            if (emit_text and vf and manifest.setup is not None
                    and (getattr(render_cfg, "reel_framing", False) or getattr(render_cfg, "close_from_face", False))):
                if getattr(render_cfg, "framing_source_fallback", False) and str(source) not in _src_face_cache:
                    _src_face_cache[str(source)] = _source_face(manifest.setup, source, ffmpeg_bin, render_cfg)
                    _sf = _src_face_cache[str(source)]
                    print("  лицо источника: " + (f"x {_sf[0]:g}, в {_sf[4]} из {_sf[5]} кадров" if _sf
                                                  else "не найдено"), flush=True)
                _reel_setup, _reel_face, _fr_note = _reel_framing(
                    manifest.setup, reel, segs, source, ffmpeg_bin, render_cfg,
                    source_face=_src_face_cache.get(str(source)) or None)
                if _reel_setup is not manifest.setup:
                    vf = _crop_vf(_reel_setup)
                print(f"  кадр {reel.id}: {_fr_note}", flush=True)

            # --- M1.7 step 1: two-shot path (feature-off → no change to vf or segs) ---
            # Planned reels (REEL_SPEC §3) carry their shots in the plan — rendered whatever the
            # two_shot flag says (the flag gates the automatic path's shot machinery only).
            _ts_on = ((getattr(render_cfg, "two_shot", False) or bool(getattr(reel, "planned", False)))
                      and vf and manifest.setup is not None)
            _ts_seg_vfs: list[str] | None = None
            _ts_seam_xfades: list[float] | None = None
            _ts_seg_overlays: "list[tuple[str, str, str] | None] | None" = None
            _ts_seam_visual: list[float] | None = None  # visual xfade durations (dissolve_sec at same-shot seams)
            _effective_vf = vf  # the crop vf to use for base_vf; replaced for single-window close
            if _ts_on:
                _cscale = getattr(render_cfg, "close_shot_scale", 1.25)
                _canchy = getattr(render_cfg, "close_shot_anchor_y", 0.35)
                if _reel_face is not None and getattr(render_cfg, "close_from_face", False):
                    _ccrop, _cz = face_close_crop(
                        _reel_setup.crop, _reel_face, out_h=int(_reel_setup.scale[1]),
                        face_h=render_cfg.close_face_h, face_y=render_cfg.close_face_y,
                        max_upscale=render_cfg.close_max_upscale, max_scale=render_cfg.close_max_scale,
                        min_scale=render_cfg.close_min_scale)
                    print(f"  крупный план {reel.id}: ×{_cz:g} по лицу", flush=True)
                else:
                    _ccrop = _close_crop(_reel_setup, scale=_cscale, anchor_y=_canchy)
                _close_vf_str = _crop_vf_for_crop(_reel_setup, _ccrop)
                if len(segs) > 1:
                    # Per-segment crops go into the prefix; vtail gets palette+ass+vfade only.
                    _ts_seg_vfs = [_close_vf_str if s.shot == "close" else vf for s in segs]  # type: ignore[list-item]
                    _ts_xf = getattr(render_cfg, "two_shot_xfade", False)
                    _dissolve_frames = getattr(render_cfg, "same_shot_dissolve_frames", 0)
                    _dissolve_sec = round(_dissolve_frames / _fps() * _fps()) / _fps() if _dissolve_frames else 0.0
                    # Accounting: same-shot seams use xfade_actual (no extra shortening vs baseline).
                    _ts_seam_xfades = _two_shot_seam_xfades(segs, _fps(), _xfade_actual, _ts_xf, 0.0)
                    # Visual: same-shot seams display dissolve_sec transition; offset still uses xfade_actual.
                    if _dissolve_sec > _xfade_actual:
                        _ts_seam_visual = _two_shot_seam_xfades(segs, _fps(), _xfade_actual, _ts_xf, _dissolve_sec)
                    _effective_vf = None  # crops are in segment_vfs; vtail uses palette only
                    # Segments with close_intervals: overlay instead of plain seg_vf.
                    _has_ci = any(getattr(s, "close_intervals", []) for s in segs)
                    if _has_ci:
                        def _ci_enable(s):  # type: ignore[no-untyped-def]
                            ci = s.close_intervals  # type: ignore[attr-defined]
                            return _close_intervals_enable(ci)
                        _ts_seg_overlays = [
                            (vf, _close_vf_str, _ci_enable(s))  # type: ignore[arg-type]
                            if getattr(s, "close_intervals", []) else None
                            for s in segs
                        ]
                        # Segments with overlay get None in seg_vfs (overlay subgraph handles crop).
                        _ts_seg_vfs = [
                            None if getattr(s, "close_intervals", []) else
                            (_close_vf_str if s.shot == "close" else vf)
                            for s in segs
                        ]
                elif segs[0].shot == "close":
                    _effective_vf = _close_vf_str

            # Beat reels: segments are non-monotonic source windows — hard cuts only, no xfade.
            if reel.beat_gap_sec is not None and len(segs) > 1:
                _ts_seam_xfades = [0.0] * (len(segs) - 1)
                _ts_seam_visual = None  # dissolve would blend dissimilar close crops across jumps
            # REEL_SPEC §1.4: a filler cut inside a planned window is a hard jump cut (no dissolve):
            # the pieces of one window then share one decoded input (_input_groups).
            if _ts_seam_xfades is not None and any(getattr(s, "window_cut", False) for s in segs[1:]):
                _ts_seam_xfades = [0.0 if getattr(segs[k + 1], "window_cut", False) else x
                                   for k, x in enumerate(_ts_seam_xfades)]
                if _ts_seam_visual is not None:
                    _ts_seam_visual = [0.0 if getattr(segs[k + 1], "window_cut", False) else x
                                       for k, x in enumerate(_ts_seam_visual)]

            # Zoom vf: always built per-reel so zoompan runs at probed source fps (prevents A/V
            # drift). Also positions the gesture at z: sentence offset when set.
            # Skipped when two-shot overrides vf management for this reel.
            if zoom_cfg is not None and zoom_cfg.enabled and not _ts_on:
                _z_speed = getattr(reel, "speed", 1.0) or 1.0
                _z_src_t0 = getattr(reel, "zoom_source_t0", None)
                _z_offset = 0.0  # default: hook at clip start
                if _z_src_t0 is not None:
                    # Convert source timestamp to output time (accounts for speed + xfade).
                    _z_acc = 0.0
                    for _zi, _zs in enumerate(segs):
                        if _zs.start <= _z_src_t0 < _zs.end:
                            _z_offset = (_z_src_t0 - _zs.start + _z_acc) / _z_speed
                            break
                        _z_acc += _zs.end - _zs.start
                        if _xfade_actual > 0 and _zi < len(segs) - 1:
                            _z_acc -= _xfade_actual
                _effective_vf = _crop_vf(_reel_setup, zoom_cfg, _fps(), _z_offset)

            if clip_dur < min_render_sec:
                print(
                    f"  ⚠ {reel.id}: {clip_dur:.1f}с < {min_render_sec}с — "
                    f"пропущен (схлопывание границ; манифест стоит пересобрать)",
                    flush=True,
                )
                continue
            if progress is not None:
                progress(reel.id)
            out = out_dir / f"{reel.id}{suffix}.mp4"
            tmp_out = out_dir / f"{reel.id}{suffix}.tmp.mp4"
            # Субтитры (R3): на каждый reel свой .ass; ass-фильтр ПОСЛЕ crop/scale
            # (в координатах финального кадра 1080×1920). Слова берутся из reel.subtitles.
            # Цветокор (палитра) — ПОСЛЕ crop/scale, ДО ass. Порядок: crop→scale→eq/unsharp→ass.
            # Two-shot: _effective_vf is None when per-segment crops go into the prefix — vtail
            # then only carries palette+ass+vfade (crops are already in segment_vfs).
            # M55: a slow push-in on every long shot (Reel.fx.push) — on the final frame, after the
            # crops (and the close-shot overlays of the prefix), before palette and subtitles.
            _fx = dict(getattr(reel, "fx", None) or {})

            def _fx_xfades(_s):
                # the dissolve at each boundary, as the concat graph applies it
                return (_ts_seam_xfades if _ts_seam_xfades is not None
                        else [_xfade_actual] * (len(_s) - 1))
            _reel_speed = getattr(reel, "speed", 1.0)
            _push_vf = ""
            # M103 (shot_transition: punch): a fast zoom leads into every close shot that comes inside a window
            _punches: list = []
            if (_ts_on and getattr(render_cfg, "shot_transition", "cut") == "punch"
                    and any(getattr(s, "close_intervals", None) for s in segs)):
                _pp = punch_point(_reel_setup.crop, _ccrop)
                if _pp is not None:
                    _punches = [(t, *_pp) for t in punch_times(segs, speed=_reel_speed, xfades=_fx_xfades(segs))]
            if _fx.get("push") or _fx.get("pop") or _punches:
                _, _fx_changes, _fx_total = fx_timeline(segs, speed=_reel_speed, xfades=_fx_xfades(segs))
                _push_vf = push_vf(_fx_changes, _fx_total,
                                   pct=float(_fx.get("push_pct", 4.0)) if _fx.get("push") else 0.0,
                                   min_sec=float(_fx.get("push_min_sec", 6.0)),
                                   size=tuple(render_cfg.scale),
                                   pop_pct=float(_fx.get("pop_pct", 0.0)) if _fx.get("pop") else 0.0,
                                   pop_sec=float(_fx.get("pop_sec", 0.6)),
                                   punches=_punches, punch_sec=float(getattr(render_cfg, "punch_sec", 0.3)),
                                   fps=_fps() if _punches else 30.0)
            base_vf = ",".join(x for x in (_effective_vf, _push_vf, palette_vf) if x) or None  # type: ignore[assignment]
            reel_vf = base_vf
            # Speed-up via setpts (video) + atempo (audio); both applied before other filters.
            if _reel_speed != 1.0:
                _pts = f"setpts=PTS/{_reel_speed:.4g}"
                reel_vf = f"{_pts},{reel_vf}" if reel_vf else _pts
            ass_cwd: str | None = None
            media_layers = []
            for index,layer in enumerate(reel.visual_layers()):
                image_path = bound_images.get((reel.id,index))
                if image_path is not None:
                    media_layers.append((layer,image_path))
                    if layer.video is not None:
                        filename = f"layer_{idx}_{index}.mp4"
                        _stage_graphic_video(ffmpeg_bin,image_path,layer,tmp_ass_dir/filename)
                    else:
                        filename = f"layer_{idx}_{index}.png"
                        _stage_graphic_image(ffmpeg_bin,image_path,layer,tmp_ass_dir/filename)
                    reel_vf = (reel_vf or "null") + _image_layer_filter(
                        layer,_reel_setup.scale,filename,index,
                        _fps() if layer.motion and layer.motion.end_scale_pct != 100 else 30.0)
                    ass_cwd = str(tmp_ass_dir)
                else:
                    graphic_vf = _graphic_layer_filter(layer)
                    reel_vf = f"{reel_vf},{graphic_vf}" if reel_vf else graphic_vf
            _title = getattr(reel, "title_overlay", "") or ""
            _fx_ass = None
            if _fx and (_fx.get("karaoke") or _fx.get("progress") or _fx.get("callouts")):
                _body0 = 1 if getattr(reel, "cold_open", None) is not None else 0
                _fx_ass = {
                    "karaoke": bool(_fx.get("karaoke")),
                    "progress": bool(_fx.get("progress")),
                    "progress_sec": round(_expected_output_duration(
                        segs, xfade_sec=_xfade_actual, speed=_reel_speed or 1.0,
                        seam_xfades=_ts_seam_xfades), 3),
                    "callout_sec": float(_fx.get("callout_sec", 2.0)),
                    "callouts": [
                        {"t": _t, "text": c["text"]} for c in (_fx.get("callouts") or [])
                        if (_t := fx_output_time(segs, float(c["t"]), speed=_reel_speed, body0=_body0)) is not None
                    ],
                }
            if getattr(render_cfg, "continue_plate", False) and getattr(reel, "open_thought", False):
                # M97 (ending package): the thought goes on past the clip — say so over its last seconds
                _end_out = round(_expected_output_duration(segs, xfade_sec=_xfade_actual, speed=_reel_speed or 1.0,
                                                           seam_xfades=_ts_seam_xfades), 3)
                _fx_ass = dict(_fx_ass or {})
                _fx_ass["continue"] = {"t": max(0.0, _end_out - render_cfg.continue_sec), "end": _end_out,
                                       "text": render_cfg.continue_text}
            if subtitles_cfg is not None and (reel.subtitles or _title or _fx_ass):
                # Remap word times onto the concatenated, speed-adjusted output timeline (gap words
                # dropped). For a single span at speed 1 this equals a shift by reel.start, so the
                # output is identical to the pre-segments renderer. A title plate (Part 4) is drawn
                # on top for the first seconds when the reel carries title_overlay.
                # Pass xfade_actual so each segment's subtitle offset is shifted back by the dissolve.
                ass_words = remap_to_output(reel.subtitles, segs, speed=_reel_speed,
                                            xfade_sec=_xfade_actual, window_rates=rates)
                ass_filename = f"{reel.id}.ass"
                ass_path = tmp_ass_dir / ass_filename
                # M53: a montage clip highlights its k: words even with subtitle_keywords off
                _kw_on = getattr(render_cfg, "subtitle_keywords", False) or bool(getattr(reel, "montage", None))
                if not _kw_on and any(getattr(w, "emph", False) for w in reel.subtitles):
                    import sys as _sys
                    print(f"  warning ({reel.id}): has k: keywords but subtitle_keywords=False"
                          " — highlighting skipped", file=_sys.stderr)
                # M74: the plate comes when the body starts (after the cold open), not over the hook
                _title_t0 = (plate_start(segs, speed=_reel_speed, xfades=_fx_xfades(segs),
                                         cold_open=getattr(reel, "cold_open", None) is not None)
                             if _title and _fx.get("plate_after_hook") else 0.0)
                ass_path.write_text(
                    build_ass(ass_words, cfg=caption_preset(subtitles_cfg,reel.subtitle_style), clip_start=0.0, title=_title,
                              enable_keywords=_kw_on, fx=_fx_ass, title_start=_title_t0),
                    encoding="utf-8",
                )
                # Передаём ffmpeg только имя файла (без пути) + cwd=tmp_ass_dir.
                # Абсолютный путь в ass= фильтре ломается на Windows: двоеточие (C:)
                # и бэкслэши — синтаксис filtergraph; относительный путь безопасен.
                ass_filter = f"ass={ass_filename}"
                # After the speed setpts (reel_vf, not base_vf): the subtitles are remapped onto the
                # sped-up timeline, and the video must be sped up too (M55: setpts was dropped here
                # whenever a clip had subtitles — only the audio got faster).
                reel_vf = f"{reel_vf},{ass_filter}" if reel_vf else ass_filter
                ass_cwd = str(tmp_ass_dir)
            # Обработка звука + фейд. Видео-фейд — ПОСЛЕ субтитров (фейдит готовый кадр целиком).
            # Длина клипа = сумма сегментов (для многосегментного — без вырезанных пауз).
            _lw_margin = getattr(ap, "last_word_margin_sec", 0.2)
            _tail_fade: tuple[float, float] | None = None   # kept for music path plumbing
            _word_end: float | None = None   # audio-detected last-word end (source time)
            _smap_fade_floor: float | None = None  # 2-frame min fade floor when smap path is tight
            _smap_fade_len: float | None = None    # fade_len from _tail_from_smap result
            # Planned reels (REEL_SPEC) arrive with their final ending — executed as-is.
            _planned = bool(getattr(reel, "planned", False))
            _end_ext, _end_loop = _ending_flags(render_cfg, reel, _planned)     # M151
            _use_smap_tail = (smap is not None
                              and getattr(render_cfg, "speech_map", False)
                              and reel.subtitles and segs and not _planned)
            _synth_active = False    # synthetic tail (room tone + slowed video) active for this reel
            _synth_params_dict: dict | None = None
            _synth_room_start: float | None = None
            _synth_post_append = False  # multi-seg: append tail after main render
            if _use_smap_tail:
                # M1.8 Stage B consumer 1: tail placement from speech map.
                # audible_end (map) replaces silencedetect; handles intruded and clean cases
                # uniformly by checking gap to next speech onset against cut_pause_min_sec.
                _last = reel.subtitles[-1]
                _smap_cfg = getattr(render_cfg, "speech_map_cfg", None)
                _smap_lookup = _smap_word_lookup(smap)
                # When dynamic_ending is on, use end_air_sec as the tail budget (not the
                # speech_map tail_pad_sec=1.50): both branches must agree on how much air to add.
                _smap_tail_pad = (
                    getattr(ap, "end_air_sec", 0.30)
                    if getattr(ap, "dynamic_ending", False)
                    else (_smap_cfg.tail_pad_sec if _smap_cfg else 1.50)
                )
                _smap_result = _tail_from_smap(
                    last_t0=_last.t0, seg_end=segs[-1].end, smap=smap,
                    lookup=_smap_lookup, last_t1=_last.t1,
                    tail_pad_sec=_smap_tail_pad,
                    onset_margin_sec=_smap_cfg.onset_margin_sec if _smap_cfg else 0.06,
                    fade_keep_sec=_smap_cfg.fade_keep_sec if _smap_cfg else 0.20,
                    own_tail_window_sec=_smap_cfg.own_tail_window_sec if _smap_cfg else 0.30,
                    own_tail_short_sec=_smap_cfg.own_tail_short_sec if _smap_cfg else 0.25,
                    own_tail_gap_min_sec=_smap_cfg.own_tail_gap_min_sec if _smap_cfg else 0.10,
                    own_tail_t1_margin_sec=_smap_cfg.own_tail_t1_margin_sec if _smap_cfg else 0.15,
                    tail_fade_sec=getattr(ap, "tail_fade_sec", 0.35),
                    fps=_fps(),
                )
                if _smap_result is not None:
                    _new_end, _fade_start, _fade_len = _smap_result
                    _word_end = _fade_start       # source-time fade start
                    _smap_fade_floor = 2.0 / _fps()
                    _smap_fade_len = _fade_len    # carry out for _tail_fade after _word_end_out
                    if len(segs) > 1:
                        # floor, not round: smap new_end ≤ next onset; round can push past it
                        _new_end = math.floor(_new_end * _fps()) / _fps()
                    if _new_end < segs[-1].start:
                        # Invariant violation: tail lands before last segment's start.
                        # _compute_word_end_out assumes word_end is within segs[-1]; if it is not,
                        # the within-segment offset is negative and word_end_out is wrong, producing
                        # a fade that spans the entire last segment. Clear _word_end so the fade
                        # computation is skipped and the labelled last segment plays without fade.
                        _word_end = None
                        print(
                            f"  [ERROR] {reel.id}: smap tail {_new_end:.3f}s lands before "
                            f"segs[-1].start {segs[-1].start:.3f}s "
                            f"(last subtitle '{_last.word}' t0={_last.t0:.3f}s not in last segment "
                            f"{segs[-1].start:.3f}–{segs[-1].end:.3f}s); "
                            f"tail adjustment skipped — last segment content is preserved",
                            flush=True,
                        )
                    elif abs(_new_end - segs[-1].end) > 1.0 / max(_fps(), 1.0):
                        segs = list(segs[:-1]) + [segs[-1].model_copy(update={"end": _new_end})]
                        clip_dur = sum(s.end - s.start for s in segs)
                # Synthetic tail: fire when real room < threshold AND single segment, no two-shot/music.
                # _tail_from_smap_full duplicates the lookup but keeps the main path unchanged.
                _synth_cfg = getattr(render_cfg, "synthetic_tail_cfg", None)
                if (
                    _synth_cfg is not None and _synth_cfg.enabled
                    and not getattr(ap, "dynamic_ending", False)   # Part 4: dynamic ending = no freeze
                    and not music_path
                    and _reel_speed == 1.0
                ):
                    _full = _tail_from_smap_full(
                        last_t0=_last.t0, seg_end=segs[-1].end, smap=smap,
                        lookup=_smap_lookup, last_t1=_last.t1,
                        tail_pad_sec=_smap_cfg.tail_pad_sec if _smap_cfg else 1.50,
                        onset_margin_sec=_smap_cfg.onset_margin_sec if _smap_cfg else 0.06,
                        fade_keep_sec=_smap_cfg.fade_keep_sec if _smap_cfg else 0.20,
                        own_tail_window_sec=_smap_cfg.own_tail_window_sec if _smap_cfg else 0.30,
                        own_tail_short_sec=_smap_cfg.own_tail_short_sec if _smap_cfg else 0.25,
                        own_tail_gap_min_sec=_smap_cfg.own_tail_gap_min_sec if _smap_cfg else 0.10,
                        own_tail_t1_margin_sec=_smap_cfg.own_tail_t1_margin_sec if _smap_cfg else 0.15,
                        tail_fade_sec=getattr(ap, "tail_fade_sec", 0.35),
                        fps=_fps(),
                    )
                    if _full is not None:
                        _sp = _synth_tail_params(
                            _full.audible_end, _full.N, _full.end,
                            onset_margin_sec=_smap_cfg.onset_margin_sec if _smap_cfg else 0.06,
                            min_room_sec=_synth_cfg.min_room_sec,
                            keep_sec=_synth_cfg.keep_sec,
                            tail_sec=_synth_cfg.tail_sec,
                        )
                        if _sp is not None:
                            _sr = _find_room_tone(smap, near_t=_full.audible_end)
                            if _sr is not None and (_sr[1] - _sr[0]) >= _synth_cfg.tail_sec * 0.8:
                                _synth_active = True
                                _synth_params_dict = _sp
                                _synth_room_start = _sr[0]
                                # crop+scale vf for tail frames — last segment's active shot
                                # (wide or close). Excludes subtitles and fades; includes palette.
                                # When _ts_seg_vfs[-1] is None the segment has close_intervals
                                # (partial close via c:); use close crop if the segment ends close.
                                if _ts_on:
                                    if _ts_seg_vfs and _ts_seg_vfs[-1] is not None:
                                        _ts_last_crop = _ts_seg_vfs[-1]
                                    elif segs and _seg_ends_close(segs[-1]):
                                        _ts_last_crop = _close_vf_str
                                    else:
                                        _ts_last_crop = vf
                                else:
                                    _ts_last_crop = _effective_vf or vf
                                _synth_crop_vf_for_tail: str | None = (
                                    f"{_ts_last_crop},{palette_vf}" if (_ts_last_crop and palette_vf)
                                    else _ts_last_crop or None
                                )
                                # Shorten last segment to cut_point; no fade on speech
                                _cut = _sp["cut_point"]
                                if len(segs) == 1:
                                    if _cut >= segs[0].start and abs(_cut - segs[0].end) > 1.0 / max(_fps(), 1.0):
                                        segs = [segs[0].model_copy(update={"end": _cut})]
                                        clip_dur = _cut - segs[0].start
                                else:
                                    _last_seg = segs[-1]
                                    if _cut >= _last_seg.start and abs(_cut - _last_seg.end) > 1.0 / max(_fps(), 1.0):
                                        segs = segs[:-1] + [_last_seg.model_copy(update={"end": _cut})]
                                _word_end = None
                                _smap_fade_floor = None
                                _smap_fade_len = None
                                print(
                                    f"  [SYNTH] {reel.id}: room={_sp['room']:.3f}s < "
                                    f"{_synth_cfg.min_room_sec}s → synthetic tail "
                                    f"({'freeze' if _sp['use_freeze'] else 'slow-mo'}, "
                                    f"cut={_cut:.3f}s, room_tone={_sr[0]:.1f}s)",
                                    flush=True,
                                )
                            else:
                                print(
                                    f"  [SYNTH] {reel.id}: room={_sp['room']:.3f}s < threshold "
                                    f"but no room tone found (nearest silence too short), skipping",
                                    flush=True,
                                )
            elif not _planned and reel.subtitles:
                # M164 (M1.8 stage C): where the last word ends and the next speech begins comes from the speech
                # map only (invariant 9). The point audio probe of the tail is gone (M164): without a
                # map (flag off, build failed) the clip keeps the end its markup gave it — nothing is guessed.
                print(f"  ⚠ {reel.id}: нет карты речи — конец клипа как в разметке (без звуковой пробы)", flush=True)
            # Convert audio word-end to output timeline for fade parameter computation.
            _word_end_out: float | None
            if _word_end is not None:
                _word_end_out = _compute_word_end_out(
                    _word_end, segs, _reel_speed or 1.0, _ts_seam_xfades, _xfade_actual)
            else:
                _word_end_out = None
            # Smap path: set explicit tail fade so audio and video use identical (start, len).
            if _smap_fade_len is not None and _word_end_out is not None:
                _tail_fade = (_word_end_out, _smap_fade_len)
            # Audio invariant: no speech between last-word audible end and clip end.
            # Synthetic tail: real content ends at cut_point; tail is room tone (no speech there).
            _clip_errors: list[str] = []
            for _tsw in getattr(reel, "_two_shot_warnings", []):
                if "[ERROR]" in _tsw:
                    _clip_errors.append(f"  [ERROR] {reel.id}: shot span — {_tsw.lstrip()}")
            if smap is not None and reel.subtitles:
                _inv_lookup = _smap_word_lookup(smap)
                _real_content_end = (
                    _synth_params_dict["cut_point"]
                    if _synth_active and _synth_params_dict
                    else segs[-1].end
                )
                _clip_errors.extend(_check_silence_at_clip_end(
                    reel.id, reel.subtitles[-1], _real_content_end, smap, _inv_lookup,
                    last_ae=(getattr(reel, "tail_last_word_end", None) if _planned else None),
                    plan_onset=getattr(reel, "tail_next_word_start", None), planned=_planned))
                _clip_errors.extend(_check_foreign_tail_word_render(
                    reel.id, reel.subtitles[-1], _real_content_end, smap, _inv_lookup,
                    plan_onset=(getattr(reel, "tail_next_word_start", None) if _planned else _NO_PLAN)))
            # First-word-cut invariant: source_start must not exceed the first subtitle word's
            # acoustic onset (audible_start per smap).  The start-fix above prevents this; the
            # check here catches any remaining violations (e.g., smap lookup mismatch).
            if _first_sub_as is not None and not _is_cold_open_first and segs and segs[0].start > _first_sub_as + 1.5 / (_fps_holder[0] if _fps_holder else 30.0):
                _clip_errors.append(
                    f"  [ERROR] {reel.id}: first word cut — "
                    f"source_start={segs[0].start:.3f}s > audible_start={_first_sub_as:.3f}s "
                    f"('{reel.subtitles[0].word}' t0={reel.subtitles[0].t0:.3f})"
                )
            _assert_end_covers_last_word(reel, segs, _fps_holder[0] if _fps_holder else 30.0)
            # End-air upper-bound: when dynamic_ending + speech_map are both on, the smap
            # tail already trimmed segs[-1].end to ae + end_air_sec; any larger gap is an error.
            # Guard requires _use_smap_tail so we only check when the smap path was active —
            # without smap, segs[-1].end is reel.end from the manifest (no trimming happened here).
            if ((_use_smap_tail or (_planned and smap is not None and reel.subtitles))
                    and getattr(ap, "dynamic_ending", False)):
                _ea_fps = _fps_holder[0] if _fps_holder else 30.0
                _ea_sec = getattr(ap, "end_air_sec", 0.30)
                # _inv_lookup is always set when smap is not None and reel.subtitles
                _ea_real_end = (
                    _synth_params_dict["cut_point"]
                    if _synth_active and _synth_params_dict
                    else segs[-1].end
                )
                _clip_errors.extend(_check_end_air(
                    reel.id, reel.subtitles[-1], _ea_real_end,
                    smap, _inv_lookup, _ea_sec, _ea_fps,
                    last_ae=(getattr(reel, "tail_last_word_end", None) if _planned else None)))
            # clip_duration = video output length, accounting for xfade overlap at each seam.
            # Audio is plain concat (no crossfade) and is trimmed to this by -shortest. Computed from
            # the final post-snap `segs` by the same helper the invariant checks against, so the
            # expected length always matches what the concat graph emits (no re-derivation drift).
            clip_duration = (timing[-1].output_end if timing is not None else
                             _expected_output_duration(segs, xfade_sec=_xfade_actual,
                                                       seam_xfades=_ts_seam_xfades))
            # Final (post-speed) length: tail fades (audio and video) land on the real clip end.
            _out_dur = clip_duration / _reel_speed if _reel_speed else clip_duration
            layers = reel.graphic_layers or ([reel.graphic_layer] if reel.graphic_layer is not None else [])
            if layers and (
                    _synth_active or _end_ext or _end_loop or _xfade_actual
                    or any(_ts_seam_xfades or []) or any(_ts_seam_visual or [])
                    or any(layer.end_ms / 1000 > _out_dur + 1e-9 for layer in layers)):
                raise RenderError("graphic layer incompatible with final montage timing")
            # M55e: a sped-up clip is made an exact whole number of frames at the output rate (the
            # setpts timeline has 1.05× the frame rate; the muxer re-timed it to the source rate and
            # the video came out up to 2 frames off the atempo'd audio — Pxl 1129: video 52 ms longer).
            # The audio (-t) is cut to the same length.
            _speed_frames: int | None = None
            if _reel_speed and _reel_speed != 1.0:
                _speed_frames = max(1, round(_out_dur * _fps()))
                _out_dur = _speed_frames / _fps()
            if _planned and getattr(ap, "dynamic_ending", False):
                # REEL_SPEC §4: audio fades over end_audio_fade_sec, but never into the last word —
                # shortened to the air after it (min 40 ms declick). Video: fixed fade (below).
                _ae_last = getattr(reel, "tail_last_word_end", None)
                _afs = getattr(ap, "end_audio_fade_sec", None) or 0.25
                _room = (segs[-1].end - _ae_last) if _ae_last is not None else _afs
                _afd = min(_afs, max(0.04, _room)) / (_reel_speed or 1.0)
                _tail_fade = (max(0.0, round(_out_dur - _afd, 3)), round(_afd, 3))
                if _ae_last is not None and segs[-1].end < _ae_last - 1.0 / _fps():
                    _clip_errors.append(
                        f"  [ERROR] {reel.id}: last word cut — clip end {segs[-1].end:.3f}s < "
                        f"audible end {_ae_last:.3f}s")
            # Synthetic tail duration is added at command-build time (single-seg) or post-render
            # (multi-seg two-pass), not here, to keep _out_dur correct for the main render.
            vfade = _video_fade_filter(ap, clip_duration)
            if vfade:
                reel_vf = f"{reel_vf},{vfade}" if reel_vf else vfade
            # Tail video fade: from fade_start to clip end, AFTER subtitle burn-in.
            # force=True in smap path: always fade to black regardless of tail_video_fade config.
            # Synthetic tail handles its own fade — skip tvfade to avoid double-fade on real content.
            if not _synth_active:
                _de = getattr(ap, "dynamic_ending", False)
                _evf = getattr(ap, "end_video_fade_sec", 0.0) if _de else 0.0
                tvfade = _tail_video_fade_filter(
                    ap, _out_dur, _word_end_out,
                    min_sec_floor=_evf if _de else _smap_fade_floor,
                    force=_use_smap_tail or (_de and _evf > 0),
                ) if not (_end_ext or _end_loop) else ""     # M151: the loop / the appended ending fade instead
                if tvfade:
                    reel_vf = f"{reel_vf},{tvfade}" if reel_vf else tvfade
            if _speed_frames is not None:
                _sf = (f"fps={_num(_fps())},tpad=stop_mode=clone:stop=3,"
                       f"trim=end_frame={_speed_frames},setpts=PTS-STARTPTS")
                reel_vf = f"{reel_vf},{_sf}" if reel_vf else _sf
            # Музыка: filter_complex со вторым входом (микс речи+музыки). Без музыки — обычный -af.
            reel_fc = None
            reel_af = None
            if music_path:
                reel_fc = _music_filter_complex(reel_vf or "", ap, music, clip_duration, speed=_reel_speed,
                                                tail_fade=_tail_fade, word_end_out=_word_end_out)
            else:
                # atempo goes FIRST; the fade st (in _out_dur / post-speed time) then lands correctly.
                reel_af = _audio_filter_chain(ap, clip_duration, out_duration=_out_dur,
                                              tail_fade=_tail_fade, word_end_out=_word_end_out) or None
                _afi = _start_fade_in(ap, _planned)
                if _afi:
                    reel_af = f"{_afi},{reel_af}" if reel_af else _afi
                if _reel_speed != 1.0:
                    _tempo = f"atempo={_reel_speed:.4g}"
                    reel_af = f"{_tempo},{reel_af}" if reel_af else _tempo
            # Single-window close_intervals: build overlay filter_complex (within-window shot change).
            if len(segs) == 1 and _ts_on and not reel_fc and _reel_speed == 1.0:
                _ci1 = getattr(segs[0], "close_intervals", [])
                if _ci1:
                    _pr1 = min(_PRE_ROLL_SEC, segs[0].start)
                    _vtrim1 = (f"trim=start={_num(_pr1)},setpts=PTS-STARTPTS"
                               if _pr1 > 0 else "setpts=PTS-STARTPTS")
                    _atrim1 = (f"atrim=start={_num(_pr1)},asetpts=PTS-STARTPTS"
                               if _pr1 > 0 else "asetpts=PTS-STARTPTS")
                    # post-overlay chain: palette → ass → vfade (no crop — overlay outputs scaled video)
                    _post_parts1: list[str] = []
                    if _push_vf:
                        _post_parts1.append(_push_vf)
                    if palette_vf:
                        _post_parts1.append(palette_vf)
                    if ass_cwd:
                        _post_parts1.append(f"ass={reel.id}.ass")
                    _vfade1 = _video_fade_filter(ap, clip_duration)
                    if _vfade1:
                        _post_parts1.append(_vfade1)
                    _de1 = getattr(ap, "dynamic_ending", False)
                    _evf1 = getattr(ap, "end_video_fade_sec", 0.0) if _de1 else 0.0
                    _tvfade1 = _tail_video_fade_filter(
                        ap, _out_dur, _word_end_out,
                        min_sec_floor=_evf1 if _de1 else _smap_fade_floor,
                        force=_de1 and _evf1 > 0,
                    ) if not (_end_ext or _end_loop) else ""     # M151
                    if _tvfade1:
                        _post_parts1.append(_tvfade1)
                    _post1 = ",".join(_post_parts1)
                    _enable1 = _close_intervals_enable(_ci1)
                    _merge_filter1 = f"[wo1][co1]overlay=enable='{_enable1}'[vm1]"
                    _v_fc = [
                        f"[0:v]{_vtrim1}[raw1]",
                        "[raw1]split=2[wi1][ci1]",
                        f"[wi1]{vf}[wo1]",
                        f"[ci1]{_close_vf_str}[co1]",
                        _merge_filter1,
                        f"[vm1]{_post1}[v]" if _post1 else "[vm1]null[v]",
                    ]
                    _a_fc_str = f"[0:a]{_atrim1}"
                    if reel_af:
                        _a_fc_str += f",{reel_af}"
                    _a_fc_str += "[a]"
                    reel_fc = ";".join(_v_fc) + ";" + _a_fc_str
            # Inline synth: single encode — synth tail built into the main filtergraph.
            # Not usable with music (has its own filter_complex) or reel_fc (close_intervals overlay).
            _synth_inline = (
                _synth_active and _synth_params_dict is not None
                and _synth_room_start is not None and not reel_fc and not music_path
            )
            # Two-pass synth: only when music is present (inline not applicable).
            _synth_post_append = (
                _synth_active and _synth_params_dict is not None
                and _synth_room_start is not None and not reel_fc and not _synth_inline
            )
            if len(segs) == 1 and rates is None and not media_layers:
                if _synth_inline:
                    _sp = _synth_params_dict
                    _tail_s = _sp["tail_sec"]
                    _qa_synth = _video_quality_args(
                        codec, enc.preset, video_bitrate, enc.pix_fmt,
                        quality=active.quality, rate_control=active.rate_control, qp=active.qp,
                    )
                    cmd = _build_synth_tail_cmd(
                        ffmpeg_bin, source, _synth_room_start, tmp_out,
                        seg_start=segs[0].start,
                        cut_point=_sp["cut_point"],
                        audible_end=_sp["bridge_start"],
                        bridge_dur=_sp["bridge_dur"],
                        slow_factor=_sp["slow_factor"],
                        use_freeze=_sp["use_freeze"],
                        tail_sec=_tail_s,
                        fade_sec=_synth_cfg.fade_sec,
                        fps=_fps(),
                        output_w=render_cfg.scale[0],
                        output_h=render_cfg.scale[1],
                        vf_no_tail=reel_vf,
                        af_no_tail=reel_af,
                        codec=codec,
                        quality_args=_qa_synth,
                        audio_codec=aud.codec,
                        audio_bitrate=aud.bitrate,
                        faststart=enc.faststart,
                        push=_synth_cfg.push,
                        synth_crop_vf=_synth_crop_vf_for_tail,
                    )
                    _out_dur += _tail_s
                else:
                    cmd = build_cut_cmd(
                        ffmpeg_bin, source, segs[0].start, segs[0].end, tmp_out,
                        codec=codec, preset=enc.preset,
                        video_bitrate=video_bitrate, pix_fmt=enc.pix_fmt, faststart=enc.faststart,
                        audio_codec=aud.codec, audio_bitrate=aud.bitrate,
                        vf=(None if reel_fc else reel_vf), af=(None if reel_fc else reel_af),
                        music_path=music_path, filter_complex=reel_fc,
                        quality=active.quality, rate_control=active.rate_control, qp=active.qp,
                        pre_roll=_PRE_ROLL_SEC,
                    )
            else:
                # Multi-window: concat the windows (cold open + body) in a single encode. Each
                # window is its OWN input with input-side seek (build_concat_cmd), so decodes are
                # independent — a cold-open hook later in the source than the body no longer buffers
                # every frame in between (was an OOM). Input i supplies [i:v]/[i:a]; music is [n:a].
                _cfr = None
                if not _synth_post_append and not _synth_inline and _vfr():
                    # M48: each input of a variable-rate source made exactly its frames at _fps():
                    # the played length of its pieces, plus the one frame build_concat_cmd adds to
                    # every input but the last when the clip has xfade seams.
                    _xf_on = _xfade_actual > 0 or bool(_ts_seam_xfades and any(x > 0 for x in _ts_seam_xfades))
                    _grp = _input_groups(segs, _ts_seam_xfades, _xfade_actual)
                    _cfr = (_fps(), [
                        round((sum(segs[i].end - segs[i].start for i in g)
                               + (1.0 / _fps() if _xf_on and len(_grp) > 1 and k < len(_grp) - 1 else 0.0))
                              * _fps())
                        for k, g in enumerate(_grp)])
                prefix, vseg, aseg = _concat_segments_graph(segs, ap.audio_edge_fade_sec,
                                                             video_xfade_sec=_xfade_actual,
                                                             pre_roll=_PRE_ROLL_SEC,
                                                             segment_vfs=_ts_seg_vfs,
                                                             seam_xfades=_ts_seam_xfades,
                                                             seam_xfade_visual_durations=_ts_seam_visual,
                                                             segment_overlays=_ts_seg_overlays,
                                                             cfr=_cfr, window_rates=rates,
                                                             rate_fps=_fps() if rates is not None else None,
                                                             seam_dip_ms=reel.seam_dip_ms)
                # One input per run of filler-cut pieces (REEL_SPEC §1.4), else one per window.
                windows = [(segs[g[0]].start, segs[g[-1]].end - segs[g[0]].start)
                           for g in _input_groups(segs, _ts_seam_xfades, _xfade_actual)]
                # Synth inline/post-append: cut_point may not be frame-aligned.
                if not _synth_post_append and not _synth_inline:
                    _assert_windows_frame_aligned(windows, _fps())   # per-segment A/V sync (no lip drift)
                _extra_inputs: "list[tuple[str | Path, float, float]] | None" = None
                if music_path:
                    music_fc = _music_filter_complex(reel_vf or "", ap, music, clip_duration,
                                                     speed=_reel_speed, vin=vseg, ain=aseg,
                                                     music_in=f"[{len(windows)}:a]", tail_fade=_tail_fade,
                                                     word_end_out=_word_end_out)
                    fc = f"{prefix};{music_fc}"
                elif _synth_inline:
                    _sp = _synth_params_dict
                    _tail_s = _sp["tail_sec"]
                    _fade_s = _synth_cfg.fade_sec
                    _n = len(windows)  # bridge input index; room_tone index = _n + 1
                    _sc_part = (
                        _synth_crop_vf_for_tail
                        if _synth_crop_vf_for_tail
                        else f"scale={render_cfg.scale[0]}:{render_cfg.scale[1]}:flags=bicubic"
                    )
                    _fade_st = _num(_tail_s - _fade_s)
                    _fade_sn = _num(_fade_s)
                    # One frame at cut point, held for tail_sec, then fade to black
                    _synth_vc = (
                        f"trim=start=0:end={_num(max(1.0 / _fps(), 0.2))},"
                        f"setpts=PTS-STARTPTS,"
                        f"loop=loop=-1:size=1,"
                        f"trim=end={_num(_tail_s)},setpts=PTS-STARTPTS,"
                        # fps normalizes VFR synth input to CFR so [v_synth] matches
                        # [v_real]'s frame rate; without this VFR sources produce
                        # ~27 frames for 1s instead of fps frames, breaking the invariant.
                        f"fps={_num(_fps())},settb=expr=1/90000,"
                        f"{_sc_part},"
                        f"fade=t=out:st={_fade_st}:d={_fade_sn}:color=black"
                    )
                    _synth_ac = (
                        f"atrim=0:{_num(_tail_s + 0.2)},asetpts=PTS-STARTPTS,"
                        f"afade=t=out:st={_fade_st}:d={_fade_sn}"
                    )
                    # fps normalizes VFR body to CFR before concat (avoids duplicate-PTS DTS
                    # collisions from variable-frame-rate sources). settb then matches v_synth's
                    # explicit 1/90000 so both concat inputs share the same timebase.
                    _fps_str = _num(_fps())
                    _vr = (f"{vseg}{reel_vf},fps={_fps_str},settb=expr=1/90000[v_real]" if reel_vf
                           else f"{vseg}fps={_fps_str},settb=expr=1/90000[v_real]")
                    _vs = f"[{_n}:v]{_synth_vc}[v_synth]"
                    # Reset PTS after loudnorm (its internal analysis delay shifts output PTS).
                    # aresample=async=1:first_pts=0 caused ~2s silence at start by inserting
                    # padding to fill the delayed PTS gap back to 0.
                    _ar = (f"{aseg}{reel_af},asetpts=PTS-STARTPTS[a_real]"
                           if reel_af else f"{aseg}asetpts=PTS-STARTPTS[a_real]")
                    _as = f"[{_n + 1}:a]{_synth_ac}[a_synth]"
                    # Single av-concat (same as two-pass _append_synth_tail_to_rendered)
                    # to avoid DTS discontinuity from separate v/a concat chains.
                    _av_concat = "[v_real][a_real][v_synth][a_synth]concat=n=2:v=1:a=1[v][a]"
                    fc = f"{prefix};{_vr};{_vs};{_ar};{_as};{_av_concat}"
                    _extra_inputs = [
                        (source, _sp["bridge_start"], _sp["bridge_dur"] + 1.0),
                        (source, _synth_room_start, _tail_s + 1.0),
                    ]
                    _out_dur += _tail_s
                else:
                    vtail = f"{vseg}{reel_vf}[v]" if reel_vf else f"{vseg}null[v]"
                    atail = f"{aseg}{reel_af}[a]" if reel_af else f"{aseg}anull[a]"
                    fc = f"{prefix};{vtail};{atail}"
                cmd = build_concat_cmd(
                    ffmpeg_bin, source, tmp_out, windows=windows, filter_complex=fc,
                    codec=codec, preset=enc.preset,
                    video_bitrate=video_bitrate, pix_fmt=enc.pix_fmt, faststart=enc.faststart,
                    audio_codec=aud.codec, audio_bitrate=aud.bitrate,
                    music_path=music_path,
                    quality=active.quality, rate_control=active.rate_control, qp=active.qp,
                    xfade_fps=_fps() if (
                        _xfade_actual > 0 or
                        (_ts_seam_xfades and any(x > 0 for x in _ts_seam_xfades))
                    ) else 0.0,
                    duration_sec=_out_dur,
                    pre_roll=_PRE_ROLL_SEC,
                    extra_inputs=_extra_inputs,
                    bf_zero=_synth_inline,
                )
            clip_dur_s = clip_duration  # actual output length (xfade/rate-adjusted)
            returncode, stderr_text = _run_ffmpeg_with_progress(
                cmd, reel_id=reel.id, idx=idx, total=total,
                duration_sec=clip_dur_s, cwd=ass_cwd,
                batch_encoded_secs=batch_encoded_secs,
                batch_total_secs=batch_total_secs,
                batch_wall_sec=time.time() - batch_start_wall,
                background=background,
            )
            batch_encoded_secs += clip_dur_s
            if returncode != 0:
                tmp_out.unlink(missing_ok=True)     # не оставлять битый частичный выход
                stderr = stderr_text.strip() or "(пустой stderr)"
                raise RenderError(
                    f"ffmpeg не смог обработать reel {reel.id} "
                    f"({_ts(reel.start)}→{_ts(reel.end)}, код {returncode}): {stderr}"
                )
            if track is not None:
                try:
                    if resolve_audio_asset(assets_dir, track.asset) != music_path:
                        raise ValueError("local soundtrack changed")
                except ValueError as exc:
                    tmp_out.unlink(missing_ok=True)
                    raise RenderError(str(exc)) from exc
            for layer,image_path in media_layers:
                try:
                    actual = (resolve_video_asset(assets_dir,layer.video)
                              if layer.video is not None
                              else resolve_image_asset(assets_dir,layer.image))
                    if actual != image_path:
                        raise ValueError("local graphic media changed")
                except ValueError as exc:
                    tmp_out.unlink(missing_ok=True)
                    raise RenderError(str(exc)) from exc
            if tmp_out.exists():
                tmp_out.rename(out)
            # Multi-seg synthetic tail: append tail to already-rendered clip (two-pass).
            if _synth_post_append and out.exists() and _synth_params_dict and _synth_room_start is not None:
                _sp2 = _synth_params_dict
                _qa2 = _video_quality_args(
                    codec, enc.preset, video_bitrate, enc.pix_fmt,
                    quality=active.quality, rate_control=active.rate_control, qp=active.qp,
                )
                _synth_tmp = out.with_suffix(".synthtail.mp4")
                _append_synth_tail_to_rendered(
                    ffmpeg_bin, out, source,
                    room_start=_synth_room_start,
                    bridge_start=_sp2["bridge_start"],
                    bridge_dur=_sp2["bridge_dur"],
                    use_freeze=_sp2["use_freeze"],
                    slow_factor=_sp2["slow_factor"],
                    tail_sec=_sp2["tail_sec"],
                    fade_sec=_synth_cfg.fade_sec,
                    fps=_fps(),
                    output_w=render_cfg.scale[0],
                    output_h=render_cfg.scale[1],
                    codec=codec,
                    quality_args=_qa2,
                    audio_codec=aud.codec,
                    audio_bitrate=aud.bitrate,
                    faststart=enc.faststart,
                    push=_synth_cfg.push,
                    tmp_path=_synth_tmp,
                    synth_crop_vf=_synth_crop_vf_for_tail,
                )
                if _synth_tmp.exists():
                    _synth_tmp.rename(out)
                _out_dur += _sp2["tail_sec"]
            # M55: a soft whoosh under every seam (Reel.fx.whoosh) — a finishing pass on the audio
            # only (video stream copied, length unchanged); before the integrity/duration checks.
            if _fx.get("whoosh") and out.exists():
                _wseams = fx_timeline(segs, speed=_reel_speed, xfades=_fx_xfades(segs))[0]
                if _wseams:
                    _wwav = out.with_suffix(".whoosh.wav")
                    _wout = out.with_suffix(".whoosh.mp4")
                    _wdur = float(_fx.get("whoosh_sec", 0.5))
                    try:
                        subprocess.run(whoosh_wav_cmd(ffmpeg_bin, _wwav, volume=float(_fx.get("whoosh_volume", 0.25)),
                                                      dur=_wdur), check=True, capture_output=True)
                        _asec = subprocess.run(
                            [_sibling_ffprobe(ffmpeg_bin), "-v", "error", "-select_streams", "a:0",
                             "-show_entries", "stream=duration", "-of", "csv=p=0", str(out)],
                            capture_output=True, text=True, check=False).stdout.strip()
                        subprocess.run(whoosh_cmd(ffmpeg_bin, out, _wwav, _wseams, _wout, dur=_wdur,
                                                  audio_bitrate=aud.bitrate or "192k",
                                                  audio_sec=float(_asec) if _asec[:1].isdigit() else None),
                                       check=True, capture_output=True)
                        _wout.replace(out)
                    except (subprocess.CalledProcessError, OSError) as _we:
                        _clip_errors.append(f"  [ERROR] {reel.id}: whoosh pass failed — {str(_we)[:200]}")
                    finally:
                        _wwav.unlink(missing_ok=True)
                        _wout.unlink(missing_ok=True)
            _ending_added = 0.0
            if _end_ext and out.exists():
                # M151: the held last frame and / or the sting, appended after the main pass
                try:
                    _ending_added = _extend_ending(
                        ffmpeg_bin, out, freeze_sec=float(getattr(render_cfg, "end_freeze_sec", 0.0) or 0.0),
                        sting_path=str(getattr(render_cfg, "end_sting_path", "") or ""),
                        sting_volume=float(getattr(render_cfg, "end_sting_volume", 0.8)),
                        fade_sec=float(getattr(ap, "end_video_fade_sec", 0.25) or 0.25), codec=codec,
                        quality_args=_video_quality_args(codec, enc.preset, video_bitrate, enc.pix_fmt,
                                                         quality=active.quality, rate_control=active.rate_control,
                                                         qp=active.qp),
                        audio_codec=aud.codec, audio_bitrate=aud.bitrate, faststart=enc.faststart)
                    _out_dur += _ending_added
                except RenderError as _ee:
                    _clip_errors.append(f"  [ERROR] {reel.id}: {str(_ee)[:300]}")
            _integrity_err = _check_integrity(out, ffmpeg_bin) if out.exists() else ""
            if _integrity_err:
                # M180 (m179: m165's «missing picture in access unit with size 12» on gamebox could not be examined —
                # the check deleted every such clip, and 41 clips now do not reproduce it): the clip is kept as
                # .ERROR.mp4 like every other check's (M47), with ffmpeg's full words beside it, so the file can be probed
                _clip_errors.append(f"  [ERROR] {reel.id}: integrity check failed — {_integrity_err[:200]}")
                try:
                    (out_dir / f"{reel.id}.integrity.txt").write_text(_integrity_err + "\n", encoding="utf-8")
                except OSError:
                    pass
            # Invariant: the file must last the length _expected_output_duration derived from the
            # final post-snap windows — the same values fed to the concat graph. Tolerance is 2.5
            # frames at OUTPUT fps (see _duration_within_tolerance); a larger drift means a stage
            # changed the duration the windows do not describe (the class of bug that lost the tail).
            # fps is read from the output stream so tolerance scales correctly for any output rate.
            _ffprobe = _sibling_ffprobe(ffmpeg_bin)
            _actual = _probe_duration_sec(out, _ffprobe) if out.exists() else None
            _inv_fps = _probe_source_fps(out, _ffprobe) if out.exists() else 30.0
            if _actual is not None and _inv_fps > 0 and not _duration_within_tolerance(_actual, _out_dur, _inv_fps):
                # M47: an error of THIS clip (.ERROR.mp4, like every other check) — it used to raise
                # and abort the whole source, so the clips after it were never rendered and the ones
                # before it lost their fingerprints (Pxl 1129: r08–r18 skipped on every run).
                _clip_errors.append(
                    f"  [ERROR] {reel.id}: rendered {_actual:.3f}s but windows imply {_out_dur:.3f}s "
                    f"(Δ{_actual - _out_dur:+.3f}s > 2.5 frames) — a render stage changed the "
                    f"duration the windows do not describe"
                )
            # Synth-tail seam check: last body frame vs first tail frame must match (SSIM >= 0.85).
            if _synth_active and out.exists():
                _seam_err = _check_synth_tail_seam(out, clip_duration, _inv_fps, ffmpeg_bin)
                if _seam_err:
                    _clip_errors.append(f"  [ERROR] {reel.id}: {_seam_err}")
            # Skip freeze detect for synthetic tail clips: the frozen/slowed tail is intentional.
            if not _synth_active:
                for _fs, _fe, _fd in _check_freezedetect(out, ffmpeg_bin):
                    if _ending_added and _actual is not None and _fs >= _actual - _ending_added - 0.5:
                        continue          # M151: the held last frame is the ending asked for, not a freeze
                    _clip_errors.append(
                        f"  [ERROR] {reel.id}: video freeze detected {_fs:.1f}s–{_fe:.1f}s ({_fd:.1f}s)"
                    )
            # Web-safe delivery check (Yandex Disk / social web players): codec, faststart,
            # start_time=0, a/v sync, opening audio.  require_h264 only for the default h264
            # delivery; a deliberate hevc/av1 render downgrades the codec line to a warning.
            if out.exists():
                for _ws in _check_web_safe(
                    out, ffmpeg_bin,
                    require_h264=_is_h264(codec),
                    fps=_inv_fps if _inv_fps > 0 else 30.0,
                ):
                    _clip_errors.append(f"  {_ws.replace('[ERROR] ', f'[ERROR] {reel.id}: ', 1)}")
            if _clip_errors:
                for _ce in _clip_errors:
                    print(_ce, flush=True)
                if out.exists():
                    out.rename(out.with_name(f"{out.stem}.ERROR.mp4"))
                _write_error_note(out_dir, reel.id, _clip_errors, codec)
            else:
                for _moved in _park_stale_errors(out_dir, reel.id):
                    print(f"  ↪ {reel.id}: прежняя ошибка клипа → {_moved.relative_to(out_dir)}", flush=True)
                outputs.append(out)
                import json as _json
                (out_dir / f"{reel.id}.render.json").write_text(
                    _json.dumps({
                        "source_start": segs[0].start,
                        "source_end": segs[-1].end,
                        "synthetic_tail_sec": (
                            _synth_params_dict["tail_sec"]
                            if _synth_active and _synth_params_dict else 0.0
                        ),
                    }),
                    encoding="utf-8",
                )
                if emit_text:
                    _write_sidecar_text(out, reel, render_cfg)
                if emit_text and getattr(render_cfg, "cover", False):     # M89: a cover for publishing
                    _write_cover(out, reel, segs, _reel_setup, source, ffmpeg_bin, palette_vf=palette_vf,
                                 subtitles_cfg=subtitles_cfg, tmp_dir=tmp_ass_dir,
                                 by_face=getattr(render_cfg, "cover_face", False))
        _unlock_dir(_lock_fd)
        return outputs


def _write_sidecar_text(clip_path: Path, reel, render_cfg=None) -> None:
    """Publish sidecars next to the rendered clip.

    <reel>.txt          — ready-to-paste: caption (description), blank line, hashtags.
    <reel>.transcript.txt — spoken words from subtitles, plain, no timecodes.

    Both are always written (overwriting stale versions). utf-8.
    """
    from autoreels.local.hashtags import derive_hashtags
    hashtags_always = getattr(render_cfg, "hashtags_always", []) if render_cfg else []
    hashtags_max = getattr(render_cfg, "hashtags_max", 5) if render_cfg else 5
    tags = derive_hashtags(reel.subtitles, hashtags_always=hashtags_always, hashtags_max=hashtags_max)
    caption = (reel.description or "").strip()
    tags_str = " ".join(tags)
    if caption and tags_str:
        txt_content = f"{caption}\n\n{tags_str}\n"
    elif caption:
        txt_content = f"{caption}\n"
    elif tags_str:
        txt_content = f"{tags_str}\n"
    else:
        txt_content = ""
    if txt_content:
        clip_path.with_suffix(".txt").write_text(txt_content, encoding="utf-8")
    transcript = " ".join(w.word for w in reel.subtitles).strip()
    if transcript:
        clip_path.with_name(clip_path.stem + ".transcript.txt").write_text(
            transcript + "\n", encoding="utf-8"
        )


def _cover_time(segs, has_cold_open: bool) -> float:
    """M89: the cover frame's source second — the middle of the longest body window (the speaker mid-thought;
    the cold open is a teaser from later and is skipped)."""
    body = list(segs[1:]) if has_cold_open and len(segs) > 1 else list(segs)
    w = max(body, key=lambda s: s.end - s.start)
    return w.start + (w.end - w.start) / 2


def _cover_cmd(ffmpeg: str, source: Path, t: float, vf: str, out: Path) -> list[str]:
    """M89: one frame of the source at `t`, through the reel's crop/scale/colour (and the plate) → JPEG."""
    return [ffmpeg, "-v", "error", "-y", "-ss", f"{t:.3f}", *input_args(source), "-frames:v", "1", "-an",
            "-vf", vf, "-q:v", "2", str(out)]


def _cover_face_time(segs, reel, setup, source: Path, ffmpeg: str, *, n: int = 7) -> float | None:
    """M96: among n moments of the body, the one whose frame (in the reel's crop) shows the largest face with open
    eyes; None without OpenCV or without a face (the middle of the longest window is used then)."""
    import subprocess as _sp
    from autoreels.local.autocrop import best_face_time, cover_candidates, opencv_face_eyes
    detect = opencv_face_eyes()
    if detect is None:
        return None
    times = cover_candidates(segs, getattr(reel, "cold_open", None) is not None, n=n)
    vf = _crop_vf_for_crop(setup, setup.crop) + ",scale=270:480,format=gray"

    def grab(t):
        import numpy as np
        try:
            raw = _sp.run([ffmpeg, "-v", "error", "-ss", f"{t:.3f}", *input_args(source), "-frames:v", "1", "-an",
                           "-vf", vf, "-f", "rawvideo", "pipe:1"], capture_output=True, check=True).stdout
        except (OSError, _sp.CalledProcessError):
            return None
        return np.frombuffer(raw[: 270 * 480], dtype=np.uint8).reshape(480, 270) if len(raw) >= 270 * 480 else None
    return best_face_time(times, grab, detect)


def _write_cover(clip_path: Path, reel, segs, setup, source: Path, ffmpeg: str, *, palette_vf: str = "",
                 subtitles_cfg=None, tmp_dir: Path, by_face: bool = False) -> Path | None:
    """M89: <reel>.cover.jpg next to the clip — the frame of _cover_time in the reel's crop and colour, with its
    plate title (title_overlay). Static, no tracking. A failure is a warning: the clip itself stays."""
    import subprocess as _sp
    out = clip_path.with_name(clip_path.stem + ".cover.jpg")
    vf = ",".join(x for x in (_crop_vf_for_crop(setup, setup.crop), palette_vf) if x)
    title = (getattr(reel, "title_overlay", "") or "").strip()
    if title and subtitles_cfg is not None:
        from autoreels.local.subtitles import build_cover_ass
        name = f"{reel.id}.cover.ass"
        (tmp_dir / name).write_text(build_cover_ass(title, cfg=subtitles_cfg, play_res=tuple(setup.scale)),
                                    encoding="utf-8")
        vf = f"{vf},ass={name}"
    t = _cover_face_time(segs, reel, setup, Path(source), ffmpeg) if by_face else None
    if t is None:
        t = _cover_time(segs, getattr(reel, "cold_open", None) is not None)
    try:
        r = _sp.run(_cover_cmd(ffmpeg, Path(source), t, vf, out), cwd=str(tmp_dir), capture_output=True, text=True)
    except OSError as exc:
        print(f"  warning ({reel.id}): обложка не записана ({exc})", flush=True)
        return None
    if r.returncode != 0 or not out.is_file():
        print(f"  warning ({reel.id}): обложка не записана ({(r.stderr or '').strip()[:160]})", flush=True)
        return None
    return out


def _write_index_md(manifest: Manifest, out_dir: Path, render_cfg=None) -> None:
    """Write index.md to out_dir listing every reel: number, duration, title, caption, hashtags."""
    from autoreels.local.hashtags import derive_hashtags
    hashtags_always = getattr(render_cfg, "hashtags_always", []) if render_cfg else []
    hashtags_max = getattr(render_cfg, "hashtags_max", 5) if render_cfg else 5
    lines = [f"# {Path(manifest.source).stem}\n"]
    for i, reel in enumerate(manifest.reels, 1):
        dur = reel.playback_duration()
        mins, secs = divmod(int(dur), 60)
        dur_str = f"{mins}:{secs:02d}"
        title = (getattr(reel, "title_overlay", "") or reel.title or "").strip()
        caption = (reel.description or "").strip()
        tags = derive_hashtags(reel.subtitles, hashtags_always=hashtags_always, hashtags_max=hashtags_max)
        tags_str = " ".join(tags)
        lines.append(f"## {i}. [{dur_str}] {title or reel.id}")
        if caption:
            lines.append(f"\n{caption}")
        if tags_str:
            lines.append(f"\n{tags_str}")
        lines.append("")
    (out_dir / "index.md").write_text("\n".join(lines), encoding="utf-8")


def render_cut(
    manifest: Manifest,
    *,
    inputs_dir: str | Path,
    out_dir: str | Path,
    render_cfg: RenderConfig,
    ffmpeg: str = "ffmpeg",
    encoder: str | None = None,
    profile: str | None = None,
    progress: Callable[[str], None] | None = None,
    background: bool = False,
) -> list[Path]:
    """R1a: для каждого reel вырезать окно из исходника КАК ЕСТЬ → `out_dir`/<id>_raw.mp4.

    Кодек+битрейт — из активного `profile` (h264|hevc|av1); явный `encoder` (флаг/env)
    переопределяет только кодек. Возвращает пути сырых клипов (горизонтальный, без кропа/субтитров).
    """
    return _render_segments(
        manifest, inputs_dir=inputs_dir, out_dir=out_dir, render_cfg=render_cfg,
        ffmpeg=ffmpeg, encoder=encoder, vf=None, suffix="_raw", profile=profile,
        progress=progress, background=background,
    )


def render_crop(
    manifest: Manifest,
    *,
    inputs_dir: str | Path,
    out_dir: str | Path,
    render_cfg: RenderConfig,
    ffmpeg: str = "ffmpeg",
    encoder: str | None = None,
    profile: str | None = None,
    palette: str | None = None,
    zoom: bool | None = None,
    music_path: str | Path | None = None,
    assets_dir: Path | None = None,
    progress: Callable[[str], None] | None = None,
    subtitles_cfg: SubtitlesConfig | None = None,
    background: bool = False,
    smap: "dict | None" = None,
    _allow_short_synthetic: bool = False,
) -> list[Path]:
    """R1b+R3: вырезать окно, применить кроп-профиль, цветокор и (опц.) выжечь субтитры → <id>.mp4.

    Кроп+скейл (`setup.crop` + `setup.scale`) — данные манифеста, один на все клипы. Если
    передан `subtitles_cfg` и у reel есть слова — на клип накладывается ASS (после crop/scale).
    `palette` — имя пресета палитры (переопределяет `render_cfg.palette`); цветокор встаёт
    между scale и субтитрами. `zoom` — bool-переопределение `render_cfg.zoom.enabled` (None =
    из конфига). Выход — вертикальный 1080×1920, отдельно от <id>_raw.mp4 (R1a).
    """
    pal_name = palette if palette is not None else render_cfg.palette
    palette_vf = palette_filter(render_cfg.palettes[pal_name])
    zoom_cfg = render_cfg.zoom
    if zoom is not None and zoom != zoom_cfg.enabled:
        zoom_cfg = zoom_cfg.model_copy(update={"enabled": zoom})
    if any(r.subtitle_style is not None for r in manifest.reels):
        if subtitles_cfg is None:
            raise RenderError("explicit subtitle style requires subtitle rendering")
        if any(r.subtitle_style is not None and
               (r.title_overlay or r.open_thought or r.fx or r.montage or
                r.subtitle_emph_words or any(w.emph for w in r.subtitles))
               for r in manifest.reels):
            raise RenderError("explicit subtitle styles currently support plain captions only")
    outputs = _render_segments(
        manifest, inputs_dir=inputs_dir, out_dir=out_dir, render_cfg=render_cfg,
        ffmpeg=ffmpeg, encoder=encoder, vf=_crop_vf(manifest.setup), suffix="",
        palette_vf=palette_vf, music_path=music_path, assets_dir=assets_dir,
        profile=profile, progress=progress, emit_text=True, subtitles_cfg=subtitles_cfg,
        background=background, zoom_cfg=zoom_cfg, smap=smap,
        **({"_allow_short_synthetic": True} if _allow_short_synthetic else {}),
    )
    retry = _vaapi_dropped_frame(Path(out_dir), manifest) if getattr(render_cfg, "vaapi_soft_retry", False) else {}
    for soft, rids in sorted({v: [r for r, s in retry.items() if s == v] for v in set(retry.values())}.items()):
        for rid in rids:
            print(f"  ↻ {rid}: аппаратный кодек потерял кадр (missing picture in access unit) — заново {soft}",
                  flush=True)
        again = _render_segments(
            manifest.model_copy(update={"reels": [r for r in manifest.reels if r.id in rids]}),
            inputs_dir=inputs_dir, out_dir=out_dir, render_cfg=render_cfg,
            ffmpeg=ffmpeg, encoder=soft, vf=_crop_vf(manifest.setup), suffix="",
            palette_vf=palette_vf, music_path=music_path, assets_dir=assets_dir,
            profile=profile, progress=progress, emit_text=True, subtitles_cfg=subtitles_cfg,
            background=background, zoom_cfg=zoom_cfg, smap=smap,
        **({"_allow_short_synthetic": True} if _allow_short_synthetic else {}),
        )
        for out in again:
            _note_soft_retry(Path(out_dir), out.stem, soft)
        outputs = sorted(outputs + again, key=lambda p: p.name)
    _write_index_md(manifest, Path(out_dir).resolve(), render_cfg)
    return outputs


_VAAPI_SOFT = {"h264_vaapi": "libx264", "hevc_vaapi": "libx265"}


def _vaapi_dropped_frame(out_dir: Path, manifest: Manifest) -> dict[str, str]:
    """M212d: the clips of this render that failed only as m212c's ab192/r03 did — .ERROR.mp4, «missing picture in access
    unit» in <rid>.integrity.txt, a *_vaapi codec in <rid>.error.txt — → {rid: the software encoder to render it with}."""
    out = {}
    for reel in manifest.reels:
        err, integ, note = (out_dir / f"{reel.id}.{s}" for s in ("ERROR.mp4", "integrity.txt", "error.txt"))
        if not (err.exists() and integ.exists() and note.exists()):
            continue
        try:
            head = note.read_text(encoding="utf-8").splitlines()[0].split()
            words = integ.read_text(encoding="utf-8")
        except (OSError, IndexError):
            continue
        codec = head[-1] if head else ""
        if "missing picture in access unit" in words and codec in _VAAPI_SOFT:
            out[reel.id] = _VAAPI_SOFT[codec]
    return out


def _note_soft_retry(out_dir: Path, rid: str, soft: str) -> None:
    """M212d: <rid>.render.json says the clip was rendered again by the software encoder and why."""
    import json as _json
    p = out_dir / f"{rid}.render.json"
    try:
        data = _json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
        data["encoder_retry"] = {"encoder": soft, "why": "missing picture in access unit (vaapi dropped a frame)"}
        p.write_text(_json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except (OSError, ValueError):
        pass


def render_preview(
    manifest: Manifest,
    *,
    inputs_dir: str | Path,
    out_dir: str | Path,
    render_cfg: RenderConfig,
    ffmpeg: str = "ffmpeg",
    palettes: list[str],
    seconds: float = 6.0,
    reel_id: str | None = None,
    profile: str | None = None,
    encoder: str | None = None,
    zoom: bool | None = None,
    ztag: str = "",
    progress: Callable[[str], None] | None = None,
) -> list[Path]:
    """Короткий фрагмент (`seconds` с начала клипа) в НЕСКОЛЬКИХ палитрах — подбор цветокора
    без полного рендера всех клипов. Один файл на палитру: `<id>__<palette>[__<ztag>].mp4`.

    Берётся первый reel (или `reel_id`), окно укорачивается до `seconds`. Кроп+скейл — как в
    боевом рендере; цветокор — из каждого пресета. `zoom` (bool|None) переопределяет
    `render_cfg.zoom.enabled` — для сравнения «с зумом / без»; `ztag` добавляется в имя файла.
    Субтитры НЕ выжигаются (чистое сравнение). Возвращает пути в порядке `palettes`.
    """
    if not manifest.reels:
        raise RenderError("в манифесте нет клипов — нечего превьюить")
    reel = manifest.reels[0]
    if reel_id is not None:
        reel = next((r for r in manifest.reels if r.id == reel_id), None)
        if reel is None:
            raise RenderError(f"клип '{reel_id}' не найден в манифесте")
    if (reel.window_rates is not None or reel.background_track is not None
            or reel.seam_dip_ms is not None or reel.graphic_layer is not None
            or reel.graphic_layers is not None):
        raise RenderError("palette preview does not support independent rates or explicit layers yet")
    short_end = min(reel.end, reel.start + seconds)
    zoom_cfg = render_cfg.zoom
    if zoom is not None and zoom != zoom_cfg.enabled:
        zoom_cfg = zoom_cfg.model_copy(update={"enabled": zoom})
    outputs: list[Path] = []
    for pal in palettes:
        if pal not in render_cfg.palettes:
            known = ", ".join(render_cfg.palettes)
            raise RenderError(f"неизвестная палитра '{pal}'; допустимо: {known}")
        palette_vf = palette_filter(render_cfg.palettes[pal])
        clip_id = f"{reel.id}__{pal}" + (f"__{ztag}" if ztag else "")
        preview_reel = reel.model_copy(update={"id": clip_id, "end": short_end,
                                               "subtitles": None})
        mini = manifest.model_copy(update={"reels": [preview_reel]})
        outputs.extend(_render_segments(
            mini, inputs_dir=inputs_dir, out_dir=out_dir, render_cfg=render_cfg,
            ffmpeg=ffmpeg, encoder=encoder, vf=_crop_vf(mini.setup), suffix="",
            palette_vf=palette_vf, profile=profile, progress=progress,
            zoom_cfg=zoom_cfg,
        ))
    return outputs
