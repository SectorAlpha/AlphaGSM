"""Bind updater transactions to the running image and serialize final mutation.

The persistent OS sidecar coordinates cooperating updaters. External installers
must not mutate the installation during replacement; this is not a historical
version journal or protection against arbitrary privileged filesystem writes.
"""
from contextlib import contextmanager
import ctypes
import hashlib
import os
from pathlib import Path
import stat
import sys

from utils.state_io import state_lock

MAX_IMAGE_BYTES = 512 * 1024**2


@contextmanager
def _regular_image(path, *, kernel_reference=False):
    flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0)
    if not kernel_reference:
        if Path(path).is_symlink():
            raise ValueError('Executable must be a regular file.')
        flags |= getattr(os, 'O_NOFOLLOW', 0)
    descriptor = os.open(path, flags)
    with os.fdopen(descriptor, 'rb') as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError('Executable must be a regular file.')
        yield handle


def _fingerprint(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _hash_handle(handle):
    before = os.fstat(handle.fileno())
    if not 0 < before.st_size <= MAX_IMAGE_BYTES:
        raise ValueError('Executable image size is invalid.')
    checksum, total = hashlib.sha256(), 0
    for chunk in iter(lambda: handle.read(1024 * 1024), b''):
        total += len(chunk)
        if total > MAX_IMAGE_BYTES:
            raise ValueError('Executable changed while being read.')
        checksum.update(chunk)
    if _fingerprint(before) != _fingerprint(os.fstat(handle.fileno())):
        raise ValueError('Executable changed while being read.')
    return checksum.hexdigest()


def file_sha256(path):
    """Hash a bounded regular executable, rejecting changes during the read."""
    with _regular_image(path) as handle:
        return _hash_handle(handle)


def _windows_mapped_path():
    """Use the kernel's mapped main image rather than a mutable job path."""
    # https://learn.microsoft.com/en-us/windows/win32/api/psapi/nf-psapi-getmappedfilenamew
    # Device paths use GLOBALROOT: https://learn.microsoft.com/en-us/windows/win32/fileio/naming-a-file
    from ctypes import wintypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.GetCurrentProcess.argtypes = []
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel.GetModuleHandleW.restype = wintypes.HMODULE
    kernel.K32GetMappedFileNameW.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.LPWSTR, wintypes.DWORD]
    kernel.K32GetMappedFileNameW.restype = wintypes.DWORD
    buffer = ctypes.create_unicode_buffer(32768)
    size = kernel.K32GetMappedFileNameW(kernel.GetCurrentProcess(), kernel.GetModuleHandleW(None),
                                      buffer, len(buffer))
    if not size or size >= len(buffer) or not buffer.value.startswith('\\Device\\'):
        raise ValueError('Cannot prove running executable identity; restart before updating.')
    return r'\\?\GLOBALROOT' + buffer.value


class _DarwinRegion(ctypes.Structure):
    # Public proc_regioninfo ABI, including all fourteen accounting uint32s.
    _fields_ = [('protection', ctypes.c_uint32 * 4), ('offset', ctypes.c_uint64),
                ('accounting', ctypes.c_uint32 * 14),
                ('address', ctypes.c_uint64), ('size', ctypes.c_uint64)]


class _DarwinVnodePath(ctypes.Structure):
    # vinfo_stat (136 bytes), vnode_info tail (16 bytes), MAXPATHLEN.
    _fields_ = [('dev', ctypes.c_uint32), ('mode', ctypes.c_uint16), ('links', ctypes.c_uint16),
                ('ino', ctypes.c_uint64), ('stat_tail', ctypes.c_byte * 120),
                ('vnode_tail', ctypes.c_byte * 16), ('path', ctypes.c_char * 1024)]


class _DarwinRegionPath(ctypes.Structure):
    _fields_ = [('region', _DarwinRegion), ('vnode', _DarwinVnodePath)]


def _darwin_mapped_identity():
    """Read the mapped main image vnode through Apple's proc_pidinfo API.

    ABI source: https://github.com/apple-oss-distributions/xnu/blob/main/bsd/sys/proc_info.h
    PROC_PIDREGIONPATHINFO and proc_regionwithpathinfo. No Mach-O parsing.
    """
    dyld = ctypes.CDLL(None)
    dyld._dyld_get_image_header.argtypes = [ctypes.c_uint32]  # pylint: disable=protected-access
    dyld._dyld_get_image_header.restype = ctypes.c_void_p  # pylint: disable=protected-access
    address = dyld._dyld_get_image_header(0)  # pylint: disable=protected-access
    proc = ctypes.CDLL('/usr/lib/libproc.dylib', use_errno=True)
    proc.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
    proc.proc_pidinfo.restype = ctypes.c_int
    info = _DarwinRegionPath()
    size = proc.proc_pidinfo(os.getpid(), 8, address or 0, ctypes.byref(info), ctypes.sizeof(info))
    if (size != ctypes.sizeof(info) or not address or not info.vnode.ino
            or not info.region.address <= address < info.region.address + info.region.size):
        raise ValueError('Cannot prove running executable identity; restart before updating.')
    return info.vnode.dev, info.vnode.ino


def running_image_sha256():
    """Fail closed if the installed path no longer names the running image."""
    try:
        if sys.platform.startswith('linux'):
            with _regular_image('/proc/self/exe', kernel_reference=True) as mapped:
                actual = os.fstat(mapped.fileno())
                identity = actual.st_dev, actual.st_ino
        elif sys.platform.startswith('win'):
            with _regular_image(_windows_mapped_path(), kernel_reference=True) as mapped:
                actual = os.fstat(mapped.fileno())
                identity = actual.st_dev, actual.st_ino
        elif sys.platform == 'darwin':
            identity = _darwin_mapped_identity()
        else:
            raise ValueError('Cannot prove running executable identity on this platform.')
        with _regular_image(Path(sys.executable).resolve(strict=True)) as handle:
            current = os.fstat(handle.fileno())
            device = current.st_dev & 0xffffffff if sys.platform == 'darwin' else current.st_dev
            if not identity[1] or identity != (device, current.st_ino):
                raise ValueError('Installed path no longer matches the running executable; restart before updating.')
            return _hash_handle(handle)
    except (OSError, AttributeError) as error:
        raise ValueError('Cannot prove running executable identity; restart before updating.') from error


@contextmanager
def guarded_installation(target, expected_current, replacement, expected_replacement):
    """Reject overlapping or stale operations, holding the lock through rollback."""
    target = Path(target)
    lock_key = target.with_name('.' + target.name + '.self-update')
    with state_lock(lock_key, timeout=0):
        try:
            current = file_sha256(target)
        except (OSError, ValueError) as error:
            raise ValueError('Installed executable changed; restart before updating.') from error
        if current != expected_current:
            raise ValueError('Installed executable changed; restart before updating.')
        if file_sha256(replacement) != expected_replacement:
            raise ValueError('Downloaded binary failed authenticated SHA256 verification.')
        yield
