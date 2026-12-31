"""Bounded, redacted evidence for a Frozen Flame smoke readiness failure."""

import hashlib
import ipaddress
from itertools import islice
import json
import os
import re
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time


MAX_BYTES = 8192
MAX_LOGS = 4
MAX_PROCESSES = 32
COMMAND_TIMEOUT = 10
MAX_A2S_TARGETS = 2
MAX_WIRE_EVENTS = 8
DEFAULT_QUERY_PORT = 27015
MAX_SOCKETS = 32
MAX_LIBRARIES = 4
MAX_LIBRARY_BYTES = 64 * 1024 * 1024
LOGGING_SWITCHES = {"-log", "-stdout", "-fullstdoutlogoutput"}
PORT_SWITCHES = {"-port", "-queryport"}
STEAM_LIBRARIES = {"steamclient.so", "libsteam_api.so"}
STEAMCLIENT_MARKER = b"SteamClient023"
CANONICAL_A2S_INFO = b"\xff\xff\xff\xffTSource Engine Query\x00"
NATIVE_GAME_EXECUTABLE = "FrozenFlame/Binaries/Linux/FrozenFlameServer-Linux-Shipping"
PASSIVE_GREETING_SECONDS = 2.0
MAX_GREETING_BYTES = 4096
GREETING_TEXT_FIELDS = {
    "name": "server_name", "ServerName": "server_name", "server_name": "server_name",
    "MetaGameServerName": "server_name", "map": "map", "MapName": "map",
    "world": "world", "WorldName": "world", "version": "version", "Version": "version",
}
GREETING_COUNT_FIELDS = {
    "players": "players", "PlayerCount": "players",
    "max_players": "max_players", "MaxPlayers": "max_players",
}
MAX_NATIVE_THREADS = 64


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


def bind_identity(address, protocol):
    """Reduce a Linux local address to family/scope without publishing the address."""
    family = "ipv6" if protocol.endswith("6") else "ipv4"
    expected = 32 if family == "ipv6" else 8
    if not re.fullmatch(r"[0-9a-fA-F]{" + str(expected) + "}", address):
        return {"family": family, "bind_category": "unknown"}
    packed = b"".join(int(address[index:index + 8], 16).to_bytes(4, sys.byteorder)
                      for index in range(0, expected, 8))
    parsed = ipaddress.ip_address(packed)
    category = "any" if parsed.is_unspecified else "loopback" if parsed.is_loopback else "other"
    return {"family": family, "bind_category": category}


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
            address, _, port = fields[1].rpartition(":")
            if not re.fullmatch(r"[0-9a-fA-F]{1,4}", port):
                continue
            row = {"protocol": protocol, "inode": int(fields[9]),
                   "local_port": int(port, 16), "state": fields[3].upper(),
                   **bind_identity(address, protocol)}
            if re.fullmatch(r"[0-9a-fA-F]{1,16}:[0-9a-fA-F]{1,16}", fields[4]):
                tx_queue, rx_queue = fields[4].split(":")
                row.update(tx_queue_bytes=int(tx_queue, 16), rx_queue_bytes=int(rx_queue, 16))
            if protocol.startswith("udp") and len(fields) > 12 and re.fullmatch(r"[0-9]{1,20}", fields[12]):
                row["drops"] = int(fields[12])
            rows.append(row)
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


class WireSocket:
    """Observe bounded framing metadata while forwarding the original socket operations."""

    def __init__(self, native, trace):
        self.native, self.trace = native, trace

    def __getattr__(self, name):
        return getattr(self.native, name)

    def __enter__(self):
        self.native.__enter__()
        return self

    def __exit__(self, *args):
        return self.native.__exit__(*args)

    def event(self, direction, packet, kind):
        events = self.trace["events"]
        if len(events) < MAX_WIRE_EVENTS:
            events.append({"direction": direction, "length": min(len(packet), 65535), "kind": kind})
        else:
            self.trace["events_omitted"] = min(self.trace.get("events_omitted", 0) + 1, 65535)

    def sendto(self, packet, address):
        if packet == CANONICAL_A2S_INFO:
            kind, stage = "canonical-info-request", "initial-reply"
        elif len(packet) == len(CANONICAL_A2S_INFO) + 4 and packet.startswith(CANONICAL_A2S_INFO):
            kind, stage = "canonical-challenge-request", "challenge-reply"
        else:
            kind, stage = "noncanonical-request", "unknown-reply"
        self.trace["stage"] = stage
        result = self.native.sendto(packet, address)
        self.event("send", packet, kind)
        return result

    def recv(self, size):
        try:
            packet = self.native.recv(size)
        except TimeoutError:
            self.trace["timeout_stage"] = self.trace["stage"]
            raise
        if packet[:4] == b"\xff\xff\xff\xff":
            kind = {b"A": "challenge", b"I": "info"}.get(packet[4:5], "simple-other")
        else:
            kind = "split" if packet[:4] == b"\xfe\xff\xff\xff" else "unknown"
        self.event("receive", packet, kind)
        return packet


