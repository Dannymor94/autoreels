"""Per-file кроп-калибровка: геометрия (показ→реальные px, 9:16) + стор по sha256.

Кроп теперь привязан к КОНКРЕТНОМУ видео (у каждого своя ручная калибровка), а не к
постоянному профилю сетапа. `calibrate` (local/, UI) ПРОИЗВОДИТ калибровку; `run` её
ЧИТАЕТ и кладёт в манифест. Между ними этот стор: `calibrations/<sha256>.json` —
ключ по содержимому видео (rename-proof, как identity в resolve_source).

Determinism-first: UI/авто-детектор лишь ПРЕДЛАГАЕТ рамку (RawSelection в display-space);
финальный кроп (реальные px, точный 9:16, в границах кадра) считает детерминированный код
здесь — он же и тестируется. Замена ручного калибратора на авто встанет за тот же
интерфейс (`Calibrator.propose`), `run` не меняется.

ТЕХ-ДОЛГ (зафиксировано, НЕ делать сейчас): сохранение из браузера реализуется через
download+watch (страница скачивает `<sha>.calib.json`, команда `calibrate` ловит его в
Downloads/). Это компромисс из-за serverless HTML без бэкенда. Если на реальном потоке
ручное перетаскивание из Downloads окажется муторным — перейти на эфемерный localhost-
сервер: страница POST'ит координаты, файл пишется сразу, без Downloads.
"""
from __future__ import annotations

import json
import math
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol

from pydantic import ValidationError

from autoreels.core.models import Crop, SetupProfile

# Целевое вертикальное разрешение 9:16 — единственно допустимое (как в core/config).
TARGET_SCALE = [1080, 1920]
_ASPECT = TARGET_SCALE[0] / TARGET_SCALE[1]   # 1080/1920 = 9/16 = 0.5625


class CalibrationError(Exception):
    """Кроп не откалиброван / битая калибровка. Останавливает run (fail-fast)."""


@dataclass(frozen=True)
class RawSelection:
    """Сырая рамка из UI (или авто-детектора): display-space + размеры показа и кадра.

    Это то, что ПРЕДЛАГАЕТ калибратор; финал считает код (to_real_pixels → snap_9_16).
    """

    x: float
    y: float
    w: float
    h: float
    display_size: tuple[int, int]    # размер кадра как он показан (м.б. уменьшен)
    frame_size: tuple[int, int]      # реальный размер исходника (напр. 3840×2160)


class Calibrator(Protocol):
    """Интерфейс калибровки: кадр → сырая рамка. Ручной (UI) сейчас, авто-детект потом."""

    def propose(self, frame_png: Path, frame_size: tuple[int, int]) -> RawSelection: ...


# ------------------------------------------------------------------------ геометрия

def to_real_pixels(sel: RawSelection) -> tuple[float, float, float, float]:
    """Пересчитать display-рамку в реальные пиксели исходника (кадр мог быть уменьшен)."""
    dw, dh = sel.display_size
    fw, fh = sel.frame_size
    sx, sy = fw / dw, fh / dh
    return (sel.x * sx, sel.y * sy, sel.w * sx, sel.h * sy)


def snap_9_16(x: float, y: float, w: float, h: float, *, frame_size: tuple[int, int]) -> Crop:
    """Привести рамку к точному 9:16 и вписать в кадр (детерминированный финал).

    Якорь — высота (вертикальный кроп): ширина пересчитывается из высоты под 9:16.
    Затем рамка задвигается внутрь кадра и округляется до целых пикселей.
    """
    fw, fh = frame_size
    h = min(round(h), fh)
    w = min(round(h * _ASPECT), fw)
    x = max(0, min(round(x), fw - w))
    y = max(0, min(round(y), fh - h))
    return Crop(x=x, y=y, w=w, h=h)


def frame_orientation(frame_w: int, frame_h: int) -> str:
    """Ориентация ОТОБРАЖАЕМОГО кадра: 'vertical' (h>w) / 'horizontal' (w>h) / 'square'."""
    if frame_h > frame_w:
        return "vertical"
    if frame_w > frame_h:
        return "horizontal"
    return "square"


