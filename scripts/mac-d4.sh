#!/bin/bash
# D4 candidate: isolated Mac model diagnostic, never a production launcher.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
mode="${1:---check}"
if [[ $# -gt 1 ]]; then echo "Usage: bash scripts/mac-d4.sh [--check|--prepare|--run]"; exit 2; fi
case "$mode" in --check|--prepare|--run) ;; *) echo "Unknown mode"; exit 2;; esac
if [[ "$(uname -s)" != Darwin || "$(uname -m)" != arm64 ]]; then
  echo "STOP: native Apple Silicon macOS required for Torch 2.8.0 profile. No fallback."
  exit 1
fi
if [[ -n "${PYTHONPATH+x}${PYTHONHOME+x}" ]]; then
  echo "STOP: remove ambient Python overrides before using this diagnostic."
  exit 1
fi
if [[ "$mode" == --prepare ]]; then
  # Explicit dependency download only; no model downloads or global installations.
  # Run exclusively in a dedicated clean checkout, not the existing working repository.
  if [[ -e .venv || -L .venv || -e ui/node_modules || -L ui/node_modules || -e ui/dist || -L ui/dist ]]; then
    echo "STOP: existing or interrupted build retained. Use a new dedicated checkout; nothing is deleted."
    exit 1
  fi
  python_bin="$(command -v python3 || true)"
  if [[ -z "$python_bin" ]]; then echo "STOP: install native CPython 3.11–3.13 separately."; exit 1; fi
  "$python_bin" -I -c 'import sys,platform; sys.exit(0 if sys.implementation.name=="cpython" and (3,11)<=sys.version_info[:2]<=(3,13) and platform.machine()=="arm64" else "STOP: unsupported Python")'
  for tool in ffmpeg ffprobe fc-match openssl say node npm; do
    command -v "$tool" >/dev/null || { echo "STOP: missing $tool"; exit 1; }
  done
  "$python_bin" -I -c 'import shutil,sys; sys.exit(0 if shutil.disk_usage(".").free >= 12*1024**3 else "STOP: at least 12 GiB free in the dedicated checkout required")'
  if ! ffmpeg -hide_banner -filters 2>/dev/null | awk '$2=="ass" {found=1} END {exit !found}'; then
    echo "STOP: FFmpeg libass filter required."
    exit 1
  fi
  for weight in regular bold; do
    if ! fc-match -f '%{family}\n' "DejaVu Sans:weight=$weight" | grep -Eq '(^|,)[[:space:]]*DejaVu Sans[[:space:]]*(,|$)'; then
      echo "STOP: DejaVu Sans ($weight) missing."
      exit 1
    fi
  done
  "$python_bin" -I -m venv .venv
  .venv/bin/python -I -m pip --isolated install -e '.[dev,nlp,align,faster-whisper]' -r ui/requirements.txt
  .venv/bin/python -I -m pip --isolated check
  (cd ui && npm ci && npm run build)
  mode=--check
fi
if [[ ! -x .venv/bin/python ]]; then echo "STOP: dedicated environment missing; use --prepare in a fresh checkout."; exit 1; fi
if [[ "$mode" == --run ]]; then
  echo "Generated speech only. Run with network disconnected; no owner media."
  export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
  exec .venv/bin/python tests/ui/mac_model_preflight.py --run
fi
exec .venv/bin/python tests/ui/mac_model_preflight.py