class WireSocketModule:
    """Replace only the diagnostic query module's socket binding, never the global socket API."""

    def __init__(self, native, trace):
        self.native, self.trace = native, trace

    def __getattr__(self, name):
        return getattr(self.native, name)

    def socket(self, *args, **kwargs):
        return WireSocket(self.native.socket(*args, **kwargs), self.trace)


def query_socket_snapshot(processes, port, proc_root):
    """Recheck only known native-child UDP inodes; queue bytes are not packet totals."""
    rows = []
    for process in processes[:MAX_PROCESSES]:
        if (process.get("executable") != "FrozenFlame/Binaries/Linux/FrozenFlameServer-Linux-Shipping"
                or type(process.get("pid")) is not int or process["pid"] <= 0):
            continue
        expected = {sock.get("inode") for sock in process.get("sockets", [])
                    if sock.get("protocol") in {"udp", "udp6"} and sock.get("local_port") == port}
        if not expected:
            continue
        for sock in collect_owned_sockets(Path(proc_root) / str(process["pid"])):
            if (sock["inode"] in expected and sock["protocol"] in {"udp", "udp6"}
                    and sock["local_port"] == port):
                rows.append({"pid": process["pid"], **sock})
                if len(rows) >= MAX_SOCKETS:
                    return rows
    return rows


def collect_a2s_evidence(processes, proc_root="/proc"):
    """Try the documented Steam query port directly, without TCP fallback or raw packet output."""
    import utils.query as query  # pylint: disable=import-outside-toplevel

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
        before = query_socket_snapshot(processes, port, proc_root)
        row = {"port": port, "query_sockets_before": before}
        trace = {"events": [], "stage": "not-started"}
        row["wire"] = trace
        native_socket_module = query.socket
        try:
            observed = before or [sock for process in processes[:MAX_PROCESSES]
                                  if process.get("executable") ==
                                  "FrozenFlame/Binaries/Linux/FrozenFlameServer-Linux-Shipping"
                                  for sock in process.get("sockets", [])[:MAX_SOCKETS]
                                  if sock.get("protocol") in {"udp", "udp6"} and sock.get("local_port") == port
                                  and sock.get("family") in {"ipv4", "ipv6"}]
            if observed and not any(sock["family"] == "ipv4" and sock["bind_category"] in {"any", "loopback"}
                                    for sock in observed):
                row["probe_skipped"] = "owned query bind is not observed IPv4 loopback-compatible"
                continue
            query.socket = WireSocketModule(native_socket_module, trace)
            packet = query.a2s_info("127.0.0.1", port, timeout=2.0)
            parsed = query.parse_a2s_info(packet)
            if parsed is None:
                row["error"] = "Malformed A2S_INFO response"
                continue
            row.update(protocol="a2s", response={
                key: value[:128] if isinstance(value, str) else value
                for key, value in parsed.items()
                if key in {"name", "map", "folder", "appid", "players", "max_players", "bots"}})
        except query.QueryError as exc:
            row["error"] = str(exc)[:256]
            if "deadline" in str(exc).lower() or isinstance(exc.__cause__, TimeoutError):
                trace.setdefault("timeout_stage", trace["stage"])
        finally:
            query.socket = native_socket_module
            row["query_sockets_after"] = query_socket_snapshot(processes, port, proc_root)
            rows.append(row)
    return rows


