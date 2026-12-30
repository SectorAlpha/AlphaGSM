"""Restores check the archive first, replace their targets and keep a safety copy."""

import datetime
import os
import shutil
import stat
import subprocess
import zipfile
from types import SimpleNamespace

import pytest

import utils.backups.backups as backups_module

# pylint: disable=missing-function-docstring

CONFIG = {"profiles": {"snapshot": {"targets": ["world", "server.properties"]}}}
TARGETS = CONFIG["profiles"]["snapshot"]["targets"]
OLD_NAME = "snapshot 2024.01.01 00-00-00.000000.zip"
LEGACY_NAME = "snapshot 2024.01.01 00:00:00.000000.zip"
NEW_NAME = "snapshot 2024.01.02 00-00-00.000000.zip"


@pytest.fixture(autouse=True)
def _backup_dir(monkeypatch):
    monkeypatch.setattr(backups_module, "BACKUPDIR", "backup")


def _server(tmp_path):
    root = tmp_path / "server"
    (root / "world").mkdir(parents=True)
    (root / "world" / "a").write_bytes(b"region a")
    (root / "world" / "b").write_bytes(b"region b")
    (root / "server.properties").write_bytes(b"motd=old\n")
    (root / "outside.txt").write_text("not a target")
    (root / "backup").mkdir()
    return root


def _snapshot(root):
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file() and "backup" not in path.relative_to(root).parts
    }


def _write_archive(path, members, compression=zipfile.ZIP_STORED):
    with zipfile.ZipFile(path, "w", compression) as archive:
        for name, data in members.items():
            if isinstance(data, tuple):  # (link target,) -> symlink member
                info = zipfile.ZipInfo(name)
                info.create_system = 3
                info.external_attr = (stat.S_IFLNK | 0o777) << 16
                archive.writestr(info, data[0])
            else:
                archive.writestr(name, data)


def _names(root):
    return [entry[2] for entry in backups_module.list_backups(str(root))]


def test_corrupt_archive_changes_nothing(tmp_path, capsys):
    root = _server(tmp_path)
    payload = b"R" * 4096
    archive = root / "backup" / NEW_NAME
    _write_archive(archive, {"world/a": b"good", "world/region.mca": payload,
                             "server.properties": b"motd=new\n"})
    data = bytearray(archive.read_bytes())
    middle = data.index(payload) + len(payload) // 2
    data[middle:middle + 8] = b"XXXXXXXX"
    archive.write_bytes(bytes(data))
    before = _snapshot(root)
    prepared = []

    with pytest.raises(backups_module.BackupError) as error:
        backups_module.restore(str(root), NEW_NAME, TARGETS,
                               prepare=lambda: prepared.append(True))

    assert str(error.value) == (
        "Backup " + NEW_NAME + " is damaged: world/region.mca failed its check")
    assert _snapshot(root) == before
    assert not prepared
    assert sorted(os.listdir(root)) == ["backup", "outside.txt", "server.properties", "world"]
    assert _names(root) == [NEW_NAME]
    assert "pre-restore" not in capsys.readouterr().out


def test_truncated_archive_is_damaged(tmp_path):
    root = _server(tmp_path)
    archive = root / "backup" / NEW_NAME
    _write_archive(archive, {"world/a": b"good" * 100})
    archive.write_bytes(archive.read_bytes()[:40])
    before = _snapshot(root)

    with pytest.raises(backups_module.BackupError,
                       match="^Backup " + NEW_NAME + " is damaged: "):
        backups_module.restore(str(root), NEW_NAME, TARGETS)

    assert _snapshot(root) == before


def test_restore_replaces_targets(tmp_path):
    root = _server(tmp_path)
    backups_module.backup(str(root), CONFIG, "snapshot")
    name = _names(root)[0]
    (root / "world" / "new-region").write_bytes(b"made after the backup")
    (root / "world" / "a").write_bytes(b"changed")
    (root / "server.properties").write_bytes(b"motd=changed\n")
    (root / "outside.txt").write_text("changed outside")
    (root / "later.txt").write_text("not a target either")

    backups_module.restore(str(root), name, TARGETS)

    assert not (root / "world" / "new-region").exists()
    assert (root / "world" / "a").read_bytes() == b"region a"
    assert (root / "world" / "b").read_bytes() == b"region b"
    assert (root / "server.properties").read_text() == "motd=old\n"
    assert (root / "outside.txt").read_text() == "changed outside"
    assert (root / "later.txt").read_text() == "not a target either"
    assert not [entry for entry in os.listdir(root) if entry.startswith(".alphagsm")]


