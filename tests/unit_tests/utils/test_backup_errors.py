"""Backup failures say why the archive could not be made."""

import os

import pytest

import utils.backups.backups as backups_module

# pylint: disable=missing-function-docstring

CONFIG = {"profiles": {"snapshot": {"targets": ["world", "server.properties"]}}}


@pytest.fixture(autouse=True)
def _backup_dir(monkeypatch):
    monkeypatch.setattr(backups_module, "BACKUPDIR", "backup")


def _fail(tmp_path, config=None):
    with pytest.raises(backups_module.BackupError) as error:
        backups_module.backup(str(tmp_path), config or CONFIG, "snapshot")
    assert backups_module.list_backups(str(tmp_path)) == []
    return error.value


def test_backup_nothing_to_do_names_missing_targets(tmp_path):
    message = str(_fail(tmp_path))

    assert message == ("Can't back up: nothing to back up, these don't exist in {}: "
                       "world, server.properties".format(tmp_path))


def test_backup_names_only_the_missing_targets(tmp_path):
    (tmp_path / "server.properties").write_text("x")
    (tmp_path / "world").mkdir()

    backups_module.backup(str(tmp_path), CONFIG, "snapshot")

    assert len(backups_module.list_backups(str(tmp_path))) == 1


def test_backup_everything_excluded_says_so(tmp_path):
    (tmp_path / "world.tmp").write_text("x")
    config = {"profiles": {"snapshot": {"targets": ["world.tmp"], "exclusions": ["*.tmp"]}}}

    assert str(_fail(tmp_path, config)) == (
        "Can't back up: nothing to back up, every target is excluded")


def test_backup_needs_no_zip_program(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    (tmp_path / "world").write_text("x")

    backups_module.backup(str(tmp_path), CONFIG, "snapshot")

    assert len(backups_module.list_backups(str(tmp_path))) == 1


def test_backup_unreadable_file_is_named(tmp_path):
    if not hasattr(os, "geteuid") or os.geteuid() == 0:
        pytest.skip("root can read any file")
    world = tmp_path / "world"
    world.mkdir()
    (world / "a").write_text("abc")
    locked = world / "b"
    locked.write_text("sevenby")
    locked.chmod(0)
    try:
        message = str(_fail(tmp_path))
    finally:
        locked.chmod(0o600)

    assert message == "Can't back up: couldn't read world/b (Permission denied)"


def test_backup_unreadable_folder_is_named(tmp_path):
    if not hasattr(os, "geteuid") or os.geteuid() == 0:
        pytest.skip("root can read any folder")
    locked = tmp_path / "world"
    locked.mkdir()
    locked.chmod(0)
    try:
        message = str(_fail(tmp_path))
    finally:
        locked.chmod(0o700)

    assert message == "Can't back up: couldn't read world (Permission denied)"
