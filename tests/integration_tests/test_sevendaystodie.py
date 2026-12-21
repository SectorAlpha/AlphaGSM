"""Integration test for sevendaystodie."""

import glob
import os
import shutil
import sys
import time
from pathlib import Path

import pytest

from conftest import (
    default_runtime_backend,
    require_integration_opt_in,
    require_steamcmd_opt_in,
    require_command_for_runtime,
    pick_free_tcp_port,
    write_config,
    alphagsm_env,
    run_and_assert_ok,
    capture_alphagsm_stop,
    assert_alphagsm_result_ok,
    run_setup_with_port_retry,
    wait_for_log_marker,
    wait_for_info_protocol,
    wait_for_tcp_closed,
    wait_for_udp_closed,
)
from gamemodules.sevendaystodie import steam_app_id

pytestmark = pytest.mark.integration

START_TIMEOUT = 900  # 7DTD generates a game world on first start, which takes several minutes
STOP_TIMEOUT = 90
SETUP_TIMEOUT = 3600


@pytest.mark.timeout(3600)  # 60 min: large download (~12 GB) + world generation on first start
def test_sevendaystodie_lifecycle(tmp_path):
    require_integration_opt_in()
    require_steamcmd_opt_in()
    runtime_backend = os.environ.get(
        "ALPHAGSM_TEST_RUNTIME_BACKEND", default_runtime_backend()
    )
    module_name = "sevendaystodie"
    require_command_for_runtime(
        "screen",
        runtime_backend=runtime_backend,
        module_name=module_name,
    )

    home_dir = tmp_path / "home"
    home_dir.mkdir()
    install_dir = tmp_path / "server"
    config_path = tmp_path / "alphagsm.conf"
    server_name = ("it7dtd" + tmp_path.name.replace("_", "")[-9:])[:15]

    write_config(
        config_path,
        home_dir,
        session_tag="AlphaGSM-IT#",
        runtime_backend=runtime_backend,
        module_name=module_name,
    )
    env = alphagsm_env(config_path)
    port = pick_free_tcp_port()

    # create
    run_and_assert_ok(env, server_name, "create", module_name)

    # setup
    _, port = run_setup_with_port_retry(
        env,
        server_name,
        port,
        install_dir,
        timeout=SETUP_TIMEOUT,
        steam_app_id=steam_app_id,
    )

    # Exercise Steam in this disposable install without requiring an EOS login.
    platform = Path(__file__).resolve().parents[1] / "fixtures/sevendaystodie/platform.cfg"
    shutil.copyfile(platform, install_dir / "platform.cfg")

    # Setup can take a long time, so refresh the claimed port just before start.
    port = pick_free_tcp_port()
    run_and_assert_ok(env, server_name, "set", "port", str(port))

    # start
    run_and_assert_ok(env, server_name, "start")

    try:
        # 7DTD writes all server output to output_log__DATE.txt in the install dir (not stdout).
        # Wait up to 60s for the output log file to appear, then use it for marker detection.
        actual_log_path = home_dir / "logs" / f"AlphaGSM-IT#{server_name}.log"  # fallback
        deadline_find = time.time() + 60
        while time.time() < deadline_find:
            candidates = sorted(glob.glob(str(install_dir / "output_log__*.txt")))
            if candidates:
                actual_log_path = Path(candidates[-1])
                break
            time.sleep(2)

        # wait for readiness
        wait_for_log_marker(
            actual_log_path,
            ["INF StartGame done"],
            START_TIMEOUT,
            env=env,
            server_name=server_name,
        )
        wait_for_info_protocol(env, server_name, "a2s", 300, expected_port=port)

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
        assert _info_data.get("port") == port, _info_data
        assert _info_data.get("players") == 0, (
            f"Expected 0 players on fresh server: {_info_data!r}"
        )
    finally:
        # stop
        stop_result = capture_alphagsm_stop(env, server_name, sys.exc_info()[1], timeout=STOP_TIMEOUT)

    # verify stopped
    assert_alphagsm_result_ok(stop_result)
    wait_for_tcp_closed("127.0.0.1", port, STOP_TIMEOUT)
    wait_for_udp_closed("127.0.0.1", port, STOP_TIMEOUT)