def passive_game_port(processes, install, proc_root, deadline):
    """Recheck exact executable, net namespace, argv and an already-owned listening inode."""
    try:
        install = Path(install).resolve(strict=True)
        expected = (install / NATIVE_GAME_EXECUTABLE).resolve(strict=True)
        if not expected.is_relative_to(install) or not expected.is_file():
            return None
        local_namespace = (Path(proc_root) / "self/ns/net").stat()
    except (OSError, RuntimeError):
        return None
    for row in processes[:MAX_PROCESSES]:
        if time.monotonic() >= deadline:
            break
        port = row.get("arguments", {}).get("ports", {}).get("-port")
        pid = row.get("pid")
        if (row.get("executable") != NATIVE_GAME_EXECUTABLE or type(pid) is not int or pid <= 0
                or type(port) is not int or not 0 < port <= 65535):
            continue
        def matching_listener(sock):
            return (sock.get("protocol") == "tcp" and sock.get("local_port") == port
                    and sock.get("state") == "0A" and sock.get("family") == "ipv4"
                    and sock.get("bind_category") in {"any", "loopback"})
        inodes = {sock.get("inode") for sock in row.get("sockets", [])[:MAX_SOCKETS]
                  if matching_listener(sock) and type(sock.get("inode")) is int and sock["inode"] > 0}
        if not inodes:
            continue
        process = Path(proc_root) / str(pid)
        try:
            if (process / "exe").resolve(strict=True) != expected:
                continue
            namespace = (process / "ns/net").stat()
            if (namespace.st_dev, namespace.st_ino) != (local_namespace.st_dev, local_namespace.st_ino):
                continue
            if collect_safe_arguments(process).get("ports", {}).get("-port") != port:
                continue
            if any(matching_listener(sock) and sock["inode"] in inodes
                   for sock in collect_owned_sockets(process)):
                return port
        except (OSError, RuntimeError):
            continue
    return None