def validate_crop_in_frame(crop: Crop, frame_w: int, frame_h: int) -> None:
    """Жёсткая проверка кропа против ОТОБРАЖАЕМЫХ размеров кадра (то, что видит человек и что
    видит crop-фильтр рендера после autorotate). Падает с числами (НЕ молча клампить):

    - вписан в кадр: x+w ≤ W, y+h ≤ H, x,y ≥ 0 — ловит рассинхрон пространств (ш/в перепутаны);
    - соотношение ≈ 9:16 — рилс вертикальный (кроп это подмножество/полоса, не поворот кадра).

    Поворот кадра мы НЕ применяем: вертикальность рилса — всегда кроп внутри отображаемого кадра.
    """
    if crop.x < 0 or crop.y < 0 or crop.x + crop.w > frame_w or crop.y + crop.h > frame_h:
        raise CalibrationError(
            f"кроп выходит за границы кадра: x={crop.x} y={crop.y} "
            f"right={crop.x + crop.w}/bottom={crop.y + crop.h} при кадре {frame_w}×{frame_h}. "
            f"Похоже координаты в другом пространстве (поворот/SAR) — перекалибруй."
        )
    ratio = crop.w / crop.h
    if abs(ratio - _ASPECT) > 0.02:
        raise CalibrationError(
            f"кроп не 9:16: {crop.w}×{crop.h} (соотношение {ratio:.3f}, ожидается {_ASPECT:.3f}). "
            f"Рилс вертикальный — рамка должна быть 9:16."
        )


def crop_fits_after_rotation(crop: Crop, frame_w: int, frame_h: int, rotation_deg: float,
                             *, tol: float = 1.0) -> bool:
    """Помещается ли кроп-прямоугольник в ЗАПОЛНЕННУЮ область повёрнутого кадра.

    Рендер поворачивает кадр на `rotation_deg` вокруг центра (тот же WxH-холст), из-за чего по
    углам появляются пустые треугольники, а кроп берётся уже из повёрнутого холста. Кроп безопасен,
    только если целиком лежит в пересечении исходного кадра и повёрнутого — центрированном
    восьмиугольнике. Проверяем консервативно для ОБОИХ направлений поворота (не зависит от знака
    угла в ffmpeg): каждый угол кропа, повёрнутый на ±θ вокруг центра, обязан попасть в [0,W]×[0,H].
    Угол 0 → всегда True (кроп уже проверен `validate_crop_in_frame`)."""
    if not rotation_deg:
        return True
    theta = math.radians(abs(rotation_deg))
    cx, cy = frame_w / 2.0, frame_h / 2.0
    corners = [(crop.x, crop.y), (crop.x + crop.w, crop.y),
               (crop.x, crop.y + crop.h), (crop.x + crop.w, crop.y + crop.h)]
    cos_t, sin_t = math.cos(theta), math.sin(theta)
    for px, py in corners:
        dx, dy = px - cx, py - cy
        for sign in (1.0, -1.0):
            rx = cx + dx * cos_t - sign * dy * sin_t
            ry = cy + sign * dx * sin_t + dy * cos_t
            if rx < -tol or ry < -tol or rx > frame_w + tol or ry > frame_h + tol:
                return False
    return True


def max_safe_rotation_deg(crop: Crop, frame_w: int, frame_h: int, *, limit: float = 10.0) -> float:
    """Наибольший |угол| (в пределах `limit`), при котором кроп ещё лежит в заполненной области.

    Для подсказки калибратору «уменьшите угол до …». Грубый скан с шагом 0.1° — достаточно для UI."""
    step = 0.1
    ok = 0.0
    a = step
    while a <= limit + 1e-9:
        if crop_fits_after_rotation(crop, frame_w, frame_h, a):
            ok = a
            a += step
        else:
            break
    return round(ok, 1)


