#!/bin/bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

if [ -z "${VENV_PY:-}" ]; then
  for CANDIDATE in "$ROOT_DIR/.venv2/bin/python" "$ROOT_DIR/venv/bin/python" "$ROOT_DIR/.venv/bin/python"; do
    if [ -x "$CANDIDATE" ]; then
      VENV_PY="$CANDIDATE"
      break
    fi
  done
fi

VENV_PY="${VENV_PY:-python}"

ARGS=("--daily" "--action-daily")
if [ "$#" -gt 1 ]; then
  echo "用法: weather_sync.sh [YYYY-MM-DD]" >&2
  exit 2
elif [ "$#" -eq 1 ]; then
  # 只有省略参数才使用今天，显式空值交给 Python 入口一并校验。
  ARGS+=("--date" "$1")
fi

cd "$ROOT_DIR"
export PYTHONPATH="$ROOT_DIR${PYTHONPATH:+:$PYTHONPATH}"

exec "$VENV_PY" -m services.pipelines.sync_weather_data "${ARGS[@]}"
