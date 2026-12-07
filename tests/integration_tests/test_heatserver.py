"""Integration test for heatserver."""

import os
import subprocess

import pytest

from heat_native_observation import observe_heat, prepare_comparison_image, run_comparison

from conftest import (
    default_runtime_backend,
    require_integration_opt_in,
    require_steamcmd_opt_in,
    require_command,
    resolve_runtime_image,
    pick_free_tcp_port,
    wait_for_glob_log_marker,
    write_config,
    alphagsm_env,
    run_and_assert_ok,
    run_alphagsm,
    log_command_result,
    skip_for_known_steamcmd_issue,
    wait_for_info_protocol,
    wait_for_tcp_closed,
    wait_for_udp_closed,
)
from gamemodules.heatserver import steam_app_id

pytestmark = [pytest.mark.integration]
START_TIMEOUT = 600
STOP_TIMEOUT = 90
LOCAL_WINE_PROTON_IMAGE = "alphagsm-wine-proton-runtime:local"
PUBLISHED_WINE_PROTON_IMAGE = "ghcr.io/sectoralpha/alphagsm-wine-proton-runtime:latest"


def test_heatserver_lifecycle(tmp_path):
    require_integration_opt_in()
    require_steamcmd_opt_in()
    runtime_backend = os.environ.get(
        "ALPHAGSM_TEST_RUNTIME_BACKEND", default_runtime_backend()
    )
    module_name = "heatserver"
    require_command("docker")
    image = resolve_runtime_image(
        "ALPHAGSM_BACKEND_DOCKER_IMAGE_WINE_PROTON",
        LOCAL_WINE_PROTON_IMAGE,
        PUBLISHED_WINE_PROTON_IMAGE,
    )

    home_dir = tmp_path / "home"
    home_dir.mkdir()
    install_dir = tmp_path / "server"
    config_path = tmp_path / "alphagsm.conf"
    server_name = "itheatserver"

    write_config(
        config_path,
        home_dir,
        session_tag="AlphaGSM-IT#",
        runtime_backend=runtime_backend,
        module_name=module_name,
    )
    env = alphagsm_env(config_path)
    port = pick_free_tcp_port()
    query_port = pick_free_tcp_port()
    while query_port == port:
        query_port = pick_free_tcp_port()

    # create
    run_and_assert_ok(env, server_name, "create", module_name)
    run_and_assert_ok(env, server_name, "set", "image", image)
    run_and_assert_ok(env, server_name, "set", "queryport", str(query_port))

    # setup
    result = run_and_assert_ok(env, server_name, "setup", "-n", str(port), str(install_dir))
    if result.returncode != 0:
        skip_for_known_steamcmd_issue(result, app_id=steam_app_id)

    # Record whether the game or the managed first-start bootstrap supplies settings.
    print("[heat-observation] config present after install:", (install_dir / "Configuration/ServerSettings.cfg").is_file())

    # Preserve one pristine install and definition. A fresh copy of both goes
    # back to the same absolute paths before every launch, on the same ports.
    saved_home = home_dir.rename(tmp_path / "pristine-home")
    saved_server = install_dir.rename(tmp_path / "pristine-server")
    base_image, masked_image = prepare_comparison_image(image)

    def launch(stage):
        for frozen, active in ((saved_server, install_dir), (saved_home, home_dir)):
            if active.exists():
                active.rename(tmp_path / f"previous-{stage}-{active.name}")
            subprocess.run(["cp", "-a", "--reflink=auto", str(frozen), str(active)], check=True)
        run_and_assert_ok(env, server_name, "set", "image", masked_image if stage == "masked" else base_image)
        _assert_native_lifecycle(env, server_name, install_dir, port, query_port)

    run_comparison(launch)


def _assert_native_lifecycle(env, server_name, install_dir, port, query_port):
    run_and_assert_ok(env, server_name, "start")

    try:
        with observe_heat(install_dir, port, query_port):
            # wait for readiness
            wait_for_glob_log_marker(
                install_dir / "Logs",
                "Console*.txt",
                ["Game has started.", "Type /shutdown to shut down the server."],
                START_TIMEOUT,
                env=env,
                server_name=server_name,
            )
            wait_for_info_protocol(env, server_name, "a2s", START_TIMEOUT, expected_port=query_port)

            # status
            run_and_assert_ok(env, server_name, "status")

            # query
            query_result = run_and_assert_ok(env, server_name, "query")
            assert (
                "Server is responding" in query_result.stdout
            ), f"Unexpected query output: {query_result.stdout!r}"

            # info
            info_result = run_and_assert_ok(env, server_name, "info")
            assert (
                "Players     : 0/" in info_result.stdout
            ), f"Unexpected info output: {info_result.stdout!r}"

            # info --json
            import json as _info_json
            info_json_result = run_and_assert_ok(env, server_name, "info", "--json")
            _info_data = _info_json.loads(info_json_result.stdout.strip())
            assert _info_data["protocol"] == "a2s", (
                f"Expected a2s protocol in info JSON: {_info_data!r}"
            )
            assert _info_data.get("game") == "Heat Server" and _info_data.get("port") == query_port
            assert _info_data.get("players") == 0, (
                f"Expected 0 players on fresh server: {_info_data!r}"
            )
    finally:
        # stop
        stopped = run_alphagsm(env, server_name, "stop")
        log_command_result("alphagsm stop", stopped)
        assert stopped.returncode == 0
        wait_for_tcp_closed("127.0.0.1", port, STOP_TIMEOUT)
        wait_for_udp_closed("127.0.0.1", query_port, STOP_TIMEOUT)
        print("[heat-comparison] stop returned 0 and both managed ports closed", flush=True)
