"""The isolated loader trial must preserve operator data and process boundaries."""

from copy import deepcopy
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

import gamemodules.frozenflameserver as module


@pytest.fixture
def server_and_sdk(tmp_path, monkeypatch):
    install = tmp_path / "game install with spaces"
    install.mkdir()
    executable = "operator launcher $.sh"
    (install / executable).write_text("#!/bin/sh\n")
    bundled = install / "FrozenFlame/Binaries/Linux/steamclient.so"
    bundled.parent.mkdir(parents=True)
    bundled.write_bytes(b"original bundled client")
    sdk = tmp_path / "managed SteamCMD with spaces/linux64"
    sdk.mkdir(parents=True)
    (sdk / "steamclient.so").write_bytes(b"managed client")
    monkeypatch.setattr(module.steamcmd, "STEAMCMD_DIR", str(sdk.parent))
    monkeypatch.setattr(module.runtime_module, "PLATFORM", "linux")
    server = SimpleNamespace(name="fixture", module=module, data={
        "dir": str(install), "exe_name": executable, "port": 28888, "queryport": 28889})
    return server, sdk, bundled


def test_loader_preference_preserves_launcher_settings_world_paths_and_shared_sdk(
        server_and_sdk, tmp_path, monkeypatch):
    server, sdk, bundled = server_and_sdk
    home = tmp_path / "existing home"
    shared = home / ".steam/sdk64/steamclient.so"
    shared.parent.mkdir(parents=True)
    shared.write_bytes(b"shared SDK must not be replaced")
    world = Path(server.data["dir"]) / "FrozenFlame/Saved/SaveGames/world.sav"
    world.parent.mkdir(parents=True)
    world.write_bytes(b"existing world")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / "data"))
    monkeypatch.setenv("LD_LIBRARY_PATH", "/operator/custom libs:/operator/second")
    monkeypatch.setenv("SDK_TRIAL_PRIVATE_CANARY", "never-expose-this-value")
    original = deepcopy(server.data)
    native, cwd = module.get_start_command(server)

    command, process_cwd = module.get_process_start_command(server)

    assert command == ["env", "LD_LIBRARY_PATH=" + str(sdk)
                       + ":/operator/custom libs:/operator/second", *native]
    assert command[2] == "./operator launcher $.sh"
    assert "-Port=28888" in command and "-QueryPort=28889" in command
    assert process_cwd == cwd == server.data["dir"]
    assert server.data == original
    assert os.environ["HOME"] == str(home)
    assert os.environ["XDG_CONFIG_HOME"] == str(home / "config")
    assert os.environ["XDG_DATA_HOME"] == str(home / "data")
    assert os.environ["LD_LIBRARY_PATH"] == "/operator/custom libs:/operator/second"
    assert "never-expose-this-value" not in repr(command)
    assert all(not value.startswith(("HOME=", "XDG_", "LD_PRELOAD=", "-UserDir=")) for value in command)
    assert shared.read_bytes() == b"shared SDK must not be replaced"
    assert bundled.read_bytes() == b"original bundled client"
    assert world.read_bytes() == b"existing world"


@pytest.mark.parametrize("inherited", [None, ""])
def test_empty_library_path_does_not_add_a_current_directory_search_entry(
        server_and_sdk, monkeypatch, inherited):
    server, sdk, _ = server_and_sdk
    if inherited is None:
        monkeypatch.delenv("LD_LIBRARY_PATH", raising=False)
    else:
        monkeypatch.setenv("LD_LIBRARY_PATH", inherited)
    command, _ = module.get_process_start_command(server)
    assert command[1] == "LD_LIBRARY_PATH=" + str(sdk)
    assert not command[1].endswith(":")


@pytest.mark.parametrize("platform", ["windows", "macos"])
def test_other_platforms_keep_the_original_process_command(server_and_sdk, monkeypatch, platform):
    server, _, _ = server_and_sdk
    monkeypatch.setattr(module.runtime_module, "PLATFORM", platform)
    assert module.get_process_start_command(server) == module.get_start_command(server)


def test_missing_managed_sdk_keeps_the_original_command(server_and_sdk):
    server, sdk, _ = server_and_sdk
    (sdk / "steamclient.so").unlink()
    assert module.get_process_start_command(server) == module.get_start_command(server)


def test_container_builder_never_receives_the_host_loader_preference(server_and_sdk, monkeypatch):
    server, sdk, _ = server_and_sdk
    captured = {}

    def container_spec(current_server, **kwargs):
        captured.update(kwargs)
        command, cwd = kwargs["get_start_command"](current_server)
        return {"command": command, "cwd": cwd}

    monkeypatch.setattr(module.runtime_module, "build_container_spec", container_spec)
    spec = module.get_container_spec(server)
    assert spec["command"] == module.get_start_command(server)[0]
    assert spec["command"][0] == "./operator launcher $.sh"
    assert str(sdk) not in repr(spec)
    assert captured["extra"]["run_as_host_user"] is True


def test_process_runtime_uses_the_existing_process_launch_hook(server_and_sdk, monkeypatch):
    server, sdk, _ = server_and_sdk
    captured = {}
    monkeypatch.delenv("LD_LIBRARY_PATH", raising=False)
    monkeypatch.setattr(module.runtime_module, "assert_host_install_requirements", lambda *args, **kwargs: None)
    monkeypatch.setattr(module.runtime_module, "resolve_runtime_metadata", lambda current_server: {"runtime": "process"})
    monkeypatch.setattr(module.runtime_module.platform_support, "validate_process_command", lambda *args, **kwargs: None)

    def start(name, command, cwd, **kwargs):
        captured.update(name=name, command=command, cwd=cwd)

    monkeypatch.setattr(module.runtime_module.screen, "start_screen", start)
    module.runtime_module.ProcessRuntime().start(server)
    assert captured["name"] == server.name
    assert captured["command"][:2] == ["env", "LD_LIBRARY_PATH=" + str(sdk)]
    assert captured["command"][2] == "./operator launcher $.sh"
    assert captured["cwd"] == server.data["dir"]
