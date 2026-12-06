#!/usr/bin/env bash
set -euo pipefail

# Required binary acceptance runs for PR, release and other reusable-workflow
# callers. This marker is not permission to clean a local or self-hosted host.
if [[ "${GITHUB_ACTIONS:-}" != true || "${RUNNER_ENVIRONMENT:-}" != github-hosted \
   || "${RUNNER_OS:-}" != Linux || "${RUNNER_ARCH:-}" != X64 \
   || "${ALPHAGSM_BINARY_TF2_CI:-}" != 1 ]]; then
  echo 'Binary TF2 preparation requires explicitly marked GitHub-hosted Linux x64 CI.' >&2
  exit 1
fi

mode="${1:-}"
if [[ "$mode" != prepare && "$mode" != check ]]; then
  echo 'Usage: prepare_tf2_binary_ci.sh prepare|check' >&2
  exit 1
fi
source /etc/os-release
if [[ "${ID:-}" != ubuntu || "${VERSION_ID:-}" != 22.04 || "$(uname -m)" != x86_64 ]]; then
  echo 'Binary TF2 preparation is limited to the pinned Ubuntu 22.04 x64 runner image.' >&2
  exit 1
fi

runner_temporary="$(realpath -e -- "$RUNNER_TEMP")"
workspace="$(realpath -e -- "$GITHUB_WORKSPACE")"
report="$(realpath -m -- "$ALPHAGSM_TF2_STORAGE_REPORT")"
if [[ "$report" != "$workspace/binary-tf2-storage.json" ]]; then
  echo 'The storage report must use the fixed binary CI evidence path.' >&2
  exit 1
fi

record_storage() {
  TF2_STORAGE_PHASE="$1" TF2_STORAGE_ROOT="$runner_temporary" python3 - <<'PYTHON'
import json
import os
from pathlib import Path
import shutil

path = Path(os.environ["ALPHAGSM_TF2_STORAGE_REPORT"])
report = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"measurements": []}
space = shutil.disk_usage(os.environ["TF2_STORAGE_ROOT"])
minimum = 40 * 1024**3
phase = os.environ["TF2_STORAGE_PHASE"]
report["minimumFreeBytes"] = minimum
report["measurements"].append({"phase": phase, "freeBytes": space.free, "totalBytes": space.total})
path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
print(f"{phase}: {space.free / 1024**3:.2f} GiB free", flush=True)
if phase == "before-real-tf2" and space.free < minimum:
    raise SystemExit("The hosted runner has less than 40 GiB free after allowed cleanup. No TF2 download was started.")
PYTHON
}

if [[ "$mode" == prepare ]]; then
  record_storage before-allowed-cleanup
  # Fixed preinstalled toolchains unused by this downloaded-binary/screen job.
  # Never expand this list to homes, the checkout, OS libraries or Docker data.
  for toolchain in /usr/local/lib/android /usr/share/dotnet /opt/ghc /usr/local/.ghcup /opt/hostedtoolcache/CodeQL; do
    if [[ -e "$toolchain" || -L "$toolchain" ]]; then
      sudo rm -rf --one-file-system -- "$toolchain"
    fi
  done
  # Valve's SteamCMD bootstrap needs the Ubuntu amd64 compatibility libraries;
  # no distribution Steam client or authenticated account is installed.
  sudo apt-get update
  sudo apt-get install -y --no-install-recommends screen lib32gcc-s1 lib32stdc++6
  record_storage after-allowed-cleanup
else
  record_storage before-real-tf2
fi
