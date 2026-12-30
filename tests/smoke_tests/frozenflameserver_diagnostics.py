"""Bounded, redacted evidence for a Frozen Flame smoke readiness failure."""

import hashlib
from itertools import islice
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile


MAX_BYTES = 8192
MAX_LOGS = 4
MAX_PROCESSES = 32
COMMAND_TIMEOUT = 10
MAX_A2S_TARGETS = 2
DEFAULT_QUERY_PORT = 27015
MAX_SOCKETS = 32
MAX_LIBRARIES = 4
MAX_LIBRARY_BYTES = 64 * 1024 * 1024
LOGGING_SWITCHES = {"-log", "-stdout", "-fullstdoutlogoutput"}
PORT_SWITCHES = {"-port", "-queryport"}
STEAM_LIBRARIES = {"steamclient.so", "libsteam_api.so"}
STEAMCLIENT_MARKER = b"SteamClient023"


def ci_game_home():
    """Permit exact game-specific home paths only on the disposable GitHub runner."""
    home = os.environ.get("HOME", "")
    return Path(home).resolve() if os.environ.get("GITHUB_ACTIONS") == "true" and Path(home).is_absolute() else None


def collect_engine_logs(install, game_home=None):
    """Read bounded Saved/Logs tails, never recurse into unrelated home files."""
    install = Path(install).resolve()
    locations = [(install, pattern, "install/") for pattern in
                 ("Saved/Logs/*.log", "*/Saved/Logs/*.log")]
    if game_home is not None:
        home = Path(game_home).resolve()
        for variable, default in (("XDG_CONFIG_HOME", ".config"),
                                  ("XDG_DATA_HOME", ".local/share"),
                                  ("XDG_STATE_HOME", ".local/state")):
            configured = Path(os.environ.get(variable) or home / default)
            if not configured.is_absolute() or not configured.resolve().is_relative_to(home):
                continue
            for project in ("FrozenFlame", "Epic/FrozenFlame"):
                leaf = configured / project / "Saved/Logs"
                # A symlinked candidate must not broaden the approved CI-home scope.
                if leaf.resolve().is_relative_to(home):
                    locations.append((home, str(leaf.relative_to(home) / "*.log"), "game-home/"))
    rows, seen = [], set()
    for root, pattern, label in locations:
        for path in islice(root.glob(pattern), 32):
            if len(rows) >= MAX_LOGS:
                return rows
            try:
                resolved = path.resolve()
                if not path.is_file() or not resolved.is_relative_to(root) or resolved in seen:
                    continue
                seen.add(resolved)
                with path.open("rb") as handle:
                    handle.seek(0, os.SEEK_END)
                    offset = max(0, handle.tell() - MAX_BYTES)
                    handle.seek(offset)
                    tail = handle.read(MAX_BYTES).decode("utf-8", errors="replace")
                    if offset:
                        tail = tail.partition("\n")[2]
                rows.append({"path": label + str(path.relative_to(root)),
                             "tail": "\n".join(tail.splitlines()[-40:])})
            except OSError as exc:
                rows.append({"path": label + str(path.relative_to(root)), "error": type(exc).__name__})
    return rows


def collect_safe_arguments(process):
    """Expose only exact logging switches and validated numeric game/query ports."""
    try:
        with (process / "cmdline").open("rb") as handle:
            data = handle.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                data = data[:MAX_BYTES].rpartition(b"\0")[0]
            arguments = data.decode("utf-8", errors="replace").split("\0")[:128]
    except OSError as exc:
        return {"unavailable": type(exc).__name__}
    result = {"logging_switches": [], "ports": {}}
    for index, argument in enumerate(arguments):
        switch, separator, value = argument.lower().partition("=")
        if argument.lower() in LOGGING_SWITCHES and argument.lower() not in result["logging_switches"]:
            result["logging_switches"].append(argument.lower())
        if switch not in PORT_SWITCHES:
            continue
        if not separator:
            value = arguments[index + 1] if index + 1 < len(arguments) else ""
        if value.isascii() and value.isdigit() and len(value) <= 5 and 0 < int(value) <= 65535:
            result["ports"][switch] = int(value)
    return result


