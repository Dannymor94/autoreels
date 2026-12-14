#!/bin/bash
# Explicit generated synthetic single-clip acceptance only.
set -euo pipefail
umask 077
cd "$(dirname "$0")"
if [[ ! -x .venv/bin/python || ! -f ui/dist/index.html ]]; then
  echo "Сначала установите зависимости и соберите интерфейс."
  exit 1
fi
if ! .venv/bin/python -c 'import pytest, uvicorn' >/dev/null 2>&1; then
  echo "Для синтетического пилота нужны dev-зависимости."
  exit 1
fi
exec .venv/bin/python tests/ui/local_registered_pilot.py --autocut
