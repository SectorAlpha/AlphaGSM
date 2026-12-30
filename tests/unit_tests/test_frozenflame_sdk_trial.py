"""CI-only SDK substitution must be scoped, atomic, reversible and private."""

from importlib import util
import os
from pathlib import Path
import stat
import subprocess
import sys
from types import SimpleNamespace

import pytest

from tests.helpers import REPO_ROOT


pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux CI-only descriptor-safe trial")
spec = util.spec_from_file_location("frozenflame_sdk_trial", REPO_ROOT / "tests/smoke_tests/frozenflame_sdk_trial.py")
trial = util.module_from_spec(spec)
spec.loader.exec_module(trial)
ORIGINAL = b"\x7fELForiginal-private-client"
MANAGED = b"\x7fELFmanaged-private-client"


@pytest.fixture
def files(tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv(trial.OPT_IN, trial.OPT_IN_VALUE)
    root = tmp_path / trial.INSTALL_NAME
    binary_dir = root.joinpath(*trial.PARENTS)
    binary_dir.mkdir(parents=True)
    destination = binary_dir / trial.CLIENT
    destination.write_bytes(ORIGINAL)
    destination.chmod(0o751)
    sdk = tmp_path / "managed SteamCMD"
    (sdk / "linux64").mkdir(parents=True)
    source = sdk / "linux64/steamclient.so"
    source.write_bytes(MANAGED)
    home = tmp_path / "untouched home"
    shared = home / ".steam/sdk64/steamclient.so"
    shared.parent.mkdir(parents=True)
    shared.write_bytes(b"shared private SDK")
    monkeypatch.setenv("HOME", str(home))
    world = root / "FrozenFlame/Saved/SaveGames/world.sav"
    world.parent.mkdir(parents=True)
    world.write_bytes(b"existing private world")
    config = root / "FrozenFlame/Saved/Config/LinuxServer/Game.ini"
    config.parent.mkdir(parents=True)
    config.write_bytes(b"private game configuration")
    return SimpleNamespace(root=root, directory=binary_dir, destination=destination, sdk=sdk,
                           source=source, home=home, shared=shared, world=world, config=config)


def test_atomic_trial_preserves_original_backup_mode_and_unrelated_paths(files):
    with files.destination.open("rb") as held_original:
        before_inode = os.fstat(held_original.fileno()).st_ino
        result = trial.apply_trial(files.root, files.sdk)
        assert held_original.read() == ORIGINAL  # atomic replacement, never an in-place overwrite
        assert files.destination.stat().st_ino != before_inode
    assert result["status"] == "applied"
    assert files.destination.read_bytes() == MANAGED
    backup = files.directory / trial.BACKUP
    assert backup.read_bytes() == ORIGINAL
    assert stat.S_IMODE(backup.stat().st_mode) == stat.S_IMODE(files.destination.stat().st_mode) == 0o751
    assert files.source.read_bytes() == MANAGED
    assert files.shared.read_bytes() == b"shared private SDK"
    assert files.world.read_bytes() == b"existing private world"
    assert files.config.read_bytes() == b"private game configuration"
    assert os.environ["HOME"] == str(files.home)


def test_apply_and_rollback_are_idempotent_and_keep_the_original_backup(files):
    trial.apply_trial(files.root, files.sdk)
    inode = files.destination.stat().st_ino
    assert trial.apply_trial(files.root, files.sdk)["status"] == "already-applied"
    assert files.destination.stat().st_ino == inode
    assert trial.restore_trial(files.root)["status"] == "restored"
    assert files.destination.read_bytes() == ORIGINAL
    assert stat.S_IMODE(files.destination.stat().st_mode) == 0o751
    assert (files.directory / trial.BACKUP).read_bytes() == ORIGINAL
    inode = files.destination.stat().st_ino
    assert trial.restore_trial(files.root)["status"] == "already-restored"
    assert files.destination.stat().st_ino == inode
    assert trial.apply_trial(files.root, files.sdk)["status"] == "applied"
    assert trial.restore_trial(files.root)["status"] == "restored"


@pytest.mark.parametrize("github,opt_in", [("false", "managed-client"), ("true", None), ("true", "wrong")])
def test_trial_refuses_without_both_explicit_ci_gates(files, monkeypatch, github, opt_in):
    monkeypatch.setenv("GITHUB_ACTIONS", github)
    if opt_in is None:
        monkeypatch.delenv(trial.OPT_IN)
    else:
        monkeypatch.setenv(trial.OPT_IN, opt_in)
    with pytest.raises(trial.TrialError, match="explicit opt-in"):
        trial.apply_trial(files.root, files.sdk)
    assert files.destination.read_bytes() == ORIGINAL
    assert not (files.directory / trial.BACKUP).exists()


@pytest.mark.parametrize("unsafe", ["destination-symlink", "destination-hardlink", "parent-symlink",
                                    "backup-symlink", "state-hardlink"])
def test_trial_refuses_links_and_escaping_parents(files, tmp_path, unsafe):
    outside = tmp_path / "unrelated-private-file"
    outside.write_bytes(b"\x7fELFunrelated private data")
    if unsafe == "destination-symlink":
        files.destination.unlink()
        files.destination.symlink_to(outside)
    elif unsafe == "destination-hardlink":
        os.link(files.destination, tmp_path / "extra-client-link")
    elif unsafe == "parent-symlink":
        moved = tmp_path / "escaped FrozenFlame"
        (files.root / "FrozenFlame").rename(moved)
        (files.root / "FrozenFlame").symlink_to(moved, target_is_directory=True)
    elif unsafe == "backup-symlink":
        (files.directory / trial.BACKUP).symlink_to(outside)
    else:
        trial.apply_trial(files.root, files.sdk)
        os.link(files.directory / trial.STATE, tmp_path / "extra-state-link")
    with pytest.raises((trial.TrialError, OSError)):
        trial.apply_trial(files.root, files.sdk)
    assert outside.read_bytes() == b"\x7fELFunrelated private data"
    assert files.shared.read_bytes() == b"shared private SDK"


@pytest.mark.parametrize("root", ["relative/frozenflameserver-server", "/frozenflameserver-server"])
def test_trial_rejects_installations_outside_the_disposable_scope(files, root):
    with pytest.raises(trial.TrialError, match="disposable"):
        trial.apply_trial(root, files.sdk)
    assert files.destination.read_bytes() == ORIGINAL


@pytest.mark.parametrize("interruption", [False, True])
def test_interrupted_atomic_publication_keeps_original_and_allows_rollback(files, monkeypatch, interruption):
    original_replace = os.replace

    def fail_publication(source, destination, **kwargs):
        if destination == trial.CLIENT:
            if interruption:
                raise KeyboardInterrupt("synthetic CI interruption")
            raise OSError("synthetic publication failure")
        return original_replace(source, destination, **kwargs)

    monkeypatch.setattr(trial.os, "replace", fail_publication)
    caught = None
    try:
        trial.apply_trial(files.root, files.sdk)
    except BaseException as exc:  # keep the synthetic interrupt inside the test
        caught = exc
    assert isinstance(caught, KeyboardInterrupt if interruption else OSError)
    assert files.destination.read_bytes() == ORIGINAL
    assert (files.directory / trial.BACKUP).read_bytes() == ORIGINAL
    assert not (files.directory / trial.LOCK).exists()
    assert not list(files.directory.glob(".alphagsm-ci-client-*.tmp"))
    assert trial.restore_trial(files.root)["status"] == "already-restored"


def test_failure_after_publication_is_recoverable_from_verified_backup(files, monkeypatch):
    original_replace, original_fsync = os.replace, os.fsync
    published = []

    def replace(source, destination, **kwargs):
        result = original_replace(source, destination, **kwargs)
        if destination == trial.CLIENT:
            published.append(True)
        return result

    def fsync(descriptor):
        if published:
            published.clear()
            raise OSError("synthetic directory durability failure")
        return original_fsync(descriptor)

    monkeypatch.setattr(trial.os, "replace", replace)
    monkeypatch.setattr(trial.os, "fsync", fsync)
    with pytest.raises(OSError):
        trial.apply_trial(files.root, files.sdk)
    assert files.destination.read_bytes() == MANAGED
    monkeypatch.setattr(trial.os, "replace", original_replace)
    monkeypatch.setattr(trial.os, "fsync", original_fsync)
    assert trial.restore_trial(files.root)["status"] == "restored"
    assert files.destination.read_bytes() == ORIGINAL
    assert stat.S_IMODE(files.destination.stat().st_mode) == 0o751


def test_changed_managed_input_fails_copy_integrity_before_publication(files, monkeypatch):
    original_digest = trial._digest
    source_inode = files.source.stat().st_ino
    changed = []

    def digest(descriptor):
        result = original_digest(descriptor)
        if not changed and os.fstat(descriptor).st_ino == source_inode:
            files.source.write_bytes(b"\x7fELFchanged managed input")
            changed.append(True)
        return result

    monkeypatch.setattr(trial, "_digest", digest)
    with pytest.raises(trial.TrialError, match="digest verification"):
        trial.apply_trial(files.root, files.sdk)
    assert files.destination.read_bytes() == ORIGINAL
    assert trial.restore_trial(files.root)["status"] == "already-restored"


def test_rollback_refuses_unrecognized_changes_instead_of_clobbering_them(files):
    trial.apply_trial(files.root, files.sdk)
    files.destination.write_bytes(b"\x7fELFunknown private change")
    with pytest.raises(trial.TrialError, match="unrecognized"):
        trial.restore_trial(files.root)
    assert files.destination.read_bytes() == b"\x7fELFunknown private change"
    assert (files.directory / trial.BACKUP).read_bytes() == ORIGINAL


def test_byte_limits_and_invalid_binary_are_refused_without_modifying_game(files):
    with files.source.open("wb") as handle:
        handle.truncate(trial.MAX_BYTES + 1)  # sparse fixture, no oversized allocation or read
    with pytest.raises(trial.TrialError, match="oversized"):
        trial.apply_trial(files.root, files.sdk)
    assert files.destination.read_bytes() == ORIGINAL
    files.source.write_bytes(b"not-an-ELF-client")
    with pytest.raises(trial.TrialError, match="ELF"):
        trial.apply_trial(files.root, files.sdk)
    assert files.destination.read_bytes() == ORIGINAL


def test_cli_output_omits_environment_configuration_and_binary_payload(files, monkeypatch, capsys):
    trial.apply_trial(files.root, files.sdk)
    monkeypatch.setenv("SDK_TRIAL_PRIVATE_CANARY", "never-print-environment")
    monkeypatch.setattr(sys, "argv", ["sdk-trial", "restore", str(files.root)])
    assert trial.main() == 0
    output = capsys.readouterr().out
    assert '"status": "restored"' in output
    assert "private" not in output
    assert "never-print-environment" not in output
    assert str(files.home) not in output
    assert str(files.sdk) not in output


def test_cli_refusal_does_not_disclose_untrusted_paths_or_os_error_text(files, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["sdk-trial", "restore", str(files.root)])

    def refuse(_install):
        raise OSError("private environment/token=never-log-this")

    monkeypatch.setattr(trial, "restore_trial", refuse)
    assert trial.main() == 1
    output = capsys.readouterr().err
    assert '"reason": "OSError"' in output
    assert "private" not in output and "never-log-this" not in output
    assert str(files.root) not in output


def test_tampered_backup_is_never_used_for_rollback(files):
    trial.apply_trial(files.root, files.sdk)
    (files.directory / trial.BACKUP).write_bytes(b"\x7fELFunexpected private backup")
    with pytest.raises(trial.TrialError, match="backup failed verification"):
        trial.restore_trial(files.root)
    assert files.destination.read_bytes() == MANAGED


@pytest.mark.parametrize("smoke_status,rollback_status,expected", [(0, 0, 0), (1, 0, 1), (0, 9, 1)])
def test_smoke_cleanup_preserves_failure_and_reports_rollback_failure(
        tmp_path, smoke_status, rollback_status, expected):
    script = (REPO_ROOT / "tests/smoke_tests/run_frozenflameserver.sh").read_text()
    cleanup = script[script.index("cleanup() {"):script.index('trap cleanup EXIT')]
    calls = tmp_path / "calls"
    prelude = '''set -Eeuo pipefail
SERVER_STARTED=0
SDK_TRIAL_ACTIVE=1
run_sdk_trial() { echo "$1" >> "$CALLS"; return "$ROLLBACK_STATUS"; }
'''
    result = subprocess.run(["bash", "-c", prelude + cleanup + '\ntrap cleanup EXIT\nexit "$SMOKE_STATUS"'],
                            capture_output=True, check=False, text=True,
                            env=dict(os.environ, CALLS=str(calls), SMOKE_STATUS=str(smoke_status),
                                     ROLLBACK_STATUS=str(rollback_status)))
    assert result.returncode == expected
    assert calls.read_text().splitlines() == ["restore"]
