"""A server that was created but never set up says so instead of leaking a missing key."""

from types import SimpleNamespace

import pytest

import server.server as server_module
from server import ServerError


class NoRuntime:
    """A runtime that must never launch anything."""

    def is_running(self, server):
        return False

    def kill(self, server):
        raise AssertionError("kill reached the runtime")

    def start(self, server, *args, **kwargs):
        raise AssertionError("start reached the runtime")


@pytest.fixture
def created_only(monkeypatch, tmp_path):
    monkeypatch.setattr(server_module, "DATAPATH", str(tmp_path))
    monkeypatch.setattr(server_module.crontab, "CronTab",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("crontab touched")))
    monkeypatch.setattr(server_module.runtime_module, "get_runtime", lambda server: NoRuntime())
    server_module.Server("mc", "minecraft.vanilla")
    return server_module.Server("mc")


@pytest.mark.parametrize("command", ["start", "info", "backup", "restore", "wipe", "query", "activate"])
def test_start_before_setup_says_not_set_up(created_only, command):
    with pytest.raises(ServerError) as caught:
        created_only.run_command(command)
    assert str(caught.value) == "Server 'mc' isn't set up yet"
    assert caught.value.hint == "Run alphagsm mc setup"
    assert "exe_name" not in str(caught.value)


@pytest.mark.parametrize("command", ["setup", "set", "dump", "status", "doctor", "help", "assets",
                                     "create", "stop", "kill", "send", "deactivate", "mod"])
def test_exempt_commands_skip_the_guard(created_only, command):
    created_only.require_setup(command)


def test_status_before_setup_still_works(created_only, monkeypatch):
    calls = []
    monkeypatch.setattr(server_module.Server, "status", lambda self, *a, **k: calls.append("status"))
    created_only.run_command("status")
    assert calls == ["status"]


def test_set_up_server_passes_the_guard(created_only):
    created_only.data.update({"dir": "/srv/mc", "port": 25565, "exe_name": "server.jar"})
    created_only.require_setup("start")


def test_module_without_configure_has_nothing_to_require(monkeypatch):
    server = server_module.Server.__new__(server_module.Server)
    server.name = "fake"
    server.data = {"module": "fake"}
    server.module = SimpleNamespace()
    server.require_setup("start")


def test_server_error_hint_defaults_to_none():
    assert ServerError("boom").hint is None
    assert ServerError("boom", "detail").args == ("boom", "detail")


@pytest.mark.parametrize("command, message", [
    ("stop", "Can't stop a server that isn't running"),
    ("kill", "Can't kill a server that isn't running"),
])
def test_stop_and_kill_before_setup_report_not_running(created_only, command, message):
    with pytest.raises(ServerError) as caught:
        created_only.run_command(command)
    assert message in str(caught.value)
    assert caught.value.hint is None


@pytest.fixture
def created_paper(created_only):
    server_module.Server("pp", "minecraft.paper")
    return server_module.Server("pp")


@pytest.mark.parametrize("action", ["apply", "cleanup"])
def test_mod_actions_that_touch_files_need_setup(created_paper, action):
    with pytest.raises(ServerError) as caught:
        created_paper.run_command("mod", action)
    assert str(caught.value) == "Server 'pp' isn't set up yet"


def test_mod_list_before_setup_still_works(created_paper, capsys):
    created_paper.run_command("mod", "list")
    assert "desired" in capsys.readouterr().out
