"""Guarded folder provisioning uses core state locks without a source checkout."""

import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[3]
pytestmark = pytest.mark.timeout(60)


@pytest.fixture
def cli(tmp_path):
    config = tmp_path / "system.conf"
    config.write_text(f"[core]\nalphagsm_path={tmp_path / 'profile'}\n[server]\ndatapath={tmp_path / 'data'}\n[runtime]\nbackend=process\n[process]\nbackend=subprocess\n")
    user = tmp_path / "user.conf"
    user.write_text("")
    env = dict(os.environ, ALPHAGSM_CONFIG_LOCATION=str(config), ALPHAGSM_USERCONFIG_LOCATION=str(user))
    env.pop("PYTHONPATH", None)

    def run(mode="create", server="Friday", folder=None, setup=None, module="terraria.vanilla"):
        return subprocess.run([sys.executable, str(ROOT / "alphagsm"), "desktop", "installation-folder",
                               mode, server, module, str(folder or tmp_path / "Games with spaces"),
                               json.dumps(setup)], env=env, cwd=tmp_path, text=True, capture_output=True, check=False)
    return run


def test_binary_protocol_create_remembers_exact_folder_without_installing(cli, tmp_path):
    folder = tmp_path / "Games with spaces"
    result = cli(folder=folder)
    assert result.returncode == 0, result.stderr
    definition = tmp_path / "data/Friday.json"
    assert json.loads(definition.read_text())["dir"] == str(folder.resolve())
    assert not folder.exists()
    before = definition.read_bytes()
    assert cli(folder=folder).returncode == 1
    assert definition.read_bytes() == before


@pytest.mark.parametrize("folder", ["relative", "/", "/srv/../other", "/srv/invalid\nsecret"])
def test_invalid_folder_fails_before_registering(cli, tmp_path, folder):
    result = cli(folder=folder)
    assert result.returncode == 1
    assert not (tmp_path / "data/Friday.json").exists()
    assert "secret" not in result.stdout + result.stderr


def test_nonempty_new_folder_and_reserved_names_never_create_state(cli, tmp_path):
    folder = tmp_path / "occupied"
    folder.mkdir()
    (folder / "keep").write_text("operator data")
    assert cli(folder=folder).returncode == 1
    for server in ("../outside", "all", "2", "Friday.secrets", "-R"):
        assert cli(server=server).returncode == 1
    assert not (tmp_path / "data/Friday.json").exists()
    assert (folder / "keep").read_text() == "operator data"


def test_setup_reuses_persisted_directory_and_never_relocates_installed_files(cli, tmp_path):
    folder = tmp_path / "original"
    assert cli(folder=folder).returncode == 0
    folder.mkdir()
    (folder / "keep").write_text("installed data")
    before = (tmp_path / "data/Friday.json").read_bytes()
    result = cli(mode="setup", folder=tmp_path / "other", setup=["--noask"])
    assert result.returncode == 1
    assert (tmp_path / "data/Friday.json").read_bytes() == before
    assert (folder / "keep").read_text() == "installed data"


@pytest.mark.parametrize("change_directory,configure_raises", [(False, False), (True, False), (True, True)])
def test_setup_guard_stays_in_process_streams_logs_and_checks_before_install(monkeypatch, tmp_path, capsys, change_directory, configure_raises):
    from core.desktop import installation_folder
    from core import program
    from server import server, runtime
    from utils import state_io

    directory = tmp_path / "chosen"
    data_path = tmp_path / "data"
    data_path.mkdir()
    definition = data_path / "Friday.json"
    definition.write_text(json.dumps({"module": "fixture", "dir": str(directory), "keep": "value"}))
    installed = []
    locks = []

    class Data(dict):
        def save(self):
            definition.write_text(json.dumps(self))

    def configure(instance, *_args, **_kwargs):
        locks.append(state_io.held_descriptor(definition))
        if change_directory:
            instance.data["dir"] = str(tmp_path / "wrong")
            instance.data["keep"] = "configured"
            instance.data.save()
        if configure_raises:
            raise RuntimeError("private-configure-failure")
        return (), {}

    module = SimpleNamespace(configure=configure)

    class Server:
        def __init__(self, name):
            self.name = name
            self.data = Data(json.loads(definition.read_text()))
            self.module = module

        def setup(self, *_args, **_kwargs):
            self.module.configure(self)
            installed.append(self.data["dir"])

    core_main = importlib.import_module("core.main")

    def setup(_binary, args):
        assert args == ["Friday", "setup", "--noask", "--eula", "--version", "1.2"]
        print("tracked setup line", flush=True)
        Server("Friday").setup()
        return 0

    monkeypatch.setattr(server, "DATAPATH", str(data_path))
    monkeypatch.setattr(server, "Server", Server)
    monkeypatch.setattr(runtime, "validate_mount_path_identity", lambda _mounts: None)
    monkeypatch.setattr(core_main, "main", setup)
    monkeypatch.setattr(program, "PATH", sys.executable)
    result = installation_folder.main(["setup", "Friday", "fixture", str(directory),
                                       '["--noask","--eula","--version","1.2"]'])
    assert result == int(change_directory)
    assert installed == ([] if change_directory else [str(directory)])
    assert locks and all(lock is not None for lock in locks)
    assert module.configure is configure
    persisted = json.loads(definition.read_text())
    assert persisted["keep"] == ("configured" if change_directory else "value")
    assert persisted["dir"] == str(directory)
    output = capsys.readouterr()
    assert "tracked setup line" in output.out
    assert str(tmp_path / "wrong") not in output.out + output.err
    assert "private-configure-failure" not in output.out + output.err


def test_setup_rejects_a_changed_game_before_persisting_the_folder(cli, tmp_path):
    assert cli().returncode == 0
    definition = tmp_path / "data/Friday.json"
    before = definition.read_bytes()
    result = cli(mode="setup", module="minecraft.vanilla", folder=tmp_path / "other",
                 setup=["--noask", "--unknown"])
    assert result.returncode == 1
    assert "selected game" in result.stderr
    assert definition.read_bytes() == before
