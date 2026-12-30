"""Integration test for blackwakeserver."""

import hashlib
from itertools import islice
import json
import os
from pathlib import Path
import stat
import re
import subprocess
import sys
import time

import pytest

from conftest import (
    _docker_bridge_gateway,
    _redact_logged_text,
    _run_readiness_diagnostic,
    alphagsm_env,
    capture_alphagsm_stop,
    assert_alphagsm_result_ok,
    fail_readiness_timeout,
    default_runtime_backend,
    effective_runtime_backend,
    pick_free_tcp_port,
    log_command_result,
    require_command,
    require_command_for_runtime,
    resolve_runtime_image,
    require_integration_opt_in,
    require_steamcmd_opt_in,
    run_alphagsm,
    run_and_assert_ok,
    run_setup_with_port_retry,
    wait_for_info_protocol,
    wait_for_tcp_closed,
    write_config,
)

pytestmark = [pytest.mark.integration]
START_TIMEOUT = 600
STOP_TIMEOUT = 90
LOCAL_WINE_PROTON_IMAGE = "alphagsm-wine-proton-runtime:local"
PUBLISHED_WINE_PROTON_IMAGE = "ghcr.io/sectoralpha/alphagsm-wine-proton-runtime:latest"
runtime_backend = os.environ.get(
    "ALPHAGSM_TEST_RUNTIME_BACKEND", default_runtime_backend()
)
module_name = "blackwakeserver"



def dump_blackwake_config_state(install_dir, stage):
    """Report bounded owned metadata and selected nonsecret settings only."""
    root = Path(install_dir)
    for name in ("Server.cfg", "Blackwake.cfg", "SERVER GUIDE.txt"):
        candidate = root / name
        details = {"state": "omitted (symlink)"}
        try:
            if not root.is_symlink() and not candidate.is_symlink():
                metadata = candidate.stat()
                details = {"state": "exists", "size": metadata.st_size}
                if not stat.S_ISREG(metadata.st_mode):
                    details["state"] = "omitted (not regular)"
                elif metadata.st_size > 65536:
                    details["state"] = "omitted (exceeds 64 KiB)"
                else:
                    with candidate.open("rb") as handle:
                        raw = handle.read(65537)
                    if len(raw) > 65536:
                        details["state"] = "omitted (exceeds 64 KiB)"
                    else:
                        details["sha256"] = hashlib.sha256(raw).hexdigest()
                        text = raw.decode("utf-8", errors="replace")
                        if name == "SERVER GUIDE.txt":
                            details["config_filenames"] = sorted(set(re.findall(
                                r"\b(?:Server|Blackwake)\.cfg\b", text, re.IGNORECASE)))
                        else:
                            details["settings"] = {}
                            for key, value in re.findall(
                                r"^\s*(port|sport|gamemode|useBots|maxplayers|serverName)\s*=\s*([^\r\n]*)",
                                text, re.MULTILINE):
                                if key != "serverName" and not value.strip().isascii():
                                    continue
                                if key != "serverName" and not value.strip().isdigit():
                                    continue
                                details["settings"][key] = _redact_logged_text(value.strip())[:128]
        except OSError as exc:
            details = {"state": "unavailable", "reason": type(exc).__name__}
        print(f"[diagnostic] Blackwake config {stage}: {name}: " + json.dumps(details, sort_keys=True))


def _blackwake_a2s(runtime, timeout=1):
    """Query only the port that doctor reports for this server's launch."""
    from utils import query

    command = runtime.get("command", [])
    ports = [value for flag, value in zip(command, command[1:]) if flag == "-queryport"]
    if len(ports) != 1 or not str(ports[0]).isascii() or not str(ports[0]).isdigit():
        return {"state": "unavailable"}
    port = int(ports[0])
    if not 1 <= port <= 65535:
        return {"state": "unavailable"}
    host = (_docker_bridge_gateway() if runtime.get("resolved_runtime") == "docker" else None) or "127.0.0.1"
    try:
        raw = query.a2s_info(host, port, timeout=timeout, phase2_timeout=timeout)
        parsed = query.parse_a2s_info(raw)
    except query.QueryError as exc:
        return {"state": "unavailable", "port": port, "reason": type(exc).__name__}
    return {"state": "parsed" if parsed else "malformed", "port": port, "info": parsed}


