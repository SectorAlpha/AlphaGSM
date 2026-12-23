import datetime
import subprocess as sp
from pathlib import Path
import shutil
import zipfile

import pytest

import utils.backups.backups as backups_module


def sample_config():
    return {
        "profiles": {
            "base": {"targets": ["world"], "exclusions": ["*.tmp"]},
            "child": {"base": "base", "targets": ["ops.json"], "lifetime": (1, "day")},
        },
        "schedule": [("child", 1, "day"), ("base", 0, "day")],
    }


def test_getprofiledata_merges_base_profile():
    profile = backups_module.getprofiledata(sample_config(), "child")

    assert profile["targets"] == ["world", "ops.json"]
    assert profile["exclusions"] == ["*.tmp"]
    assert profile["lifetime"] == (1, "day")


def test_getprofiledata_raises_for_unknown_profile():
    with pytest.raises(backups_module.BackupError, match="Unknown backup profile"):
        backups_module.getprofiledata(sample_config(), "missing")


def test_applydelta_supports_year_month_week_and_day(capsys):
    ts = datetime.datetime(2024, 1, 31, 12, 0, 0)

    assert backups_module.applydelta(ts, 1, "year") == datetime.datetime(2025, 1, 31, 12, 0, 0)
    assert backups_module.applydelta(ts, 1, "month") == datetime.datetime(2024, 2, 29, 12, 0, 0)
    assert backups_module.applydelta(ts, 1, "week") == datetime.datetime(2024, 2, 7, 12, 0, 0)
    assert backups_module.applydelta(ts, 1, "day") == datetime.datetime(2024, 2, 1, 12, 0, 0)
    assert backups_module.applydelta(ts, 1, "mystery") == ts
    assert "Unknown time unit" in capsys.readouterr().out


def test_doschedule_selects_first_due_profile():
    now = datetime.datetime(2024, 1, 10, 12, 0, 0)
    backups = {
        "child": [("child old.zip", now - datetime.timedelta(days=2))],
        "base": [("base recent.zip", now)],
    }

    assert backups_module.doschedule(sample_config(), now, backups) == "child"


def test_doschedule_requires_non_empty_schedule():
    with pytest.raises(backups_module.BackupError, match="No schedule defined"):
        backups_module.doschedule({"schedule": []}, datetime.datetime.utcnow(), {})


def test_backup_creates_zip_command_and_prunes_old_files(tmp_path, monkeypatch):
    monkeypatch.setattr(backups_module, "BACKUPDIR", "backup")
    now = datetime.datetime(2024, 1, 10, 12, 0, 0)
    monkeypatch.setattr(backups_module.datetime, "datetime", type("FakeDatetime", (), {
        "utcnow": staticmethod(lambda: now),
        "strptime": staticmethod(datetime.datetime.strptime),
    }))
    backup_dir = tmp_path / "backup"
    backup_dir.mkdir()
    old_name = "child 2024.01.08 12:00:00.000000.zip"
    keep_name = "child 2024.01.10 11:00:00.000000.zip"
    (backup_dir / old_name).write_text("old")
    (backup_dir / keep_name).write_text("keep")
    calls = []
    removed = []

    def archive(cmd, cwd=None):
        calls.append((cmd, cwd))
        Path(cwd, cmd[2]).write_bytes(b"archive")
    monkeypatch.setattr(backups_module.sp, "check_call", archive)
    monkeypatch.setattr(backups_module.os, "remove", lambda path: removed.append(path))

    backups_module.backup(str(tmp_path), sample_config(), profile="child")

    assert calls
    assert calls[0][0][:2] == ["zip", "-ry"]
    assert (backup_dir / "child 2024.01.10 12:00:00.000000.zip").read_bytes() == b"archive"
    assert Path(calls[0][0][2]).parent.name.startswith(".alphagsm-backup-")
    assert calls[0][1] == str(tmp_path)
    assert str(backup_dir / old_name) in removed
    assert str(backup_dir / keep_name) not in removed


@pytest.mark.parametrize("failure", ["partial", "missing-archiver", "publish", "interrupt"])
def test_backup_failure_does_not_publish_or_prune(tmp_path, monkeypatch, failure):
    monkeypatch.setattr(backups_module, "BACKUPDIR", "backup")
    archive_dir = tmp_path / "backup"
    archive_dir.mkdir()
    old = archive_dir / "child 2024.01.01 00:00:00.000000.zip"
    old.write_bytes(b"previous recovery")
    def fail(cmd, cwd=None):
        if failure == "missing-archiver":
            raise FileNotFoundError("zip missing")
        Path(cwd, cmd[2]).write_bytes(b"partial archive")
        if failure == "partial":
            raise sp.CalledProcessError(1, cmd)
        if failure == "interrupt":
            raise KeyboardInterrupt
    monkeypatch.setattr(backups_module.sp, "check_call", fail)
    if failure == "publish":
        def fail_publish(*args):
            raise OSError("disk full")
        monkeypatch.setattr(backups_module.os, "replace", fail_publish)
    with pytest.raises(KeyboardInterrupt if failure == "interrupt" else backups_module.BackupError):
        backups_module.backup(str(tmp_path), sample_config(), profile="child")
    assert old.read_bytes() == b"previous recovery"
    assert list(archive_dir.iterdir()) == [old]
    assert [entry[2] for entry in backups_module.list_backups(str(tmp_path))] == [old.name]


