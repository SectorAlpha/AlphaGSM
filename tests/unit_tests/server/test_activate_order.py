"""`activate` only registers start-on-boot once the server has started."""

import importlib
import io
from types import SimpleNamespace

import pytest

import core.program
import server.errors as errors_module
import server.server as server_module
from server import ServerError

# `core` re-exports the main() function under the submodule's name.
main_module = importlib.import_module("core.main")
PROGRAM = "/opt/alphagsm/alphagsm"


class FakeJob:
    def __init__(self, command):
        self.command = command
        self.slices = SimpleNamespace(special="@reboot")

    def is_enabled(self):
        return True

    def every_reboot(self):
        return None


class FakeCronTab(list):
    """Stands in for the user's crontab so the real one is never touched."""

    writes = 0

    def new(self, command):
        self.append(FakeJob(command))
        return self[-1]

    def remove(self, job):
        super().remove(job)

    def write(self):
        self.writes += 1


@pytest.fixture
def cron(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    table = FakeCronTab()
    monkeypatch.setattr(server_module.crontab, "CronTab", lambda *a, **k: table)
    monkeypatch.setattr(core.program, "PATH", PROGRAM, raising=False)
    monkeypatch.setattr(server_module.runtime_module, "check_server_running", lambda server: False)
    return table


def make_server(start=lambda: None):
    server = object.__new__(server_module.Server)
    server.name = "mc"
    server.start = start
    return server


def fail_start():
    raise ServerError("Server exited straight away")


def test_activate_does_not_write_crontab_when_start_fails(cron):
    with pytest.raises(ServerError):
        make_server(fail_start).activate()

    assert cron == []
    assert cron.writes == 0


def test_activate_leaves_an_existing_entry_alone_when_start_fails(cron):
    cron.append(FakeJob(PROGRAM + " other start"))

    with pytest.raises(ServerError):
        make_server(fail_start).activate()

    assert [job.command for job in cron] == [PROGRAM + " other start"]
    assert cron.writes == 0


def test_activate_writes_crontab_after_a_successful_start(cron):
    events = []
    cron.write = lambda: events.append("write")

    make_server(lambda: events.append("start")).activate()

    assert events == ["start", "write"]
    assert [job.command for job in cron] == [PROGRAM + " mc start"]


def test_activate_with_delay_writes_crontab_without_starting(cron):
    make_server(fail_start).activate(start=False)

    assert [job.command for job in cron] == [PROGRAM + " mc start"]
    assert cron.writes == 1


def test_deactivate_without_entry_says_not_active(cron, monkeypatch, capsys):
    server = make_server()
    server.module = SimpleNamespace(commands=(), command_args={}, command_descriptions={})
    server.data = {}
    monkeypatch.setattr(main_module, "load_server", lambda tag, quiet=False: server)

    code = main_module._run_one_unlocked("alphagsm", (None, "mc"), "deactivate", [])

    assert code == 0
    assert "mc was not activated" in capsys.readouterr().out
    assert cron.writes == 0


HINT = "Hint: Install cron or allow your user to use crontab, then try again."
NO_CRONTAB = "Can't read crontab; No crontab program 'crontab'"


def expected_crontab_hint(action):
    if errors_module._on_windows():
        return ("Hint: {} isn't supported on Windows; use Task Scheduler to start the "
                "server at boot, or start it manually.".format(action))
    return HINT


def run_activate(monkeypatch, tmp_path, server, *args, command="activate"):
    """Run `alphagsm mc activate` through the CLI entry point.

    Returns the exit status and the lines written to standard error.
    """
    errors = io.StringIO()
    # core.main binds sys.stderr at import, so capsys can't see what it writes.
    monkeypatch.setattr(main_module, "stderr", errors)
    server.module = SimpleNamespace(commands=(), command_args={}, command_descriptions={})
    server.data = {}
    server.require_setup = lambda *a, **k: None
    monkeypatch.setattr(main_module.servermodule, "DATAPATH", str(tmp_path))
    monkeypatch.setattr(main_module, "load_server", lambda tag, quiet=False: server)
    code = main_module.main("alphagsm", ["mc", command, *args])
    return code, errors.getvalue().splitlines()


def test_activate_without_a_usable_crontab_does_not_start(cron, monkeypatch, tmp_path):
    started = []

    def unreadable(*args, **kwargs):
        raise OSError(NO_CRONTAB)

    monkeypatch.setattr(server_module.crontab, "CronTab", unreadable)

    code, errors = run_activate(monkeypatch, tmp_path, make_server(lambda: started.append(True)))

    assert code == 4
    assert started == []
    assert errors == ["Error: Can't activate mc: " + NO_CRONTAB, expected_crontab_hint("activate")]


@pytest.mark.parametrize("failing", ["read", "write"])
def test_activate_failing_after_start_says_server_is_running(
        cron, monkeypatch, tmp_path, failing):
    started = []

    def fail():
        raise OSError("crontab: permission\ndenied\n")

    def open_crontab(*args, **kwargs):
        if failing == "read" and started:
            fail()
        return cron

    monkeypatch.setattr(server_module.crontab, "CronTab", open_crontab)
    cron.write = fail

    code, errors = run_activate(monkeypatch, tmp_path, make_server(lambda: started.append(True)))

    assert code == 4
    assert started == [True]
    assert errors == [
        "Error: Can't activate mc: crontab: permission denied. "
        "The server is running but won't restart automatically.",
        expected_crontab_hint("activate"),
    ]


def test_activate_with_delay_does_not_claim_a_stopped_server_is_running(
        cron, monkeypatch, tmp_path):
    def fail():
        raise OSError("crontab: permission denied")

    cron.write = fail

    code, errors = run_activate(monkeypatch, tmp_path, make_server(fail_start), "--delay")

    assert code == 4
    assert errors[0].startswith("Error: Can't activate mc: ")
    assert "running" not in errors[0]


def test_deactivate_without_a_usable_crontab_does_not_stop(cron, monkeypatch, tmp_path):
    stopped = []

    def unreadable(*args, **kwargs):
        raise OSError(NO_CRONTAB)

    monkeypatch.setattr(server_module.crontab, "CronTab", unreadable)
    monkeypatch.setattr(server_module.runtime_module, "check_server_running", lambda server: True)
    server = make_server()
    server.stop = lambda: stopped.append(True)

    code, errors = run_activate(monkeypatch, tmp_path, server, command="deactivate")

    assert code == 4
    assert stopped == []
    assert errors == ["Error: Can't deactivate mc: " + NO_CRONTAB, expected_crontab_hint("deactivate")]


@pytest.mark.parametrize("command", ["activate", "deactivate"])
def test_crontab_hint_on_windows_says_activate_is_not_supported(
        cron, monkeypatch, tmp_path, command):
    def unreadable(*args, **kwargs):
        raise OSError(NO_CRONTAB)

    monkeypatch.setattr(server_module.crontab, "CronTab", unreadable)
    monkeypatch.setattr(errors_module, "_on_windows", lambda: True)

    code, errors = run_activate(monkeypatch, tmp_path, make_server(), command=command)

    assert code == 4
    assert errors[0] == "Error: Can't {} mc: {}".format(command, NO_CRONTAB)
    assert errors[1] == (
        "Hint: {} isn't supported on Windows; use Task Scheduler to start the "
        "server at boot, or start it manually.".format(command))


def test_crontab_error_hint_follows_os_name(monkeypatch):
    monkeypatch.setattr(errors_module.os, "name", "nt")
    windows = errors_module.CrontabError("mc", OSError("no crontab"))
    monkeypatch.setattr(errors_module.os, "name", "posix")
    posix = errors_module.CrontabError("mc", OSError("no crontab"), action="deactivate")

    assert "isn't supported on Windows" in windows.hint
    assert windows.reason == "Can't activate mc: no crontab"
    assert posix.hint == HINT
    assert posix.reason == "Can't deactivate mc: no crontab"


def test_deactivate_failing_to_write_crontab_is_a_crontab_error(cron):
    cron.append(FakeJob(PROGRAM + " mc start"))

    def fail():
        raise OSError("crontab: permission denied")

    cron.write = fail

    with pytest.raises(errors_module.CrontabError) as error:
        make_server().deactivate()

    assert error.value.reason == "Can't deactivate mc: crontab: permission denied"
    assert error.value.hint == expected_crontab_hint("deactivate")
