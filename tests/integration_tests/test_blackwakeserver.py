"""Integration test for blackwakeserver."""

import hashlib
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


def dump_blackwake_a2s(env, server_name):
    """Observe one parsed A2S reply at the effective managed queryport only."""
    from utils import query

    details = {"state": "unavailable"}
    try:
        result = run_alphagsm(env, server_name, "doctor", "--json", timeout=5, capture_diagnostics=False)
        payload = json.loads(result.stdout)
        runtime = payload.get("runtime", {}) if isinstance(payload, dict) else {}
        command = runtime.get("command", []) if isinstance(runtime, dict) else []
        # Doctor's Docker command is the effective AlphaGSM launch spec; do not
        # infer a query port from an old guide or probe a range of alternatives.
        ports = [command[index + 1] for index, item in enumerate(command[:-1]) if item == "-queryport"]
        if result.returncode == 0 and len(ports) == 1 and str(ports[0]).isascii() and str(ports[0]).isdigit():
            port = int(ports[0])
            if 1 <= port <= 65535:
                raw = query.a2s_info("127.0.0.1", port, timeout=1, phase2_timeout=1)
                parsed = query.parse_a2s_info(raw)
                details = {"state": "parsed" if parsed else "malformed", "port": port,
                           "info": parsed}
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


def _wait_for_blackwake_running(env, server_name, backend, deadline):
    """Require five continuous seconds of trustworthy native runtime liveness."""
    stable_since = None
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
        if now - stable_since >= 5:
            return
        time.sleep(min(0.5, deadline - now))


def _observe_native_launch(env, server_name, install_dir, launch, deadline):
    """Sample the published UDP endpoint and the real container within one shared budget."""
    from utils import query

    began = time.monotonic()
    host = _docker_bridge_gateway() or "127.0.0.1"
    cfg = Path(install_dir) / "Server.cfg"
    cfg_seen = False
    first_reply = None
    next_report = began
    while time.monotonic() < deadline:
        doctor = run_alphagsm(env, server_name, "doctor", "--json", timeout=8, capture_diagnostics=False)
        assert doctor.returncode == 0
        data = json.loads(doctor.stdout)
        assert data["server"] == server_name and data["module"] == module_name
        runtime = data["runtime"]
        command = runtime["command"]
        assert command.count("-queryport") == 1
        port = int(command[command.index("-queryport") + 1])
        assert 0 < port <= 65535
        age = round(time.monotonic() - began, 1)
        if not cfg_seen and cfg.is_file() and not cfg.is_symlink():
            cfg_seen = True
            print(f"[first-launch] {launch} observed generated Server.cfg at {age}s")
            dump_blackwake_config_state(install_dir, launch)
        if runtime.get("container_state") != "running" or runtime.get("running") is not True:
            name = runtime["container_name"]
            state = subprocess.run(["docker", "inspect", "--format", "{{json .State}}", name],
                                   capture_output=True, text=True, check=True, timeout=8)
            state = json.loads(state.stdout)
            print(f"[first-launch] {launch} native end at {age}s; "
                  f"state={state['Status']}, exit={state['ExitCode']}, OOM={state['OOMKilled']}, "
                  f"started={state['StartedAt']}, finished={state['FinishedAt']}")
            assert state["Status"] in {"exited", "dead"}
            return "exited"
        try:
            parsed = query.parse_a2s_info(query.a2s_info(host, port, timeout=1, phase2_timeout=1))
        except query.QueryError:
            parsed = None
        if parsed and first_reply is None:
            first_reply = time.monotonic()
            info = {key: parsed[key] for key in ("name", "map", "game", "appid", "players", "max_players")}
            print(f"[first-launch] {launch} first parsed A2S on {host}:{port} after {age}s: "
                  + _redact_logged_text(json.dumps(info))[:1024])
        if parsed and first_reply is not None and time.monotonic() - first_reply >= 30:
            print(f"[first-launch] {launch} confirmed A2S after another 30s at age {age}s")
            return "serving"
        if time.monotonic() >= next_report:
            print(f"[first-launch] {launch} running at {age}s; generated_cfg={cfg_seen}, "
                  f"parsed_A2S={bool(parsed)}, endpoint={host}:{port}")
            next_report = time.monotonic() + 30
        time.sleep(min(3, max(0, deadline - time.monotonic())))
    return "timed out"


def test_blackwakeserver_lifecycle(tmp_path):
    _run_blackwake_lifecycle(tmp_path, observe_first_launch=False)


def test_blackwakeserver_first_launch_observation(tmp_path):
    _run_blackwake_lifecycle(tmp_path, observe_first_launch=True)


def _run_blackwake_lifecycle(tmp_path, *, observe_first_launch):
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
        _run_readiness_diagnostic("Blackwake config state",
                                  lambda: dump_blackwake_config_state(install_dir, "before start"))
        cfg = Path(install_dir) / "Server.cfg"
        pristine = not cfg.is_symlink() and not cfg.exists()
        run_and_assert_ok(env, server_name, "start")
        if observe_first_launch:
            first = _observe_native_launch(env, server_name, install_dir, "first", deadline)
            dump_blackwake_config_state(install_dir, "after first launch observation")
            dump_blackwake_native_logs(install_dir)
            if first != "serving":
                if (first == "exited" and pristine and cfg.is_file() and not cfg.is_symlink()
                        and time.monotonic() < deadline):
                    print("[first-launch] first launch exited after generating config; "
                          "trying a separate ordinary start on the same install")
                    run_and_assert_ok(env, server_name, "start")
                    second = _observe_native_launch(env, server_name, install_dir, "second", deadline)
                    print(f"[first-launch] same-install second launch outcome: {second}")
                    dump_blackwake_config_state(install_dir, "after second launch observation")
                    dump_blackwake_native_logs(install_dir)
                pytest.fail(f"First ordinary Blackwake start {first} before sustained A2S service")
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
            _run_readiness_diagnostic("Blackwake config state",
                                      lambda: dump_blackwake_config_state(install_dir, "after failure"))
            _run_readiness_diagnostic("Blackwake Unity logs", lambda: dump_blackwake_native_logs(install_dir))
            _run_readiness_diagnostic("Blackwake A2S observation", lambda: dump_blackwake_a2s(env, server_name))
        # Capture native logs before cleanup and preserve the original failure.
        stop = capture_alphagsm_stop(env, server_name, failure, timeout=STOP_TIMEOUT)
    assert_alphagsm_result_ok(stop)

    # verify stopped
    wait_for_tcp_closed("127.0.0.1", port, STOP_TIMEOUT)