def rotation_safety_warning(crop: Crop, frame_w: int, frame_h: int,
                            rotation_deg: float) -> str | None:
    """Текст предупреждения, если кроп при данном угле вылезает в пустую зону (иначе None)."""
    if crop_fits_after_rotation(crop, frame_w, frame_h, rotation_deg):
        return None
    safe = max_safe_rotation_deg(crop, frame_w, frame_h)
    return (f"при повороте на {rotation_deg:g}° кроп задевает пустые углы повёрнутого кадра — "
            f"уменьшите угол до ≈{safe:g}° или сдвиньте/уменьшите рамку")


def crop_orientation_warnings(crop: Crop, frame_w: int, frame_h: int) -> list[str]:
    """Мягкие предупреждения по ориентации (не падать, но подсветить вероятную ошибку рамки).

    Вертикальный кадр: кроп ≈ весь кадр (нечего приближать) или шире кадра. Горизонтальный:
    кроп занимает почти всю ширину (пользователь, вероятно, нарисовал горизонтальную рамку —
    из 16:9 нужна узкая вертикальная полоса)."""
    warns: list[str] = []
    orient = frame_orientation(frame_w, frame_h)
    if orient == "vertical":
        if crop.w > frame_w:
            warns.append(f"кроп шире кадра: {crop.w} > {frame_w}px")
        if crop.h >= 0.97 * frame_h:
            warns.append(
                f"кроп почти во весь кадр (высота {crop.h}/{frame_h}px) — приближать нечего"
            )
    elif orient == "horizontal":
        if crop.w >= 0.9 * frame_w:
            warns.append(
                f"из горизонтального кадра ({frame_w}×{frame_h}) кроп занимает почти всю ширину "
                f"({crop.w}px) — ожидалась узкая вертикальная полоса 9:16"
            )
    return warns


def finalize_selection(sel: RawSelection) -> Crop:
    """Сырая рамка из UI → финальный кроп: пересчёт в реальные px + 9:16 + в границах.

    Жёсткая валидация ДО клампа: если сырая рамка заметно вылезает за кадр (>2px допуска) —
    ошибка, а не молчаливый кламп (иначе рамка в чужом пространстве проходит и ломает рендер).
    """
    x, y, w, h = to_real_pixels(sel)
    fw, fh = sel.frame_size
    tol = 2
    if x + w > fw + tol or y + h > fh + tol or x < -tol or y < -tol:
        raise CalibrationError(
            f"рамка вне кадра: право={round(x + w)}/низ={round(y + h)} при кадре {fw}×{fh} — "
            f"вероятно координаты в другом пространстве (поворот/SAR)"
        )
    return snap_9_16(x, y, w, h, frame_size=sel.frame_size)


# --------------------------------------------------------------- стор (ключ = sha256)

def calibration_path(calibrations_dir: str | Path, source_sha256: str) -> Path:
    """Путь к калибровке видео: <calibrations_dir>/<sha256>.json."""
    return Path(calibrations_dir) / f"{source_sha256}.json"


def save_calibration(
    calibrations_dir: str | Path,
    *,
    source_name: str,
    source_sha256: str,
    crop: Crop,
    frame,
    setup_label: str | None = None,
    rotation_deg: float = 0.0,
    palette: str | None = None,
) -> Path:
    """Записать калибровку для файла (ключ — sha256). `setup_label` → setup_id манифеста.
    `rotation_deg` — угол выравнивания горизонта (0 = без поворота). `palette` — палитра
    цветокора для этого видео (None → палитра по умолчанию из render.yaml)."""
    calibrations_dir = Path(calibrations_dir)
    calibrations_dir.mkdir(parents=True, exist_ok=True)
    rec = {
        "source_name": source_name,
        "source_sha256": source_sha256,
        "setup_label": setup_label or Path(source_name).stem,
        "crop": crop.model_dump(),
        "scale": TARGET_SCALE,
        "frame": list(frame),
        "rotation_deg": float(rotation_deg),
        "palette": palette,
        # Пространство координат — ОТОБРАЖАЕМОЕ: кадр калибровки извлечён с autorotate (как
        # видит человек), рендер тоже autorotate → crop-фильтр в том же повёрнутом кадре.
        # frame здесь = display-размеры (после rotation-метаданных). Поворот кадра не делаем —
        # вертикальность рилса достигается кропом.
        "rotation_applied": True,
    }
    path = calibration_path(calibrations_dir, source_sha256)
    # newline="\n": на Windows write_text в text-режиме иначе пишет CRLF, и калибровка,
    # сохранённая на системнике, конфликтует по git с LF-версией с Mac (весь файл «изменён»).
    path.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
    return path


