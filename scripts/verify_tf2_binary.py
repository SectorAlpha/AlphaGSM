#!/usr/bin/env python3
"""Download and operate real TF2 through a relocated Linux x64 standalone binary.

The controller is stdlib-only. Every AlphaGSM operation executes the copied native
artifact, with a fresh home, SteamCMD directory and GNU screen socket namespace.
Only WORK/evidence is intended for upload; WORK also contains Valve game files.
"""

import argparse
import configparser
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import socket
import struct
import sys
import time
import uuid

if __package__:
    from . import select_test_port
    from .verify_binary import BinaryRunner, verify_binary_identity
else:
    import select_test_port
    from verify_binary import BinaryRunner, verify_binary_identity


INFO_REQUEST = b"\xff\xff\xff\xffTSource Engine Query\0"


def parse_tf2_info(packet):
    """Reject fallback/non-TF2/truncated data instead of accepting an open socket."""
    if packet[:5] != b"\xff\xff\xff\xffI":
        raise ValueError("Expected an A2S_INFO response")
    offset = 6
    values = {}
    try:
        for key in ("name", "map", "folder", "game"):
            end = packet.index(b"\0", offset)
            values[key] = packet[offset:end].decode("utf-8")
            offset = end + 1
        values["appid"] = struct.unpack_from("<H", packet, offset)[0]
        offset += 9  # app ID plus players/max/bots/type/environment/visibility/VAC.
        end = packet.index(b"\0", offset)
        values["version"] = packet[offset:end].decode("utf-8")
    except (ValueError, UnicodeError, struct.error) as exc:
        raise ValueError("Truncated or invalid A2S_INFO response") from exc
    if values["appid"] != 440 or values["folder"] != "tf":
        raise ValueError("A2S responder is not Team Fortress 2")
    return values


def query_tf2(host, port, timeout=2):
    """Perform the real Source UDP protocol, including its challenge exchange."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout)
        sock.connect((host, port))
        sock.send(INFO_REQUEST)
        packet = sock.recv(4096)
        if packet[:5] == b"\xff\xff\xff\xffA" and len(packet) == 9:
            sock.send(INFO_REQUEST + packet[5:9])
            packet = sock.recv(4096)
    return parse_tf2_info(packet)


def query_host():
    """Use the same local-interface default as AlphaGSM's Source process route."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))  # Selects the route without transmitting.
            host = sock.getsockname()[0]
            if host and not host.startswith("127."):
                return host
    except OSError:
        pass
    return "127.0.0.1"


def require_screen_socket_path(directory, session_tag, name):
    """Fail before downloading if GNU screen's Unix socket cannot fit sun_path."""
    socket_path = directory / ("9" * 10 + "." + session_tag + name)
    if len(os.fsencode(socket_path)) > 107:
        raise ValueError("GNU screen socket path is too long; choose a shorter --work-dir")


def configure_tf2(runner):
    """Scope both system-only screen settings and Steam's per-home side effects."""
    token = uuid.uuid4().hex[:8]
    session_tag = f"BT-{token}#"
    name = f"tf2-{token}"
    sockets = runner.work / "s"
    require_screen_socket_path(sockets, session_tag, name)
    config = runner.configure("process", "screen")
    for location in (config, runner.binary.parent / "alphagsm.conf"):
        settings = configparser.ConfigParser()
        settings.read(location, encoding="utf-8")
        for section in ("screen", "downloader.steamcmd"):
            if not settings.has_section(section):
                settings.add_section(section)
        settings["screen"]["sessiontag"] = session_tag
        settings["downloader.steamcmd"]["steamcmd_path"] = str(runner.work / "steamcmd")
        with location.open("w", encoding="utf-8") as handle:
            settings.write(handle)
    sockets.mkdir(mode=0o700)
    runner.env["SCREENDIR"] = str(sockets)
    return name, session_tag


def wait_for_tf2(runner, name, host, port, expected_name, timeout):
    """Require matching real UDP identity and the compiled CLI's A2S info output."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            info = query_tf2(host, port)
            if info["name"] != expected_name or info["map"] != "cp_dustbowl":
                raise ValueError("A2S responder does not match the owned server")
            result = runner.run(name, "info", "--json", check=False, timeout=30)
            if result.returncode == 0:
                cli = json.loads(result.stdout)
                if (cli.get("protocol"), cli.get("port"), cli.get("appid"), cli.get("folder"),
                    cli.get("name"), cli.get("map")) == ("a2s", port, 440, "tf", expected_name, "cp_dustbowl"):
                    return info
        except (OSError, ValueError):
            pass
        time.sleep(2)
    raise RuntimeError("Owned TF2 did not answer the real A2S and binary info checks")


def has_console_marker(output, marker):
    """A PTY's echoed input command must not count as an engine response."""
    normalized = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", output)
    return any(line.strip() == marker for line in normalized.splitlines())


