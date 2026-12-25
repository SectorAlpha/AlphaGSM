"""AlphaGSM's own folders are never group-writable, and unsafe ones say how to fix them."""

import os
import shlex
import stat

import pytest

import server.runtime as runtime_module
import screen.screen as screen_module
from screen.backend import ProcessBackend
from utils import state_io

# pylint: disable=protected-access
pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits")


@pytest.fixture(autouse=True)
def _group_umask():
    """Run with the umask that made Ubuntu hosts create group-writable folders."""
    previous = os.umask(0o002)
    yield
    os.umask(previous)


def _mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def test_new_state_dirs_are_not_group_writable(tmp_path):
    leaf = tmp_path / "home" / "conf"

    state_io.make_state_dirs(leaf)

    assert _mode(leaf) == 0o700
    assert not _mode(leaf.parent) & 0o022


def test_existing_dirs_are_left_alone(tmp_path):
    existing = tmp_path / "shared"
    existing.mkdir()
    existing.chmod(0o775)

    state_io.make_state_dirs(existing / "conf")
    state_io.make_state_dirs(existing)

    assert _mode(existing) == 0o775


def test_a_file_in_the_way_is_reported(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")

    with pytest.raises(FileExistsError):
        state_io.make_state_dirs(blocker)
    with pytest.raises(NotADirectoryError):
        state_io.make_state_dirs(blocker / "conf")


def test_state_lock_creates_folders_without_group_write(tmp_path):
    definition = tmp_path / "home" / "conf" / "alpha.json"

    with state_io.state_lock(definition):
        pass

    assert not _mode(definition.parent) & 0o022
    assert not _mode(definition.parent.parent) & 0o022


def test_screen_log_and_config_folders_are_not_group_writable(monkeypatch, tmp_path):
    home = tmp_path / "home"
    monkeypatch.setattr(screen_module.settings, "_user", _core_settings(home), raising=False)
    monkeypatch.setattr(screen_module, "SCREENRC", str(home / "screenrc"))
    monkeypatch.setattr(screen_module, "LOGPATH", str(home / "logs"))

    screen_module.write_screenrc()
    ProcessBackend._ensure_log_dir(type("Backend", (), {"_log_path": str(home / "logs")})())

    assert not _mode(home) & 0o022
    assert not _mode(home / "logs") & 0o022


def _core_settings(home):
    from utils.settings._settings import SettingsSection
    return SettingsSection({"core": SettingsSection({}, {"alphagsm_path": str(home)})}, {})


@pytest.mark.parametrize("folder", ["plain", "with space"])
def test_group_writable_error_includes_fix_command(tmp_path, folder):
    path = tmp_path / folder
    path.mkdir()
    path.chmod(0o775)

    with pytest.raises(runtime_module.RuntimeError, match="group- or world-writable") as error:
        runtime_module._validate_secure_runtime_directory(
            str(path), os.lstat(path), os.geteuid())

    assert error.value.hint == "Run: chmod go-w " + shlex.quote(str(path))
    assert _mode(path) == 0o775
