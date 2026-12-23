"""Pin a trusted outer static observer independently of candidate image contents."""
import hashlib
import os
from pathlib import Path
import re
import struct

MAX_OBSERVER_BYTES = 16 * 1048576


def _static_elf(data):
    if len(data) < 64 or data[:4] != b'\x7fELF' or data[4] not in (1, 2) or data[5] not in (1, 2):
        raise ValueError('observer-must-be-static-elf')
    endian = '<' if data[5] == 1 else '>'
    if data[4] == 2:
        offset = struct.unpack_from(endian + 'Q', data, 32)[0]
        size, count = struct.unpack_from(endian + 'HH', data, 54)
    else:
        offset = struct.unpack_from(endian + 'I', data, 28)[0]
        size, count = struct.unpack_from(endian + 'HH', data, 42)
    if count > 256 or (count and size < 32) or offset + size * count > len(data):
        raise ValueError('observer-must-be-static-elf')
    for index in range(count):
        if struct.unpack_from(endian + 'I', data, offset + size * index)[0] == 3:
            # PT_INTERP would run a dynamic loader supplied by the candidate image.
            raise ValueError('observer-must-be-static-elf')


def prepare_observer(source, expected_digest, directory):
    """The expected digest comes from trusted outer configuration, never the candidate manifest."""
    if not re.fullmatch(r'[0-9a-f]{64}', expected_digest or ''):
        raise ValueError('trusted-observer-required')
    source = Path(source)
    if not source.is_absolute() or source.is_symlink():
        raise ValueError('trusted-observer-required')
    descriptor = os.open(source, os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0))
    try:
        if os.fstat(descriptor).st_mode & 0o022:
            raise ValueError('trusted-observer-must-not-be-writable')
        with os.fdopen(descriptor, 'rb', closefd=False) as file:
            data = file.read(MAX_OBSERVER_BYTES + 1)
    finally:
        os.close(descriptor)
    if len(data) > MAX_OBSERVER_BYTES or hashlib.sha256(data).hexdigest() != expected_digest:
        raise ValueError('trusted-observer-identity-mismatch')
    _static_elf(data)
    directory = Path(directory).absolute()
    if any(part.is_symlink() for part in [directory, *directory.parents]):
        raise ValueError('private-observer-state-required')
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.stat().st_mode & 0o077:
        raise ValueError('private-observer-state-required')
    target = directory / ('observer-' + expected_digest)
    if any(character in str(target) for character in ',\r\n'):
        raise ValueError('observer-path-not-representable')
    try:
        descriptor = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0), 0o500)
    except FileExistsError:
        if target.is_symlink() or hashlib.sha256(target.read_bytes()).hexdigest() != expected_digest:
            raise ValueError('trusted-observer-identity-mismatch')
    else:
        with os.fdopen(descriptor, 'wb') as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        # Container UID differs from the host owner; expose only these immutable public tool bytes.
        target.chmod(0o555)
    if target.stat().st_mode & 0o222:
        raise ValueError('trusted-observer-must-not-be-writable')
    return target