def test_real_archiver_missing_target_and_restore_round_trip(tmp_path, monkeypatch):
    if not shutil.which("zip") or not shutil.which("unzip"):
        pytest.skip("zip and unzip required")
    monkeypatch.setattr(backups_module, "BACKUPDIR", "backup")
    config = {"profiles": {"snapshot": {"targets": ["world"]}}}
    with pytest.raises(backups_module.BackupError):
        backups_module.backup(str(tmp_path), config, "snapshot")
    assert backups_module.list_backups(str(tmp_path)) == []
    world = tmp_path / "world"
    world.write_bytes(b"original world")
    backups_module.backup(str(tmp_path), config, "snapshot")
    archives = backups_module.list_backups(str(tmp_path))
    assert len(archives) == 1
    with zipfile.ZipFile(tmp_path / "backup" / archives[0][2]) as archive:
        assert archive.read("world") == b"original world"
    world.write_bytes(b"changed")
    backups_module.restore(str(tmp_path), archives[0][2])
    assert world.read_bytes() == b"original world"


def test_checkdatavalue_validates_profile_and_schedule_entries():
    data = {"profiles": {"base": {}}, "schedule": []}

    assert backups_module.checkdatavalue(data, ("profiles", "base"), "DELETE") == "DELETE"
    assert backups_module.checkdatavalue(data, ("profiles", "base", "targets"), "world", "ops.json") == ["world", "ops.json"]
    assert backups_module.checkdatavalue(data, ("profiles", "base", "replace_targets"), "yes") is True
    assert backups_module.checkdatavalue(data, ("profiles", "base", "replace_targets"), "off") is False
    assert backups_module.checkdatavalue(data, ("profiles", "base", "lifetime"), "2", "week") == [2, "week"]
    assert backups_module.checkdatavalue(data, ("schedule", "0"), "base", "1", "day") == ["base", 1, "day"]


def test_checkdatavalue_rejects_invalid_values():
    data = {"profiles": {"base": {}}, "schedule": []}

    with pytest.raises(backups_module.BackupError, match="Invalid backup profile name"):
        backups_module.checkdatavalue(data, ("profiles", "bad-name", "targets"), "x")
    with pytest.raises(backups_module.BackupError, match="Only boolean values allowed"):
        backups_module.checkdatavalue(data, ("profiles", "base", "replace_targets"), "maybe")
    with pytest.raises(backups_module.BackupError, match="Profile base must be a valid profile"):
        backups_module.checkdatavalue(data, ("profiles", "base", "base"), "missing")
    with pytest.raises(backups_module.BackupError, match="valid time unit"):
        backups_module.checkdatavalue(data, ("schedule", "0"), "base", "1", "hour")
    with pytest.raises(backups_module.BackupError, match="Invalid key"):
        backups_module.checkdatavalue(data, ("unknown",), "x")


# ---------------------------------------------------------------------------
# list_backups
# ---------------------------------------------------------------------------

def test_list_backups_returns_empty_when_dir_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(backups_module, "BACKUPDIR", "backup")
    # No backup subdir
    result = backups_module.list_backups(str(tmp_path))
    assert result == []


def test_list_backups_parses_and_sorts_entries(tmp_path, monkeypatch):
    monkeypatch.setattr(backups_module, "BACKUPDIR", "backup")
    monkeypatch.setattr(backups_module, "TIMESTAMPFORMAT", "%Y.%m.%d %H:%M:%S.%f")
    backup_dir = tmp_path / "backup"
    backup_dir.mkdir()
    names = [
        "default 2024.06.15 12:00:00.000000.zip",
        "default 2024.01.01 00:00:00.000000.zip",
    ]
    for n in names:
        (backup_dir / n).write_text("")

    result = backups_module.list_backups(str(tmp_path))

    assert len(result) == 2
    # sorted ascending by date
    assert result[0][2] == "default 2024.01.01 00:00:00.000000.zip"
    assert result[1][2] == "default 2024.06.15 12:00:00.000000.zip"


def test_list_backups_skips_malformed_files(tmp_path, monkeypatch):
    monkeypatch.setattr(backups_module, "BACKUPDIR", "backup")
    monkeypatch.setattr(backups_module, "TIMESTAMPFORMAT", "%Y.%m.%d %H:%M:%S.%f")
    backup_dir = tmp_path / "backup"
    backup_dir.mkdir()
    (backup_dir / "corrupt.zip").write_text("")
    (backup_dir / "default 2024.01.01 00:00:00.000000.zip").write_text("")

    result = backups_module.list_backups(str(tmp_path))

    assert len(result) == 1


# ---------------------------------------------------------------------------
# restore
# ---------------------------------------------------------------------------

