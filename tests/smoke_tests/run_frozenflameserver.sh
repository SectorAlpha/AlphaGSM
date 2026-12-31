#!/usr/bin/env bash
set -Eeuo pipefail
set -x

_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(git rev-parse --show-toplevel 2>/dev/null || (cd "$_SCRIPT_DIR/../.." && pwd))"
PYTHON_BIN="${PYTHON_BIN:-python3}"
ALPHAGSM_SCRIPT="$REPO_ROOT/alphagsm"

START_TIMEOUT_SECONDS="${START_TIMEOUT_SECONDS:-300}"
STOP_TIMEOUT_SECONDS="${STOP_TIMEOUT_SECONDS:-90}"
SERVER_NAME="${SERVER_NAME:-itfrozenflam}"
SERVER_STARTED=0
SDK_TRIAL_ACTIVE=0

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

# shellcheck source=tests/smoke_tests/steamcmd_helpers.sh
source "$REPO_ROOT/tests/smoke_tests/steamcmd_helpers.sh"


run_sdk_trial() {
  ALPHAGSM_CONFIG_LOCATION="$CONFIG_PATH" PYTHONPATH="$REPO_ROOT/src" \
    "$PYTHON_BIN" "$REPO_ROOT/tests/smoke_tests/frozenflame_sdk_trial.py" "$1" "$INSTALL_DIR"
}

cleanup() {
  local smoke_status=$?
  set +e
  if [[ "${SERVER_STARTED:-0}" == "1" ]] && [[ -n "${CONFIG_PATH:-}" && -f "${CONFIG_PATH:-}" ]]; then
    ALPHAGSM_CONFIG_LOCATION="$CONFIG_PATH" PYTHONPATH="$REPO_ROOT/src" "$PYTHON_BIN" "$ALPHAGSM_SCRIPT" "$SERVER_NAME" stop
  fi
  if [[ "${SDK_TRIAL_ACTIVE:-0}" == "1" ]]; then
    if ! run_sdk_trial restore; then
      echo '[diagnostic] CI SDK rollback refused or failed; retain the disposable install and inspect its trial state' >&2
      [[ "$smoke_status" != "0" ]] || smoke_status=1
    fi
  fi
  exit "$smoke_status"
}

trap cleanup EXIT

require_cmd "$PYTHON_BIN"
require_cmd screen

WORK_DIR="$(mktemp -d)"
HOME_DIR="$WORK_DIR/alphagsm-home"
INSTALL_DIR="$WORK_DIR/frozenflameserver-server"
CONFIG_PATH="$WORK_DIR/alphagsm-frozenflameserver.conf"
LOG_PATH="$HOME_DIR/logs/AlphaGSM-frozenflam-IT#$SERVER_NAME.log"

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
sessiontag = AlphaGSM-frozenflam-IT#
keeplogs = 1
EOF

echo "Using install dir: $INSTALL_DIR"
echo "Using port: $PORT"

run_create_or_skip_disabled "$SERVER_NAME" create frozenflameserver
run_setup_or_skip_steamcmd "$SERVER_NAME" setup -n "$PORT" "$INSTALL_DIR"

if [[ -n "${ALPHAGSM_FROZENFLAME_SDK_TRIAL:-}" ]]; then
  SDK_TRIAL_ACTIVE=1
  run_sdk_trial apply
fi

if [[ "${ALPHAGSM_FROZENFLAME_SAVE_TRIAL:-}" == "1" ]]; then
  echo '[diagnostic] Save headers before AlphaGSM start'
  "$PYTHON_BIN" "$REPO_ROOT/tests/smoke_tests/frozenflame_stack_probe.py" --save-metadata "$INSTALL_DIR" >&2 || true
fi
run_alphagsm "$SERVER_NAME" start
SERVER_STARTED=1
if ! wait_for_ready "$LOG_PATH" "$START_TIMEOUT_SECONDS"; then
  "$PYTHON_BIN" "$REPO_ROOT/tests/smoke_tests/frozenflameserver_diagnostics.py" \
    "$REPO_ROOT" "$SERVER_NAME" "$CONFIG_PATH" "$INSTALL_DIR" --passive-game-greeting --native-profile >&2 || true
  if [[ "${ALPHAGSM_FROZENFLAME_SAVE_TRIAL:-}" == "1" ]]; then
    echo '[diagnostic] Save headers after failed readiness'
    "$PYTHON_BIN" "$REPO_ROOT/tests/smoke_tests/frozenflame_stack_probe.py" --save-metadata "$INSTALL_DIR" >&2 || true
  fi
  if [[ "${ALPHAGSM_FROZENFLAME_STACK_TRIAL:-}" == "1" ]]; then
    sudo -n --preserve-env=GITHUB_ACTIONS /usr/bin/python3 \
      "$REPO_ROOT/tests/smoke_tests/frozenflame_stack_probe.py" "$INSTALL_DIR" >&2 || true
  fi
  exit 1
fi
if [[ "${SDK_TRIAL_ACTIVE:-0}" == "1" ]]; then
  "$PYTHON_BIN" "$REPO_ROOT/tests/smoke_tests/frozenflameserver_diagnostics.py" \
    "$REPO_ROOT" "$SERVER_NAME" "$CONFIG_PATH" "$INSTALL_DIR" >&2 || true
fi
run_alphagsm "$SERVER_NAME" status
run_stop_or_skip "$SERVER_NAME"
SERVER_STARTED=0

run_alphagsm "$SERVER_NAME" status

