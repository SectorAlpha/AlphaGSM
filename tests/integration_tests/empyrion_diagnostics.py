"""Opt-in, bounded Empyrion failure metadata captured before lifecycle cleanup.

Read only the declared Player log and public Steam build manifest. Executable
and install identity are stat-only. Unknown text is never serialized, and a
positive exception token is an observation rather than an inferred cause.
"""

from contextlib import contextmanager
import json
import os
import re
import stat
import uuid

import pytest


_MANIFEST_LIMIT = 16384
_LOG_READ_LIMIT = 65536
_LOG_SIZE_LIMIT = 16 * 1024 * 1024
_RECORD_LIMIT = 65536
# Preserve capability identities when a test wraps os.open for read auditing.
# Flags are deliberately accessed only after the runtime capability guard.
_DIR_FD_FUNCTIONS = (os.open, os.stat, os.mkdir, os.unlink)
_STAT_FUNCTION = os.stat


class _Refused(Exception):
    """Carry only a fixed internal reason enum, never filesystem error text."""


def _supported_filesystem():
    flags = ("O_NOFOLLOW", "O_DIRECTORY", "O_NONBLOCK", "O_CLOEXEC")
    return (all(hasattr(os, name) for name in flags)
            and all(function in os.supports_dir_fd for function in _DIR_FD_FUNCTIONS)
            and _STAT_FUNCTION in os.supports_follow_symlinks)


