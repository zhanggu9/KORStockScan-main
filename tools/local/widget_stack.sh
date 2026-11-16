#!/usr/bin/env bash
set -euo pipefail

# Run the widget stack (web API + read-only collectors) without nginx,
# gunicorn, or systemd.  Usage: widget_stack.sh start|stop|status|run [options]
# See docs/local-runtime.md.

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PYTHON_BIN="${KORSTOCKSCAN_PYTHON_BIN:-$PROJECT_DIR/.venv/bin/python}"

cd "$PROJECT_DIR"
exec env PYTHONPATH="$PROJECT_DIR" "$PYTHON_BIN" \
  -m src.engine.infrastructure.local_widget_stack "$@"