def test_restore_keeps_file_modes_and_symlinks(tmp_path):
    if os.name == "nt":
        pytest.skip("POSIX modes and symlinks")
    root = _server(tmp_path)
    start = root / "world" / "start.sh"
    start.write_text("#!/bin/sh\n")
    start.chmod(0o750)
    os.symlink("a", root / "world" / "latest")
    backups_module.backup(str(root), CONFIG, "snapshot")
    name = _names(root)[0]
    start.unlink()
    (root / "world" / "latest").unlink()

    backups_module.restore(str(root), name, TARGETS)

    assert stat.S_IMODE(start.stat().st_mode) == 0o750
    assert os.readlink(root / "world" / "latest") == "a"


def test_restore_targets_missing_from_archive_are_left_alone(tmp_path, capsys):
    root = _server(tmp_path)
    _write_archive(root / "backup" / NEW_NAME, {"world/a": b"from backup"})

    backups_module.restore(str(root), NEW_NAME, TARGETS + ["mods"])

    assert (root / "world" / "a").read_bytes() == b"from backup"
    assert not (root / "world" / "b").exists()
    assert (root / "server.properties").read_text() == "motd=old\n"
    assert "server.properties" in capsys.readouterr().out


def test_restore_without_targets_or_record_replaces_only_what_is_stored(tmp_path):
    root = _server(tmp_path)
    _write_archive(root / "backup" / NEW_NAME, {"world/a": b"from backup"})

    backups_module.restore(str(root), NEW_NAME)

    assert (root / "world" / "a").read_bytes() == b"from backup"
    assert sorted(os.listdir(root / "world")) == ["a", "b"]
    assert (root / "server.properties").read_text() == "motd=old\n"


@pytest.mark.parametrize("name", [
    "../x.zip", "/etc/x.zip", "backup/" + NEW_NAME, "missing 2024.01.01 00-00-00.000000.zip",
])
def test_restore_rejects_names_not_in_listing(tmp_path, name):
    root = _server(tmp_path)
    _write_archive(root / "backup" / NEW_NAME, {"world/a": b"x"})
    _write_archive(tmp_path / "x.zip", {"world/a": b"x"})
    before = _snapshot(root)

    with pytest.raises(backups_module.BackupError) as error:
        backups_module.restore(str(root), name, TARGETS)

    assert str(error.value) == "No backup named " + name
    assert _snapshot(root) == before


@pytest.mark.parametrize("members", [
    {"world/a": b"ok", "world/../../escape": b"x"},
    {"world/a": b"ok", "/abs/escape": b"x"},
    {"world/a": b"ok", "world\\..\\..\\escape": b"x"},
    {"world/a": b"ok", "C:/escape": b"x"},
    {"world/a": b"ok", "world/link": ("../../outside-server",)},
    {"world/a": b"ok", "world/link": ("/etc",)},
    {"world/link": ("..",), "world/link/../escape": b"x"},
    {"world/link": ("b",), "world/link/through": b"x"},
], ids=["dotdot", "absolute", "backslash", "drive", "relative-link", "absolute-link",
        "dotdot-via-link", "through-link"])
def test_restore_rejects_unsafe_members(tmp_path, members):
    root = _server(tmp_path)
    _write_archive(root / "backup" / NEW_NAME, members)
    before = _snapshot(root)
    prepared = []

    with pytest.raises(backups_module.BackupError) as error:
        backups_module.restore(str(root), NEW_NAME, TARGETS,
                               prepare=lambda: prepared.append(True))

    assert str(error.value).startswith("Backup " + NEW_NAME + " is unsafe to restore: ")
    assert _snapshot(root) == before
    assert not prepared
    assert not (tmp_path / "escape").exists()
    assert not (tmp_path / "outside-server").exists()
    assert sorted(os.listdir(root)) == ["backup", "outside.txt", "server.properties", "world"]


def test_restore_allows_links_inside_the_server(tmp_path):
    if os.name == "nt":
        pytest.skip("POSIX symlinks")
    root = _server(tmp_path)
    _write_archive(root / "backup" / NEW_NAME,
                   {"world/a": b"new", "world/link": ("../server.properties",)})

    backups_module.restore(str(root), NEW_NAME, TARGETS)

    assert os.readlink(root / "world" / "link") == "../server.properties"


