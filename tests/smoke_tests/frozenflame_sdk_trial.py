"""Opt-in SDK substitution confined to a disposable Linux CI game installation.

No source downloads, shared SDK writes, authentication changes, or world/config
changes occur here. The original remains in a fixed backup beside the game DLL.
"""

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import uuid


OPT_IN = "ALPHAGSM_FROZENFLAME_SDK_TRIAL"
OPT_IN_VALUE = "managed-client"
INSTALL_NAME = "frozenflameserver-server"
PARENTS = ("FrozenFlame", "Binaries", "Linux")
CLIENT = "steamclient.so"
BACKUP = ".alphagsm-ci-original-steamclient.so"
STATE = ".alphagsm-ci-sdk-trial.json"
LOCK = ".alphagsm-ci-sdk-trial.lock"
MAX_BYTES = 64 * 1024 * 1024
STATE_LIMIT = 1024
CHUNK = 1 << 20


class TrialError(Exception):
    """Refuse unsafe or ambiguous trial state without exposing caller data."""


def require_ci():
    if (sys.platform != "linux" or os.environ.get("GITHUB_ACTIONS") != "true"
            or os.environ.get(OPT_IN) != OPT_IN_VALUE):
        raise TrialError("SDK trial requires Linux GitHub Actions and explicit opt-in")


def _open_chain(path):
    descriptor = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for part in Path(path).parts[1:]:
            following = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                                dir_fd=descriptor)
            os.close(descriptor)
            descriptor = following
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


@contextmanager
def _game_directory(install):
    require_ci()
    root = Path(install)
    temporary_root = Path(tempfile.gettempdir()).resolve()
    if (not root.is_absolute() or ".." in root.parts or root.name != INSTALL_NAME
            or not root.is_relative_to(temporary_root)
            or len(root.relative_to(temporary_root).parts) < 2):
        raise TrialError("SDK trial accepts only the expected disposable game installation")
    descriptor = _open_chain(root)
    lock = None
    try:
        if os.fstat(descriptor).st_uid != os.geteuid():
            raise TrialError("Disposable installation must belong to the CI user")
        for part in PARENTS:
            following = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                                dir_fd=descriptor)
            os.close(descriptor)
            descriptor = following
        lock = os.open(LOCK, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                       0o600, dir_fd=descriptor)
        yield descriptor
    finally:
        if lock is not None:
            os.close(lock)
            os.unlink(LOCK, dir_fd=descriptor)
        os.close(descriptor)


@contextmanager
def _checked_file(directory, name, *, limit=MAX_BYTES, missing=False, single_link=True, elf=True):
    try:
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                             dir_fd=directory)
    except FileNotFoundError:
        if not missing:
            raise
        yield None
        return
    try:
        status = os.fstat(descriptor)
        if (not stat.S_ISREG(status.st_mode) or status.st_size <= 0 or status.st_size > limit
                or (single_link and status.st_nlink != 1)):
            raise TrialError("Unsafe or oversized game client or trial file")
        if elf and os.pread(descriptor, 4, 0) != b"\x7fELF":
            raise TrialError("SDK trial accepts only ELF client files")
        yield descriptor
    finally:
        os.close(descriptor)


def _chunks(descriptor):
    os.lseek(descriptor, 0, os.SEEK_SET)
    total = 0
    while True:
        block = os.read(descriptor, min(CHUNK, MAX_BYTES - total + 1))
        if not block:
            return
        total += len(block)
        if total > MAX_BYTES:
            raise TrialError("Client grew beyond the trial byte limit")
        yield block


def _digest(descriptor):
    digest = hashlib.sha256()
    for block in _chunks(descriptor):
        digest.update(block)
    return digest.hexdigest()


def _identity(descriptor):
    status = os.fstat(descriptor)
    return status.st_dev, status.st_ino


def _check_destination(directory, name, expected):
    try:
        current = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        if expected is None:
            return
        raise TrialError("Trial destination disappeared before publication") from None
    if (expected is None or not stat.S_ISREG(current.st_mode) or current.st_nlink != 1
            or (current.st_dev, current.st_ino) != expected):
        raise TrialError("Trial destination changed or is unsafe")


def _publish(directory, name, chunks, mode, *, expected=None, expected_hash=None):
    temporary = ".alphagsm-ci-client-" + uuid.uuid4().hex + ".tmp"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                         0o600, dir_fd=directory)
    try:
        with os.fdopen(descriptor, "wb") as target:
            written_hash = hashlib.sha256()
            for block in chunks:
                target.write(block)
                written_hash.update(block)
            if expected_hash is not None and written_hash.hexdigest() != expected_hash:
                raise TrialError("Trial copy failed digest verification")
            target.flush()
            os.fchmod(target.fileno(), mode)
            os.fsync(target.fileno())
        _check_destination(directory, name, expected)
        os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        try:
            os.unlink(temporary, dir_fd=directory)
        except FileNotFoundError:
            pass