def collect_owned_sockets(process):
    """Join this child's socket FDs to its network namespace; omit remote endpoints."""
    inodes = set()
    try:
        for entry in islice((process / "fd").iterdir(), 256):
            if not entry.name.isdigit():
                continue
            try:
                match = re.fullmatch(r"socket:\[([0-9]{1,20})\]", os.readlink(entry))
                if match:
                    inodes.add(match[1])
            except OSError:
                continue
    except OSError:
        return []
    rows = []
    for protocol in ("tcp", "tcp6", "udp", "udp6"):
        try:
            with (process / "net" / protocol).open(encoding="ascii", errors="replace") as handle:
                lines = handle.read(65536).splitlines()[1:513]
        except OSError:
            continue
        for line in lines:
            fields = line.split()
            if len(fields) < 10 or fields[9] not in inodes or not re.fullmatch(r"[0-9a-fA-F]{2}", fields[3]):
                continue
            port = fields[1].rsplit(":", 1)[-1]
            if not re.fullmatch(r"[0-9a-fA-F]{1,4}", port):
                continue
            rows.append({"protocol": protocol, "inode": int(fields[9]),
                         "local_port": int(port, 16), "state": fields[3].upper()})
            if len(rows) >= MAX_SOCKETS:
                return rows
    return rows