def dump_blackwake_a2s(env, server_name):
    """Observe one parsed A2S reply at the effective managed queryport only."""
    details = {"state": "unavailable"}
    try:
        result = run_alphagsm(env, server_name, "doctor", "--json", timeout=5, capture_diagnostics=False)
        payload = json.loads(result.stdout)
        runtime = payload.get("runtime", {}) if isinstance(payload, dict) else {}
        if result.returncode == 0 and isinstance(runtime, dict):
            details = _blackwake_a2s(runtime)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError) as exc:
        details = {"state": "unavailable", "reason": type(exc).__name__}
    print("[diagnostic] Blackwake A2S observation only: " + _redact_logged_text(json.dumps(details))[:4096])


def dump_blackwake_native_logs(install_dir):
    """Read only bounded Unity log tails within this test's owned install."""
    root = Path(install_dir)
    if root.is_symlink():
        print("[diagnostic] Blackwake install is a symlink; native logs omitted")
        return
    root = root.resolve()
    # Unity 5 writes beside the executable even when stdout only shows Mono
    # bootstrap paths. Do not recurse into game content or Wine's host links.
    for relative in ("BlackwakeServer_Data/output_log.txt",):
        candidate = root / relative
        try:
            if any(part.is_symlink() for part in (candidate, candidate.parent)):
                print(f"[diagnostic] Blackwake native log omitted (symlink): {relative}")
                continue
            if not candidate.resolve().is_relative_to(root):
                continue
            metadata = candidate.stat()
            if not stat.S_ISREG(metadata.st_mode):
                print(f"[diagnostic] Blackwake native log omitted (not regular): {relative}")
                continue
            with candidate.open("rb") as handle:
                handle.seek(max(0, metadata.st_size - 8192))
                raw = handle.read(8192)
            # Discard a partial first line rather than expose a secret whose
            # key fell outside the bounded read. Redact before retaining lines.
            if metadata.st_size > 8192:
                raw = raw.partition(b"\n")[2]
            text = _redact_logged_text(raw.decode("utf-8", errors="replace"))
            print(f"[diagnostic] Blackwake Unity log tail (<=8192 bytes, <=50 lines): {relative}")
            print("\n".join(text.splitlines()[-50:]))
        except OSError as exc:
            print(f"[diagnostic] Blackwake native log unavailable: {relative} ({type(exc).__name__})")


def dump_blackwake_cpu():
    """Record only CPU family/model and selected instruction capabilities."""
    path = Path("/proc/cpuinfo")
    if not path.is_file():
        return
    with path.open(encoding="ascii", errors="replace") as handle:
        cpu = dict(line.split(":", 1) for line in handle.read(8192).split("\n\n", 1)[0].splitlines()
                   if ":" in line)
    cpu = {key.strip(): value.strip() for key, value in cpu.items()}
    facts = {key: cpu.get(key, "")[:160] for key in ("vendor_id", "model name", "cpu family", "model", "stepping")}
    flags = cpu.get("flags", "").split()
    facts["features"] = [flag for flag in ("sha_ni", "ssse3", "aes", "avx", "avx2") if flag in flags]
    print("[diagnostic] Blackwake CPU: " + json.dumps(facts, sort_keys=True))


