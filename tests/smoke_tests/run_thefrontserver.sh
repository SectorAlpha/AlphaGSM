#!/usr/bin/env bash
set -Eeuo pipefail
set -x

_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(git rev-parse --show-toplevel 2>/dev/null || (cd "$_SCRIPT_DIR/../.." && pwd))"
PYTHON_BIN="${PYTHON_BIN:-python3}"
ALPHAGSM_SCRIPT="$REPO_ROOT/alphagsm"

START_TIMEOUT_SECONDS="${START_TIMEOUT_SECONDS:-300}"
STOP_TIMEOUT_SECONDS="${STOP_TIMEOUT_SECONDS:-90}"
SERVER_NAME="${SERVER_NAME:-itthefrontse}"
SERVER_STARTED=0

require_cmd() {
  command -v "$1" >/dev/null 2>&1 || {
    echo "Required command not found: $1" >&2
    exit 1
  }
}

run_alphagsm() {
  echo
  echo "=== alphagsm $* ==="
  ALPHAGSM_CONFIG_LOCATION="$CONFIG_PATH" PYTHONPATH="$REPO_ROOT/src" "$PYTHON_BIN" "$ALPHAGSM_SCRIPT" "$@"
}

# shellcheck source=smoke_tests/steamcmd_helpers.sh
source "$REPO_ROOT/tests/smoke_tests/steamcmd_helpers.sh"


cleanup() {
  local result=$?
  set +e
  if [[ "$result" -ne 0 && "$result" -ne 77 && -n "${INSTALL_DIR:-}" ]]; then
    local binary="$INSTALL_DIR/ProjectWar/Binaries/Linux/TheFrontServer"
    local manifest="$INSTALL_DIR/steamapps/appmanifest_2334200.acf"
    awk '/^model name[[:space:]]*:/{print "[diagnostic] " substr($0, 1, 160); exit}' /proc/cpuinfo >&2
    if [[ -f "$binary" && "$(realpath -- "$binary")" == "$INSTALL_DIR/"* ]]; then
      sha256sum -- "$binary" >&2
    fi
    if [[ -f "$manifest" && "$(realpath -- "$manifest")" == "$INSTALL_DIR/"* ]]; then
      head -c 65536 -- "$manifest" | awk '$1 == "\"buildid\"" && $2 ~ /^"[0-9]+"$/ {print "[diagnostic] Steam 2334200 build", $2; exit}' >&2
    fi
  fi
  if [[ "${SERVER_STARTED:-0}" == "1" ]] && [[ -n "${CONFIG_PATH:-}" && -f "${CONFIG_PATH:-}" ]]; then
    ALPHAGSM_CONFIG_LOCATION="$CONFIG_PATH" PYTHONPATH="$REPO_ROOT/src" "$PYTHON_BIN" "$ALPHAGSM_SCRIPT" "$SERVER_NAME" stop
  fi
}

trap cleanup EXIT

require_cmd "$PYTHON_BIN"
require_cmd screen

WORK_DIR="$(mktemp -d)"
HOME_DIR="$WORK_DIR/alphagsm-home"
INSTALL_DIR="$WORK_DIR/thefrontserver-server"
CONFIG_PATH="$WORK_DIR/alphagsm-thefrontserver.conf"
LOG_PATH="$HOME_DIR/logs/AlphaGSM-thefrontse-IT#$SERVER_NAME.log"

mkdir -p "$HOME_DIR"

PORT="$(pick_free_port)" 

cat > "$CONFIG_PATH" <<EOF
[core]
alphagsm_path = $HOME_DIR
userconf = $HOME_DIR

[downloader]
db_path = $HOME_DIR/downloads/downloads.txt
target_path = $HOME_DIR/downloads/downloads

[server]
datapath = $HOME_DIR/conf

[screen]
screenlog_path = $HOME_DIR/logs
sessiontag = AlphaGSM-thefrontse-IT#
keeplogs = 1
EOF

echo "Using install dir: $INSTALL_DIR"
echo "Using port: $PORT"

run_create_or_skip_disabled "$SERVER_NAME" create thefrontserver
run_setup_or_skip_steamcmd "$SERVER_NAME" setup -n "$PORT" "$INSTALL_DIR"

run_alphagsm "$SERVER_NAME" start
SERVER_STARTED=1
deadline=$((SECONDS + START_TIMEOUT_SECONDS))
query_port="$("$PYTHON_BIN" -c 'import json, sys; print(int(json.load(sys.stdin)["queryport"]))' < "$HOME_DIR/conf/$SERVER_NAME.json")"
wait_for_ready "$LOG_PATH" "$START_TIMEOUT_SECONDS"
wait_for_info_protocol "$SERVER_NAME" a2s "$((deadline - SECONDS))" "$query_port" ProjectWar
run_alphagsm "$SERVER_NAME" status
run_stop_or_skip "$SERVER_NAME"
SERVER_STARTED=0

run_alphagsm "$SERVER_NAME" status
