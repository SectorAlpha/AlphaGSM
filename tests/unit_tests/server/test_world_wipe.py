"""World deletion must preview, confirm, and stay within the installation."""

from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from server import Server, ServerError
import server.runtime as runtime_module
from utils.cmdparse.cmdparse import parse


@pytest.fixture(autouse=True)
def operator_terminal(monkeypatch):
    """Confirmations are answered by mocking input(), so these tests stand in for a terminal."""
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)


@pytest.fixture
def world_server(tmp_path, monkeypatch):
    (tmp_path / "world").mkdir()
    (tmp_path / "world" / "level.dat").write_text("world data")
    (tmp_path / "server.properties").write_text("configuration")
    (tmp_path / "plugins").mkdir()
    (tmp_path / "plugins" / "example.jar").write_text("plugin")
    monkeypatch.setattr(runtime_module, "check_server_running", lambda server: False)
    return SimpleNamespace(
        name="example", data={"dir": str(tmp_path)},
        module=SimpleNamespace(wipe_paths=["world"]),
    )


@pytest.mark.parametrize("answer", ["", "n", "no", "anything else"])
def test_wipe_previews_and_cancels_by_default(world_server, monkeypatch, capsys, tmp_path, answer):
    def confirm(prompt):
        assert str(tmp_path / "world") in capsys.readouterr().out
        assert "[y/N]" in prompt
        return answer
    monkeypatch.setattr("builtins.input", confirm)

    Server.wipe(world_server)

    assert (tmp_path / "world" / "level.dat").read_text() == "world data"
    assert "cancel" in capsys.readouterr().out.lower()


@pytest.mark.parametrize("command", ["wipe", "reset-world"])
@pytest.mark.parametrize("yes", [False, True])
def test_wipe_confirmed_removes_only_previewed_world(world_server, monkeypatch, capsys, tmp_path, yes, command):
    def confirm(_prompt):
        assert not yes, "-Y must skip the confirmation prompt"
        return "yes"
    monkeypatch.setattr("builtins.input", confirm)
    args, options = parse(["-Y"] if yes else [], Server.default_command_args[command])

    Server.wipe(world_server, *args, **options)

    output = capsys.readouterr().out
    assert str(tmp_path / "world") in output
    assert "contents" in output
    assert not (tmp_path / "world").exists()
    assert (tmp_path / "server.properties").read_text() == "configuration"
    assert (tmp_path / "plugins" / "example.jar").read_text() == "plugin"


def test_hard_wipe_reinstalls_and_restores_configuration(world_server, tmp_path):
    config = tmp_path / "server.properties"
    installed = []

    def install(server):
        installed.append(server)
        (tmp_path / "binary").write_text("new server")

    world_server.module.install = install
    world_server.module.get_hard_wipe_preserve_paths = lambda server: ["server.properties"]

    Server.wipe(world_server, yes=True, mode="hard")

    assert installed == [world_server]
    assert not (tmp_path / "world").exists()
    assert (tmp_path / "binary").read_text() == "new server"
    assert config.read_text() == "configuration"
    assert not (tmp_path / "plugins").exists()


def test_hard_wipe_restores_configuration_when_install_fails(world_server, tmp_path):
    def install(_server):
        raise RuntimeError("download failed")

    world_server.module.install = install
    world_server.module.get_hard_wipe_preserve_paths = lambda server: ["server.properties"]

    with pytest.raises(RuntimeError, match="download failed"):
        Server.wipe(world_server, yes=True, mode="hard")

    assert (tmp_path / "server.properties").read_text() == "configuration"


def test_wipe_rejects_unknown_mode(world_server):
    with pytest.raises(ServerError, match="soft or hard"):
        Server.wipe(world_server, yes=True, mode="archive")


def test_wipe_eof_does_not_delete(world_server, monkeypatch, tmp_path):
    def no_input(_prompt):
        raise EOFError
    monkeypatch.setattr("builtins.input", no_input)
    Server.wipe(world_server)
    assert (tmp_path / "world").exists()


@pytest.mark.parametrize("bad_path", ["", ".", "..", "../outside", "/tmp/outside", "world/.."])
def test_wipe_rejects_unsafe_paths_before_deleting_anything(world_server, bad_path, tmp_path):
    world_server.module.wipe_paths = ["world", bad_path]
    with pytest.raises(ServerError, match="[Uu]nsafe"):
        Server.wipe(world_server, yes=True)
    assert (tmp_path / "world").exists()


@pytest.mark.parametrize("path", ["linked", "linked/world"])
def test_wipe_rejects_symlinked_targets_and_parents(world_server, tmp_path, path):
    (tmp_path / "linked").symlink_to(tmp_path, target_is_directory=True)
    world_server.module.wipe_paths = [path]
    with pytest.raises(ServerError, match="[Ss]ymlink"):
        Server.wipe(world_server, yes=True)
    assert (tmp_path / "world" / "level.dat").exists()


def test_wipe_refuses_server_started_during_confirmation(world_server, monkeypatch, tmp_path):
    def confirm(_prompt):
        monkeypatch.setattr(runtime_module, "check_server_running", lambda server: True)
        return "yes"
    monkeypatch.setattr("builtins.input", confirm)
    with pytest.raises(ServerError, match="running"):
        Server.wipe(world_server)
    assert (tmp_path / "world").exists()