def dump_blackwake_crash_evidence(install_dir):
    """Report whitelisted Unity crash header fields and shipped OpenSSL version markers."""
    root = Path(install_dir)
    if root.is_symlink() or not root.is_dir():
        return
    headers = []
    for entry in islice(root.iterdir(), 256):
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}[_-][\d_-]{6,24}", entry.name) or entry.is_symlink():
            continue
        crash = entry / "error.log"
        if crash.is_symlink() or not crash.is_file():
            continue
        with crash.open("rb") as handle:
            # Unity crash logs may contain register/memory dumps. Retain only
            # the exception code and module basename from the fixed header.
            header = handle.read(2048).decode("utf-8", errors="replace")
        fault = re.search(r"caused [^\r\n]{1,80}\((0x[\da-fA-F]{8})\)", header)
        module = re.search(r"in module ([\w.-]{1,100}\.(?:dll|exe))\b", header, re.IGNORECASE)
        headers.append({"exception": fault.group(1) if fault else None,
                        "module": module.group(1) if module else None})
        if len(headers) == 4:
            break
    print("[diagnostic] Blackwake crash headers: " + json.dumps(headers))
    versions = {}
    for folder in (root, root / "BlackwakeServer_Data" / "Plugins", root / "BlackwakeServer_Data" / "Plugins" / "x86_64"):
        if any(part.is_symlink() for part in (folder, *folder.parents) if part == root or root in part.parents):
            continue
        if not folder.is_dir():
            continue
        for entry in islice(folder.iterdir(), 256):
            if not re.fullmatch(r"(?:BlackwakeServer\.exe|(?:steam[\w-]*|libcrypto[\w-]*|libssl[\w-]*|libeay32|ssleay32)\.dll)",
                                entry.name, re.IGNORECASE) or entry.is_symlink() or not entry.is_file():
                continue
            with entry.open("rb") as handle:
                raw = handle.read(32 * 1024 * 1024)
            found = re.findall(rb"OpenSSL [0-9]+\.[0-9]+\.[0-9]+[a-z]{0,2}\b", raw)
            versions[str(entry.relative_to(root))] = sorted({match.decode("ascii") for match in found})
            if len(versions) >= 12:
                break
        if len(versions) >= 12:
            break
    print("[diagnostic] Blackwake shipped library version markers: " + json.dumps(versions))


def _wait_for_blackwake_running(env, server_name, backend, deadline):
    """On Docker require managed service past the native bootstrap exit window."""
    stable_since = None
    serving_since = None
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            fail_readiness_timeout(env, server_name, "Blackwake stability exceeded the 600s startup budget")
        valid = False
        try:
            result = run_alphagsm(env, server_name, "doctor", "--json",
                                  timeout=min(10, remaining), capture_diagnostics=False)
            payload = json.loads(result.stdout)
            runtime = payload.get("runtime", {}) if isinstance(payload, dict) else {}
            valid = (result.returncode == 0 and isinstance(payload, dict)
                     and payload.get("schema_version") == 1
                     and payload.get("server") == server_name
                     and payload.get("module") == module_name
                     and isinstance(runtime, dict) and runtime.get("running") is True
                     and runtime.get("resolved_runtime") == backend
                     and not any(key.endswith("_error") and value for key, value in runtime.items()))
            if valid and backend == "docker":
                valid = (runtime.get("container_state") == "running"
                         and any(Path(str(arg)).name == "BlackwakeServer.exe"
                                 for arg in runtime.get("command", [])))
        except (OSError, subprocess.SubprocessError, ValueError, TypeError):
            pass
        if not valid:
            fail_readiness_timeout(env, server_name,
                                   "Blackwake native runtime did not remain running during startup stability check")
        now = time.monotonic()
        if now > deadline:
            fail_readiness_timeout(env, server_name, "Blackwake stability exceeded the 600s startup budget")
        if stable_since is None:
            stable_since = now
        if backend == "docker" and now < deadline:
            reply = _blackwake_a2s(runtime, timeout=min(1, (deadline - now) / 2))
            now = time.monotonic()
            name = (reply.get("info") or {}).get("name", "")
            if name == server_name or name.endswith(" " + server_name):
                if serving_since is None:
                    serving_since = now
                    print("[diagnostic] Managed Blackwake A2S reply: "
                          + _redact_logged_text(json.dumps(reply))[:2048])
                # The unconfigured first run can answer A2S and then quit at
                # about 65s. Require continuous managed replies past that age.
                if now <= deadline and now - stable_since >= 75 and now - serving_since >= 30:
                    print(f"[diagnostic] Managed Blackwake A2S remained available for "
                          f"{now - serving_since:.1f}s at native age {now - stable_since:.1f}s")
                    return
            else:
                serving_since = None
        elif backend != "docker" and now - stable_since >= 5:
            return
        time.sleep(min(0.5 if backend != "docker" else 2, max(0, deadline - now)))

