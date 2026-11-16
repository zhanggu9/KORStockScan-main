# shellcheck shell=bash
# Shared by the systemd installers.  Source it; do not execute it.
#
# deploy/systemd is written for the server layout (/home/ubuntu/KORStockScan,
# service account ubuntu).  On that layout this helper returns the source
# directory untouched.  On any other checkout it renders path/account-rewritten
# copies into a temp directory so the same installer works on a workstation.
# It never enables, adds, or edits a unit beyond that rewrite.

KORSTOCKSCAN_CANONICAL_PROJECT_DIR="/home/ubuntu/KORStockScan"
KORSTOCKSCAN_CANONICAL_SERVICE_USER="ubuntu"

# The account the installed services run as.  Only the path is rewritten by
# default: several live machines pin the ubuntu account as a credential
# contract (same procfs credentials as bot_main.py), so another account must be
# an explicit operator choice, never something inferred from the sudo caller.
korstockscan_service_user() {
  printf '%s\n' "${KORSTOCKSCAN_SERVICE_USER:-$KORSTOCKSCAN_CANONICAL_SERVICE_USER}"
}

# korstockscan_prepare_systemd_dir PROJECT_DIR SOURCE_DIR UNIT...
# Prints the directory the caller must install the listed units from.
korstockscan_prepare_systemd_dir() {
  local project_dir="$1"
  local source_dir="$2"
  shift 2
  local service_user render_dir
  service_user="$(korstockscan_service_user)"

  if [[ "$project_dir" == "$KORSTOCKSCAN_CANONICAL_PROJECT_DIR" \
    && "$service_user" == "$KORSTOCKSCAN_CANONICAL_SERVICE_USER" ]]; then
    printf '%s\n' "$source_dir"
    return 0
  fi

  render_dir="$(/usr/bin/mktemp -d)"
  if ! PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$project_dir" \
    "$project_dir/.venv/bin/python" -m src.engine.infrastructure.systemd_units \
    render \
    --project-dir "$project_dir" \
    --user "$service_user" \
    --output-dir "$render_dir" \
    "$@" >&2; then
    /bin/rm -rf "$render_dir"
    echo "failed to render systemd units for project_dir=$project_dir user=$service_user" >&2
    return 1
  fi
  echo "rendered systemd units for project_dir=$project_dir user=$service_user" >&2
  printf '%s\n' "$render_dir"
}
