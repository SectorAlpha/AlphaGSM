"""`activate` only registers start-on-boot once the server has started."""

import importlib
from types import SimpleNamespace

import pytest

import core.program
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
