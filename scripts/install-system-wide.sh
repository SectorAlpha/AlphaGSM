#!/usr/bin/env bash

# Copy AlphaGSM under /usr/local and point it at /etc/alphagsm.conf.
# Code installed under /usr uses that system file. Each operator's servers
# stay in that operator's home. The download cache is shared.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
INSTALL_ROOT="${INSTALL_ROOT:-/usr/local/lib/alphagsm}"
BIN_DIR="${BIN_DIR:-/usr/local/bin}"
CONFIG_PATH="/etc/alphagsm.conf"
SUDOERS_PATH="${SUDOERS_PATH:-/etc/sudoers.d/gameservers}"
ALPHAGSM_USER="${ALPHAGSM_USER:-alphagsm}"
INSTALL_ROOT="$(realpath -m -- "$INSTALL_ROOT")"
BIN_DIR="$(realpath -m -- "$BIN_DIR")"

case "$INSTALL_ROOT" in
  /usr/*) ;;
  *)
    echo "The system source install must be under /usr to read /etc/alphagsm.conf." >&2
    exit 1
    ;;
esac

if [[ "$ALPHAGSM_USER" == root ]]; then
  echo "The shared downloader must use an unprivileged account." >&2
  exit 1
fi

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
  echo "This installer must be run as root." >&2
  exit 1
fi

if ! command -v visudo >/dev/null 2>&1; then
  echo "visudo is required to validate the downloader sudoers rule." >&2
  exit 1
fi

if ! command -v runuser >/dev/null 2>&1; then
  echo "runuser is required to initialize the shared cache without root privileges." >&2
  exit 1
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "python3 is required to write /etc/alphagsm.conf." >&2
  exit 1
fi

case "$INSTALL_ROOT" in
  "$REPO_ROOT"|"$REPO_ROOT"/*)
    echo "INSTALL_ROOT must be outside the repository: $INSTALL_ROOT" >&2
    exit 1
    ;;
esac

if [[ ! -f "$REPO_ROOT/alphagsm.conf-template" ]]; then
  echo "Missing $REPO_ROOT/alphagsm.conf-template" >&2
  exit 1
fi

if ! id "$ALPHAGSM_USER" >/dev/null 2>&1; then
  useradd --system --create-home --home-dir "/home/$ALPHAGSM_USER" --shell /usr/sbin/nologin "$ALPHAGSM_USER"
fi

ALPHAGSM_HOME="$(getent passwd "$ALPHAGSM_USER" | cut -d: -f6)"
ALPHAGSM_GROUP="$(id -gn "$ALPHAGSM_USER")"
if [[ "$(id -u "$ALPHAGSM_USER")" -eq 0 ]]; then
  echo "The shared downloader must not have UID 0." >&2
  exit 1
fi
if [[ -z "$ALPHAGSM_HOME" || "$ALPHAGSM_HOME" == "/" ]]; then
  echo "Refusing empty or root home for $ALPHAGSM_USER" >&2
  exit 1
fi

# Never perform privileged writes inside the service account's writable home.
# Pin each directory and the index with no-follow descriptors, then change only
# those service-owned objects. A concurrent rename cannot redirect these writes.
runuser -u "$ALPHAGSM_USER" -- python3 -I - "$ALPHAGSM_HOME" <<'PY_CACHE'
import contextlib
import os
import stat
import sys

uid = os.getuid()
os.umask(0o022)
directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

with contextlib.ExitStack() as handles:
    def owned_descriptor(path, flags, *, parent=None, mode=0o755):
        descriptor = os.open(path, flags, mode, dir_fd=parent)
        handles.callback(os.close, descriptor)
        metadata = os.fstat(descriptor)
        if metadata.st_uid != uid:
            raise SystemExit("Shared cache objects must belong to the downloader account")
        return descriptor

    def directory(name, parent):
        try:
            os.mkdir(name, mode=0o755, dir_fd=parent)
        except FileExistsError:
            pass
        return owned_descriptor(name, directory_flags, parent=parent)

    home = owned_descriptor(sys.argv[1], directory_flags)
    directory("gitlive", home)
    cache = directory("downloads", home)
    directory("downloads", cache)
    index = owned_descriptor(
        "downloads.txt", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
        parent=cache, mode=0o644,
    )
    metadata = os.fstat(index)
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
        raise SystemExit("Shared cache index must be a regular file without hard links")
    os.fchmod(home, stat.S_IMODE(os.fstat(home).st_mode) | 0o011)
    os.fchmod(cache, 0o755)
    os.fchmod(index, 0o644)
PY_CACHE

mkdir -p "$INSTALL_ROOT" "$BIN_DIR"

tar -C "$REPO_ROOT" \
  --exclude-vcs \
  --exclude-vcs-ignores \
  --exclude=.codex \
  --exclude=.agents \
  --exclude=.env \
  --exclude='*.secrets.json' \
  --exclude=docs/superpowers \
  --exclude=alphagsm.conf \
  --exclude=env \
  --exclude=.venv \
  --exclude=__pycache__ \
  -cf - . | tar -C "$INSTALL_ROOT" --no-same-owner -xf -
chown -R root:root "$INSTALL_ROOT"

if [[ ! -f "$CONFIG_PATH" ]]; then
  cp "$INSTALL_ROOT/alphagsm.conf-template" "$CONFIG_PATH"
  CONFIG_PATH="$CONFIG_PATH" ALPHAGSM_USER="$ALPHAGSM_USER" ALPHAGSM_HOME="$ALPHAGSM_HOME" \
    python3 - <<'PY'
import os
from pathlib import Path

path = Path(os.environ["CONFIG_PATH"])
user = os.environ["ALPHAGSM_USER"]
home = os.environ["ALPHAGSM_HOME"]
text = path.read_text(encoding="utf-8")
header = "[downloader]\n"
start = text.find(header)
if start < 0:
    raise SystemExit("alphagsm.conf has no [downloader] section")
body_start = start + len(header)
rest = text[body_start:]
end = rest.find("\n[")
body = rest if end < 0 else rest[:end]
if any(line.startswith("user ") or line.startswith("user=") for line in body.splitlines()):
    raise SystemExit(0)
block = (
    f"user = {user}\n"
    f"db_path = {home}/downloads/downloads.txt\n"
    f"target_path = {home}/downloads/downloads\n"
)
path.write_text(text[:body_start] + block + text[body_start:], encoding="utf-8")
PY
fi

ln -sfn "$INSTALL_ROOT/alphagsm" "$BIN_DIR/alphagsm"

SUDOERS_TEMP="$(mktemp "${SUDOERS_PATH}.tmp.XXXXXX")"
trap 'rm -f -- "$SUDOERS_TEMP"' EXIT
cat >"$SUDOERS_TEMP" <<EOF
%$ALPHAGSM_GROUP ALL = ($ALPHAGSM_USER) NOPASSWD:$INSTALL_ROOT/alphagsm-downloads
EOF
chmod 0440 "$SUDOERS_TEMP"
visudo -cf "$SUDOERS_TEMP"
mv -f -- "$SUDOERS_TEMP" "$SUDOERS_PATH"
trap - EXIT

cat <<EOF
AlphaGSM system-wide install complete.

System config:
  $CONFIG_PATH

Shared download account:
  $ALPHAGSM_USER ($ALPHAGSM_HOME)

Shared download cache:
  $ALPHAGSM_HOME/downloads/downloads.txt
  $ALPHAGSM_HOME/downloads/downloads

Operator checkout directory, unused by the running command:
  $ALPHAGSM_HOME/gitlive

Code install root:
  $INSTALL_ROOT

Shared command:
  $BIN_DIR/alphagsm

Sudoers file:
  $SUDOERS_PATH

Add each operator to the $ALPHAGSM_GROUP group so shared downloads do not prompt:
  usermod -aG $ALPHAGSM_GROUP USER
EOF
