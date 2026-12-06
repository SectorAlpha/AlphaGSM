"""Keep Conan's strict mount check and expose native evidence when it fails."""
from pathlib import Path
import subprocess
import sys

import pytest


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
