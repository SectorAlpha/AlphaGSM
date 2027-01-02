"""Check smoke command failures propagate through actual shell control flow."""
import os
from pathlib import Path
import subprocess

import pytest

from tests.helpers import REPO_ROOT, load_module_from_repo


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


@pytest.mark.parametrize(("scenario", "body", "expected_exit", "eligible"), [
    ("direct-start", 'run_observed_alphagsm fixture start', 23, True),
    ("direct-stop", 'run_observed_alphagsm fixture stop', 23, True),
    ("setup", 'run_observed_alphagsm fixture setup', 23, False),
    ("create", 'run_observed_alphagsm fixture create mumbleserver', 23, False),
    ("successful-cli-assertion", 'run_observed_alphagsm fixture status\nfalse', 1, False),
    ("handled-cli-assertion", 'if run_observed_alphagsm fixture start; then :; fi\nfalse', 1, False),
    ("same-exit-handled-cli", 'run_observed_alphagsm fixture start || true\n(exit 23)', 23, False),
    ("recovered-cli-assertion", 'run_observed_alphagsm fixture start || true\n'
                                'run_observed_alphagsm fixture status\nfalse', 1, False),
    ("missing-prerequisite", 'require_command_or_skip definitely_missing_smoke_fixture_command', 77, False),
])
def test_only_terminal_unhandled_live_calls_supply_smoke_failure_evidence(
        tmp_path, monkeypatch, scenario, body, expected_exit, eligible):
    """Real wrapper/helper control flow, exclusively against a temporary fake CLI."""
    import json

    from scripts import ci_execution_ledger as ledger

    assert callable(getattr(ledger, "observed_smoke_failure", None)), "missing terminal call-local smoke evidence reader"
    wrapper = load_module_from_repo("smoke_terminal_workshop_wrapper", "scripts/run_ci_workshop_tests.py")
    logical_script = "tests/smoke_tests/run_mumbleserver.sh"
    script = tmp_path / logical_script
    script.parent.mkdir(parents=True)
    fake_cli = tmp_path / "fake_cli.py"
    fake_cli.write_text("import sys\nprint('timeout is only literal fixture output')\n"
                        "raise SystemExit(0 if sys.argv[2] == 'status' else 23)\n")
    script.write_text('set -Eeuo pipefail\n' + body + '\n')
    # BASH_ENV defines the existing helper; the invoked script remains exactly
    # the requested logical script rather than a permissive fixture wrapper.
    shell_env = tmp_path / "shell-env"
    shell_env.write_text(f'source "{REPO_ROOT / "tests/smoke_tests/steamcmd_helpers.sh"}"\n')
    observations = tmp_path / "observations"
    observations.mkdir()
    launch = observations / (ledger.digest(logical_script.encode()) + ".launch")
    launch_bytes = (json.dumps({"effective_backend": "process", "family": None,
                               "game_image_id": "inapplicable", "process_adapter": "screen",
                               "os": "Linux", "architecture": "x86_64", "python_version": "3.10.5"}) + "\n").encode()
    launch.write_bytes(launch_bytes)
    for key, value in {"GITHUB_ACTIONS": "true", "ALPHAGSM_CI_SCRIPT": logical_script,
                       "ALPHAGSM_CI_OBSERVATIONS": str(observations), "BASH_ENV": str(shell_env),
                       "ALPHAGSM_DIAGNOSTICS_DIR": str(tmp_path / "diagnostics"),
                       "REPO_ROOT": str(REPO_ROOT), "PYTHON_BIN": os.sys.executable,
                       "ALPHAGSM_SCRIPT": str(fake_cli), "CONFIG_PATH": str(tmp_path / "config")}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(wrapper, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(ledger, "OBS", observations)
    monkeypatch.chdir(tmp_path)
    assert wrapper.main(["bash", "./" + logical_script]) == expected_exit, scenario
    observed = ledger.observed_smoke_failure(logical_script, expected_exit)
    assert (observed is not None) == eligible, scenario
    if eligible:
        assert observed["kind"] == "live-command" and observed["phase"] == "call"
        assert observed["terminal"] is True and observed["handled"] is False
        assert observed["raw_exit"] == expected_exit and observed["script"] == logical_script
        assert observed["operation"] == scenario.removeprefix("direct-")
    assert launch.read_bytes() == launch_bytes, "failure diagnostics must not change the launch contract"
