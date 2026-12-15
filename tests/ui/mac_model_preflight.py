"""Owner-machine diagnostic on generated speech only; no live launcher.

No installation, external API, download, microphone or user-selected media.
The optional actual model run requires already installed trusted weights.
It is not a network sandbox: run disconnected from the network for proof.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import closing
from importlib.metadata import PackageNotFoundError, version
import json
import os
from pathlib import Path
import platform
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from uuid import uuid4

REPO = Path(__file__).resolve().parents[2]
DEFAULT_MODEL = Path.home() / "Library/Application Support/Autoreels/models/offline-v1"
PACKAGES = {"autoreels": None, "pytest": None, "fastapi": None,
            "faster-whisper": None, "torch": "2.8.0", "torchaudio": "2.8.0",
            "praat-parselmouth": "0.4.7", "pymorphy3": None}
MODEL_FILES = ("model.bin", "config.json", "tokenizer.json", "mms-fa.pt")
TEXT = {
    "ru": ("Это локальная проверка распознавания речи. "
           "Сначала программа извлекает звук из видео. "
           "Затем она определяет границы слов и предложений. "
           "Все вычисления выполняются на этом компьютере."),
    "en": ("This is a local speech recognition test. "
           "First the program extracts sound from a video. "
           "Then it identifies the boundaries of words and sentences. "
           "All calculations happen on this computer."),
}
MARKERS = {"ru": ("проверк", "реч", "видео", "компьютер"),
           "en": ("local", "speech", "video", "computer")}


def _run(argv, timeout=30):
    return subprocess.run(list(map(str, argv)), check=True, capture_output=True,
                          text=True, timeout=timeout, stdin=subprocess.DEVNULL).stdout


def inspect(model_dir: Path, language: str, voice: str | None):
    report = {"schema": 1, "platform": platform.platform(),
              "architecture": platform.machine(), "python": platform.python_version(),
              "model_dir": str(model_dir), "packages": {}, "tools": {}, "blockers": [],
              "language": language, "voice": None, "scope": "generated-speech-only",
              "actual_inference": False}
    errors = report["blockers"]
    if sys.platform != "darwin":
        errors.append("This preflight targets macOS.")
    # The pinned 2.8.0 official macOS wheels are ARM64 only, and the
    # supported CPython intersection for this repository is 3.11–3.13.
    # An Intel/Rosetta runtime is not silently downgraded or redirected.
    if sys.platform == "darwin" and platform.machine() != "arm64":
        errors.append("Native ARM64 Python required for the pinned official Torch/TorchAudio 2.8.0 Mac profile. Intel or Rosetta needs a separately reviewed runtime.")
    if sys.implementation.name != "cpython" or not (3, 11) <= sys.version_info[:2] <= (3, 13):
        errors.append("This pinned model profile requires CPython 3.11–3.13.")
    if sys.platform == "darwin":
        report["macos_version"] = platform.mac_ver()[0]
        if report["macos_version"] and int(report["macos_version"].split(".")[0]) < 11:
            errors.append("Pinned ARM64 wheel profile requires macOS 11 or later.")
    if os.name != "posix" or not all(hasattr(os, x) for x in
                                     ("waitid", "WNOWAIT", "killpg", "P_PID")):
        errors.append("Existing POSIX waitid supervision is unavailable; do not bypass.")
    if not (REPO / "ui/dist/index.html").is_file():
        errors.append("UI build is missing.")
    for name, required in PACKAGES.items():
        try:
            actual = version(name)
            report["packages"][name] = actual
            if required and actual.split("+")[0] != required:
                errors.append(f"{name}: expected {required}, found {actual}")
        except PackageNotFoundError:
            errors.append(f"Missing package: {name}")
    for name in ("ffmpeg", "ffprobe", "fc-match", "openssl", "say"):
        found = shutil.which(name)
        if found:
            report["tools"][name] = str(Path(found).resolve())
        else:
            errors.append(f"Missing tool: {name}")
    tools = report["tools"]
    if "ffmpeg" in tools:
        try:
            filters = _run([tools["ffmpeg"], "-hide_banner", "-filters"])
            if not any(len(line.split()) >= 2 and line.split()[1] == "ass"
                       for line in filters.splitlines()):
                errors.append("FFmpeg libass filter required.")
        except (OSError, subprocess.SubprocessError):
            errors.append("FFmpeg filter inspection failed.")
    if "fc-match" in tools:
        fonts = {}
        for weight in ("regular", "bold"):
            try:
                raw = _run([tools["fc-match"], "-f", "%{family}\\n%{weight}\\n%{file}",
                            f"DejaVu Sans:weight={weight}"])
                family, numeric, filename = raw.splitlines()
                value = int(numeric.split(",")[0])
                valid_weight = 70 <= value <= 100 if weight == "regular" else value >= 180
                if ("DejaVu Sans" not in [f.strip() for f in family.split(",")]
                        or not valid_weight or not Path(filename).is_file()):
                    raise ValueError(f"{family}, weight={numeric}")
                fonts[weight] = str(Path(filename).resolve())
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                errors.append(f"DejaVu Sans ({weight}) unavailable: {exc}; no silent fallback.")
        if len(fonts)==2 and fonts["regular"]==fonts["bold"]:
            errors.append("Regular and bold resolved to the same font file.")
        report["fonts"] = fonts
    if not model_dir.is_absolute() or model_dir != model_dir.resolve() or not model_dir.is_dir():
        errors.append("Canonical installed local model directory required.")
    else:
        files = list(model_dir.iterdir())
        for name in MODEL_FILES:
            p = model_dir / name
            if p.is_symlink() or not p.is_file() or p.stat().st_size <= 0:
                errors.append(f"Missing or invalid local model file: {name}")
        if (len(files) > 32 or any(p.is_symlink() or not p.is_file() for p in files)
                or sum(p.stat().st_size for p in files if p.is_file()) > 16 * 1024**3):
            errors.append("Model folder must meet existing pipeline file/size limits.")
    if "say" in tools:
        try:
            raw = _run([tools["say"], "-v", "?"])
            voices = []
            for line in raw.splitlines():
                m = re.match(r"^\s*(.+?)\s+([a-z]{2}_[A-Z]{2})\s+#", line)
                if m and m.group(2).startswith(language + "_"):
                    voices.append(m.group(1).strip())
            preferred = "Milena" if language == "ru" else "Samantha"
            chosen = voice or (preferred if preferred in voices else next(iter(voices), None))
            if chosen not in voices:
                errors.append(f"No matching installed/listed {language} speech voice; select one explicitly.")
            else:
                report["voice"] = chosen
        except (OSError, subprocess.SubprocessError):
            errors.append("Cannot inspect local speech voices.")
    if any(k.startswith("RENDER_") or k in ("PYTHONPATH", "PYTHONHOME", "FFMPEG_BINARY", "FFPROBE_BINARY",
            "FONTCONFIG_FILE", "FONTCONFIG_PATH", "LD_PRELOAD", "DYLD_INSERT_LIBRARIES")
           for k in os.environ):
        errors.append("Ambient Python/renderer overrides present; use a clean trusted environment.")
    if shutil.disk_usage(tempfile.gettempdir()).free < 3 * 1024**3:
        errors.append("At least 3 GiB free temporary disk space required.")
    report["status"] = "blocked" if errors else "ready_for_generated_test"
    return report


def exercise(report, model_dir, session, stop):
    """Only newly generated source; actual existing worker, no test inference doubles."""
    import pytest
    from fastapi import Request
    from autoreels.core.models import Transcript
    from autoreels.orchestr import execution, local_intake, local_pipeline, process_supervisor
    from test_real_staged_render import _stage_config

    # Existing supervisor must work on this host, not just expose the names.
    probe = process_supervisor.supervise((sys.executable, "-c", "pass"),
        cwd=session, timeout_sec=10, stop_requested=stop.is_set)
    if probe.status != "success":
        raise RuntimeError(f"Local supervisor probe: {probe.status}")
    tools = report["tools"]
    root, work, control = (session / p for p in ("intake", "analysis", "control"))
    for p in (root, work, control):
        p.mkdir(mode=0o700)
    # Same bounded render/analysis configuration as the synthetic fixture,
    # but no fixture ASR/MMS stubs or weakened selection thresholds.
    with pytest.MonkeyPatch.context() as mp:
        _stage_config(work, mp)
    (work / "inputs").rmdir()
    (work / "reviews").rmdir()

    aiff, source = session / "generated.aiff", session / "generated.mp4"
    _run([tools["say"], "-v", report["voice"], "-r", "160", "-o", aiff,
          TEXT[report["language"]]], timeout=60)
    _run([tools["ffmpeg"], "-v", "error", "-nostdin", "-n",
          "-f", "lavfi", "-i", "testsrc2=s=320x240:r=24",
          "-i", aiff, "-c:v", "libx264", "-threads", "2", "-preset", "ultrafast",
          "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "64k", "-shortest",
          "-t", "45", "-movflags", "+faststart", source], timeout=60)
    if not 0 < source.stat().st_size <= 64 * 1024**2:
        raise RuntimeError("Generated source exceeds fixture limit.")
    if stop.is_set():
        raise RuntimeError("Stopped before intake.")
    with source.open("rb") as handle:
        async def receive():
            data = handle.read(1024 * 1024)
            return {"type": "http.request", "body": data, "more_body": bool(data)}
        request = Request({"type": "http", "method": "PUT",
            "headers": [(b"content-length", str(source.stat().st_size).encode("ascii"))]}, receive)
        admitted = asyncio.run(local_intake.admit(root, True, source.name, str(uuid4()), request))
    bound = local_pipeline.bind(root, work, control, enabled=True,
        source_id=admitted.source_id, source_sha256=admitted.source_sha256,
        model_dir=model_dir, language=report["language"])
    report["source_sha256"] = bound.source_sha256
    report["config_sha256"] = bound.request.config_sha256

    # These are explicit offline hints in addition to the actual adapters'
    # local-only weights checks. They do not constitute OS network isolation.
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    with closing(sqlite3.connect(control / "jobs.sqlite")) as db:
        ledger = execution.Ledger(db)
        local_pipeline.submit(ledger, bound)
        started = time.monotonic()
        job = local_pipeline.worker_once(ledger, bound, stop=stop)
        report["elapsed_seconds"] = round(time.monotonic() - started, 1)
        report["job_status"] = job.status
        if job.status not in ("success", "empty"):
            raise RuntimeError(f"Full model pipeline stopped: {job.status}")
        # A silent or unrecognized synthetic phrase is a diagnostic failure,
        # even though empty is a valid business outcome for arbitrary media.
        tx_path, = (work / "cache").glob("*.transcript.json")
        tx = Transcript.model_validate_json(tx_path.read_bytes())
        text = " ".join(w.word.lower() for w in tx.words)
        markers = [m for m in MARKERS[report["language"]] if m in text]
        report["word_count"] = len(tx.words)
        report["recognized_markers"] = markers
        if len(tx.words) < 8 or len(markers) < 2:
            raise RuntimeError("Generated phrase was not sufficiently recognized.")
        stem = bound.source_id
        alignment = json.loads((work / "transcripts" / (stem + ".align.json")).read_text())
        prosody = json.loads((work / "transcripts" / (stem + ".prosody.json")).read_text())
        needed = [w for w in tx.words if any(c.isalpha() for c in w.word)
                  and not any(c.isdigit() for c in w.word)]
        keys = {round(w["t0"] * 1000) for w in alignment["words"] if w.get("start") is not None}
        ratio = sum(round(w.t0 * 1000) in keys for w in needed) / max(1, len(needed))
        report["alignment_coverage"] = round(ratio, 4)
        if (ratio < 0.9 or alignment.get("failed_chunks")
                or alignment["source_sha256"] != bound.source_sha256
                or prosody["source_sha256"] != bound.source_sha256
                or prosody["align_transcript"] != alignment["transcript"]):
            raise RuntimeError("Generated phrase alignment/prosody gate failed.")
        report["candidate_count"] = (len(local_pipeline.result(ledger, bound).candidates)
                                     if job.status == "success" else 0)
    report["actual_inference"] = True
    report["status"] = "generated_models_pass"
    # This proves runtime on a short TTS fixture, not real video quality,
    # production readiness, or a full browser/render acceptance.


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-dir", type=Path,
                        default=Path(os.environ.get("AUTOREELS_LOCAL_MODEL_DIR", str(DEFAULT_MODEL))))
    parser.add_argument("--language", choices=("ru", "en"), default="ru")
    parser.add_argument("--voice")
    parser.add_argument("--run", action="store_true",
                        help="run actual installed models on generated speech; disconnect network first")
    args = parser.parse_args()
    os.umask(0o077)
    model = args.model_dir.expanduser()
    report = inspect(model, args.language, args.voice)
    if report["blockers"] or not args.run:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 1 if report["blockers"] else 0
    session = Path(tempfile.mkdtemp(prefix="autoreels-model-preflight-")).resolve()
    if session.is_relative_to(REPO):
        raise SystemExit("Temporary directory must be outside repository.")
    report["session"] = str(session)
    print("Generated model test, report:", session / "report.json", flush=True)
    stop = threading.Event()
    previous = {}
    for sig in (signal.SIGINT, signal.SIGTERM):
        previous[sig] = signal.signal(sig, lambda *_: stop.set())
    try:
        exercise(report, model, session, stop)
    except Exception as exc:
        report["status"] = "blocked"
        report["blockers"].append(f"{type(exc).__name__}: {exc}")
    finally:
        for sig, old in previous.items():
            signal.signal(sig, old)
        raw = json.dumps(report, ensure_ascii=False, indent=2)
        (session / "report.json").write_text(raw + "\n", encoding="utf-8")
        print(raw)
    return 0 if report["status"] == "generated_models_pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