def library_identity(path, install, game_home=None):
    """Hash only named Steam SDK libraries within the install or known CI Steam roots."""
    path, install = Path(path), Path(install).resolve()
    roots = [(install, "install/")]
    if game_home is not None:
        home = Path(game_home).resolve()
        for relative in ("Steam", ".steam", ".local/share/Steam", "steamcmd"):
            root = (home / relative).resolve()
            if root.is_relative_to(home):
                roots.append((root, "game-home/" + relative + "/"))
    resolved = path.resolve()
    row = {"name": path.name}
    if path.name not in STEAM_LIBRARIES:
        return {"unavailable": "not a Steam SDK library"}
    for root, label in roots:
        if resolved.is_relative_to(root):
            row["path"] = label + str(resolved.relative_to(root))
            break
    else:
        return {**row, "unavailable": "outside approved library roots"}
    try:
        if not resolved.is_file():
            return {**row, "unavailable": "library is not a regular file"}
        with resolved.open("rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            row["size"] = size
            if size > MAX_LIBRARY_BYTES:
                return {**row, "hash_skipped": "library exceeds byte limit"}
            digest = hashlib.sha256()
            marker_present, overlap = False, b""
            remaining = MAX_LIBRARY_BYTES + 1
            while remaining:
                block = handle.read(min(1 << 20, remaining))
                if not block:
                    row["sha256"] = digest.hexdigest()
                    if path.name == "steamclient.so":
                        row["steamclient023_marker_present"] = marker_present
                    return row
                if path.name == "steamclient.so":
                    window = overlap + block
                    marker_present = marker_present or STEAMCLIENT_MARKER in window
                    overlap = window[-len(STEAMCLIENT_MARKER) + 1:]
                digest.update(block)
                remaining -= len(block)
            row["hash_skipped"] = "library grew beyond byte limit"
    except OSError as exc:
        row["unavailable"] = type(exc).__name__
    return row


def collect_mapped_libraries(process, install, game_home=None):
    """Keep identities of bounded mapped Steam libraries, never raw memory maps."""
    try:
        with (process / "maps").open(encoding="utf-8", errors="replace") as handle:
            lines = handle.read(128 * 1024).splitlines()
    except OSError:
        return []
    paths = set()
    for line in lines:
        fields = line.split(maxsplit=5)
        if len(fields) == 6:
            path = fields[5].removesuffix(" (deleted)")
            if len(path) <= 512 and Path(path).is_absolute() and Path(path).name in STEAM_LIBRARIES:
                paths.add(path)
        if len(paths) >= MAX_LIBRARIES:
            break
    return [library_identity(path, install, game_home) for path in sorted(paths)]


def collect_a2s_evidence(processes):
    """Try the documented Steam query port directly, without TCP fallback or raw packet output."""
    from utils.query import QueryError, a2s_info, parse_a2s_info  # pylint: disable=import-outside-toplevel

    ports = sorted({row.get("arguments", {}).get("ports", {}).get("-queryport")
                    for row in processes} - {None})[:MAX_A2S_TARGETS]
    default_owned = any(
        row.get("executable") == "FrozenFlame/Binaries/Linux/FrozenFlameServer-Linux-Shipping"
        and any(sock.get("protocol") in {"udp", "udp6"} and sock.get("local_port") == DEFAULT_QUERY_PORT
                for sock in row.get("sockets", []))
        for row in processes)
    if default_owned and DEFAULT_QUERY_PORT not in ports:
        ports = ports[:MAX_A2S_TARGETS - 1] + [DEFAULT_QUERY_PORT]
    rows = []
    for port in ports:
        try:
            packet = a2s_info("127.0.0.1", port, timeout=2.0)
            parsed = parse_a2s_info(packet)
            if parsed is None:
                rows.append({"port": port, "error": "Malformed A2S_INFO response"})
                continue
            rows.append({"port": port, "protocol": "a2s", "response": {
                key: value[:128] if isinstance(value, str) else value
                for key, value in parsed.items()
                if key in {"name", "map", "folder", "appid", "players", "max_players", "bots"}}})
        except QueryError as exc:
            rows.append({"port": port, "error": str(exc)[:256]})
    return rows


def collect_process_state(install, proc_root="/proc", game_home=None):
    """Read matching child identity and allowlisted evidence; never arbitrary argv or environment."""
    install = Path(install).resolve()
    rows = []
    for process in sorted(Path(proc_root).glob("[0-9]*"))[:512]:
        if len(rows) >= MAX_PROCESSES:
            break
        try:
            if not (process / "cwd").resolve().is_relative_to(install):
                continue
            with (process / "stat").open(encoding="utf-8", errors="replace") as handle:
                fields = handle.read(4096).rsplit(")", 1)[-1].split()
            executable = (process / "exe").resolve()
            with (process / "comm").open(encoding="utf-8", errors="replace") as handle:
                comm = handle.read(64).strip()
            with (process / "wchan").open(encoding="utf-8", errors="replace") as handle:
                wait_channel = handle.read(128).strip()
            rows.append({"pid": int(process.name), "state": fields[0],
                         "parent_pid": int(fields[1]), "comm": comm,
                         "executable": str(executable.relative_to(install))
                         if executable.is_relative_to(install) else executable.name,
                         "wait_channel": wait_channel,
                         "arguments": collect_safe_arguments(process),
                         "sockets": collect_owned_sockets(process),
                         "steam_libraries": collect_mapped_libraries(process, install, game_home),
                         "exit_code": int(fields[49]) if fields[0] == "Z" and len(fields) > 49 else None})
        except (OSError, ValueError, IndexError):
            continue
    return rows


def collect_command(command):
    """Keep command status and bounded output without an unbounded capture buffer."""
    with tempfile.TemporaryFile() as output:
        try:
            result = subprocess.run(command, stdout=output, stderr=subprocess.STDOUT,
                                    check=False, timeout=COMMAND_TIMEOUT)
            returncode = result.returncode
        except subprocess.TimeoutExpired:
            returncode = 124
        except OSError as exc:
            return {"returncode": None, "error": type(exc).__name__}
        output.seek(0)
        return {"returncode": returncode,
                "output": output.read(MAX_BYTES).decode("utf-8", errors="replace")}


def main():
    repo, server, config, install = sys.argv[1:]
    sys.path.insert(0, repo)
    sys.path.insert(0, str(Path(repo) / "src"))
    os.environ["ALPHAGSM_CONFIG_LOCATION"] = config
    # Use the same credential-aware redaction as the existing CI failure reports.
    from tests.integration_tests.conftest import _redact_logged_text  # pylint: disable=import-outside-toplevel

    game_home = ci_game_home()
    report = {"engine_logs": collect_engine_logs(install, game_home=game_home),
              "processes": collect_process_state(install, game_home=game_home), "commands": {}}
    report["direct_steam_queries"] = collect_a2s_evidence(report["processes"])
    candidates = [("bundled/" + name, Path(install) / "FrozenFlame/Binaries/Linux" / name)
                  for name in sorted(STEAM_LIBRARIES)]
    if game_home is not None:
        candidates.append(("sdk64/steamclient.so", game_home / ".steam/sdk64/steamclient.so"))
    report["steam_sdk_files"] = [{"candidate": label, **library_identity(path, install, game_home)}
                                for label, path in candidates]
    if not report["processes"]:
        report["process_note"] = "No matching live process; exited process status is unavailable."
    for args in (("status",), ("query",), ("info", "--json"), ("doctor", "--json")):
        report["commands"][" ".join(args)] = collect_command(
            [sys.executable, str(Path(repo) / "alphagsm"), server, *args])
    print("[diagnostic] Frozen Flame readiness failure (bounded and redacted)")
    # Redact text before JSON encoding so escaped quotes cannot conceal key/value pairs.
    def clean(value):
        if isinstance(value, dict):
            return {key: clean(item) for key, item in value.items()}
        if isinstance(value, list):
            return [clean(item) for item in value]
        if isinstance(value, str):
            return _redact_logged_text(value)
        return value
    print(json.dumps(clean(report), ensure_ascii=True))


if __name__ == "__main__":
    main()