def test_backup_names_have_no_colons(tmp_path):
    root = _server(tmp_path)

    backups_module.backup(str(root), CONFIG, "snapshot")

    (name,) = _names(root)
    assert ":" not in name
    stamp = name[len("snapshot "):-len(".zip")]
    datetime.datetime.strptime(stamp, "%Y.%m.%d %H-%M-%S.%f")


@pytest.mark.parametrize("filename", [LEGACY_NAME, OLD_NAME])
def test_legacy_and_portable_backup_names_parse_on_every_platform(filename):
    assert backups_module._parse_name(filename) == ("snapshot", datetime.datetime(2024, 1, 1))


@pytest.mark.skipif(os.name == "nt", reason="NTFS cannot store legacy colon filenames")
def test_old_colon_names_still_list_and_restore(tmp_path):
    root = _server(tmp_path)
    _write_archive(root / "backup" / LEGACY_NAME, {"world/a": b"old style"})
    _write_archive(root / "backup" / NEW_NAME, {"world/a": b"new style"})

    listed = backups_module.list_backups(str(root))

    assert [entry[2] for entry in listed] == [LEGACY_NAME, NEW_NAME]
    assert listed[0][1] == datetime.datetime(2024, 1, 1)
    backups_module.restore(str(root), LEGACY_NAME, TARGETS)
    assert (root / "world" / "a").read_bytes() == b"old style"
    backups_module.backup(str(root), CONFIG, "snapshot")  # old names don't break a new backup
    assert LEGACY_NAME in _names(root)


def test_backup_ignores_safety_copies_when_pruning(tmp_path):
    root = _server(tmp_path)
    config = {"profiles": {"snapshot": {"targets": ["world"], "lifetime": [1, "day"]}}}
    _write_archive(root / "backup" / "pre-restore 2020.01.01 00-00-00.000000.zip",
                   {"world/a": b"x"})

    backups_module.backup(str(root), config, "snapshot")

    assert "pre-restore 2020.01.01 00-00-00.000000.zip" in _names(root)


def test_safety_copy_before_restore(tmp_path, capsys):
    root = _server(tmp_path)
    backups_module.backup(str(root), CONFIG, "snapshot")
    name = _names(root)[0]
    (root / "world" / "a").write_bytes(b"current state")
    order = []

    backups_module.restore(str(root), name, TARGETS,
                           prepare=lambda: order.append(list(_names(root))))

    assert order == [[name]]  # prepare runs before the safety copy is written
    names = _names(root)
    safety = [entry for entry in names if entry.startswith("pre-restore ")]
    assert len(safety) == 1 and ":" not in safety[0]
    with zipfile.ZipFile(root / "backup" / safety[0]) as archive:
        assert archive.read("world/a") == b"current state"
        assert archive.read("server.properties") == b"motd=old\n"
        assert "outside.txt" not in archive.namelist()
    assert safety[0] in capsys.readouterr().out
    assert (root / "world" / "a").read_bytes() == b"region a"
    # The safety copy restores like any other backup.
    backups_module.restore(str(root), safety[0])
    assert (root / "world" / "a").read_bytes() == b"current state"


def test_failed_swap_puts_everything_back(tmp_path, monkeypatch):
    root = _server(tmp_path)
    backups_module.backup(str(root), CONFIG, "snapshot")
    name = _names(root)[0]
    (root / "world" / "a").write_bytes(b"current")
    (root / "server.properties").write_bytes(b"motd=current\n")
    before = _snapshot(root)
    real_rename = os.rename
    moved = []
    failed = []

    def flaky_rename(src, dst):
        if (not failed and os.path.basename(dst) == "server.properties"
                and ".alphagsm" in src):
            failed.append(src)
            raise OSError(28, "No space left on device")
        moved.append((src, dst))
        return real_rename(src, dst)
    monkeypatch.setattr(backups_module.os, "rename", flaky_rename)

    with pytest.raises(backups_module.BackupError, match="^Can't restore " + name):
        backups_module.restore(str(root), name, TARGETS)

    assert moved
    assert _snapshot(root) == before
    assert not [entry for entry in os.listdir(root) if entry.startswith(".alphagsm")]


def test_backup_unreadable_file_is_named(tmp_path):
    if os.name == "nt" or os.geteuid() == 0:
        pytest.skip("needs POSIX permissions and a non-root user")
    root = _server(tmp_path)
    locked = root / "world" / "b"
    locked.chmod(0)
    try:
        with pytest.raises(backups_module.BackupError) as error:
            backups_module.backup(str(root), CONFIG, "snapshot")
    finally:
        locked.chmod(0o600)

    assert str(error.value) == "Can't back up: couldn't read world/b (Permission denied)"
    assert _names(root) == []


