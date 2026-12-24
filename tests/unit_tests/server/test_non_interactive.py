"""Callers without a terminal get a clear error instead of a silent cancel."""

import io
import sys
from types import SimpleNamespace

import pytest

from server import Server, ServerError
import server.runtime as runtime_module
import utils.gamemodules.common as gamemodule_common
from utils.interaction import require_setup_input, require_tty


@pytest.fixture(autouse=True)
def no_terminal(monkeypatch):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)

    def forbidden(*_args):
        raise AssertionError("input() must not be called without a terminal")

    monkeypatch.setattr("builtins.input", forbidden)


@pytest.fixture
def world_server(tmp_path, monkeypatch):
    (tmp_path / "world").mkdir()
    (tmp_path / "server.properties").write_text("configuration")
    monkeypatch.setattr(runtime_module, "check_server_running", lambda server: False)
    return SimpleNamespace(
        name="example", data={"dir": str(tmp_path)},
        module=SimpleNamespace(wipe_paths=["world"], install=lambda server: None),
    )


@pytest.mark.parametrize("mode", ["soft", "hard"])
def test_wipe_without_yes_fails_when_not_a_tty(world_server, tmp_path, mode):
    with pytest.raises(ServerError, match="needs confirmation") as error:
        Server.wipe(world_server, mode=mode)

    assert error.value.hint == "Re-run with --yes"
    assert (tmp_path / "world").is_dir()
    assert not list(tmp_path.parent.glob(".alphagsm-hard-wipe-*"))


def test_wipe_with_yes_needs_no_terminal(world_server, tmp_path):
    Server.wipe(world_server, yes=True)

    assert not (tmp_path / "world").exists()


@pytest.mark.parametrize("call, field", [
    (lambda s: gamemodule_common.configure_port(s, True, None, default_port=1, prompt="Port:"), "port"),
    (lambda s: gamemodule_common.configure_install_dir(s, True, None, prompt="Dir:"), "install directory"),
    (lambda s: gamemodule_common.configure_download_source(
        s, True, default_url="http://x/a.zip", prompt="URL:"), "download URL"),
    (lambda s: gamemodule_common.configure_resolved_download_source(
        s, True, resolve_download=lambda version: ("1", "http://x/a.zip"), prompt="URL:"), "download URL"),
])
def test_prompt_without_tty_names_the_missing_field(call, field):
    server = SimpleNamespace(name="example", data={})

    with pytest.raises(ServerError, match=field) as error:
        call(server)

    assert "--noask" in error.value.hint


def test_prompt_is_not_needed_when_asking_is_off():
    server = SimpleNamespace(name="example", data={})

    assert gamemodule_common.configure_port(server, False, None, default_port=7, prompt="Port:") == 7


def test_connect_refuses_when_not_running(monkeypatch):
    calls = []
    runtime = SimpleNamespace(is_running=lambda server: False, connect=calls.append)
    monkeypatch.setattr(runtime_module, "get_runtime", lambda server: runtime)

    with pytest.raises(ServerError, match="isn't running") as error:
        Server.connect(SimpleNamespace(name="example"))

    assert error.value.hint == "Start it with: alphagsm example start"
    assert not calls


def test_connect_attaches_to_a_running_server(monkeypatch):
    calls = []
    runtime = SimpleNamespace(is_running=lambda server: True, connect=calls.append)
    monkeypatch.setattr(runtime_module, "get_runtime", lambda server: runtime)
    server = SimpleNamespace(name="example")

    Server.connect(server)

    assert calls == [server]


@pytest.mark.parametrize("module_name, ask_field", [
    ("gamemodules.minecraft.custom", "port"),
    ("gamemodules.q3server.main", "port"),
])
def test_module_prompts_name_the_missing_field(module_name, ask_field, tmp_path):
    module = __import__(module_name, fromlist=["configure"])

    class Data(dict):
        def save(self):
            raise AssertionError("must not save")

    server = SimpleNamespace(name="example", data=Data())

    with pytest.raises(ServerError, match=ask_field):
        module.configure(server, True, None, str(tmp_path))


def test_minecraft_eula_prompt_points_at_the_eula_option(tmp_path, monkeypatch):
    from gamemodules.minecraft import custom  # pylint: disable=import-outside-toplevel

    original = custom.require_setup_input

    def only_guard_eula(field, **kwargs):
        if field == "EULA acceptance":
            original(field, **kwargs)

    monkeypatch.setattr(custom, "require_setup_input", only_guard_eula)
    monkeypatch.setattr(custom.gamemodule_common, "require_setup_input", lambda *a, **k: None)
    monkeypatch.setattr("builtins.input", lambda prompt: "")
    server = SimpleNamespace(name="example", data={})

    with pytest.raises(ServerError, match="EULA") as error:
        custom.configure(server, True, 1, str(tmp_path))

    assert "--eula" in error.value.hint


def _closed_stream():
    stream = io.StringIO()
    stream.close()
    return stream


def _broken_stream():
    def isatty():
        raise OSError("bad file descriptor")

    return SimpleNamespace(isatty=isatty)


@pytest.mark.parametrize("stream", [None, _closed_stream(), _broken_stream()], ids=["none", "closed", "broken"])
def test_unusable_stdin_counts_as_no_terminal(monkeypatch, stream):
    monkeypatch.setattr(sys, "stdin", stream)

    with pytest.raises(ServerError, match="needs confirmation"):
        require_tty("Wiping world data")


def test_setup_prompt_message_is_exact():
    with pytest.raises(ServerError) as error:
        require_setup_input("port")

    assert str(error.value) == "Setup needs a value for port: stdin is not a terminal"