def load_calibration(calibrations_dir: str | Path, source_sha256: str) -> SetupProfile:
    """Прочитать калибровку видео по sha256 → SetupProfile для манифеста.

    Нет файла → CalibrationError с подсказкой откалибровать.
    """
    path = calibration_path(calibrations_dir, source_sha256)
    if not path.is_file():
        raise CalibrationError(
            f"кроп не откалиброван (sha256={source_sha256[:12]}…) — "
            f"сначала: autoreels calibrate <video>"
        )
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise CalibrationError(f"битая калибровка {path}: {e}") from e
    try:
        return SetupProfile(
            setup_id=rec.get("setup_label") or "calibrated",
            crop=Crop.model_validate(rec["crop"]),
            scale=rec.get("scale", TARGET_SCALE),
            frame=rec["frame"],
            rotation_deg=rec.get("rotation_deg", 0.0),
            palette=rec.get("palette"),
        )
    except (KeyError, ValidationError) as e:
        raise CalibrationError(f"невалидная калибровка {path}: {e}") from e


# ----------------------------------------------------------------- авто-кроп (центр)

def auto_crop(frame_size: tuple[int, int]) -> Crop:
    """Центральный кроп 9:16 из ОТОБРАЖАЕМОГО кадра: полная высота, ширина под аспект, x по центру.

    frame_size — отображаемые (после rotation) размеры, то же пространство, где рендерит crop-фильтр.
    Вертикальный кадр (h≥w*9/16): ширина = h*9/16 ≤ w → берём полную высоту, полосу по центру.
    Горизонтальный: та же формула даёт узкую вертикальную полосу. В обоих случаях кроп ВПИСАН
    в кадр (никогда не шире), потому что 9:16 всегда уже квадрата."""
    W, H = frame_size
    w = round(H * _ASPECT)
    if w > W:                       # экстремально узкий кадр (H*9/16 > W) — упираем в ширину
        w = W
    x = (W - w) // 2
    return Crop(x=x, y=0, w=w, h=H)


def face_crop(frame_size: tuple[int, int], faces, *, samples: int = 0,
              min_share: float = 0.3) -> Crop | None:
    """M78 (owner on PXL_20260729_copy: «ракурс сбит» — no manual calibration, the centre crop cut the speaker
    sitting left of centre): the 9:16 crop of auto_crop (full height) moved so the median face centre is in
    its middle. `faces` — (cx, cy, w, h) in DISPLAY px, one per sampled frame where a face was found;
    `samples` — frames looked at. None when a face was found in fewer than min_share of them (then the
    centre crop stays). Static — one rectangle for the whole source, no tracking (CLAUDE.md). M87: faces in
    different places of the frame are grouped; only the group seen most often counts."""
    faces = list(faces or [])
    if not faces or (samples and len(faces) < min_share * samples):
        return None
    W, _H = frame_size
    base = auto_crop(frame_size)
    faces = dominant_faces(faces, base.w / 2)
    if samples and len(faces) < min_share * samples:
        return None
    cx = _median([float(f[0]) for f in faces])
    x = int(round(cx - base.w / 2))
    x = max(0, min(W - base.w, x))
    return Crop(x=x, y=base.y, w=base.w, h=base.h)


def _median(xs) -> float:
    xs = sorted(xs)
    mid = len(xs) // 2
    return xs[mid] if len(xs) % 2 else (xs[mid - 1] + xs[mid]) / 2


