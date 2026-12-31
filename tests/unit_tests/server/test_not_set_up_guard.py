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


@pytest.fixture
def created_tf2(created_only):
    server_module.Server("tf", "teamfortress2")
    return server_module.Server("tf")


def test_map_add_and_list_before_setup_edit_the_desired_maps(created_tf2, capsys):
    # The binary acceptance check adds a curated map to a created-only TF2 server.
    created_tf2.run_command("map", "add", "curated", "cp_granary_pro_rc8")
    created_tf2.run_command("map", "list")
    desired = created_tf2.data["maps"]["desired"]["curated"]
    assert [entry["requested_id"] for entry in desired] == ["cp_granary_pro_rc8"]
    assert "cp_granary_pro_rc8" in capsys.readouterr().out


def test_map_apply_needs_setup(created_tf2):
    with pytest.raises(ServerError) as caught:
        created_tf2.run_command("map", "apply")
    assert str(caught.value) == "Server 'tf' isn't set up yet"
    assert caught.value.hint == "Run alphagsm tf setup"


@pytest.mark.parametrize("command, action", [("map", "add"), ("map", "list"), ("map", None),
                                             ("mod", "add"), ("mod", "remove"), ("mod", None)])
def test_desired_state_actions_skip_the_guard(created_tf2, command, action):
    created_tf2.require_setup(command, action)


@pytest.mark.parametrize("command, action", [("map", "apply"), ("mod", "apply"), ("mod", "cleanup")])
def test_file_changing_actions_hit_the_guard(created_tf2, command, action):
    with pytest.raises(ServerError):
        created_tf2.require_setup(command, action)


def test_logs_before_setup_says_not_set_up(created_only):
    # A server that was never set up has never run, so it has no console log to show.
    with pytest.raises(ServerError) as caught:
        created_only.run_command("logs", lines=100)
    assert str(caught.value) == "Server 'mc' isn't set up yet"


@pytest.fixture
def created_l4d2(created_only):
    server_module.Server("l4", "l4d2server")
    return server_module.Server("l4")


def test_workshop_list_before_setup_shows_the_staged_items(created_l4d2, capsys):
    # The L4D2 smoke test lists workshop downloads on a created-only server.
    created_l4d2.run_command("workshop", "list")
    assert "items" in capsys.readouterr().out


def test_workshop_download_needs_setup(created_l4d2):
    with pytest.raises(ServerError) as caught:
        created_l4d2.run_command("workshop", "download", "item", "214630948")
    assert str(caught.value) == "Server 'l4' isn't set up yet"
    assert caught.value.hint == "Run alphagsm l4 setup"
