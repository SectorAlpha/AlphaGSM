"""Extract portable ZIP releases into a downloader-owned, retryable cache."""

import os
from pathlib import Path
import shutil
import stat
import tempfile
import unicodedata
import zipfile

from downloader import DownloaderError

_RESERVED = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$", "CLOCK$"} | {
    prefix + number for prefix in ("COM", "LPT") for number in "123456789¹²³"
}


def _portable_parts(info):
    # On Windows ZipInfo.filename can normalize separators from the original name.
    parts = info.orig_filename.removesuffix("/").split("/")
    if info.orig_filename != info.filename or "\\" in info.orig_filename:
        raise DownloaderError("Unsafe ZIP archive path")
    for part in parts:
        if (not part or part in (".", "..") or part.rstrip(" .") != part
                or any(ord(char) < 32 or char in '<>:"|?*' for char in part)
                or part.split(".", 1)[0].rstrip(" ").upper() in _RESERVED):
            raise DownloaderError("Unsafe ZIP archive path")
    return tuple(parts)


def _check_link(path):
    if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
        raise DownloaderError("Unsafe ZIP cache link")


def _destination(root, parts):
    destination = root
    for part in parts:
        destination = destination / part
        _check_link(destination)
    if not destination.resolve().is_relative_to(root):
        raise DownloaderError("Unsafe ZIP cache destination")
    return destination


def _validated_entries(archive, root, source):
    members = archive.infolist()
    size = sum(info.file_size for info in members)
    if len(members) > 100_000 or size > 64 * 1024**3:
        raise DownloaderError("ZIP download exceeds the extraction limit")
    if size > shutil.disk_usage(root).free:
        raise DownloaderError("Not enough space to extract ZIP download")

    seen = set()
    paths = {}
    entries = []
    for info in members:
        parts = _portable_parts(info)
        mode = info.external_attr >> 16
        kind = stat.S_IFMT(mode)
        if kind not in (0, stat.S_IFREG, stat.S_IFDIR) or (kind == stat.S_IFDIR and not info.is_dir()):
            raise DownloaderError("Unsafe ZIP archive entry type")
        key = tuple(unicodedata.normalize("NFC", part).casefold() for part in parts)
        if key in seen:
            raise DownloaderError("Duplicate ZIP archive path")
        seen.add(key)
        for depth in range(1, len(parts) + 1):
            prefix = key[:depth]
            entry = (parts[:depth], depth < len(parts) or info.is_dir())
            if paths.setdefault(prefix, entry) != entry:
                raise DownloaderError("Conflicting ZIP archive path")
        destination = _destination(root, parts)
        if destination.resolve() == source:
            raise DownloaderError("ZIP archive cannot replace its own download")
        if destination.exists() and destination.is_dir() != info.is_dir():
            raise DownloaderError("Conflicting ZIP cache entry")
        entries.append((info, parts, mode))
    return entries


def _write_file(archive, info, destination, mode):
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as output:
            temporary = Path(output.name)
            with archive.open(info) as source:
                shutil.copyfileobj(source, output, length=1024 * 1024)
        os.chmod(temporary, (mode & 0o777) | 0o600)
        os.replace(temporary, destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def extract_release_zip(archive_path, cache_directory):
    """Check the full member list before replacing any cached payload file."""
    directory = Path(cache_directory)
    try:
        _check_link(directory)
        root = directory.resolve()
        if not root.is_dir():
            raise DownloaderError("Unsafe ZIP cache directory")
        source = Path(archive_path).resolve()
        with zipfile.ZipFile(source) as archive:
            for info, parts, mode in _validated_entries(archive, root, source):
                destination = _destination(root, parts)
                if info.is_dir():
                    destination.mkdir(parents=True, exist_ok=True)
                else:
                    _write_file(archive, info, destination, mode)
    except (OSError, ValueError, zipfile.BadZipFile, RuntimeError) as exc:
        raise DownloaderError("ZIP download could not be extracted safely") from exc
