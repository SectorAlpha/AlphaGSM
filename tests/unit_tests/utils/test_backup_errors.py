"""Backup failures say why zip could not make the archive."""

import os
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


# Captured from Zip 3.0 with world/b at mode 000 (exit status 18).
UNREADABLE_OUTPUT = """\
  adding: world/ (stored 0%)
  adding: world/b
zip warning: Permission denied
\tzip warning: could not open for reading: world/b
  adding: world/a (stored 0%)

zip warning: Not all files were readable
  files/entries read:  2 (3 bytes)  skipped:  1 (7 bytes)
"""


def test_backup_unreadable_file_is_named(tmp_path, monkeypatch):
    tools = tmp_path / "tools"
    tools.mkdir()
    captured = tmp_path / "zip-output"
    captured.write_text(UNREADABLE_OUTPUT)
    fake = tools / "zip"
    fake.write_text(f"#!/bin/sh\n/bin/cat '{captured}'\nexit 18\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(tools))

    assert str(_fail(tmp_path)) == "Can't back up: zip couldn't read world/b (Permission denied)"


def test_backup_real_zip_names_unreadable_file(tmp_path):
    if not shutil.which("zip"):
        pytest.skip("zip required")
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

    assert message == "Can't back up: zip couldn't read world/b (Permission denied)"
