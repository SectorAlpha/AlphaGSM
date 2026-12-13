"""Keep Conan's strict mount check and expose native evidence when it fails."""
from pathlib import Path
import ast
import os
import subprocess
import sys

import pytest


@pytest.mark.parametrize('record, expected', [
    ('LogModManager: Mounting mod pak file: Mods/3733835102/StorageReachExpanded.pak', True),
    ("LogModManager: Mod 'Storage Reach Expanded' (StorageReachExpanded) mounted successfully "
     'from /srv/server/ConanSandbox/Mods/3733835102/StorageReachExpanded.pak.', True),
    ("LogModManager: Mod 'Storage Reach Expanded' (StorageReachExpanded) mounted successfully "
     r'from Z:\server\ConanSandbox\Mods\3733835102\StorageReachExpanded.pak.', True),
    ('LogModManager: Validating mod file: Mods/3733835102/StorageReachExpanded.pak', False),
    ('LogPakFile: Mounted Pak file Mods/3733835102/StorageReachExpanded.pak', False),
    ("LogModManager: Mod 'Other' mounted successfully from Mods/999/StorageReachExpanded.pak.", False),
    ("LogModManager: Mod 'Other' mounted successfully from Mods/13733835102/StorageReachExpanded.pak.", False),
    ("LogModManager: Mod 'Other' mounted successfully from Mods/3733835102/StorageReachExpanded.pak.bak", False),
])
def test_both_lifecycle_checks_require_native_success_for_the_owned_pak(record, expected):
    import re  # pylint: disable=import-outside-toplevel
    root = Path(__file__).resolve().parents[2]
    smoke = (root / 'tests/smoke_tests/run_conanexiles.sh').read_text()
    probe = ast.parse(smoke.split("<<'PY'\n", 1)[1].split('\nPY', 1)[0])
    smoke_pattern = next(ast.literal_eval(node.value) for node in ast.walk(probe)
                         if isinstance(node, ast.Assign)
                         and any(isinstance(target, ast.Name) and target.id == 'pattern'
                                 for target in node.targets))
    integration = ast.parse((root / 'tests/integration_tests/test_conanexiles.py').read_text())
    integration_pattern = next(ast.literal_eval(node.args[0]) for node in ast.walk(integration)
                               if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                               and node.func.attr == 'search')
    for pattern in (smoke_pattern, integration_pattern):
        assert bool(re.search(pattern, record)) == expected


@pytest.mark.parametrize('mounted', [False, True])
def test_native_mount_check_retains_diagnostics_without_accepting_activation_alone(tmp_path, mounted):
    root = Path(__file__).resolve().parents[2]
    script = (root / 'tests/smoke_tests/run_conanexiles.sh').read_text()
    probe = script.split("<<'PY'\n", 1)[1].split('\nPY', 1)[0]
    logs = tmp_path / 'ConanSandbox/Saved/Logs'
    logs.mkdir(parents=True)
    native = ('LogPakFile: Mounted Pak file Mods/3733835102/StorageReachExpanded.pak\n'
              '[StorageReachExpanded] Active!\n')
    if mounted:
        native += ('LogModManager: Mounting mod pak file: '
                   'Mods/3733835102/StorageReachExpanded.pak\n')
    (logs / 'ConanSandbox.log').write_text(native)
    result = subprocess.run([sys.executable, '-', str(tmp_path)], input=probe,
                            capture_output=True, text=True, check=False, timeout=5)
    assert (result.returncode == 0) == mounted
    if not mounted:
        assert 'The fresh native engine log did not prove Workshop PAK mounting' in result.stderr
        assert '[diagnostic] Native Conan mod records' in result.stdout
        assert 'LogPakFile: Mounted Pak file Mods/3733835102/StorageReachExpanded.pak' in result.stdout
        assert len(result.stdout) < 40000


@pytest.mark.parametrize('ready', ['complete', 'activation-only', 'timeout'])
def test_a2s_readiness_waits_for_native_mod_log_without_accepting_partial_proof(tmp_path, ready):
    root = Path(__file__).resolve().parents[2]
    script = (root / 'tests/smoke_tests/run_conanexiles.sh').read_text()
    lifecycle = script[script.index('run_alphagsm "$SERVER_NAME" start'):]
    logs = tmp_path / 'ConanSandbox/Saved/Logs'
    logs.mkdir(parents=True)
    log = logs / 'ConanSandbox.log'
    log.write_text('')
    wrapper = '''set -Eeuo pipefail
SERVER_NAME=owned
START_TIMEOUT_SECONDS=3
run_alphagsm() { :; }
run_stop_or_skip() { :; }
wait_for_info_protocol() { :; }
wait_for_glob_ready() {
  [[ "$2" -ge 0 && "$2" -le "$START_TIMEOUT_SECONDS" ]] || exit 9
  [[ "$READY" != timeout ]] || return 1
  printf '[StorageReachExpanded] Active!\\n' > "$NATIVE_LOG"
  if [[ "$READY" == complete ]]; then
    printf 'LogModManager: Mounting mod pak file: Mods/3733835102/StorageReachExpanded.pak\\n' >> "$NATIVE_LOG"
  fi
}
'''
    env = {**os.environ, 'INSTALL_DIR': str(tmp_path), 'PYTHON_BIN': sys.executable,
           'NATIVE_LOG': str(log), 'READY': ready}
    result = subprocess.run(['bash', '-c', wrapper + lifecycle], env=env,
                            capture_output=True, text=True, check=False, timeout=5)
    assert (result.returncode == 0) == (ready == 'complete'), result.stderr
