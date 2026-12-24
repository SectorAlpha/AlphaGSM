"""Backup failures say why zip could not make the archive."""

import shutil

import pytest

import utils.backups.backups as backups_module

# pylint: disable=missing-function-docstring

CONFIG = {"profiles": {"snapshot": {"targets": ["world", "server.properties"]}}}


@pytest.fixture(autouse=True)
def _backup_dir(monkeypatch):
    monkeypatch.setattr(backups_module, "BACKUPDIR", "backup")


def _fail(tmp_path):
    with pytest.raises(backups_module.BackupError) as error:
        backups_module.backup(str(tmp_path), CONFIG, "snapshot")
    assert backups_module.list_backups(str(tmp_path)) == []
    return error.value


def test_backup_nothing_to_do_says_so(tmp_path):
    if not shutil.which("zip"):
        pytest.skip("zip required")

    message = str(_fail(tmp_path))

    assert message.startswith("Can't back up: nothing to back up")
    assert "world, server.properties" in message


def test_backup_without_zip_says_so(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))

    error = _fail(tmp_path)

    assert str(error) == "Can't back up: the zip program isn't installed"
    assert "Install zip" in error.hint


def test_backup_failure_includes_zip_reason(tmp_path, monkeypatch, capsys):
    tools = tmp_path / "tools"
    tools.mkdir()
    fake = tools / "zip"
    fake.write_text(
        "#!/bin/sh\n"
        "echo '  adding: world/'\n"
        "echo 'zip I/O error: No space left on device' >&2\n"
        "exit 14\n"
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(tools))

    message = str(_fail(tmp_path))

    assert message == "Can't back up: zip I/O error: No space left on device"
    assert "adding: world/" in capsys.readouterr().out