def test_wipe_refuses_changed_targets_after_confirmation(world_server, monkeypatch, tmp_path):
    def confirm(_prompt):
        (tmp_path / "world").rename(tmp_path / "original")
        (tmp_path / "world").mkdir()
        return "yes"
    monkeypatch.setattr("builtins.input", confirm)
    with pytest.raises(ServerError, match="changed"):
        Server.wipe(world_server)
    assert (tmp_path / "world").exists()
    assert (tmp_path / "original" / "level.dat").exists()


def test_wipe_empty_plan_needs_no_confirmation(world_server, monkeypatch, capsys):
    world_server.module.wipe_paths = ["missing"]
    monkeypatch.setattr("builtins.input", lambda prompt: pytest.fail("unexpected prompt"))
    Server.wipe(world_server)
    assert "No world" in capsys.readouterr().out


@pytest.mark.parametrize("failure", ["clear", "install", "restore"])
def test_hard_wipe_keeps_durable_recovery_after_destructive_failure(
        world_server, tmp_path, monkeypatch, capsys, failure):
    import server.worlds as worlds
    recovery = tmp_path.parent / (tmp_path.name + "-recovery")
    recovery.mkdir()
    def stage_recovery(**kwargs):
        assert kwargs["dir"] == tmp_path.parent
        return str(recovery)
    monkeypatch.setattr(worlds.tempfile, "mkdtemp", stage_recovery)
    world_server.module.get_hard_wipe_preserve_paths = lambda server: ["server.properties"]
    world_server.module.install = lambda server: None
    if failure == "clear":
        def interrupt_clear(root):
            (root / "server.properties").unlink()
            raise KeyboardInterrupt
        monkeypatch.setattr(worlds, "_clear_install_directory", interrupt_clear)
    elif failure == "install":
        def interrupt_install(server):
            raise KeyboardInterrupt
        world_server.module.install = interrupt_install
    else:
        original_copy = worlds.shutil.copy2
        def fail_restore(source, destination, *args, **kwargs):
            if Path(source).is_relative_to(recovery):
                raise OSError("restore disk full")
            return original_copy(source, destination, *args, **kwargs)
        monkeypatch.setattr(worlds.shutil, "copy2", fail_restore)
    with pytest.raises((KeyboardInterrupt, OSError)):
        Server.wipe(world_server, yes=True, mode="hard")
    assert (recovery / "server.properties").read_bytes() == b"configuration"
    assert str(recovery) in capsys.readouterr().out


def test_hard_wipe_removes_recovery_after_success_or_cancellation(
        world_server, tmp_path, monkeypatch):
    import server.worlds as worlds
    world_server.module.install = lambda server: None
    world_server.module.get_hard_wipe_preserve_paths = lambda server: ["server.properties"]
    monkeypatch.setattr("builtins.input", lambda prompt: "no")
    for yes in (False, True):
        recovery = tmp_path.parent / (tmp_path.name + "-recovery")
        recovery.mkdir()
        monkeypatch.setattr(worlds.tempfile, "mkdtemp", lambda **kwargs: str(recovery))
        Server.wipe(world_server, yes=yes, mode="hard")
        assert not recovery.exists()


@pytest.mark.parametrize("interrupt", [False, True])
def test_hard_wipe_with_protected_install_parent_uses_external_recovery(
        world_server, tmp_path, monkeypatch, capsys, interrupt):
    import server.worlds as worlds
    recovery = tmp_path.parent / (tmp_path.name + "-external-recovery")
    mkdir = worlds.tempfile.mkdtemp
    def stage_recovery(**kwargs):
        if kwargs.get("dir") == tmp_path.parent:
            raise PermissionError("shared install parent is read-only")
        assert "dir" not in kwargs
        return mkdir(dir=tmp_path.parent, prefix=recovery.name)
    monkeypatch.setattr(worlds.tempfile, "mkdtemp", stage_recovery)
    world_server.module.get_hard_wipe_preserve_paths = lambda server: ["server.properties"]
    def install(server):
        (tmp_path / "binary").write_bytes(b"new payload")
        if interrupt:
            raise KeyboardInterrupt
    world_server.module.install = install
    if interrupt:
        with pytest.raises(KeyboardInterrupt):
            Server.wipe(world_server, yes=True, mode="hard")
        retained = list(tmp_path.parent.glob(recovery.name + "*"))
        assert len(retained) == 1
        assert (retained[0] / "server.properties").read_bytes() == b"configuration"
        assert str(retained[0]) in capsys.readouterr().out
    else:
        Server.wipe(world_server, yes=True, mode="hard")
        assert not list(tmp_path.parent.glob(recovery.name + "*"))
    assert (tmp_path / "server.properties").read_bytes() == b"configuration"


def test_hard_wipe_rejects_temporary_fallback_inside_the_installation(
        world_server, tmp_path, monkeypatch):
    import server.worlds as worlds
    def stage_recovery(**kwargs):
        if "dir" in kwargs:
            raise PermissionError("shared install parent is read-only")
        recovery = tmp_path / "unsafe-temporary"
        recovery.mkdir()
        return str(recovery)
    monkeypatch.setattr(worlds.tempfile, "mkdtemp", stage_recovery)
    world_server.module.install = lambda server: pytest.fail("must not delete or install")
    with pytest.raises(ServerError, match="outside"):
        Server.wipe(world_server, yes=True, mode="hard")
    assert (tmp_path / "server.properties").read_bytes() == b"configuration"
