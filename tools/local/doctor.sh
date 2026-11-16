#!/usr/bin/env bash
set -euo pipefail

# Read-only check of what this checkout still needs to run on a workstation.
# See docs/local-runtime.md.

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PYTHON_BIN="${KORSTOCKSCAN_PYTHON_BIN:-$PROJECT_DIR/.venv/bin/python}"

cd "$PROJECT_DIR"
exec env PYTHONPATH="$PROJECT_DIR" "$PYTHON_BIN" \
  -m src.engine.infrastructure.local_doctor "$@"