def test_restore_extracts_zip_to_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(backups_module, "BACKUPDIR", "backup")
    backup_dir = tmp_path / "backup"
    backup_dir.mkdir()
    zip_name = "default 2024.01.01 00:00:00.000000.zip"
    with zipfile.ZipFile(backup_dir / zip_name, "w") as archive:
        archive.writestr("world", b"saved")

    calls = []
    monkeypatch.setattr(
        backups_module.sp,
        "run",
        lambda cmd, check: (calls.append(cmd), type("R", (), {"returncode": 0})())[1],
    )

    backups_module.restore(str(tmp_path), zip_name)

    assert calls[0][:3] == ["unzip", "-o", str(backup_dir / zip_name)]
    assert calls[0][4] == str(tmp_path)


def test_restore_raises_if_file_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(backups_module, "BACKUPDIR", "backup")
    (tmp_path / "backup").mkdir()

    with pytest.raises(backups_module.BackupError, match="not found"):
        backups_module.restore(str(tmp_path), "ghost.zip")


def test_restore_raises_if_unzip_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(backups_module, "BACKUPDIR", "backup")
    backup_dir = tmp_path / "backup"
    backup_dir.mkdir()
    zip_name = "snap.zip"
    with zipfile.ZipFile(backup_dir / zip_name, "w") as archive:
        archive.writestr("world", b"saved")

    monkeypatch.setattr(
        backups_module.sp,
        "run",
        lambda cmd, check: type("R", (), {"returncode": 1})(),
    )

    with pytest.raises(backups_module.BackupError, match="Failed to restore"):
        backups_module.restore(str(tmp_path), zip_name)


@pytest.mark.parametrize(
    "key,value",
    [
        ("targets", ["-T", "-TT", "sh -c 'touch pwned'"]),
        ("targets", ["/home/user/.ssh"]),
        ("targets", ["world/../../etc"]),
        ("exclusions", ["-TT"]),
        ("targets", [""]),
    ],
)
def test_backup_refuses_option_like_or_escaping_paths(tmp_path, monkeypatch, key, value):
    monkeypatch.setattr(backups_module, "BACKUPDIR", "backup")
    monkeypatch.setattr(
        backups_module.sp, "check_call",
        lambda *args, **kwargs: pytest.fail("zip must not run"),
    )
    profile = {"targets": ["world"]}
    profile[key] = value
    with pytest.raises(backups_module.BackupError, match="Backup"):
        backups_module.backup(str(tmp_path), {"profiles": {"p": profile}}, "p")


def _write_backup(tmp_path, members):
    backup_dir = tmp_path / "backup"
    backup_dir.mkdir(exist_ok=True)
    name = "p 2026.12.23 00:00:00.000000.zip"
    with zipfile.ZipFile(backup_dir / name, "w") as archive:
        for member, data, is_link in members:
            info = zipfile.ZipInfo(member)
            if is_link:
                info.external_attr = (0o120777 << 16)
            archive.writestr(info, data)
    return name


def test_restore_refuses_to_write_through_an_existing_symlink(tmp_path, monkeypatch):
    monkeypatch.setattr(backups_module, "BACKUPDIR", "backup")
    outside = tmp_path.parent / (tmp_path.name + "-outside")
    outside.mkdir()
    server = tmp_path / "server"
    server.mkdir()
    (server / "plugins").symlink_to(outside, target_is_directory=True)
    name = _write_backup(server, [("plugins/authorized_keys", b"ssh-ed25519 AAAA", False)])
    monkeypatch.setattr(backups_module.sp, "run", lambda *a, **k: pytest.fail("unzip must not run"))
    with pytest.raises(backups_module.BackupError, match="symlink"):
        backups_module.restore(str(server), name)
    assert not (outside / "authorized_keys").exists()


@pytest.mark.parametrize(
    "members",
    [
        [("../escape", b"x", False)],
        [("/abs", b"x", False)],
        [("cfg", b"/home/user/.ssh", True), ("cfg/authorized_keys", b"x", False)],
    ],
)
def test_restore_refuses_archives_that_escape_the_server_folder(tmp_path, monkeypatch, members):
    monkeypatch.setattr(backups_module, "BACKUPDIR", "backup")
    name = _write_backup(tmp_path, members)
    monkeypatch.setattr(backups_module.sp, "run", lambda *a, **k: pytest.fail("unzip must not run"))
    with pytest.raises(backups_module.BackupError):
        backups_module.restore(str(tmp_path), name)


def test_restore_may_replace_a_symlink_with_the_archived_symlink(tmp_path, monkeypatch):
    monkeypatch.setattr(backups_module, "BACKUPDIR", "backup")
    (tmp_path / "steamapps").symlink_to("/srv/shared/steamapps")
    name = _write_backup(tmp_path, [("steamapps", b"/srv/shared/steamapps", True)])
    calls = []
    monkeypatch.setattr(
        backups_module.sp, "run",
        lambda cmd, check: (calls.append(cmd), type("R", (), {"returncode": 0})())[1],
    )
    backups_module.restore(str(tmp_path), name)
    assert calls and calls[0][0] == "unzip"