def test_blackwakeserver_lifecycle(tmp_path):
    require_integration_opt_in()
    require_steamcmd_opt_in()
    selected_runtime_backend = effective_runtime_backend(
        runtime_backend,
        module_name=module_name,
    )
    require_command_for_runtime(
        "screen",
        runtime_backend=runtime_backend,
        module_name=module_name,
    )
    if selected_runtime_backend == "docker":
        require_command("docker")

    home_dir = tmp_path / "home"
    home_dir.mkdir()
    install_dir = tmp_path / "server"
    config_path = tmp_path / "alphagsm.conf"
    server_name = ("itbw" + tmp_path.name.replace("_", "")[-11:])[:15]
    image = resolve_runtime_image(
        "ALPHAGSM_BACKEND_DOCKER_IMAGE_WINE_PROTON",
        LOCAL_WINE_PROTON_IMAGE,
        PUBLISHED_WINE_PROTON_IMAGE,
    )

    write_config(
        config_path,
        home_dir,
        session_tag="AlphaGSM-IT#",
        backend="subprocess",
        runtime_backend=runtime_backend,
        module_name=module_name,
    )
    env = alphagsm_env(config_path)
    port = pick_free_tcp_port()

    # create
    run_and_assert_ok(env, server_name, "create", module_name)
    run_and_assert_ok(env, server_name, "set", "image", image)

    # setup
    _setup_result, port = run_setup_with_port_retry(
        env,
        server_name,
        port,
        install_dir,
    )

    # start
    deadline = time.monotonic() + START_TIMEOUT
    try:
        _run_readiness_diagnostic("Blackwake CPU", dump_blackwake_cpu)
        _run_readiness_diagnostic("Blackwake config state",
                                  lambda: dump_blackwake_config_state(install_dir, "before start"))
        run_and_assert_ok(env, server_name, "start")
        # A Docker TCP proxy can accept before the native Unity process exits.
        # Keep the generic TCP contract, then require native runtime continuity.
        wait_for_info_protocol(env, server_name, "tcp", max(0, deadline - time.monotonic()),
                               expected_port=port)
        _wait_for_blackwake_running(env, server_name, selected_runtime_backend, deadline)

        # status
        run_and_assert_ok(env, server_name, "status")

        # query
        query_result = run_and_assert_ok(env, server_name, "query")
        assert (
            "TCP ping on port" in query_result.stdout
        ), f"Unexpected query output: {query_result.stdout!r}"

        # info
        info_result = run_and_assert_ok(env, server_name, "info")
        assert (
            "No further details available." in info_result.stdout
        ), f"Unexpected info output: {info_result.stdout!r}"

        # info --json
        import json as _info_json
        info_json_result = run_and_assert_ok(env, server_name, "info", "--json")
        _info_data = _info_json.loads(info_json_result.stdout.strip())
        assert _info_data["protocol"] == "tcp", (
            f"Expected tcp protocol in info JSON: {_info_data!r}"
        )
        assert _info_data.get("port") == port, (
            f"Expected managed port in info JSON: {_info_data!r}"
        )
        _run_readiness_diagnostic("Blackwake config state",
                                  lambda: dump_blackwake_config_state(install_dir, "before stop"))
        _run_readiness_diagnostic("Blackwake Unity logs", lambda: dump_blackwake_native_logs(install_dir))
    finally:
        failure = sys.exc_info()[1]
        if failure is not None:
            _run_readiness_diagnostic("Blackwake crash evidence", lambda: dump_blackwake_crash_evidence(install_dir))
            _run_readiness_diagnostic("Blackwake config state",
                                      lambda: dump_blackwake_config_state(install_dir, "after failure"))
            _run_readiness_diagnostic("Blackwake Unity logs", lambda: dump_blackwake_native_logs(install_dir))
            _run_readiness_diagnostic("Blackwake A2S observation", lambda: dump_blackwake_a2s(env, server_name))
        # Capture native logs before cleanup and preserve the original failure.
        stop = capture_alphagsm_stop(env, server_name, failure, timeout=STOP_TIMEOUT)
    assert_alphagsm_result_ok(stop)

    # verify stopped
    wait_for_tcp_closed("127.0.0.1", port, STOP_TIMEOUT)