def dominant_faces(faces, gap: float) -> list:
    """M87 (Pxl 20260621: faces in 10–11 of 20 frames, the median put the frame 68–85 % of its width aside): faces
    far apart are different people or false finds — the median of all of them can land between them, on nobody.
    Faces closer than `gap` (half the crop width) form one group (one place in the frame); the group seen in the
    most frames wins (equal: the larger faces). Returns its faces ([] for none)."""
    groups: list[list] = []
    for f in sorted(faces or [], key=lambda f: float(f[0])):
        if groups and float(f[0]) - float(groups[-1][-1][0]) <= gap:
            groups[-1].append(f)
        else:
            groups.append([f])
    if not groups:
        return []

    def _area(g):
        a = sorted(float(f[2]) * float(f[3]) for f in g)
        return a[len(a) // 2]
    return max(groups, key=lambda g: (len(g), _area(g)))


def reel_face(faces, samples: int, gap: float, *, min_share: float = 0.4) -> tuple | None:
    """M102: the speaker's face in one reel — the median (cx, cy, w, h) of the dominant place (dominant_faces) over
    the frames looked at; None when that place was seen in fewer than min_share of `samples` frames."""
    dom = dominant_faces(faces, gap)
    if not dom or len(dom) < min_share * max(1, samples):
        return None
    return tuple(round(_median([float(f[i]) for f in dom]), 1) for i in range(4))


def reel_face_span(faces, gap: float) -> tuple[float, float] | None:
    """M130: how far the speaker's face goes across in one reel — (leftmost, rightmost edge) of the face boxes of the
    dominant place (dominant_faces); None for no face."""
    dom = dominant_faces(faces, gap)
    if not dom:
        return None
    return (round(min(float(f[0]) - float(f[2]) / 2 for f in dom), 1),
            round(max(float(f[0]) + float(f[2]) / 2 for f in dom), 1))


def reel_crop(base: Crop, frame_size: tuple[int, int], face, *, center_zone: float = 0.15) -> Crop:
    """M102 (owner: «чтобы кадры подбирались автоматически»): the reel's own frame — the source's crop (calibration,
    manual or by face) moved sideways so the face of THIS reel is in its middle, when the face is more than
    center_zone of the crop width away from the middle. Static within the reel — no tracking (CLAUDE.md). No face
    (None) or a face near the middle — the source's crop as is (a manual calibration stays unless it misses)."""
    if face is None:
        return base
    span = (float(face[4]), float(face[5])) if len(face) >= 6 else None
    inside = span is None or (base.x <= span[0] and span[1] <= base.x + base.w)
    if abs(float(face[0]) - (base.x + base.w / 2)) <= center_zone * base.w and inside:
        return base
    x = int(round(float(face[0]) - base.w / 2))
    if span is not None and span[1] - span[0] <= base.w:      # M130: the whole way the face goes stays in the frame
        x = int(min(max(x, span[1] - base.w), span[0]))
    x = max(0, min(int(frame_size[0]) - base.w, x))
    return base if x == base.x else Crop(x=x, y=base.y, w=base.w, h=base.h)


def face_close_crop(wide: Crop, face, *, out_h: int, face_h: float = 0.28, face_y: float = 0.40,
                    max_upscale: float = 2.5, max_scale: float = 1.6, min_scale: float = 1.15) -> tuple[Crop, float]:
    """M102: the close shot from the face, not a fixed ×1.25 at the centre — (rectangle, scale). Tight enough that
    the face box is face_h of the frame height, its centre at face_y from the top and in the middle across; the
    scale (wide height / close height) at most max_scale and at most what keeps the upscale to out_h within
    max_upscale (the picture would go soft), at least min_scale (else the switch is not seen). The rectangle stays
    inside the wide one — what the close shot shows, the wide shot shows too."""
    z = wide.h * face_h / max(1.0, float(face[3]))
    z = min(z, max_scale, wide.h * max_upscale / max(1, out_h))
    span = (float(face[4]), float(face[5])) if len(face) >= 6 else None
    if span is not None:                  # M130 (owner, Pxl r06: the speaker leaned out of the close shot): the
        z = min(z, wide.w / max(1.0, (span[1] - span[0]) * 1.2))   # close shot holds the whole way his face goes
    z = max(z, min_scale)
    ch = max(2, int(wide.h / z)) & ~1
    cw = max(2, round(ch * wide.w / wide.h / 2) * 2)
    cx = float(face[0]) if span is None else (span[0] + span[1]) / 2
    x = int(round(cx - cw / 2))
    y = int(round(float(face[1]) - face_y * ch))
    x = max(wide.x, min(x, wide.x + wide.w - cw))
    y = max(wide.y, min(y, wide.y + wide.h - ch))
    return Crop(x=x, y=y, w=cw, h=ch), round(wide.h / ch, 3)


def _rotation_from_stream(stream: dict) -> int:
    """Угол поворота из ffprobe-стрима: display-matrix side_data (совр. ffmpeg) или tag rotate
    (старые файлы). Нормализуется в целые градусы; направление знака не важно (берём abs%180)."""
    rot = 0
    tags = stream.get("tags") or {}
    if "rotate" in tags:
        try:
            rot = int(float(tags["rotate"]))
        except (TypeError, ValueError):
            pass
    for sd in stream.get("side_data_list") or []:
        if "rotation" in sd:
            try:
                rot = int(float(sd["rotation"]))
            except (TypeError, ValueError):
                pass
    return rot


def display_size_from_stream(stream: dict) -> tuple[int, int]:
    """Кодированные width/height + rotation → ОТОБРАЖАЕМЫЕ (что видит человек, что даёт
    ffmpeg autorotate). При повороте на ±90° меняем ш/в местами. Чистая функция (тестируема)."""
    w, h = int(stream["width"]), int(stream["height"])
    if abs(_rotation_from_stream(stream)) % 180 == 90:
        w, h = h, w
    return (w, h)


def _probe_frame_size_for_auto(video: str | Path, *, ffprobe: str = "ffprobe",
                               restricted_mp4: bool = False) -> tuple[int, int]:
    """ffprobe → ОТОБРАЖАЕМЫЕ (display, после rotation-метаданных) width×height исходника.

    Это единое пространство координат калибратора и рендера: ffmpeg по умолчанию autorotate,
    и калибровка, и crop-фильтр видят кадр в этой ориентации. НЕ кодированное (иначе для
    телефонных видео с rotation ш/в перепутаны). Точка подмены в тестах."""
    from autoreels.core.media_input import input_args
    source_args = input_args(video, restricted_mp4=True) if restricted_mp4 else [str(video)]
    proc = subprocess.run(
        [ffprobe, "-v", "error", "-select_streams", "v:0",
         "-show_streams", "-of", "json", *source_args],
        capture_output=True, text=True, check=False,
        **({"timeout": 30} if restricted_mp4 else {}),
    )
    try:
        streams = json.loads(proc.stdout or "{}").get("streams") or []
        return display_size_from_stream(streams[0])
    except (json.JSONDecodeError, IndexError, KeyError, ValueError) as e:
        raise CalibrationError(f"не удалось определить размер кадра {video}: {proc.stderr.strip()}") from e


def _read_calibration_meta(path: Path) -> dict:
    """Сырой JSON калибровки (для диагностики: kind/rotation_applied/frame/source_name)."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def load_or_auto_calibrate(
    calibrations_dir: str | Path,
    source_sha256: str,
    source_name: str,
    *,
    get_frame_size: Callable[[], tuple[int, int]],
    get_faces: "Callable[[], tuple[list, int] | None] | None" = None,
) -> SetupProfile:
    """Вернуть SetupProfile: ручная калибровка (если есть по ключу) или авто-кроп по центру.

    НИКОГДА не пишет на диск: существующую калибровку только читает, автокроп считает в памяти.
    Запись файла — отдельная явная команда (calibrate), не побочка чтения (иначе git-churn).
    ЯВНО логирует исход (найдена/не найдена/какая) — откат на автокроп НЕ должен быть молчаливым.
    Защита: если по ключу калибровки нет, но в каталоге есть РУЧНАЯ калибровка для видео с тем же
    именем файла — это почти наверняка «тот самый» файл под другим хэшем (файл изменился/пересжат).
    В этом случае ПАДАЕМ, а не подменяем ручную настройку автокропом (инвариант «не молча»).
    """
    calibrations_dir = Path(calibrations_dir)
    path = calibration_path(calibrations_dir, source_sha256)
    print(f"ищу калибровку по ключу sha={source_sha256[:12]}… в {calibrations_dir}", flush=True)
    if path.is_file():
        rec = _read_calibration_meta(path)
        setup = load_calibration(calibrations_dir, source_sha256)
        kind = "авто" if rec.get("auto") else "РУЧНАЯ"
        rot = rec.get("rotation_applied")
        c = setup.crop
        print(f"калибровка найдена ({kind}): {path.name}  "
              f"кроп {c.w}×{c.h}@{c.x},{c.y}, кадр {setup.frame}, rotation_applied={rot}", flush=True)
        return setup

    # По ключу не найдена — показать, что искали и что вообще есть в каталоге.
    existing = sorted(calibrations_dir.glob("*.json")) if calibrations_dir.is_dir() else []
    print(f"калибровка НЕ найдена по ключу sha={source_sha256[:12]}…", flush=True)
    if existing:
        print(f"  калибровки в каталоге: {', '.join(p.name for p in existing)}", flush=True)
    # Есть ли РУЧНАЯ калибровка для файла с этим же именем? Тогда это «тот самый» видос под
    # другим хэшем — не подменяем автокропом молча, а требуем перекалибровать именно его.
    for p in existing:
        meta = _read_calibration_meta(p)
        if not meta.get("auto") and meta.get("source_name") == source_name:
            raise CalibrationError(
                f"есть ручная калибровка для «{source_name}» ({p.name}), но под ДРУГИМ хэшем "
                f"(искали {source_sha256[:12]}…). Видеофайл изменился/пересжат после калибровки "
                f"или это другая копия. Перекалибруй именно это видео: autoreels calibrate "
                f"«{source_name}». Автокроп НЕ подставляю (ручная настройка важнее)."
            )

    frame_size = get_frame_size()
    if get_faces is not None:
        # M78: «умное распознавание» — the same in-memory auto crop, placed on the speaker's face (static).
        found = None
        try:
            found = get_faces()
        except Exception as exc:  # noqa: BLE001 — face search is a bonus; the centre crop is the fallback
            print(f"поиск лица не удался ({type(exc).__name__}: {str(exc)[:120]}) — кроп по центру", flush=True)
        if found:
            faces, n = found
            fc = face_crop(frame_size, faces, samples=n)
            if fc is not None:
                print(f"кроп не откалиброван → авто-кроп 9:16 ПО ЛИЦУ: лицо найдено в {len(faces)} из {n} кадров, "
                      f"кроп {fc.w}×{fc.h}@{fc.x},{fc.y} в кадре {frame_size[0]}×{frame_size[1]} "
                      f"(по центру было бы x={auto_crop(frame_size).x}; в памяти, файл не пишется)", flush=True)
                return SetupProfile(setup_id="auto-face", crop=fc, scale=TARGET_SCALE, frame=list(frame_size))
            print(f"лицо найдено только в {len(faces)} из {n} кадров — кроп по центру", flush=True)
    print(
        f"кроп не откалиброван → авто-кроп 9:16 по центру в ОТОБРАЖАЕМОМ кадре "
        f"{frame_size[0]}×{frame_size[1]} (в памяти, файл не пишется; "
        f"autoreels calibrate <video> — для ручной настройки)",
        flush=True,
    )
    # Автокроп — ДЕТЕРМИНИРОВАННАЯ функция размера кадра: НЕ персистим его на диск. Запись
    # автокропа как побочный эффект «чтения» плодила git-конфликты (обе машины независимо
    # писали один и тот же файл при каждом run). Кроп всё равно уезжает на рендер ВНУТРИ
    # манифеста; calibrations/ хранит только НАМЕРЕННЫЕ ручные калибровки. Нужна запись —
    # это явная команда (calibrate), а не побочка чтения.
    return SetupProfile(
        setup_id="auto",
        crop=auto_crop(frame_size),
        scale=TARGET_SCALE,
        frame=list(frame_size),
    )