def test_backup_holding_none_of_the_targets_changes_nothing(tmp_path):
    root = _server(tmp_path)
    _write_archive(root / "backup" / NEW_NAME, {"mods/x": b"x"})
    before = _snapshot(root)
    prepared = []

    with pytest.raises(backups_module.BackupError) as error:
        backups_module.restore(str(root), NEW_NAME, TARGETS,
                               prepare=lambda: prepared.append(True))

    assert str(error.value) == "Backup " + NEW_NAME + " holds nothing to restore"
    assert _snapshot(root) == before and not prepared


def test_failed_extract_changes_nothing(tmp_path, monkeypatch):
    root = _server(tmp_path)
    backups_module.backup(str(root), CONFIG, "snapshot")
    name = _names(root)[0]
    (root / "world" / "a").write_bytes(b"current")
    before = _snapshot(root)

    def full_disk(*args, **kwargs):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(backups_module.shutil, "copyfileobj", full_disk)

    with pytest.raises(backups_module.BackupError) as error:
        backups_module.restore(str(root), name, TARGETS)

    assert str(error.value) == (
        "Can't restore " + name + ": couldn't extract it (No space left on device)")
    assert _snapshot(root) == before
    assert not [entry for entry in os.listdir(root) if entry.startswith(".alphagsm")]


def _bepinex(tmp_path):
    root = tmp_path / "server"
    (root / "BepInEx" / "config").mkdir(parents=True)
    (root / "BepInEx" / "plugins").mkdir()
    (root / "BepInEx" / "config" / "a.cfg").write_text("old")
    (root / "BepInEx" / "plugins" / "p.dll").write_text("plugin")
    (root / "mods").mkdir()
    (root / "mods" / "m").write_text("mod")
    return root


def test_pre_restore_round_trip_with_nested_target_is_an_exact_undo(tmp_path):
    root = _bepinex(tmp_path)
    config = {"profiles": {"default": {"targets": ["BepInEx/config", "mods"]}}}
    backups_module.backup(str(root), config, "default")
    name = _names(root)[0]
    (root / "BepInEx" / "config" / "a.cfg").write_text("new")
    (root / "BepInEx" / "config" / "added.cfg").write_text("added")
    (root / "BepInEx" / "plugins" / "q.dll").write_text("second plugin")
    for path in (root / "mods").iterdir():
        path.unlink()
    (root / "mods").rmdir()
    before = _snapshot(root)

    backups_module.restore(str(root), name, ["BepInEx/config", "mods"])
    assert (root / "mods" / "m").read_text() == "mod"
    assert (root / "BepInEx" / "plugins" / "q.dll").exists()
    safety = [entry for entry in _names(root) if entry.startswith("pre-restore ")][0]
    backups_module.restore(str(root), safety)

    assert _snapshot(root) == before
    assert not (root / "mods").exists()  # the restore created it, the undo removes it


def test_old_archive_without_a_record_replaces_the_deepest_common_paths(tmp_path):
    root = _bepinex(tmp_path)
    (root / "BepInEx" / "config" / "later.cfg").write_text("later")
    (root / "backup").mkdir()
    _write_archive(root / "backup" / OLD_NAME,
                   {"BepInEx/config/": b"", "BepInEx/config/a.cfg": b"from backup"})

    backups_module.restore(str(root), OLD_NAME)

    assert (root / "BepInEx" / "config" / "a.cfg").read_text() == "from backup"
    assert not (root / "BepInEx" / "config" / "later.cfg").exists()
    assert (root / "BepInEx" / "plugins" / "p.dll").read_text() == "plugin"
    assert (root / "mods" / "m").read_text() == "mod"


EXCLUDING = {"profiles": {"snapshot": {"targets": ["world"],
                                       "exclusions": ["*.tmp", "world/cache/*"]}}}


def test_excluded_live_files_survive_restore(tmp_path):
    root = _server(tmp_path)
    backups_module.backup(str(root), EXCLUDING, "snapshot")
    name = _names(root)[0]
    (root / "world" / "scratch.tmp").write_text("excluded")
    (root / "world" / "cache").mkdir()
    (root / "world" / "cache" / "c").write_text("cached")
    (root / "world" / "added").write_text("not excluded")

    backups_module.restore(str(root), name)

    assert (root / "world" / "scratch.tmp").read_text() == "excluded"
    assert (root / "world" / "cache" / "c").read_text() == "cached"
    assert not (root / "world" / "added").exists()
    assert (root / "world" / "a").read_bytes() == b"region a"


