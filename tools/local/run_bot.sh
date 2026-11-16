#!/usr/bin/env bash
set -euo pipefail

# Start the main bot on a workstation.
#
# This is the standard supervisor (src/run_bot.sh) with the local runtime
# profile selected.  The profile only removes dependencies on AWS-side
# infrastructure (Bedrock-only AI routes, the server's cron/systemd audit);
# every trading rule, guard, and threshold handoff is unchanged.
# See docs/local-runtime.md.

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"

export KORSTOCKSCAN_RUNTIME_PROFILE=local
cd "$PROJECT_DIR/src"
exec ./run_bot.sh "$@"