def verify_console(runner, name, phase):
    """Require fresh Unicode output from each independently invoked live console."""
    marker = f"binary-tf2-{phase}-{uuid.uuid4().hex[:16]}-café"
    # Keep the marker's UTF-8 bytes in one Source command argument.
    runner.run(name, "send", f'echo "{marker}"')
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        result = runner.run(name, "logs", "-n", "100", check=False, timeout=30)
        if result.returncode == 0 and has_console_marker(result.stdout, marker):
            return
        time.sleep(1)
    raise RuntimeError("Unicode echo did not produce a fresh standalone console response")


def verify_shutdown(host, port, timeout=30):
    """Require protocol nonresponse plus released TCP and UDP ownership for all six ports."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        responding = True
        try:
            query_tf2(host, port)
        except (OSError, ValueError):
            responding = False
        ports_free = all(select_test_port.port_free_for_both(value) for value in range(port, port + 6))
        if not responding and ports_free:
            return
        time.sleep(1)
    raise RuntimeError("TF2 still responds or its six claimed ports remain owned after Stop")


def verify_lifecycle(runner, name, timeout, setup_timeout):
    """Use real game provisioning and ordinary lifecycle commands through the artifact."""
    port = select_test_port.pick_free_port_group(6)
    install = runner.work / "tf2-server"
    expected_name = "AlphaGSM binary TF2 " + name
    runner.run(name, "create", "teamfortress2")
    runner.run(name, "setup", "-n", port, install, timeout=setup_timeout)
    runner.capture_installation(name)
    if not any((install / launcher).is_file() for launcher in ("srcds_run_64", "srcds_run")):
        raise RuntimeError("SteamCMD setup did not install the TF2 launcher")
    config = install / "tf/cfg/server.cfg"
    with config.open("a", encoding="utf-8") as handle:
        handle.write("\nsv_hibernate_when_empty 0\ntf_allow_server_hibernation 0\n")
    runner.run(name, "set", "servername", expected_name)
    host = query_host()
    restart_forced = False
    info = None
    try:
        for action in ("start", "restart"):
            result = runner.run(name, action, timeout=timeout)
            if action == "restart":
                restart_forced = "Killing Server" in result.stdout
            info = wait_for_tf2(runner, name, host, port, expected_name, timeout)
            assert "Server is running" in runner.run(name, "status").stdout
            assert "Server is responding" in runner.run(name, "query").stdout
            assert "Server info (A2S" in runner.run(name, "info").stdout
            verify_console(runner, name, action)
    except Exception:
        runner.capture_failure()
        raise
    finally:
        stop = runner.run(name, "stop", timeout=timeout, check=sys.exc_info()[0] is None)
    assert "isn't running" in runner.run(name, "status").stdout
    verify_shutdown(host, port)
    return {"protocol": "a2s", "appid": 440, "map": info["map"],
            "gameVersion": info.get("version"), "unicodeConsole": True, "restartVerified": True,
            "restartForcedStopFallback": restart_forced, "forcedStopFallback": "Killing Server" in stop.stdout,
            "shutdownVerified": True, "clientJoinVerified": False}


def main():
    """Accept only the built Linux x64 executable and retain narrow evidence."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--work-dir", type=Path, required=True, help="Empty disposable directory with room for a real TF2 download")
    parser.add_argument("--expected-version")
    parser.add_argument("--setup-timeout", type=int, default=1800)
    parser.add_argument("--timeout", type=int, default=240)
    args = parser.parse_args()
    if sys.platform != "linux" or platform.machine().lower() not in ("x86_64", "amd64"):
        parser.error("Real TF2 artifact acceptance requires native Linux x64")
    if not shutil.which("screen"):
        parser.error("Real TF2 artifact acceptance requires installed GNU screen")
    if args.work_dir.exists() and any(args.work_dir.iterdir()):
        parser.error("--work-dir must be empty")
    runner = BinaryRunner(args.binary.resolve(), args.work_dir)
    report = {"schemaVersion": 1, "result": "failed", "stage": "binary-identity", "mode": "tf2-lifecycle",
              "runtime": "process", "backend": "screen", "binary": None, "lifecycle": None}
    try:
        identity = verify_binary_identity(runner.binary, "linux", "X64")
        report["binary"] = {**identity, "sha256": hashlib.sha256(runner.binary.read_bytes()).hexdigest()}
        report["stage"] = "bootstrap"
        runner.binary.parent.chmod(0o555)
        version = runner.run("--version").stdout.strip()
        report["version"] = version
        if args.expected_version:
            assert version == f"AlphaGSM {args.expected_version}", version
        runner.run("--help")
        runner.binary.parent.chmod(0o755)
        name, _session_tag = configure_tf2(runner)
        runner.binary.parent.chmod(0o555)
        report["stage"] = "tf2-lifecycle"
        report["lifecycle"] = verify_lifecycle(runner, name, args.timeout, args.setup_timeout)
    except Exception:
        runner.write_acceptance(report)
        runner.capture_failure()
        raise
    finally:
        runner.binary.parent.chmod(0o755)
    report.update(result="passed", stage="complete")
    runner.write_acceptance(report)
    print("Standalone TF2 artifact acceptance passed", flush=True)


if __name__ == "__main__":
    main()