def test_old_archive_uses_the_profile_exclusions_given(tmp_path):
    root = _server(tmp_path)
    _write_archive(root / "backup" / OLD_NAME, {"world/": b"", "world/a": b"restored"})
    (root / "world" / "scratch.tmp").write_text("excluded")

    backups_module.restore(str(root), OLD_NAME, ["world"], exclusions=["*.tmp"])

    assert (root / "world" / "scratch.tmp").read_text() == "excluded"
    assert (root / "world" / "a").read_bytes() == b"restored"
    assert not (root / "world" / "b").exists()


def test_failed_swap_puts_excluded_files_back(tmp_path, monkeypatch):
    root = _server(tmp_path)
    config = {"profiles": {"snapshot": {"targets": ["world", "server.properties"],
                                        "exclusions": ["*.tmp"]}}}
    backups_module.backup(str(root), config, "snapshot")
    name = _names(root)[0]
    (root / "world" / "scratch.tmp").write_text("excluded")
    before = _snapshot(root)
    real_rename = os.rename

    def flaky_rename(src, dst):
        if os.path.basename(dst) == "server.properties" and ".alphagsm" in src:
            monkeypatch.setattr(backups_module.os, "rename", real_rename)
            raise OSError(28, "No space left on device")
        return real_rename(src, dst)
    monkeypatch.setattr(backups_module.os, "rename", flaky_rename)

    with pytest.raises(backups_module.BackupError):
        backups_module.restore(str(root), name)

    assert _snapshot(root) == before


@pytest.mark.filterwarnings("ignore:Duplicate name")
def test_duplicate_members_are_refused(tmp_path):
    root = _server(tmp_path)
    _write_archive(root / "backup" / NEW_NAME,
                   {"world/a": b"ok", "world/l": ("a",)})
    with zipfile.ZipFile(root / "backup" / NEW_NAME, "a") as archive:
        archive.writestr("world/l", b"written through the link")
    before = _snapshot(root)

    with pytest.raises(backups_module.BackupError,
                       match="is unsafe to restore: world/l appears more than once"):
        backups_module.restore(str(root), NEW_NAME, TARGETS)

    assert _snapshot(root) == before


def test_duplicate_safe_members_are_refused(tmp_path):
    root = _server(tmp_path)
    _write_archive(root / "backup" / NEW_NAME, {"world/a": b"one"})
    with pytest.warns(UserWarning):
        with zipfile.ZipFile(root / "backup" / NEW_NAME, "a") as archive:
            archive.writestr("world/a", b"two")

    with pytest.raises(backups_module.BackupError,
                       match="unsafe to restore: world/a appears more than once"):
        backups_module.restore(str(root), NEW_NAME, TARGETS)


def test_leftover_restore_folders_are_reported(tmp_path, capsys):
    root = _server(tmp_path)
    leftover = root / ".alphagsm-restore-abc123"
    leftover.mkdir()

    backups_module.backup(str(root), CONFIG, "snapshot")
    backups_module.restore(str(root), _names(root)[0], TARGETS)

    out = capsys.readouterr().out
    assert out.count("Warning: an earlier restore was interrupted and left " + str(leftover)) == 2
    assert "pre-restore backup" in out
    assert leftover.exists()


def test_only_the_newest_three_pre_restore_copies_are_kept(tmp_path):
    root = _server(tmp_path)
    old = ["pre-restore 2024.01.0{} 00-00-00.000000.zip".format(day) for day in range(1, 5)]
    for name in old:
        _write_archive(root / "backup" / name, {"world/a": b"x"})
    _write_archive(root / "backup" / NEW_NAME, {"world/a": b"restored"})

    backups_module.restore(str(root), NEW_NAME, TARGETS)

    safety = [entry for entry in _names(root) if entry.startswith("pre-restore ")]
    assert len(safety) == 3
    assert safety[:2] == old[2:]
    assert NEW_NAME in _names(root)


def _tree(path):
    return {
        entry.relative_to(path).as_posix(): entry.read_bytes()
        for entry in sorted(path.rglob("*")) if entry.is_file()
    }


