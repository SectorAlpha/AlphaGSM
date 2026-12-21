"""Extract portable ZIP releases into a downloader-owned, retryable cache."""

from collections import defaultdict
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
    parts = tuple(part for part in parts if part != ".")
    for part in parts:
        _check_component(part)
    if not parts and not info.is_dir():
        raise DownloaderError("Unsafe ZIP archive path")
    return parts


def _check_component(part):
    if (not part or part in (".", "..") or part.rstrip(" .") != part
            or any(ord(char) < 32 or char in '<>:"|?*' for char in part)
            or part.split(".", 1)[0].rstrip(" ").upper() in _RESERVED):
        raise DownloaderError("Unsafe ZIP archive path")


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


_MAX_ENTRIES = 100_000
_MAX_SIZE = 64 * 1024**3
_MAX_DEPTH = 128


def _link_target(archive, info, parent):
    """Read a bounded relative target without consulting the host filesystem."""
    if not 0 < info.file_size <= 4096:
        raise DownloaderError("Invalid ZIP link target")
    target = archive.read(info).decode("utf-8")
    parts = list(parent)
    for component in target.split("/"):
        if component == ".":
            continue
        if component == "..":
            if not parts:
                raise DownloaderError("ZIP link leaves the archive")
            parts.pop()
        else:
            _check_component(component)
            if "\\" in component:
                raise DownloaderError("Invalid ZIP link target")
            parts.append(component)
    return tuple(parts)


def _archive_tree(archive):
    members = archive.infolist()
    if len(members) > _MAX_ENTRIES or sum(info.file_size for info in members) > _MAX_SIZE:
        raise DownloaderError("ZIP download exceeds the extraction limit")
    children = defaultdict(list)
    nodes = {(): None}
    links = {}
    spellings = {}
    explicit = set()
    for info in members:
        parts = _portable_parts(info)
        if len(parts) > _MAX_DEPTH:
            raise DownloaderError("ZIP archive path is too deep")
        if parts in explicit:
            raise DownloaderError("Duplicate ZIP archive path")
        explicit.add(parts)
        kind = stat.S_IFMT(info.external_attr >> 16)
        if (kind not in (0, stat.S_IFREG, stat.S_IFDIR, stat.S_IFLNK)
                or (kind == stat.S_IFDIR and not info.is_dir()) or (kind == stat.S_IFLNK and info.is_dir())):
            raise DownloaderError("Unsafe ZIP archive entry type")
        if kind == stat.S_IFLNK:
            links[parts] = _link_target(archive, info, parts[:-1])
        key = tuple(unicodedata.normalize("NFC", part).casefold() for part in parts)
        for depth in range(1, len(parts) + 1):
            path = parts[:depth]
            entry = None if depth < len(parts) or info.is_dir() else info
            if spellings.setdefault(key[:depth], path) != path:
                raise DownloaderError("Conflicting ZIP archive path")
            if path not in nodes:
                if len(nodes) > _MAX_ENTRIES:
                    raise DownloaderError("ZIP download exceeds the extraction limit")
                nodes[path] = entry
                children[path[:-1]].append(path)
            elif nodes[path] != entry:
                raise DownloaderError("Conflicting ZIP archive path")
    return nodes, children, links


def _resolve_member(parts, links):
    """Resolve aliases against the ZIP tree, including links to directory aliases."""
    visited = set()
    while True:
        for depth in range(1, len(parts) + 1):
            prefix = parts[:depth]
            if prefix in links:
                if prefix in visited or len(visited) >= _MAX_DEPTH:
                    raise DownloaderError("Cyclic or excessive ZIP link chain")
                visited.add(prefix)
                parts = links[prefix] + parts[depth:]
                if len(parts) > _MAX_DEPTH:
                    raise DownloaderError("ZIP link path is too deep")
                break
        else:
            return parts


def _validated_entries(archive, root, source):
    nodes, children, links = _archive_tree(archive)
    entries = []
    size = 0
    available = shutil.disk_usage(root).free
    pending = [(path, path, frozenset({()})) for path in children[()]]
    while pending:
        path, output, parents = pending.pop()
        member = _resolve_member(path, links)
        if member not in nodes:
            raise DownloaderError("ZIP link target is missing")
        info = nodes[member]
        is_dir = info is None
        if len(entries) >= _MAX_ENTRIES or len(output) > _MAX_DEPTH:
            raise DownloaderError("ZIP download exceeds the extraction limit")
        destination = _destination(root, output)
        if destination.resolve() == source:
            raise DownloaderError("ZIP archive cannot replace its own download")
        if destination.exists() and destination.is_dir() != is_dir:
            raise DownloaderError("Conflicting ZIP cache entry")
        entries.append((info, output))
        if is_dir:
            if member in parents:
                raise DownloaderError("Cyclic ZIP directory link")
            if len(entries) + len(pending) + len(children[member]) > _MAX_ENTRIES:
                raise DownloaderError("ZIP download exceeds the extraction limit")
            descendants = parents | {member}
            pending.extend((child, output + (child[-1],), descendants) for child in children[member])
        else:
            size += info.file_size
            if size > _MAX_SIZE:
                raise DownloaderError("ZIP download exceeds the extraction limit")
            if size > available:
                raise DownloaderError("Not enough space to extract ZIP download")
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
            for info, parts in _validated_entries(archive, root, source):
                destination = _destination(root, parts)
                if info is None:
                    destination.mkdir(parents=True, exist_ok=True)
                else:
                    _write_file(archive, info, destination, info.external_attr >> 16)
    except (OSError, ValueError, zipfile.BadZipFile, RuntimeError) as exc:
        raise DownloaderError("ZIP download could not be extracted safely") from exc