def unique_greeting_object(pairs):
    """Ambiguous duplicate JSON fields must never become diagnostic metadata."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate field")
        result[key] = value
    return result


def reject_greeting_constant(_value):
    """Reject non-JSON NaN/Infinity extensions without preserving their input."""
    raise ValueError("non-JSON constant")


def classify_passive_greeting(data):
    """Recognize only complete plain JSON; never infer a request or a length-prefix protocol."""
    result = {"byte_count": len(data), "framing": "unrecognized", "type": "unknown"}
    if len(data) >= MAX_GREETING_BYTES:
        return {**result, "type": "byte-limit"}
    if data.lstrip()[:1] not in {b"{", b"["}:
        return result
    try:
        decoded = json.loads(data.decode("utf-8"), object_pairs_hook=unique_greeting_object,
                             parse_constant=reject_greeting_constant)
    except (UnicodeError, ValueError, RecursionError):
        return result
    result.update(framing="plain-json", type="json-object" if isinstance(decoded, dict) else "json-array")
    if not isinstance(decoded, dict):
        return result
    metadata = {}
    for key, field in GREETING_TEXT_FIELDS.items():
        value = decoded.get(key)
        if (not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}", value)
                or ".." in value or re.search(r"password|passwd|secret|token|authorization|credential|cookie|bearer|api.?key",
                                             value, re.IGNORECASE)
                or re.search(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", value)):
            continue
        if field == "version" and not re.fullmatch(r"\d{1,4}(?:\.\d{1,4}){1,3}(?:[-+][A-Za-z0-9._-]{1,24})?", value):
            continue
        metadata[field] = value
    for key, field in GREETING_COUNT_FIELDS.items():
        value = decoded.get(key)
        if type(value) is int and 0 <= value <= 65535:
            metadata[field] = value
    if metadata:
        result["metadata"] = metadata
    return result


def collect_passive_game_greeting(processes, install, proc_root="/proc"):
    """One localhost connection, no application writes, <=2 seconds and <=4096 received bytes.

    A greeting, absent greeting, or JSON metadata is evidence only, never a health assertion.
    """
    deadline = time.monotonic() + PASSIVE_GREETING_SECONDS
    empty = {"byte_count": 0, "framing": "none", "type": "not-attempted"}
    port = passive_game_port(processes, install, proc_root, deadline)
    remaining = deadline - time.monotonic()
    if port is None or remaining <= 0:
        return empty
    data = bytearray()
    stage = "connection-unavailable"
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as connection:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return empty
            connection.settimeout(remaining)
            connection.connect(("127.0.0.1", port))
            stage = "receive-unavailable"
            while len(data) < MAX_GREETING_BYTES:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                connection.settimeout(remaining)
                packet = connection.recv(MAX_GREETING_BYTES - len(data))
                if not packet:
                    break
                data.extend(packet)
    except TimeoutError:
        if stage == "connection-unavailable":
            return {**empty, "type": stage}
    except OSError:
        return {"byte_count": len(data), "framing": "unrecognized" if data else "none", "type": stage}
    if not data:
        return {**empty, "type": "no-passive-greeting"}
    return classify_passive_greeting(bytes(data))


def native_profile_text(path):
    """Read only a bounded procfs record; never return its text as report data."""
    with path.open("rb") as handle:
        data = handle.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("oversized procfs record")
    return data.decode("utf-8", errors="replace")


def native_profile_number(text):
    """Accept bounded unsigned kernel counters, excluding arbitrary input text."""
    if not text.isascii() or not text.isdecimal() or len(text) > 20:
        raise ValueError("invalid procfs counter")
    value = int(text)
    if value >= 2**64:
        raise ValueError("oversized procfs counter")
    return value


def native_profile_stat(path, pid):
    """Parse numeric stat fields even when the process name contains parentheses."""
    head, separator, tail = native_profile_text(path).rpartition(")")
    prefix = f"{pid} ("
    fields = tail.split()
    if not separator or not head.startswith(prefix) or len(fields) < 20:
        raise ValueError("invalid procfs stat")
    return {"start": native_profile_number(fields[19]),
            "cpu": native_profile_number(fields[11]) + native_profile_number(fields[12]),
            "state": {"R": "runnable", "S": "sleeping", "D": "io-wait", "Z": "zombie",
                      "T": "stopped", "t": "traced", "I": "idle"}.get(fields[0], "other"),
            "role": "game" if head[len(prefix):] == "GameThread" else "worker"}


def native_profile_snapshot(pid, install, proc_root):
    """Revalidate fixture identity and keep only numeric process/thread observations."""
    process = Path(proc_root) / str(pid)
    install = Path(install).resolve(strict=True)
    expected = (install / NATIVE_GAME_EXECUTABLE).resolve(strict=True)
    if (not expected.is_relative_to(install) or not expected.is_file()
            or (process / "exe").resolve(strict=True) != expected):
        raise ValueError("different native executable")
    wanted = {"Uid", "VmRSS", "VmHWM", "VmSwap", "Threads",
              "voluntary_ctxt_switches", "nonvoluntary_ctxt_switches"}
    status = {}
    for line in native_profile_text(process / "status").splitlines():
        key, separator, value = line.partition(":")
        if separator and key in wanted:
            status[key] = value.split()
    if len(status.get("Uid", [])) != 4 or any(
            native_profile_number(value) != os.getuid() for value in status["Uid"]):
        raise ValueError("different native user")
    if any(status[source][1:] != ["kB"] for source in ("VmRSS", "VmHWM", "VmSwap")):
        raise ValueError("invalid procfs memory units")
    stat = native_profile_stat(process / "stat", pid)
    stat["memory"] = {key: native_profile_number(status[source][0]) for key, source in
                      (("rss", "VmRSS"), ("high_water", "VmHWM"), ("swap", "VmSwap"))}
    stat["count"] = native_profile_number(status["Threads"][0])
    stat["switches"] = {key: native_profile_number(status[source][0]) for key, source in
                        (("voluntary", "voluntary_ctxt_switches"),
                         ("involuntary", "nonvoluntary_ctxt_switches"))}
    threads = {}
    candidates = list(islice((process / "task").iterdir(), MAX_NATIVE_THREADS + 1))
    for thread in candidates[:MAX_NATIVE_THREADS]:
        if not thread.name.isascii() or not thread.name.isdecimal():
            continue
        try:
            item = native_profile_stat(thread / "stat", int(thread.name))
            item["role"] = "main" if thread.name == str(pid) else item["role"]
            wait = native_profile_text(thread / "wchan").strip()
            item["wait"] = ("timer" if wait.startswith(("hrtimer", "do_nanosleep", "clock_nanosleep"))
                            else "futex" if wait.startswith("futex")
                            else "poll" if wait.startswith(("poll", "ep_poll", "do_epoll"))
                            else "unobserved" if wait == "0" else "other")
            threads[int(thread.name)] = item
        except (OSError, ValueError, RuntimeError):
            continue
    stat.update(threads=threads, limit_reached=len(candidates) > MAX_NATIVE_THREADS)
    return stat


def collect_native_profile(processes, install, proc_root="/proc"):
    """Observe two read-only samples after failure; no process signals or debugger attachment."""
    pid, before = None, None
    for row in processes[:MAX_PROCESSES]:
        candidate = row.get("pid")
        if (row.get("executable") != NATIVE_GAME_EXECUTABLE or type(candidate) is not int
                or not 0 < candidate < 2**31):
            continue
        try:
            before = native_profile_snapshot(candidate, install, proc_root)
            pid = candidate
            break
        except (OSError, ValueError, RuntimeError, KeyError, IndexError):
            continue
    if before is None:
        return {"status": "unavailable"}
    started = time.monotonic()
    time.sleep(1.0)
    try:
        after = native_profile_snapshot(pid, install, proc_root)
        if before["start"] != after["start"]:
            return {"status": "process-changed"}
    except (OSError, ValueError, RuntimeError, KeyError, IndexError):
        return {"status": "process-changed"}
    cpu = after["cpu"] - before["cpu"]
    switches = {key: value - before["switches"][key] for key, value in after["switches"].items()}
    if cpu < 0 or any(value < 0 for value in switches.values()):
        return {"status": "counter-reset"}
    roles, states, waits = {}, {}, {}
    for tid, thread in after["threads"].items():
        states[thread["state"]] = states.get(thread["state"], 0) + 1
        waits[thread["wait"]] = waits.get(thread["wait"], 0) + 1
        old = before["threads"].get(tid)
        if old is not None and old["start"] == thread["start"] and thread["cpu"] >= old["cpu"]:
            role = thread["role"]
            roles[role] = roles.get(role, 0) + thread["cpu"] - old["cpu"]
    return {"status": "observed", "interval_ms": round((time.monotonic() - started) * 1000),
            "cpu_ticks_delta": cpu, "ticks_per_second": os.sysconf("SC_CLK_TCK"),
            "main_context_switch_delta": switches, "memory_kib": after["memory"],
            "thread_count": after["count"],
            "threads": {"sampled": len(after["threads"]), "state_counts": states, "wait_counts": waits,
                        "cpu_ticks_delta_by_role": roles,
                        "limit_reached": before["limit_reached"] or after["limit_reached"]},
            "debugger": {"lldb18_available": shutil.which("lldb-18") is not None, "stack": "not-collected"}}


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
    arguments = sys.argv[1:]
    flags = set()
    while arguments and arguments[-1] in {"--passive-game-greeting", "--native-profile"}:
        flags.add(arguments.pop())
    repo, server, config, install = arguments
    sys.path.insert(0, repo)
    sys.path.insert(0, str(Path(repo) / "src"))
    os.environ["ALPHAGSM_CONFIG_LOCATION"] = config
    # Use the same credential-aware redaction as the existing CI failure reports.
    from tests.integration_tests.conftest import _redact_logged_text  # pylint: disable=import-outside-toplevel

    game_home = ci_game_home()
    report = {"engine_logs": collect_engine_logs(install, game_home=game_home),
              "processes": collect_process_state(install, game_home=game_home), "commands": {}}
    report["direct_steam_queries"] = collect_a2s_evidence(report["processes"])
    if "--passive-game-greeting" in flags:
        report["passive_game_greeting"] = collect_passive_game_greeting(report["processes"], install)
    if "--native-profile" in flags:
        report["native_profile"] = collect_native_profile(report["processes"], install)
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
    print("[diagnostic] Frozen Flame runtime evidence (bounded and redacted)")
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