def _linked_world(tmp_path):
    if os.name == "nt":
        pytest.skip("POSIX symlinks")
    root = tmp_path / "server"
    (root / "world" / "sub").mkdir(parents=True)
    (root / "world" / "sub" / "a").write_text("a")
    config = {"profiles": {"default": {"targets": ["world/sub"], "exclusions": ["*.tmp"]}}}
    backups_module.backup(str(root), config, "default")
    outside = tmp_path / "outside"
    (outside / "sub").mkdir(parents=True)
    (outside / "sub" / "x.tmp").write_text("outside tmp")
    (outside / "sub" / "y").write_text("outside y")
    (root / "world").rename(root / "world.real")
    os.symlink(outside, root / "world")
    return root, outside


def test_restore_refuses_a_target_reached_through_an_outside_link(tmp_path):
    root, outside = _linked_world(tmp_path)
    name = _names(root)[0]
    outside_before, live_before = _tree(outside), _tree(root)
    prepared = []

    with pytest.raises(backups_module.BackupError) as error:
        backups_module.restore(str(root), name, prepare=lambda: prepared.append(True))

    assert str(error.value) == (
        "Can't restore " + name + ": world/sub goes through a link that points outside "
        "the server folder")
    assert "world" in error.value.hint
    assert _tree(outside) == outside_before
    assert _tree(root) == live_before
    assert not prepared
    assert _names(root) == [name]  # no pre-restore copy either
    assert not [entry for entry in os.listdir(root) if entry.startswith(".alphagsm")]


def test_restore_refuses_a_target_reached_through_an_inside_link(tmp_path):
    root, _ = _linked_world(tmp_path)
    (root / "world").unlink()
    os.symlink("world.real", root / "world")
    name = _names(root)[0]
    live_before = _tree(root)

    with pytest.raises(backups_module.BackupError, match="world/sub goes through the link world"):
        backups_module.restore(str(root), name)

    assert _tree(root) == live_before


def test_a_target_that_is_itself_a_link_is_replaced_and_its_target_kept(tmp_path):
    if os.name == "nt":
        pytest.skip("POSIX symlinks")
    root = _server(tmp_path)
    backups_module.backup(str(root), CONFIG, "snapshot")
    name = _names(root)[0]
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("outside")
    for path in (root / "world").iterdir():
        path.unlink()
    (root / "world").rmdir()
    os.symlink(outside, root / "world")

    backups_module.restore(str(root), name, TARGETS)

    assert not (root / "world").is_symlink()
    assert (root / "world" / "a").read_bytes() == b"region a"
    assert _tree(outside) == {"keep": b"outside"}


def test_pruning_never_removes_the_new_pre_restore_copy(tmp_path):
    root = _server(tmp_path)
    future = ["pre-restore 2099.01.0{} 00-00-00.000000.zip".format(day) for day in range(1, 4)]
    for name in future:
        _write_archive(root / "backup" / name, {"world/a": b"x"})
    _write_archive(root / "backup" / NEW_NAME, {"world/a": b"restored"})

    backups_module.restore(str(root), NEW_NAME, TARGETS)

    safety = [entry for entry in _names(root) if entry.startswith("pre-restore ")]
    assert len(safety) == 3
    assert safety[1:] == future[1:]
    assert not safety[0].startswith("pre-restore 2099")


def _skip_unless_posix_user():
    if os.name == "nt" or os.geteuid() == 0:
        pytest.skip("POSIX permissions as a normal user")


def _make_writable(path):
    for entry in [path, *path.rglob("*")]:
        if entry.is_dir() and not entry.is_symlink():
            entry.chmod(0o755)


def test_restore_removes_its_folder_even_with_read_only_folders(tmp_path, capsys):
    _skip_unless_posix_user()
    root = _server(tmp_path)
    locked = root / "world" / "locked"
    locked.mkdir()
    (locked / "data").write_text("locked data")
    locked.chmod(0o555)
    try:
        backups_module.backup(str(root), CONFIG, "snapshot")
        name = _names(root)[0]

        backups_module.restore(str(root), name, TARGETS)
        assert not [entry for entry in os.listdir(root) if entry.startswith(".alphagsm")]
        assert (locked / "data").read_text() == "locked data"
        capsys.readouterr()

        backups_module.backup(str(root), CONFIG, "snapshot")
        out = capsys.readouterr().out
        assert "interrupted" not in out
        assert "Restore finished" not in out
    finally:
        _make_writable(root)


