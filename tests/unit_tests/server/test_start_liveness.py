"""Starting a server reports it when the server exits straight away."""

import importlib
import sys
from types import SimpleNamespace

import pytest

import screen
from screen.managed_subprocess import ManagedSubprocessBackend
from screen.subprocess_backend import SubprocessBackend
from server import ServerError
from server import runtime as runtime_module
from server import server as server_module
from tests.unit_tests.server.test_server import DummyData, DummyModule


def set_window(monkeypatch, value):
    """Set ``[core] start_check_seconds`` as the runtime reads it."""
    section = {} if value is None else {"start_check_seconds": value}
    user = SimpleNamespace(getsection=lambda name: section if name == "core" else {})
    monkeypatch.setattr(runtime_module, "settings", SimpleNamespace(user=user))


def make_server(monkeypatch, tmp_path, script):
    """A process-backed server whose game is a small Python program."""
    module = DummyModule()
    module.get_start_command = lambda server: ([sys.executable, "-c", script], str(tmp_path))
    server = server_module.Server.__new__(server_module.Server)
    server.name = "alpha"
    server.module = module
    server.data = DummyData()
    monkeypatch.setattr(server, "_assert_start_ports_available", lambda: None)
    monkeypatch.setattr(runtime_module, "assert_platform_requirements", lambda *a, **k: None)
    monkeypatch.setattr(runtime_module, "assert_host_install_requirements", lambda *a, **k: None)
    monkeypatch.setattr(runtime_module, "get_runtime", lambda current: runtime_module.ProcessRuntime())
    monkeypatch.setattr(
        runtime_module.platform_support, "validate_process_command", lambda *a, **k: None
    )
    monkeypatch.setattr(runtime_module, "resolve_runtime_metadata", lambda current: {})
    return server


@pytest.fixture(params=[SubprocessBackend, ManagedSubprocessBackend])
def backend(request, monkeypatch, tmp_path):
    instance = request.param("test#", str(tmp_path / "logs"), 2)
    monkeypatch.setattr(screen, "_backend", instance)
    yield instance
    if instance.is_running("alpha"):
        instance.kill("alpha")


CRASH = (
    "import sys\n"
    "for n in range(1, 7): print('loading', n)\n"
    "print('Error: Invalid or corrupt jarfile')\n"
    "print()\n"
    "sys.exit(1)\n"
)


def test_start_fails_when_process_exits_immediately(monkeypatch, tmp_path, capsys, backend):
    set_window(monkeypatch, "10")
    server = make_server(monkeypatch, tmp_path, CRASH)
    server.module.poststart = lambda *a, **k: pytest.fail("poststart after a failed start")

    with pytest.raises(ServerError) as error:
        server.start()

    assert str(error.value) == (
        "Server 'alpha' stopped straight after starting: Error: Invalid or corrupt jarfile"
    )
    assert error.value.hint == "See the full log: alphagsm alpha logs"
    assert capsys.readouterr().out == (
        "Last log lines:\n  loading 3\n  loading 4\n  loading 5\n  loading 6\n"
        "  Error: Invalid or corrupt jarfile\n"
    )


def test_start_succeeds_when_process_stays_up(monkeypatch, tmp_path, capsys, backend):
    set_window(monkeypatch, "0.5")
    server = make_server(monkeypatch, tmp_path, "import time; time.sleep(30)")

    server.start()

    assert backend.is_running("alpha")
    assert capsys.readouterr().out == ""


def test_supervisor_start_returns_when_the_server_already_exited(monkeypatch, tmp_path):
    """A very fast exit must reach the liveness check, not look like a supervisor fault."""
    instance = ManagedSubprocessBackend("test#", str(tmp_path / "logs"), 2)
    monkeypatch.setattr(instance, "is_running", lambda name: False)

    instance.start("alpha", [sys.executable, "-c", "print('bye')"], cwd=str(tmp_path))

    with open(instance.logpath("alpha"), encoding="utf-8") as handle:
        assert "bye" in handle.read()


class FakeRuntime(runtime_module.BaseRuntime):
    def __init__(self, running, logs=""):
        self.running = list(running)
        self.logs = logs
        self.checks = 0

    def is_running(self, server):
        self.checks += 1
        state = self.running.pop(0) if len(self.running) > 1 else self.running[0]
        if isinstance(state, Exception):
            raise state
        return state

    def read_logs(self, server, lines=50):
        if isinstance(self.logs, Exception):
            raise self.logs
        return self.logs


SERVER = SimpleNamespace(name="alpha")


@pytest.fixture(name="clock")
def fixture_clock(monkeypatch):
    now = [0.0]

    def sleep(seconds):
        now[0] += seconds

    monkeypatch.setattr(
        runtime_module, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=sleep)
    )
    return now