def _directory(parent, name, *, create=False):
    if create:
        try:
            os.mkdir(name, mode=0o700, dir_fd=parent)
        except FileExistsError:
            pass
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if not stat.S_ISDIR(info.st_mode):
        raise _Refused("unsafe_filesystem")
    descriptor = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
    try:
        current = os.fstat(descriptor)
        if (info.st_dev, info.st_ino) != (current.st_dev, current.st_ino):
            raise _Refused("unsafe_filesystem")
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _absolute_directory(value, *, create=False):
    value = os.fspath(value)
    if (not isinstance(value, str) or not value.startswith("/") or len(value) > 4096
            or any(part in (".", "..") for part in value.split("/"))):
        raise _Refused("unsafe_filesystem")
    descriptor = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for part in value.split("/"):
            if not part:
                continue
            child = _directory(descriptor, part, create=create)
            os.close(descriptor)
            descriptor = child
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _regular_file(parent, name, size_limit, *, tail_limit=None, stat_only=False):
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise _Refused("unsafe_filesystem")
    if info.st_size > size_limit:
        raise _Refused("file_limit")
    if stat_only:
        return info, b""
    descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent)
    try:
        current = os.fstat(descriptor)
        if (not stat.S_ISREG(current.st_mode) or current.st_nlink != 1
                or (info.st_dev, info.st_ino) != (current.st_dev, current.st_ino)):
            raise _Refused("unsafe_filesystem")
        if current.st_size > size_limit:
            raise _Refused("file_limit")
        read_limit = tail_limit if tail_limit is not None else size_limit
        os.lseek(descriptor, max(0, current.st_size - read_limit), os.SEEK_SET)
        chunks, remaining = [], min(current.st_size, read_limit)
        while remaining:
            chunk = os.read(descriptor, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return current, b"".join(chunks)
    finally:
        os.close(descriptor)


def _build_id(body):
    try:
        text = body.decode("utf-8")
    except UnicodeError:
        raise _Refused("invalid_manifest") from None
    tokens, position = [], 0
    token_pattern = re.compile(r'\s*("(?:\\.|[^"\\])*"|[{}])')
    while position < len(text):
        if not text[position:].strip():
            break
        match = token_pattern.match(text, position)
        if match is None or len(tokens) >= 2048:
            raise _Refused("invalid_manifest")
        tokens.append(match[1])
        position = match.end()
    cursor = 0

    def fields(depth):
        nonlocal cursor
        if depth > 8:
            raise _Refused("invalid_manifest")
        result = {}
        while cursor < len(tokens):
            key = tokens[cursor]
            cursor += 1
            if key == "}":
                return result
            if not key.startswith('"') or key in result or cursor >= len(tokens):
                raise _Refused("invalid_manifest")
            value = tokens[cursor]
            cursor += 1
            if value == "{":
                result[key] = fields(depth + 1)
            elif value.startswith('"'):
                result[key] = value[1:-1]
            else:
                raise _Refused("invalid_manifest")
        raise _Refused("invalid_manifest")

    if len(tokens) < 2 or tokens[:2] != ['"AppState"', '{']:
        raise _Refused("invalid_manifest")
    cursor = 2
    public = fields(0)
    build = public.get('"buildid"')
    if (cursor != len(tokens) or public.get('"appid"') != "530870"
            or not isinstance(build, str) or re.fullmatch(r"[0-9]{1,20}", build) is None):
        raise _Refused("invalid_manifest")
    return build


def _stats(info):
    return {"device": info.st_dev, "inode": info.st_ino,
            "size_bytes": info.st_size, "mtime_ns": info.st_mtime_ns}


def _log_observations(body):
    text = body.decode("utf-8", errors="replace")
    observations, codes = set(), set()
    if "Application tried to create a window, but no driver could be loaded." in text:
        observations.add("wine_display_driver_unavailable")
    for line in text.splitlines():
        if ":err:module:" in line and "Importing dlls for " in line and " failed, status " in line:
            observations.add("wine_dll_import_failed")
            match = re.search(r" failed, status (c0000135|c000007b|c0000142)\b", line, re.IGNORECASE)
            if match:
                codes.add("0x" + match[1].lower())
    for pattern, category in (
        (r"\b(?:System\.)?DllNotFoundException\b", "managed_missing_dll"),
        (r"\bYamlDotNet\.Core\.(?:YamlException|SyntaxErrorException|SemanticErrorException)\b", "yaml_parse_error"),
        (r"\bUnhandled (?:Exception|exception):", "managed_unhandled_exception"),
        (r"\b(?:NullReferenceException|TypeInitializationException):", "managed_exception_seen"),
        (r"\b(?:System\.IO\.)?FileNotFoundException\b", "managed_file_not_found_seen"),
        (r"\b(?:System\.IO\.)?DirectoryNotFoundException\b", "managed_directory_not_found_seen"),
        (r"\b(?:System\.)?BadImageFormatException\b", "managed_bad_image_seen"),
        (r"\b(?:System\.)?OutOfMemoryException\b", "managed_out_of_memory_seen"),
        (r"\b(?:Fatal error|Fatal Error|FATAL ERROR):", "fatal_error_marker"),
        (r"\bInitialize engine version:", "engine_version_banner"),
        (r"\bMono JIT compiler version\b", "mono_runtime_banner"),
    ):
        if re.search(pattern, text):
            observations.add(category)
    return {"observations": sorted(observations), "public_error_codes": sorted(codes)}


def _game_identity(server, descriptors):
    try:
        descriptors.append(_directory(server, "steamapps"))
        _, body = _regular_file(descriptors[-1], "appmanifest_530870.acf", _MANIFEST_LIMIT)
        build = _build_id(body)
    except FileNotFoundError:
        return {"status": "unavailable", "reason": "manifest_unavailable"}
    except _Refused as error:
        if error.args[0] not in ("invalid_manifest", "file_limit"):
            raise
        return {"status": "unavailable", "reason": error.args[0]}
    try:
        descriptors.append(_directory(server, "DedicatedServer"))
        executable, _ = _regular_file(descriptors[-1], "EmpyrionDedicated.exe", (1 << 63) - 1, stat_only=True)
    except FileNotFoundError:
        return {"status": "unavailable", "reason": "executable_unavailable"}
    install = os.fstat(server)
    return {"status": "observed", "appid": 530870, "build_id": build,
            "install": {"device": install.st_dev, "inode": install.st_ino},
            "executable": _stats(executable)}


def read_empyrion_failure_metadata(root):
    """Read one known install using fixed paths; never emit raw diagnostic data."""
    if not _supported_filesystem():
        return {"schema_version": 1, "status": "unavailable", "reason": "unsupported_platform"}
    descriptors = []
    try:
        descriptors.append(_absolute_directory(root))
        server = descriptors[-1]
        game = _game_identity(server, descriptors)
        log = {"status": "unavailable", "observations": [], "public_error_codes": []}
        try:
            descriptors.append(_directory(server, "Logs"))
            info, body = _regular_file(descriptors[-1], "alphagsm-dedicated.log", _LOG_SIZE_LIMIT,
                                       tail_limit=_LOG_READ_LIMIT)
            log = dict(_stats(info), status="observed", bytes_read=len(body),
                       truncated=info.st_size > _LOG_READ_LIMIT, **_log_observations(body))
        except FileNotFoundError:
            pass
        return {"schema_version": 1, "status": "observed", "module": "empyrionserver",
                "game": game, "log": log}
    except _Refused as error:
        return {"schema_version": 1, "status": "refused", "reason": error.args[0]}
    except (OSError, ValueError, TypeError, OverflowError):
        return {"schema_version": 1, "status": "refused", "reason": "unsafe_filesystem"}
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def _write_failure_metadata(directory, metadata):
    content = (json.dumps(metadata, sort_keys=True) + "\n").encode("utf-8")
    if len(content) > _RECORD_LIMIT:
        return
    parent = _absolute_directory(directory, create=True)
    descriptor = None
    created = False
    name = "empyrion-failure-" + uuid.uuid4().hex + ".json"
    try:
        descriptor = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                             0o600, dir_fd=parent)
        created = True
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise _Refused("unsafe_filesystem")
        remaining = memoryview(content)
        while remaining:
            written = os.write(descriptor, remaining)
            if written <= 0:
                raise OSError()
            remaining = remaining[written:]
    except BaseException:
        if created:
            try:
                os.unlink(name, dir_fd=parent)
            except OSError:
                pass
        raise
    finally:
        if descriptor is not None:
            os.close(descriptor)
        os.close(parent)


@contextmanager
def empyrion_failure_capture(env, root):
    """Capture opted-in failures before stop/teardown, preserving the exception."""
    try:
        yield
    except (Exception, pytest.fail.Exception):
        try:
            directory = env.get("ALPHAGSM_DIAGNOSTICS_DIR")
            if directory and _supported_filesystem():
                metadata = read_empyrion_failure_metadata(root)
                metadata["provenance"] = None
                try:
                    from tests.integration_tests.runtime_diagnostics import _source_identity
                    metadata["provenance"] = _source_identity(env)
                except Exception:
                    pass
                _write_failure_metadata(directory, metadata)
        except Exception:  # Best-effort metadata must never replace the failure.
            pass
        raise