def test_restore_that_cannot_remove_its_folder_says_so_without_calling_it_interrupted(
        tmp_path, monkeypatch, capsys):
    root = _server(tmp_path)
    backups_module.backup(str(root), CONFIG, "snapshot")
    name = _names(root)[0]
    (root / "world" / "a").write_bytes(b"changed")

    real_rmtree = backups_module.shutil.rmtree

    def refuse(path, *args, **kwargs):
        # Only the restore staging folder refuses to go; other cleanups
        # (for example tempfile.TemporaryDirectory, which uses shutil.rmtree
        # on Python 3.10) behave normally.
        if os.path.basename(str(path)).startswith(".alphagsm-restore-"):
            raise PermissionError(13, "Permission denied", str(path))
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(backups_module.shutil, "rmtree", refuse)
    backups_module.restore(str(root), name, TARGETS)
    monkeypatch.undo()
    monkeypatch.setattr(backups_module, "BACKUPDIR", "backup")

    out = capsys.readouterr().out
    leftovers = [entry for entry in os.listdir(root) if entry.startswith(".alphagsm")]
    assert len(leftovers) == 1
    leftover = os.path.join(str(root), leftovers[0])
    assert "Restore finished, but couldn't remove {}. You can delete it.".format(leftover) in out
    assert (root / "world" / "a").read_bytes() == b"region a"

    backups_module.backup(str(root), CONFIG, "snapshot")
    out = capsys.readouterr().out
    assert "interrupted" not in out
    assert leftover in out
    assert "You can delete it." in out


def test_refusal_treats_a_link_on_another_drive_as_outside(tmp_path, monkeypatch):
    root, _ = _linked_world(tmp_path)
    (root / "world").unlink()
    os.symlink("world.real", root / "world")
    name = _names(root)[0]

    def other_drive(paths):
        raise ValueError("Paths don't have the same drive")

    monkeypatch.setattr(backups_module.os.path, "commonpath", other_drive)

    with pytest.raises(backups_module.BackupError,
                       match="goes through a link that points outside the server folder"):
        backups_module.restore(str(root), name)


def test_link_entries_are_marked_as_unix_even_when_written_on_windows(tmp_path, monkeypatch):
    if os.name == "nt":
        pytest.skip("POSIX symlinks")
    root = _server(tmp_path)
    os.symlink("a", root / "world" / "latest")
    real_zip_info = backups_module._zip_info

    def windows_zip_info(arcname, status):
        info = real_zip_info(arcname, status)
        info.create_system = 0  # what zipfile picks on Windows
        return info

    monkeypatch.setattr(backups_module, "_zip_info", windows_zip_info)
    backups_module.backup(str(root), CONFIG, "snapshot")

    with zipfile.ZipFile(root / "backup" / _names(root)[0]) as archive:
        link = archive.getinfo("world/latest")
    assert link.create_system == 3
    assert stat.S_ISLNK(link.external_attr >> 16)


@pytest.mark.parametrize("target", ["world/sub", "world/*"])
def test_backup_refuses_targets_through_a_link(tmp_path, target):
    root, outside = _linked_world(tmp_path)
    before = _tree(outside)
    config = {"profiles": {"snapshot": {"targets": [target]}}}

    with pytest.raises(backups_module.BackupError, match="goes through a link"):
        backups_module.backup(str(root), config, "snapshot")

    assert _tree(outside) == before
    assert len(_names(root)) == 1  # only the original backup


def _mock_junction(monkeypatch, path):
    original = os.lstat

    def lstat(entry, *args, **kwargs):
        if os.fspath(entry) == os.fspath(path):
            return SimpleNamespace(st_mode=stat.S_IFDIR | 0o755,
                                   st_file_attributes=0x400)
        return original(entry, *args, **kwargs)

    monkeypatch.setattr(backups_module.os, "lstat", lstat)


def test_backup_refuses_windows_reparse_directories(tmp_path, monkeypatch):
    root = _server(tmp_path)
    _mock_junction(monkeypatch, root / "world")

    with pytest.raises(backups_module.BackupError, match="refusing Windows reparse point"):
        backups_module.backup(str(root), CONFIG, "snapshot")

    assert not _names(root)


def test_restore_refuses_windows_reparse_parents_before_prepare(tmp_path, monkeypatch):
    root = _server(tmp_path)
    _write_archive(root / "backup" / NEW_NAME, {"world/sub/a": b"saved"})
    _mock_junction(monkeypatch, root / "world")
    prepared = []

    with pytest.raises(backups_module.BackupError, match="goes through the link world"):
        backups_module.restore(str(root), NEW_NAME, ["world/sub"],
                               prepare=lambda: prepared.append(True))

    assert not prepared
    assert _names(root) == [NEW_NAME]