@pytest.mark.parametrize("value,window", [(None, 3), ("1", 1), ("nonsense", 3), ("-1", 3), ("inf", 3)])
def test_window_comes_from_the_core_setting(monkeypatch, clock, capsys, value, window):
    set_window(monkeypatch, value)

    runtime_module.verify_server_stayed_up(SERVER, FakeRuntime([True]))

    assert clock[0] == pytest.approx(window, abs=0.25)
    warned = "start_check_seconds" in capsys.readouterr().err
    assert warned is (value in ("nonsense", "-1", "inf"))


def test_zero_disables_the_check(monkeypatch, clock):
    set_window(monkeypatch, "0")
    runtime = FakeRuntime([False])

    runtime_module.verify_server_stayed_up(SERVER, runtime)

    assert runtime.checks == 0


@pytest.mark.parametrize(
    "logs,hint",
    [
        ("", "See the full log: alphagsm alpha logs"),
        ("\n  \n", "See the full log: alphagsm alpha logs"),
        # No log file (tmux can lose an instant crash): "logs" would only fail.
        (runtime_module.RuntimeError("No log file found at: x"), None),
        (OSError("gone"), None),
    ],
)
def test_exit_without_any_log_still_fails(monkeypatch, clock, capsys, logs, hint):
    set_window(monkeypatch, "1")

    with pytest.raises(ServerError) as error:
        runtime_module.verify_server_stayed_up(SERVER, FakeRuntime([True, False], logs))

    assert str(error.value) == "Server 'alpha' stopped straight after starting and no log was captured"
    assert error.value.hint == hint
    assert capsys.readouterr().out == ""


def test_log_lines_are_stripped_of_terminal_codes(monkeypatch, clock):
    set_window(monkeypatch, "1")
    logs = "\x1b[31mbad config\x1b[0m\r\n\x1b]0;title\x07\r\n"

    with pytest.raises(ServerError, match="after starting: bad config$"):
        runtime_module.verify_server_stayed_up(SERVER, FakeRuntime([False], logs))


@pytest.mark.parametrize("when", ["liveness", "logs"])
def test_docker_daemon_problem_is_not_reported_as_an_exit(monkeypatch, clock, when):
    set_window(monkeypatch, "1")
    problem = runtime_module.DockerUnavailableError("daemon gone")
    runtime = FakeRuntime([problem]) if when == "liveness" else FakeRuntime([False], problem)

    with pytest.raises(runtime_module.DockerUnavailableError):
        runtime_module.verify_server_stayed_up(SERVER, runtime)


def test_exited_container_reports_the_container_log(monkeypatch, clock):
    set_window(monkeypatch, "1")
    monkeypatch.setattr(
        runtime_module, "resolve_runtime_metadata", lambda server: {"container_name": "alphagsm-alpha"}
    )
    monkeypatch.setattr(
        runtime_module, "get_container_spec", lambda server: {"container_name": "alphagsm-alpha"}
    )
    monkeypatch.setattr(
        runtime_module.ContainerRuntime, "_run_check_output",
        staticmethod(lambda command, text=False: "false\n"),
    )
    monkeypatch.setattr(
        runtime_module.sp, "run",
        lambda command, **kwargs: SimpleNamespace(
            returncode=0, stdout="starting\n", stderr="Error: Invalid or corrupt jarfile\n"
        ),
    )

    with pytest.raises(ServerError, match="Invalid or corrupt jarfile"):
        runtime_module.verify_server_stayed_up(SERVER, runtime_module.ContainerRuntime())


def test_cli_exits_1_with_log_lines_before_the_error(monkeypatch, tmp_path, capsys, clock):
    main_module = importlib.import_module("core.main")
    monkeypatch.setattr(main_module.servermodule, "DATAPATH", str(tmp_path / "conf"))
    monkeypatch.setattr(main_module, "DEBUG", False)
    monkeypatch.setattr(main_module, "stderr", sys.stderr)
    monkeypatch.setattr(main_module, "stdout", sys.stdout)
    assert main_module.main("alphagsm", ["x", "create", "minecraft.vanilla"]) == 0
    capsys.readouterr()
    set_window(monkeypatch, "1")
    logs = "Error: Invalid or corrupt jarfile\n"
    monkeypatch.setattr(
        server_module.Server, "run_command",
        lambda self, command, *a, **k: runtime_module.verify_server_stayed_up(
            self, FakeRuntime([False], logs)
        ),
    )

    status = main_module.main("alphagsm", ["x", "start"])

    captured = capsys.readouterr()
    assert status == 1
    assert captured.out == "Last log lines:\n  Error: Invalid or corrupt jarfile\n"
    assert captured.err.splitlines() == [
        "Error: Server 'x' stopped straight after starting: Error: Invalid or corrupt jarfile",
        "Hint: See the full log: alphagsm x logs",
    ]
