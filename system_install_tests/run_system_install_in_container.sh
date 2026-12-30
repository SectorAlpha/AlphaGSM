#!/usr/bin/env bash

set -Eeuo pipefail
set -x

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONTAINER_IMAGE="${CONTAINER_IMAGE:-ubuntu:24.04}"

docker run --rm \
  -v "$REPO_ROOT:/src:ro" \
  "$CONTAINER_IMAGE" \
  /bin/bash -lc '
set -Eeuo pipefail
export DEBIAN_FRONTEND=noninteractive

apt-get update
apt-get install -y python3 python3-pip python3-venv sudo git

# The installer reads the tree from a writable copy. A read-only mount keeps
# the test from changing the checkout.
mkdir -p /tmp/src
tar -C /src -cf - . | tar -C /tmp/src -xf -

python3 -m pip install --break-system-packages -r /tmp/src/requirements-runtime.txt

useradd --create-home checkoutowner
useradd --create-home gsmoperator
chown -R checkoutowner:checkoutowner /tmp/src
cd /tmp/src
mkdir -p docs/superpowers
printf "private fixture\n" > docs/superpowers/private-install-marker.txt
printf "private fixture\n" > .env
bash ./scripts/install-system-wide.sh

test -f /etc/alphagsm.conf
grep -q "^user = alphagsm$" /etc/alphagsm.conf
grep -q "^db_path = /home/alphagsm/downloads/downloads.txt$" /etc/alphagsm.conf
grep -q "^target_path = /home/alphagsm/downloads/downloads$" /etc/alphagsm.conf
test -d /home/alphagsm/gitlive
test -d /home/alphagsm/downloads/downloads
test -d /usr/local/lib/alphagsm
test -f /usr/local/lib/alphagsm/alphagsm
test -f /usr/local/lib/alphagsm/alphagsm-downloads
test -L /usr/local/bin/alphagsm
test "$(readlink -f /usr/local/bin/alphagsm)" = "/usr/local/lib/alphagsm/alphagsm"
test ! -e /usr/local/lib/alphagsm/.git
test -f /etc/sudoers.d/gameservers
grep -Fx "%alphagsm ALL = (alphagsm) NOPASSWD:/usr/local/lib/alphagsm/alphagsm-downloads" /etc/sudoers.d/gameservers
visudo -cf /etc/sudoers.d/gameservers
test "$(stat -c %U /home/alphagsm/downloads)" = alphagsm

# The service user must own the index before the gsmoperator first reads it.
usermod -aG alphagsm gsmoperator
printf "system-install fixture\n" > /tmp/install-payload.txt
runuser -u gsmoperator -- python3 /tmp/src/system_install_tests/check_gsmoperator_download.py > /tmp/download-before
cp /home/alphagsm/downloads/downloads.txt /tmp/index-before
test "$(stat -c %U /home/alphagsm/downloads/downloads.txt)" = alphagsm
test -z "$(find /usr/local/lib/alphagsm -not -user root -print -quit)"
test ! -e /usr/local/lib/alphagsm/.env
test ! -e /usr/local/lib/alphagsm/docs/superpowers/private-install-marker.txt
chmod 0700 /home/alphagsm
printf "\n# install-test-marker\n" >> /etc/alphagsm.conf
bash ./scripts/install-system-wide.sh
grep -q "install-test-marker" /etc/alphagsm.conf
cmp /home/alphagsm/downloads/downloads.txt /tmp/index-before
runuser -u gsmoperator -- python3 /tmp/src/system_install_tests/check_gsmoperator_download.py > /tmp/download-after
cmp /tmp/download-before /tmp/download-after

python3 /usr/local/bin/alphagsm --help >/tmp/alphagsm-help.txt
test -s /tmp/alphagsm-help.txt

# The same symlink launcher must work for one ordinary account, preserving config.
runuser -u gsmoperator -- bash /tmp/src/scripts/install-local-user.sh
LOCAL_ROOT=/home/gsmoperator/.local/lib/alphagsm
test ! -e "$LOCAL_ROOT/.git"
test ! -e "$LOCAL_ROOT/.env"
test ! -e "$LOCAL_ROOT/docs/superpowers/private-install-marker.txt"
printf "\n# local-config-marker\n" >> "$LOCAL_ROOT/alphagsm.conf"
runuser -u gsmoperator -- bash /tmp/src/scripts/install-local-user.sh
grep -q "local-config-marker" "$LOCAL_ROOT/alphagsm.conf"
runuser -u gsmoperator -- /home/gsmoperator/.local/bin/alphagsm --help >/tmp/local-help.txt
test -s /tmp/local-help.txt

# A service account can modify its home between installs. Root must not follow
# index or parent symlinks into files/directories that account cannot access.
link_failures=0
printf "root-only sentinel\n" >/root/install-index-sentinel
chmod 0600 /root/install-index-sentinel
cp /root/install-index-sentinel /tmp/install-index-sentinel-before
mv /home/alphagsm/downloads/downloads.txt /home/alphagsm/downloads/downloads.txt.saved
runuser -u alphagsm -- ln -s /root/install-index-sentinel /home/alphagsm/downloads/downloads.txt
if bash ./scripts/install-system-wide.sh; then
  echo "FAIL: installer accepted a symlinked download index" >&2
  link_failures=$((link_failures + 1))
fi
if [[ "$(stat -c %a:%U:%G /root/install-index-sentinel)" != "600:root:root" ]] || ! cmp /root/install-index-sentinel /tmp/install-index-sentinel-before; then
  echo "FAIL: installer mutated the root-only index sentinel" >&2
  link_failures=$((link_failures + 1))
fi
rm /home/alphagsm/downloads/downloads.txt
mv /home/alphagsm/downloads/downloads.txt.saved /home/alphagsm/downloads/downloads.txt

mkdir /root/install-parent-sentinel
chmod 0700 /root/install-parent-sentinel
mv /home/alphagsm/downloads /home/alphagsm/downloads.saved
runuser -u alphagsm -- ln -s /root/install-parent-sentinel /home/alphagsm/downloads
if bash ./scripts/install-system-wide.sh; then
  echo "FAIL: installer accepted a symlinked download parent" >&2
  link_failures=$((link_failures + 1))
fi
if [[ "$(stat -c %a:%U:%G /root/install-parent-sentinel)" != "700:root:root" ]] || [[ -n "$(find /root/install-parent-sentinel -mindepth 1 -print -quit)" ]]; then
  echo "FAIL: installer mutated the root-only parent sentinel" >&2
  link_failures=$((link_failures + 1))
fi
rm /home/alphagsm/downloads
mv /home/alphagsm/downloads.saved /home/alphagsm/downloads
test "$link_failures" -eq 0

'
