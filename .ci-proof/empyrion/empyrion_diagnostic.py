"""External Linux collector. Reads fixed Empyrion metadata; emits no raw text.

No project imports, subprocesses, network, game launch or Docker mutation.
CLI: python empyrion_diagnostic.py ABSOLUTE_WORKROOT [--verified-docker-env-stdin]
The optional stdin MUST be the selected container's docker inspect .Config.Env
JSON array. Policy enums describe configuration, never the observed launcher.
"""
import json
import os
import re
import stat
import sys

ENTRY_LIMIT = 256
MANIFEST_LIMIT = 16384
LOG_READ_LIMIT = 65536
LOG_SIZE_LIMIT = 16 * 1024 * 1024
STDIN_LIMIT = 65536
_ROOT_NAME = re.compile(r"test_empyrionserver_lifecycle-[A-Za-z0-9_-]{1,64}\Z")
_UNKNOWN_LAUNCHER = {"policy": "unavailable", "display": "unavailable", "actual": "unavailable"}


class Refused(Exception):
    """Only a fixed reason enum may reach the caller."""


def _directory(parent, name):
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if not stat.S_ISDIR(info.st_mode):
        raise Refused("unsafe_filesystem")
    descriptor = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
    current = os.fstat(descriptor)
    if (info.st_dev, info.st_ino) != (current.st_dev, current.st_ino):
        os.close(descriptor)
        raise Refused("unsafe_filesystem")
    return descriptor


def _workroot(value):
    if (not isinstance(value, str) or not value.startswith("/") or len(value) > 4096
            or any(part in (".", "..") for part in value.split("/"))):
        raise Refused("invalid_workroot")
    descriptor = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for part in value.split("/"):
            if not part:
                continue
            child = _directory(descriptor, part)
            os.close(descriptor)
            descriptor = child
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _file(parent, name, limit, *, tail_limit=None, stat_only=False):
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise Refused("unsafe_filesystem")
    if info.st_size > limit:
        raise Refused("file_limit")
    if stat_only:
        return info, b""
    descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent)
    try:
        current = os.fstat(descriptor)
        if (not stat.S_ISREG(current.st_mode) or current.st_nlink != 1
                or (info.st_dev, info.st_ino) != (current.st_dev, current.st_ino)):
            raise Refused("unsafe_filesystem")
        if current.st_size > limit:
            raise Refused("file_limit")
        read_limit = tail_limit if tail_limit is not None else limit
        offset = max(0, current.st_size - read_limit)
        os.lseek(descriptor, offset, os.SEEK_SET)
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


def _manifest(body):
    try:
        text = body.decode("utf-8")
    except UnicodeError:
        raise Refused("invalid_manifest") from None
    tokens, position = [], 0
    token_pattern = re.compile(r'\s*("(?:\\.|[^"\\])*"|[{}])')
    while position < len(text):
        if not text[position:].strip():
            break
        match = token_pattern.match(text, position)
        if match is None or len(tokens) >= 2048:
            raise Refused("invalid_manifest")
        tokens.append(match[1])
        position = match.end()
    cursor = 0

    def fields(depth):
        nonlocal cursor
        if depth > 8:
            raise Refused("invalid_manifest")
        result = {}
        while cursor < len(tokens):
            key = tokens[cursor]
            cursor += 1
            if key == "}":
                return result
            if not key.startswith('"') or key in result or cursor >= len(tokens):
                raise Refused("invalid_manifest")
            value = tokens[cursor]
            cursor += 1
            if value == "{":
                result[key] = fields(depth + 1)
            elif value.startswith('"'):
                result[key] = value[1:-1]
            else:
                raise Refused("invalid_manifest")
        raise Refused("invalid_manifest")

    if len(tokens) < 2 or tokens[:2] != ['"AppState"', '{']:
        raise Refused("invalid_manifest")
    cursor = 2
    public = fields(0)
    build = public.get('"buildid"')
    if (cursor != len(tokens) or public.get('"appid"') != "530870"
            or not isinstance(build, str) or re.fullmatch(r"[0-9]{1,20}", build) is None):
        raise Refused("invalid_manifest")
    return build


def _stats(info):
    return {"device": info.st_dev, "inode": info.st_ino, "size_bytes": info.st_size, "mtime_ns": info.st_mtime_ns}


def classify_log(body):
    """Positive token observations only. Unknown/no-match never means healthy."""
    text = body.decode("utf-8", errors="replace")
    found, codes = set(), set()
    if "Application tried to create a window, but no driver could be loaded." in text:
        found.add("wine_display_driver_unavailable")
    for line in text.splitlines():
        if ":err:module:" in line and "Importing dlls for " in line and " failed, status " in line:
            found.add("wine_dll_import_failed")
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
            found.add(category)
    return {"observations": sorted(found), "public_error_codes": sorted(codes)}