def _state(directory):
    with _checked_file(directory, STATE, limit=STATE_LIMIT, missing=True, elf=False) as descriptor:
        if descriptor is None:
            return None
        try:
            result = json.loads(os.read(descriptor, STATE_LIMIT).decode("utf-8"))
        except (ValueError, UnicodeError):
            raise TrialError("Invalid SDK trial state") from None
    if (not isinstance(result, dict) or set(result) != {"version", "original", "replacement", "mode"}
            or type(result["version"]) is not int or result["version"] != 1 or type(result["mode"]) is not int
            or not 0 <= result["mode"] <= 0o7777
            or any(not isinstance(result[key], str) or not re.fullmatch(r"[0-9a-f]{64}", result[key])
                   for key in ("original", "replacement"))):
        raise TrialError("Invalid SDK trial state")
    return result


def _validate_backup(directory, state):
    with _checked_file(directory, BACKUP) as backup:
        if (_digest(backup) != state["original"]
                or stat.S_IMODE(os.fstat(backup).st_mode) != state["mode"]):
            raise TrialError("Original client backup failed verification")


def apply_trial(install, managed_steamcmd):
    with _game_directory(install) as directory:
        source_root = Path(managed_steamcmd).resolve(strict=True)
        source_directory = _open_chain(source_root / "linux64")
        try:
            with _checked_file(source_directory, CLIENT, single_link=False) as source:
                replacement = _digest(source)
                with _checked_file(directory, CLIENT) as current:
                    current_hash = _digest(current)
                    state = _state(directory)
                    if state is None:
                        mode = stat.S_IMODE(os.fstat(current).st_mode)
                        state = {"version": 1, "original": current_hash,
                                 "replacement": replacement, "mode": mode}
                        _publish(directory, BACKUP, _chunks(current), mode, expected_hash=current_hash)
                        encoded = json.dumps(state, sort_keys=True).encode("utf-8")
                        _publish(directory, STATE, [encoded], 0o600)
                    _validate_backup(directory, state)
                    if replacement != state["replacement"]:
                        raise TrialError("Managed SDK changed since this trial was created")
                    if current_hash == state["replacement"]:
                        return {"status": "already-applied", "backup": BACKUP}
                    if current_hash != state["original"]:
                        raise TrialError("Refusing to overwrite an unrecognized game client")
                    _publish(directory, CLIENT, _chunks(source), state["mode"],
                             expected=_identity(current), expected_hash=replacement)
        finally:
            os.close(source_directory)
    return {"status": "applied", "backup": BACKUP, "original_sha256": state["original"],
            "replacement_sha256": replacement}


def restore_trial(install):
    with _game_directory(install) as directory:
        state = _state(directory)
        if state is None:
            return {"status": "not-applied"}
        _validate_backup(directory, state)
        with _checked_file(directory, CLIENT, missing=True) as current:
            current_hash = _digest(current) if current is not None else None
            if current_hash == state["original"]:
                return {"status": "already-restored", "backup": BACKUP}
            if current_hash not in (None, state["replacement"]):
                raise TrialError("Refusing to overwrite an unrecognized game client")
            with _checked_file(directory, BACKUP) as backup:
                expected = _identity(current) if current is not None else None
                _publish(directory, CLIENT, _chunks(backup), state["mode"],
                         expected=expected, expected_hash=state["original"])
    return {"status": "restored", "backup": BACKUP}


def main():
    try:
        require_ci()
        if len(sys.argv) != 3 or sys.argv[1] not in {"apply", "restore"}:
            raise TrialError("Use SDK trial apply or restore with the disposable install")
        if sys.argv[1] == "apply":
            from utils.steamcmd import STEAMCMD_DIR  # pylint: disable=import-outside-toplevel
            result = apply_trial(sys.argv[2], STEAMCMD_DIR)
        else:
            result = restore_trial(sys.argv[2])
    except (TrialError, OSError, ValueError) as exc:
        reason = str(exc) if isinstance(exc, TrialError) else type(exc).__name__
        print(json.dumps({"status": "refused", "reason": reason}), file=sys.stderr)
        return 1
    print("[diagnostic] CI-only Frozen Flame SDK trial " + json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
