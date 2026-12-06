#!/bin/bash
# Local synthetic demo only; never use the owner workspace.
set -euo pipefail
umask 077
cd "$(dirname "$0")"
if [[ ! -x .venv/bin/python || ! -f ui/dist/index.html ]]; then
  echo "Сначала установите зависимости и соберите интерфейс."
  exit 1
fi
if /usr/sbin/lsof -nP -iTCP:8766 -sTCP:LISTEN >/dev/null 2>&1; then
  echo "Порт 8766 занят. Остановите прежний тестовый сервер."
  exit 1
fi
demo=$(mktemp -d "${TMPDIR:-/tmp}/autoreels-demo.XXXXXXXX")
echo "Изолированные тестовые данные: $demo"
echo "Редактор: http://127.0.0.1:8766/#/editor"
exec .venv/bin/python -m autoreels.orchestr --root "$demo" --port 8766 --synthetic-editor --synthetic-jobs