def classify_docker_env(values):
    """Call only with verified selected container .Config.Env; discard secrets."""
    result = dict(_UNKNOWN_LAUNCHER)
    if not isinstance(values, list) or len(values) > 256:
        return result
    selected = {"ALPHAGSM_PREFER_PROTON": [], "ALPHAGSM_XVFB": []}
    for value in values:
        if not isinstance(value, str) or len(value) > 4096:
            return result
        key, separator, item = value.partition("=")
        if separator and key in selected:
            selected[key].append(item)
    if selected["ALPHAGSM_PREFER_PROTON"] == ["0"]:
        result["policy"] = "wine_auto"
    elif selected["ALPHAGSM_PREFER_PROTON"] == ["1"]:
        result["policy"] = "proton_preferred"
    if selected["ALPHAGSM_XVFB"] == ["0"]:
        result["display"] = "headless"
    elif selected["ALPHAGSM_XVFB"] == ["1"]:
        result["display"] = "xvfb"
    return result


def _game_identity(server, descriptors):
    """Missing public identity must not discard independently useful log data."""
    try:
        descriptors.append(_directory(server, "steamapps"))
        _, body = _file(descriptors[-1], "appmanifest_530870.acf", MANIFEST_LIMIT)
        build = _manifest(body)
    except FileNotFoundError:
        return {"status": "unavailable", "reason": "manifest_unavailable"}
    except Refused as error:
        if error.args[0] not in ("invalid_manifest", "file_limit"):
            raise
        return {"status": "unavailable", "reason": error.args[0]}
    try:
        descriptors.append(_directory(server, "DedicatedServer"))
        executable, _ = _file(descriptors[-1], "EmpyrionDedicated.exe", (1 << 63) - 1, stat_only=True)
    except FileNotFoundError:
        return {"status": "unavailable", "reason": "executable_unavailable"}
    install = os.fstat(server)
    return {"status": "observed", "appid": 530870, "build_id": build,
            "install": {"device": install.st_dev, "inode": install.st_ino},
            "executable": _stats(executable)}


def collect(workroot):
    """Read one retained canonical lifecycle install; fail closed on ambiguity."""
    descriptors = []
    try:
        descriptors.append(_workroot(workroot))
        descriptors.append(_directory(descriptors[-1], "pytest-integration"))
        candidates = []
        with os.scandir(descriptors[-1]) as entries:
            for ordinal, entry in enumerate(entries):
                if ordinal >= ENTRY_LIMIT:
                    raise Refused("directory_limit")
                if _ROOT_NAME.fullmatch(entry.name):
                    if not entry.is_dir(follow_symlinks=False):
                        raise Refused("unsafe_filesystem")
                    candidates.append(entry.name)
                    if len(candidates) > 1:
                        raise Refused("ambiguous_test_root")
        if not candidates:
            raise Refused("test_root_unavailable")
        descriptors.append(_directory(descriptors[-1], candidates[0]))
        descriptors.append(_directory(descriptors[-1], "server"))
        server = descriptors[-1]
        game = _game_identity(server, descriptors)
        log = {"status": "unavailable", "observations": [], "public_error_codes": []}
        try:
            descriptors.append(_directory(server, "Logs"))
            info, body = _file(descriptors[-1], "alphagsm-dedicated.log", LOG_SIZE_LIMIT, tail_limit=LOG_READ_LIMIT)
            log = dict(_stats(info), status="observed", bytes_read=len(body), truncated=info.st_size > LOG_READ_LIMIT,
                       **classify_log(body))
        except FileNotFoundError:
            pass
        return {"schema_version": 1, "status": "observed", "module": "empyrionserver",
                "game": game, "log": log, "launcher": dict(_UNKNOWN_LAUNCHER)}
    except Refused as error:
        return {"schema_version": 1, "status": "refused", "reason": error.args[0]}
    except (OSError, ValueError, TypeError, OverflowError):
        return {"schema_version": 1, "status": "refused", "reason": "unsafe_filesystem"}
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def main(arguments=None):
    arguments = sys.argv[1:] if arguments is None else arguments
    valid = (len(arguments) == 1 or (len(arguments) == 2 and arguments[1] == "--verified-docker-env-stdin"))
    if not valid or not arguments[0].startswith("/"):
        payload = {"schema_version": 1, "status": "refused", "reason": "invalid_arguments"}
    else:
        payload = collect(arguments[0])
        if len(arguments) == 2 and payload["status"] == "observed":
            try:
                body = sys.stdin.buffer.read(STDIN_LIMIT + 1)
                if len(body) > STDIN_LIMIT:
                    raise ValueError()
                payload["launcher"] = classify_docker_env(json.loads(body))
            except (OSError, UnicodeError, ValueError, TypeError, RecursionError):
                payload["launcher"] = dict(_UNKNOWN_LAUNCHER)
    print(json.dumps(payload, sort_keys=True))
    return 0 if payload["status"] == "observed" else 2


if __name__ == "__main__":
    raise SystemExit(main())
