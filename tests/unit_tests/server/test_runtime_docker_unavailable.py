"""A Docker daemon that can't be asked is reported as such, not as a stopped server."""

import json
import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

import server.runtime as runtime_module

LAUNCHER = Path(__file__).resolve().parents[3] / "alphagsm"
DAEMON_DOWN = "Cannot connect to the Docker daemon at unix:///x. Is the docker daemon running?"
HINT = "Hint: Start Docker, or check that your user can reach it (docker info)."

pytestmark = pytest.mark.skipif(os.name == "nt", reason="uses a shell script as the fake docker")


class Sandbox:
    """A Docker-backed server, run through the real launcher with only a fake docker on PATH."""

    def __init__(self, root):
        self.root = root
        self.bin = root / "bin"
        self.bin.mkdir()
        (root / "home").mkdir()
        (root / "conf").mkdir()
        (root / "game").mkdir()
        (root / "game" / "server.jar").write_text("")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        (root / "conf" / "x.json").write_text(json.dumps({
            "module": "minecraft.vanilla", "runtime": "docker", "port": port,
            "dir": str(root / "game"), "exe_name": "server.jar", "java_major": 21,
        }))
        self.config = root / "alphagsm.conf"
        self.config.write_text(
            "[core]\nalphagsm_path = {0}/alphagsm\nuserconf = {0}/userconf\n"
            "[downloader]\ndb_path = {0}/downloads/downloads.txt\n"
            "target_path = {0}/downloads/downloads\n"
            "[server]\ndatapath = {0}/conf\n"
            "[runtime]\nbackend = docker\n".format(root)
        )

    def fake_docker(self, body):
        script = self.bin / "docker"
        script.write_text("#!/bin/sh\n" + body + "\n")
        script.chmod(0o755)

    def daemon_down(self):
        self.fake_docker('echo "{}" >&2\nexit 1'.format(DAEMON_DOWN))

    def run(self, *args):
        env = dict(os.environ, HOME=str(self.root / "home"), PATH=str(self.bin),
                   ALPHAGSM_CONFIG_LOCATION=str(self.config))
        for name in ("ALPHAGSM_USERCONFIG_LOCATION", "ALPHAGSM_DEBUG", "PYTHONPATH"):
            env.pop(name, None)
        return subprocess.run([sys.executable, str(LAUNCHER), "x", *args], cwd=self.root,
                              env=env, text=True, capture_output=True, timeout=120, check=False)


@pytest.fixture
def sandbox(tmp_path):
    return Sandbox(tmp_path)


def assert_daemon_error(result):
    assert result.returncode == 4, result.stdout + result.stderr
    assert result.stderr.splitlines() == [
        "Error: Docker daemon not reachable: " + DAEMON_DOWN, HINT]
    assert "isn't running" not in result.stdout
    assert "template:" not in result.stdout + result.stderr


def test_status_reports_daemon_unreachable(sandbox):
    sandbox.daemon_down()

    result = sandbox.run("status")

    assert result.returncode == 4, result.stdout + result.stderr
    assert result.stderr.splitlines() == [
        "Server status unknown: Docker daemon not reachable (" + DAEMON_DOWN + ")"]
    assert "isn't running" not in result.stdout


@pytest.mark.parametrize("command", [
    ["start"], ["stop"], ["kill"], ["restart"], ["logs"], ["connect"], ["send", "hi"], ["info"],
    ["query"],
])
def test_commands_report_daemon_unreachable(sandbox, command):
    sandbox.daemon_down()

    assert_daemon_error(sandbox.run(*command))


def test_permission_denied_is_unreachable(sandbox):
    reason = ("permission denied while trying to connect to the Docker daemon socket at "
              "unix:///var/run/docker.sock")
    sandbox.fake_docker('echo "[]"\necho "{}" >&2\nexit 1'.format(reason))

    result = sandbox.run("status")

    assert result.returncode == 4
    assert result.stderr.splitlines() == [
        "Server status unknown: Docker daemon not reachable (" + reason + ")"]


@pytest.mark.parametrize("message", [
    "Error: No such object: alphagsm-x", "error: no such object: alphagsm-x",
])
def test_missing_container_still_means_not_running(sandbox, message):
    sandbox.fake_docker('echo "{}" >&2\nexit 1'.format(message))

    result = sandbox.run("status")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Server isn't running as no docker container" in result.stdout


@pytest.mark.parametrize("command, first_line", [
    (["status"], "Server status unknown: Docker is not installed or not on PATH"),
    (["start"], "Error: Docker is not installed or not on PATH"),
    (["logs"], "Error: Docker is not installed or not on PATH"),
])
def test_missing_docker_binary_reported(sandbox, command, first_line):
    result = sandbox.run(*command)

    assert result.returncode == 4, result.stdout + result.stderr
    lines = result.stderr.splitlines()
    assert lines[0] == first_line
    if command != ["status"]:
        assert lines[1:] == [
            "Hint: Install Docker, or set 'backend = process' under [runtime] "
            "in the AlphaGSM config."]


@pytest.mark.parametrize("script", [
    'echo "{}" >&2; exit 1'.format(DAEMON_DOWN),
    # Older clients exit 0 and leave the OS type empty when the daemon is away.
    'echo "{}"; exit 0'.format(DAEMON_DOWN),
])
def test_platform_report_probes_the_daemon_before_formatting(monkeypatch, script):
    calls = []

    def run(command, text=False):
        calls.append(command)
        if script.endswith("exit 1"):
            raise runtime_module.DockerUnavailableError(DAEMON_DOWN)
        return DAEMON_DOWN

    monkeypatch.setattr(runtime_module.ContainerRuntime, "_run_check_output", staticmethod(run))

    with pytest.raises(runtime_module.DockerUnavailableError, match="Cannot connect"):
        runtime_module.ContainerRuntime().container_platform_report({"runtime_family": "java"})

    assert calls == [["docker", "info"]]


def test_doctor_still_reports_the_daemon_problem_as_a_check(sandbox):
    sandbox.daemon_down()

    result = sandbox.run("doctor")

    assert result.returncode == 1, result.stdout + result.stderr
    assert DAEMON_DOWN in result.stdout
    assert "Traceback" not in result.stdout + result.stderr
