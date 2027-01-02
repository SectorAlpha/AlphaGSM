"""Two opt-in smoke callers preserve their existing shell command contract."""
import json
import os
import shlex
import subprocess
import sys

import pytest

from tests.helpers import REPO_ROOT


CALLERS = ("run_mumbleserver.sh", "run_minecraft_vanilla.sh")
ARGS = ("fixture name", "status", "value with spaces", "$literal")


def wrapper(name):
    text = (REPO_ROOT / "tests/smoke_tests" / name).read_text()
    start = text.index("run_alphagsm() {")
    return text[start:text.index("\n}", start) + 2]


@pytest.mark.parametrize("name", CALLERS)
def test_real_smoke_wrapper_delegates_once_with_exact_args_exit_and_banner(tmp_path, name):
    body = wrapper(name)
    # An independent fake seam catches direct CLI calls and recursive wrappers.
    # No production helper API is needed for this supplemental RED.
    for code in (0, 23):
        log = tmp_path / f"observed-{code}"
        shell = ("set -u\n" + body + "\n" +
                 'run_observed_alphagsm() { printf "%s\\0" "$@" >> "$CALL_LOG"; return "$FIXTURE_EXIT"; }\n'
                 'run_alphagsm "fixture name" status "value with spaces" \'$literal\'\n')
        env = dict(os.environ, PYTHON_BIN=sys.executable, ALPHAGSM_SCRIPT="/nonexistent-smoke-fixture-cli",
                   CONFIG_PATH="/unused", REPO_ROOT=str(REPO_ROOT), CALL_LOG=str(log), FIXTURE_EXIT=str(code))
        result = subprocess.run(["bash", "-c", shell], env=env, text=True, capture_output=True, check=False, timeout=5)
        assert log.is_file(), f"{name} must delegate through run_observed_alphagsm"
        assert log.read_bytes().split(b"\0")[:-1] == [value.encode() for value in ARGS]
        assert result.returncode == code, result.stdout + result.stderr
        assert "=== alphagsm " + " ".join(ARGS) + " ===" in result.stdout


@pytest.mark.parametrize("name", CALLERS)
def test_real_smoke_wrapper_opt_out_still_invokes_cli_once_without_observations(tmp_path, name):
    cli = tmp_path / "cli.py"
    log = tmp_path / "cli-log"
    cli.write_text("import json, os, sys\nfrom pathlib import Path\n"
                   "with Path(os.environ['CALL_LOG']).open('a') as stream: stream.write(json.dumps(sys.argv[1:])+'\\n')\n"
                   "print('fixture-cli-output')\nraise SystemExit(23)\n")
    helper = shlex.quote(str(REPO_ROOT / "tests/smoke_tests/steamcmd_helpers.sh"))
    shell = ("set -u\n" + wrapper(name) + f"\nsource {helper}\n"
             'run_alphagsm "fixture name" status "value with spaces" \'$literal\'\n')
    env = dict(os.environ, PYTHON_BIN=sys.executable, ALPHAGSM_SCRIPT=str(cli), REPO_ROOT=str(REPO_ROOT),
               CONFIG_PATH="/unused", CALL_LOG=str(log), ALPHAGSM_DIAGNOSTICS_DIR="",
               ALPHAGSM_PROTOCOL_DIAGNOSTICS_DIR="", ALPHAGSM_CI_OBSERVATIONS="", ALPHAGSM_CI_SCRIPT="")
    result = subprocess.run(["bash", "-c", shell], env=env, text=True, capture_output=True, check=False, timeout=5)
    assert result.returncode == 23, result.stdout + result.stderr
    assert log.read_text().splitlines() == [json.dumps(list(ARGS))]
    assert "fixture-cli-output" in result.stdout
    assert "=== alphagsm " + " ".join(ARGS) + " ===" in result.stdout
