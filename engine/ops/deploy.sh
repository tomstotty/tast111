#!/usr/bin/env sh
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)

if [ -n "${GO_FACTORY_PYTHON:-}" ]; then
  PYTHON_BIN=$GO_FACTORY_PYTHON
elif command -v python3 >/dev/null 2>&1; then
  PYTHON_BIN=python3
elif command -v python >/dev/null 2>&1; then
  PYTHON_BIN=python
else
  echo "找不到 Python 3；请设置 GO_FACTORY_PYTHON。" >&2
  exit 127
fi

exec "$PYTHON_BIN" "$SCRIPT_DIR/deploy.py" "$@"
