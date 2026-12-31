"""Frozen Flame lifecycle readiness from a fresh, stable persisted world.

Current dedicated builds can initialize without console readiness markers.
Inspect only the bounded save header, never world property values. Runtime
status, query/info and shutdown assertions remain in the lifecycle fixtures.
"""
import argparse
from itertools import islice
import os
from pathlib import Path
import re
import stat
import struct
import time

WORLD_CLASS = "WorldSaveGame"
MAX_ENTRIES = 256
MAX_FILES = 64
POLL_SECONDS = 0.5

def read_save_class(stream):
    """Read only the bounded GVAS v2/v3 header, stopping before save properties.

    Header field layout corroborated by the primary gvas/uesave implementations:
    https://docs.rs/gvas/latest/src/gvas/lib.rs.html
    """
    consumed = 0

    def take(size):
        nonlocal consumed
        if not 0 <= size <= 8192 - consumed:
            raise ValueError("oversized save header")
        value = stream.read(size)
        consumed += size
        if len(value) != size:
            raise ValueError("incomplete save header")
        return value

    def integer():
        return struct.unpack("<I", take(4))[0]

    def string(limit):
        length = struct.unpack("<i", take(4))[0]
        if abs(length) > limit:
            raise ValueError("oversized header string")
        if not length:
            return ""
        width = 2 if length < 0 else 1
        raw = take(abs(length) * width)
        if raw[-width:] != b"\0" * width:
            raise ValueError("invalid string terminator")
        return raw[:-width].decode("utf-16-le" if width == 2 else "ascii")

    try:
        if take(4) != b"GVAS":
            return None
        version = integer()
        if version not in {2, 3}:
            return None
        take(8 if version == 3 else 4)  # Package versions, not property data.
        take(10)  # Engine version components.
        string(512)  # Engine branch, deliberately never returned.
        if integer() != 3:
            return None
        count = integer()
        if count > 256:
            return None
        take(count * 20)  # Custom version GUIDs and numbers.
        name = string(161)
        if re.fullmatch(r"/Script/FrozenFlame\.[A-Za-z_][A-Za-z0-9_]{0,127}", name, re.ASCII):
            return name.rsplit(".", 1)[1]
        if re.fullmatch(r"FSaveGame[A-Za-z0-9_]{0,119}", name, re.ASCII):
            return name
        if re.fullmatch(r"/Game/FrozenFlame/(?:[A-Za-z_][A-Za-z0-9_]*/)*[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?", name, re.ASCII):
            leaf = name.rsplit("/", 1)[-1].rsplit(".", 1)[-1]
            return leaf if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", leaf, re.ASCII) else None
    except (OSError, ValueError, struct.error, TypeError):
        pass
    return None



def _open_directory_chain(path):
    descriptor = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for part in path.parts[1:]:
            following = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                                dir_fd=descriptor)
            os.close(descriptor)
            descriptor = following
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _signature(metadata):
    return metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_mtime_ns


def world_save_snapshot(install, after_ns):
    """Return numeric identities of complete fresh world headers in the install."""
    if type(after_ns) is not int or not 0 < after_ns < 2**63:
        raise ValueError("A valid startup request timestamp is required")
    pending, observed = [], set()
    try:
        install = Path(install).resolve(strict=True)
        root = install / "FrozenFlame/Saved/SaveGames"
        if root.is_symlink() or not root.resolve().is_relative_to(install):
            return frozenset()
        pending.append((_open_directory_chain(root), 0))
    except (OSError, ValueError, RuntimeError):
        return frozenset()
    examined, files = 0, 0
    try:
        while pending and examined < MAX_ENTRIES and files < MAX_FILES:
            directory, depth = pending.pop()
            try:
                with os.scandir(directory) as listing:
                    entries = list(islice(listing, MAX_ENTRIES - examined))
                for entry in entries:
                    examined += 1
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if depth < 2:
                                child = os.open(entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                                                dir_fd=directory)
                                pending.append((child, depth + 1))
                            continue
                        descriptor = os.open(entry.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                                             dir_fd=directory)
                        with os.fdopen(descriptor, "rb", buffering=0) as stream:
                            before = os.fstat(stream.fileno())
                            if not stat.S_ISREG(before.st_mode):
                                continue
                            files += 1
                            if before.st_nlink == 1 and before.st_mtime_ns >= after_ns:
                                name = read_save_class(stream)
                                after = os.fstat(stream.fileno())
                                if (name == WORLD_CLASS and before.st_size >= stream.tell() + 9
                                        and after.st_nlink == 1 and _signature(before) == _signature(after)):
                                    observed.add(_signature(after))
                        if files >= MAX_FILES:
                            break
                    except (OSError, ValueError):
                        continue
            finally:
                os.close(directory)
    finally:
        for descriptor, _depth in pending:
            os.close(descriptor)
    return frozenset(observed)


def wait_for_fresh_world_save(install, after_ns, timeout_seconds):
    """Require the same fresh world file across two polls within one deadline."""
    if not 0 < timeout_seconds <= 3600:
        raise ValueError("Readiness timeout must be positive and bounded")
    if type(after_ns) is not int or not 0 < after_ns < 2**63:
        raise ValueError("A valid startup request timestamp is required")
    deadline = time.monotonic() + timeout_seconds
    previous = frozenset()
    while time.monotonic() < deadline:
        current = world_save_snapshot(install, after_ns)
        if current.intersection(previous) and time.monotonic() <= deadline:
            return
        previous = current
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(POLL_SECONDS, remaining))
    raise TimeoutError("Frozen Flame did not persist a fresh, stable WorldSaveGame within the startup budget")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("install")
    parser.add_argument("after_ns", type=int)
    parser.add_argument("timeout_seconds", type=float)
    args = parser.parse_args()
    try:
        wait_for_fresh_world_save(args.install, args.after_ns, args.timeout_seconds)
    except (ValueError, TimeoutError) as error:
        parser.exit(1, str(error) + "\n")
    print("Frozen Flame persisted a fresh, stable WorldSaveGame")


if __name__ == "__main__":
    main()
