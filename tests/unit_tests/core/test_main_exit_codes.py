"""Each kind of CLI failure exits with its own code and one plain error line."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
LAUNCHER = REPO_ROOT / "alphagsm"


class Sandbox:
    """An isolated home, config file and server data folder for the real launcher."""

    def __init__(self, root):
        self.root = root
        self.home = root / "home"
        self.home.mkdir()
        self.config = root / "alphagsm.conf"
        self.datapath = root / "conf"
        self.write_config()

    def write_config(self, extra=""):
        self.config.write_text(
            "[core]\n"
            "alphagsm_path = {root}/alphagsm\n"
            "userconf = {root}/userconf\n"
            "[downloader]\n"
            "db_path = {root}/downloads/downloads.txt\n"
            "target_path = {root}/downloads/downloads\n"
            "[server]\n"
            "datapath = {datapath}\n"
            "{extra}".format(root=self.root, datapath=self.datapath, extra=extra)
        )

    def definition(self, tag, text):
        self.datapath.mkdir(exist_ok=True)
        path = self.datapath / (tag + ".json")
        path.write_text(text)
        return path

    def env(self):
        env = dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                   ALPHAGSM_CONFIG_LOCATION=str(self.config))
        for name in ("ALPHAGSM_USERCONFIG_LOCATION", "ALPHAGSM_DEBUG", "PYTHONPATH"):
            env.pop(name, None)
        return env

    def run(self, *args):
        return self._run([sys.executable, str(LAUNCHER), *args])

    def run_script(self, script):
        return self._run([sys.executable, "-c", script])

    def _run(self, command):
        return subprocess.run(command, cwd=self.root, env=self.env(), text=True,
                              capture_output=True, timeout=120, check=False)


@pytest.fixture
def sandbox(tmp_path):
    return Sandbox(tmp_path)


def assert_clean(result):
    assert "Traceback" not in result.stdout + result.stderr
    assert len(result.stderr.splitlines()) <= 3


def test_missing_config_exits_4(sandbox):
    sandbox.config.unlink()
    result = sandbox.run("x", "status")
    assert result.returncode == 4
    assert result.stderr.startswith(
        "Error: AlphaGSM config not usable: {}: Config file not found".format(sandbox.config))
    assert_clean(result)
    assert "Config file not found" not in result.stdout


def test_unparsable_config_exits_4(sandbox):
    sandbox.config.write_text("not a config\n")
    result = sandbox.run("x", "status")
    assert result.returncode == 4
    assert result.stderr.startswith(
        "Error: AlphaGSM config not usable: {}: ".format(sandbox.config))
    assert_clean(result)


def test_invalid_runtime_backend_exits_4(sandbox):
    sandbox.write_config("[runtime]\nbackend = bogus\n")
    sandbox.definition("x", '{"module": "minecraft.vanilla"}')
    result = sandbox.run("x", "status")
    assert result.returncode == 4
    lines = result.stderr.splitlines()
    assert lines[0].startswith("Error: AlphaGSM config not usable: ")
    assert "Unknown runtime backend: 'bogus'" in lines[0]
    assert lines[1].startswith("Hint: ")
    assert "process, docker" in lines[1]
    assert_clean(result)


def test_invalid_json_definition_exits_5(sandbox):
    sandbox.definition("x", "{")
    result = sandbox.run("x", "status")
    assert result.returncode == 5
    assert result.stderr.startswith("Error: Server definition x.json is corrupt:")
    assert_clean(result)


def test_non_object_definition_exits_5(sandbox):
    sandbox.definition("x", "[1]")
    result = sandbox.run("x", "status")
    assert result.returncode == 5
    assert result.stderr.startswith("Error: Server definition x.json is corrupt:")
    assert_clean(result)


def test_wrong_type_definition_exits_5(sandbox):
    sandbox.definition("x", '{"module": "minecraft.vanilla", "port": "abc"}')
    result = sandbox.run("x", "status")
    assert result.returncode == 5
    assert result.stderr.startswith("Error: Server definition x.json is corrupt:")
    assert "port" in result.stderr
    assert_clean(result)


def test_corrupt_definition_hint_never_suggests_removing_it(sandbox):
    path = sandbox.definition("x", "{")
    result = sandbox.run("x", "status")
    assert result.returncode == 5
    assert result.stderr.splitlines()[-1] == "Hint: Check {} for invalid JSON or values.".format(path)
    assert "remove" not in result.stderr.lower()
    assert_clean(result)


def test_wrong_type_definition_hint_names_the_definition(sandbox):
    path = sandbox.definition("x", '{"module": "minecraft.vanilla", "port": "abc"}')
    result = sandbox.run("x", "status")
    assert result.returncode == 5
    assert result.stderr.splitlines()[-1] == "Hint: Check {} for invalid JSON or values.".format(path)
    assert_clean(result)


@pytest.mark.parametrize("secrets", ["{", "[1]"])
def test_corrupt_secrets_file_exits_5_naming_it(sandbox, secrets):
    sandbox.definition("x", '{"module": "minecraft.vanilla"}')
    secrets_path = sandbox.datapath / "x.secrets.json"
    secrets_path.write_text(secrets)
    result = sandbox.run("x", "status")
    assert result.returncode == 5
    lines = result.stderr.splitlines()
    assert lines[0].startswith("Error: Server definition x.secrets.json is corrupt:")
    assert lines[-1] == "Hint: Check {} for invalid JSON or values.".format(secrets_path)
    assert_clean(result)


def test_command_before_setup_says_not_set_up(sandbox):
    sandbox.definition("x", '{"module": "minecraft.vanilla"}')
    result = sandbox.run("x", "start")
    assert result.returncode == 1
    assert result.stderr.splitlines() == [
        "Error: Server 'x' isn't set up yet",
        "Hint: Run: alphagsm x setup",
    ]
    assert_clean(result)


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0,
                    reason="needs a user that file permissions apply to")
def test_unreadable_definition_exits_4(sandbox):
    path = sandbox.definition("x", '{"module": "minecraft.vanilla"}')
    path.chmod(0)
    try:
        result = sandbox.run("x", "status")
    finally:
        path.chmod(0o600)
    assert result.returncode == 4
    assert result.stderr.startswith("Error: Can't read server definition x.json:")
    assert_clean(result)


def test_unusable_datapath_exits_4(sandbox):
    sandbox.datapath.write_text("not a folder")
    result = sandbox.run("x", "status")
    assert result.returncode == 4
    assert str(sandbox.datapath) in result.stderr
    assert result.stderr.startswith("Error: ")
    assert_clean(result)


def test_unusable_datapath_for_all_servers_exits_4(sandbox):
    sandbox.datapath.write_text("not a folder")
    result = sandbox.run("*", "status")
    assert result.returncode == 4
    assert str(sandbox.datapath) in result.stderr
    assert_clean(result)


def test_unknown_server_reads_plainly(sandbox):
    result = sandbox.run("nosuch", "status")
    assert result.returncode == 1
    lines = result.stderr.splitlines()
    assert lines[0] == "Error: Can't find server 'nosuch'"
    assert all(line.startswith("Hint: ") for line in lines[1:])
    assert_clean(result)


def test_start_all_without_saved_list_exits_1(sandbox):
    result = sandbox.run("*/*", "start")
    assert result.returncode == 1
    assert result.stderr.startswith("Error: ")
    assert "*/* stop" in result.stderr
    assert_clean(result)


def test_server_name_with_two_slashes_is_a_usage_error(sandbox):
    result = sandbox.run("a/b/c", "status")
    assert result.returncode == 2
    assert result.stderr.startswith("Error: Invalid server name")
    assert_clean(result)


def test_keyboard_interrupt_exits_130(sandbox):
    script = (
        "import runpy, sys\n"
        "sys.path.insert(0, {src!r})\n"
        "import core\n"
        "def interrupted(*args, **kwargs):\n"
        "    raise KeyboardInterrupt\n"
        "sys.modules['core.main'].run_one = interrupted\n"
        "sys.argv = ['alphagsm', 'x', 'status']\n"
        "runpy.run_path({launcher!r}, run_name='__main__')\n"
    ).format(src=str(REPO_ROOT / "src"), launcher=str(LAUNCHER))
    result = sandbox.run_script(script)
    assert result.returncode == 130
    assert result.stderr == "Interrupted.\n"
    assert_clean(result)


def test_unexpected_failure_exits_3_without_traceback(sandbox):
    script = (
        "import runpy, sys\n"
        "sys.path.insert(0, {src!r})\n"
        "import core\n"
        "def broken(*args, **kwargs):\n"
        "    raise LookupError('something odd')\n"
        "sys.modules['core.main'].run_one = broken\n"
        "sys.argv = ['alphagsm', 'x', 'status']\n"
        "runpy.run_path({launcher!r}, run_name='__main__')\n"
    ).format(src=str(REPO_ROOT / "src"), launcher=str(LAUNCHER))
    result = sandbox.run_script(script)
    assert result.returncode == 3
    assert result.stderr.startswith("Error: ")
    assert "something odd" in result.stderr
    assert_clean(result)


def test_debug_mode_keeps_tracebacks(sandbox):
    sandbox.config.unlink()
    env = dict(sandbox.env(), ALPHAGSM_DEBUG="1")
    result = subprocess.run([sys.executable, str(LAUNCHER), "x", "status"], cwd=sandbox.root,
                            env=env, text=True, capture_output=True, timeout=120, check=False)
    assert result.returncode == 4
    assert "Traceback" in result.stderr
    assert "Error: AlphaGSM config not usable: " in result.stderr