@pytest.mark.skipif(os.name != "nt", reason="native Windows junctions")
@pytest.mark.parametrize("action", ["backup", "restore"])
def test_native_windows_junctions_never_reach_outside_files(tmp_path, action):
    root = _server(tmp_path)
    outside = tmp_path / "outside"
    (outside / "sub").mkdir(parents=True)
    (outside / "sub" / "keep").write_bytes(b"outside")
    shutil.rmtree(root / "world")
    subprocess.run(["cmd", "/c", "mklink", "/J", str(root / "world"), str(outside)],
                   check=True, capture_output=True)
    try:
        if action == "backup":
            config = {"profiles": {"snapshot": {"targets": ["world/sub"]}}}
            with pytest.raises(backups_module.BackupError, match="goes through a link"):
                backups_module.backup(str(root), config, "snapshot")
        else:
            _write_archive(root / "backup" / NEW_NAME, {"world/sub/a": b"saved"})
            with pytest.raises(backups_module.BackupError, match="goes through a link"):
                backups_module.restore(str(root), NEW_NAME, ["world/sub"])
        assert list((outside / "sub").iterdir()) == [outside / "sub" / "keep"]
        assert (outside / "sub" / "keep").read_bytes() == b"outside"
    finally:
        os.rmdir(root / "world")  # remove the junction itself, never its target


@pytest.mark.parametrize("undo_fails", [False, True], ids=["undo-succeeds", "undo-fails"])
def test_interrupted_restore_keeps_recovery_files_when_undo_fails(tmp_path, monkeypatch, undo_fails):
    root = _server(tmp_path)
    _write_archive(root / "backup" / OLD_NAME, {"world/a": b"archived"})
    (root / "world" / "a").write_bytes(b"current original")
    before = _snapshot(root)
    real_rename = os.rename
    moved_aside = []
    interrupted = []

    def interrupted_rename(src, dst):
        if os.fspath(src) == os.fspath(root / "world"):
            moved_aside.append(os.fspath(dst))
        elif os.fspath(dst) == os.fspath(root / "world"):
            if moved_aside and os.fspath(src) == moved_aside[0]:
                if undo_fails:
                    raise OSError(13, "Recovery rename denied")
            elif not interrupted:
                interrupted.append(True)
                raise KeyboardInterrupt("Interrupted during restore")
        return real_rename(src, dst)

    monkeypatch.setattr(backups_module.os, "rename", interrupted_rename)
    caught = None
    try:
        backups_module.restore(str(root), OLD_NAME, ["world"])
    except BaseException as exc:  # contain the synthetic interrupt inside this test
        caught = exc

    assert interrupted and moved_aside
    assert caught is not None
    if undo_fails:
        recovery = os.path.dirname(os.path.dirname(moved_aside[0]))
        assert os.path.isfile(os.path.join(moved_aside[0], "a")), (
            "Failed rollback must retain the original files in its recovery folder")
        with open(os.path.join(moved_aside[0], "a"), "rb") as original:
            assert original.read() == b"current original"
        assert isinstance(caught, backups_module.BackupError)
        assert getattr(caught, "keep_staging", False)
        assert recovery in caught.hint
        assert "couldn't be put back" in caught.hint
    else:
        assert isinstance(caught, KeyboardInterrupt)
        assert _snapshot(root) == before
        assert not [entry for entry in os.listdir(root) if entry.startswith(".alphagsm")]


@pytest.mark.parametrize("collision", ["same-path", "archived-parent-file"])
def test_legacy_restore_preserves_excluded_files_on_archive_collisions(tmp_path, collision):
    root = _server(tmp_path)
    members = {"world/": b"", "world/a": b"archived region"}
    if collision == "same-path":
        excluded = root / "world" / "scratch.tmp"
        members["world/scratch.tmp"] = b"archived excluded data"
    else:
        excluded = root / "world" / "cache" / "scratch.tmp"
        excluded.parent.mkdir()
        members["world/cache"] = b"archived file replacing a folder"
    excluded.write_bytes(b"current excluded data")
    _write_archive(root / "backup" / OLD_NAME, members)
    before = _snapshot(root)

    try:
        backups_module.restore(str(root), OLD_NAME, ["world"], exclusions=["*.tmp"])
    except backups_module.BackupError:
        # A shape collision may instead be refused before changing live files.
        assert _snapshot(root) == before
    else:
        assert excluded.is_file(), "The excluded live file must survive the restore"
        assert excluded.read_bytes() == b"current excluded data"
        assert (root / "world" / "a").read_bytes() == b"archived region"
