"""Check smoke command failures propagate through actual shell control flow."""
import os
from pathlib import Path
import subprocess

import pytest

from tests.helpers import REPO_ROOT


@pytest.mark.parametrize('command', ['wait-for-status', 'wait-for-closed'])
def test_minecraft_readiness_and_shutdown_timeouts_fail(tmp_path, command):
    helper = tmp_path / 'fake-python'
    helper.write_text('#!/bin/bash\n[[ "$2" != "$FAIL_COMMAND" ]]\n')
    helper.chmod(0o755)
    script = (REPO_ROOT / 'tests/smoke_tests/run_minecraft_vanilla.sh').read_text()
    lifecycle = script[script.index('run_alphagsm "$SERVER_NAME" start'):]
    prelude = ('set -Eeuo pipefail\nrun_alphagsm() { :; }\nSERVER_NAME=test\n'
               'STATUS_HELPER=unused\nPORT=1234\nSTART_TIMEOUT_SECONDS=0\nSTOP_TIMEOUT_SECONDS=0\n')
    result = subprocess.run(['bash', '-c', prelude + lifecycle], check=False, capture_output=True,
                            env=dict(os.environ, PYTHON_BIN=str(helper), FAIL_COMMAND=command))
    assert result.returncode != 0


def test_make_all_smoke_runs_remaining_tests_but_returns_failure(tmp_path):
    smoke_dir = tmp_path / 'tests/smoke_tests'
    smoke_dir.mkdir(parents=True)
    for name, command in [('a', 'exit 1'), ('b', 'touch remaining-ran'), ('c', 'exit 77')]:
        (smoke_dir / f'run_{name}.sh').write_text(command + '\n')
    makefile = (REPO_ROOT / 'Makefile').read_text()
    recipe = makefile[makefile.index('smoke-test:\n'):].split('\n\n', 1)[0]
    (tmp_path / 'Makefile').write_text(recipe + '\n')
    result = subprocess.run(['make', 'smoke-test'], cwd=tmp_path, capture_output=True, check=False)
    assert (tmp_path / 'remaining-ran').exists()
    assert result.returncode != 0


def test_make_all_smoke_accepts_deliberate_skip(tmp_path):
    smoke_dir = tmp_path / 'tests/smoke_tests'
    smoke_dir.mkdir(parents=True)
    (smoke_dir / 'run_skip.sh').write_text('exit 77\n')
    makefile = (REPO_ROOT / 'Makefile').read_text()
    (tmp_path / 'Makefile').write_text(makefile[makefile.index('smoke-test:\n'):].split('\n\n', 1)[0] + '\n')
    result = subprocess.run(['make', 'smoke-test'], cwd=tmp_path, capture_output=True, check=False)
    assert result.returncode == 0


@pytest.mark.parametrize("ready_rc,diagnostic_rc", [(0, 0), (0, 17), (1, 0), (1, 17)])
@pytest.mark.parametrize("trial_active", ["0", "1"])
def test_frozenflame_readiness_failure_captures_evidence_without_becoming_success(
        tmp_path, ready_rc, diagnostic_rc, trial_active):
    script = (REPO_ROOT / "tests/smoke_tests/run_frozenflameserver.sh").read_text()
    lifecycle = script[script.index('run_alphagsm "$SERVER_NAME" start'):]
    calls = tmp_path / "calls"
    prelude = '''set -Eeuo pipefail
SERVER_NAME=fixture
START_TIMEOUT_SECONDS=300
SERVER_STARTED=0
REPO_ROOT=/repository
CONFIG_PATH=/fixture.conf
INSTALL_DIR=/fixture-server
LOG_PATH=/fixture.log
PYTHON_BIN=diagnostic_python
run_alphagsm() { echo "$*" >> "$CALLS"; }
wait_for_ready() { echo "readiness $*" >> "$CALLS"; return "$READY_RC"; }
run_stop_or_skip() { echo stop >> "$CALLS"; }
diagnostic_python() { echo "diagnostics $*" >> "$CALLS"; return "$DIAGNOSTIC_RC"; }
'''
    result = subprocess.run(
        ["bash", "-c", prelude + lifecycle], capture_output=True, check=False,
        env=dict(os.environ, CALLS=str(calls), READY_RC=str(ready_rc),
                 DIAGNOSTIC_RC=str(diagnostic_rc), SDK_TRIAL_ACTIVE=trial_active),
    )
    observed = calls.read_text().splitlines()
    assert "readiness /fixture.log 300" in observed
    assert result.returncode == (0 if ready_rc == 0 else 1)
    diagnostics = [line for line in observed if line.startswith("diagnostics ")]
    assert bool(diagnostics) == (ready_rc != 0 or trial_active == "1")
    if ready_rc != 0:
        assert "frozenflameserver_diagnostics.py" in diagnostics[0]
        assert "fixture /fixture.conf /fixture-server" in diagnostics[0]
        assert "stop" not in observed  # EXIT cleanup owns stopping the failed smoke
    else:
        assert "stop" in observed
