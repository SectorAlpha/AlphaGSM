"""Integration test for frozenflameserver."""

import os
import time

import pytest

from tests.frozenflame_readiness import wait_for_fresh_world_save

from conftest import (
    require_integration_opt_in,
    require_steamcmd_opt_in,
    default_runtime_backend,
    require_command_for_runtime,
    pick_free_tcp_port,
    write_config,
    alphagsm_env,
    run_and_assert_ok,
    run_alphagsm,
    log_command_result,
    skip_for_known_steamcmd_issue,
    _dump_alphagsm_runtime_logs,
    _run_readiness_diagnostic,
    wait_for_tcp_open,
    wait_for_tcp_closed,
)
from gamemodules.frozenflameserver import steam_app_id

pytestmark = pytest.mark.integration

START_TIMEOUT = 600
STOP_TIMEOUT = 90


def test_frozenflameserver_lifecycle(tmp_path):
    require_integration_opt_in()
    require_steamcmd_opt_in()
    runtime_backend = os.environ.get(
        "ALPHAGSM_TEST_RUNTIME_BACKEND", default_runtime_backend()
    )
    module_name = "frozenflameserver"
    require_command_for_runtime(
        "screen",
        runtime_backend=runtime_backend,
        module_name=module_name,
    )

    home_dir = tmp_path / "home"
    home_dir.mkdir()
    install_dir = tmp_path / "server"
    config_path = tmp_path / "alphagsm.conf"
    server_name = "itfrozenflames"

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
    result = run_and_assert_ok(env, server_name, "setup", "-n", str(port), str(install_dir))
    if result.returncode != 0:
        skip_for_known_steamcmd_issue(result, app_id=steam_app_id)

    # Capture the request time before the game can write its first world save.
    started_after_ns = time.time_ns()
    run_and_assert_ok(env, server_name, "start")

    try:
        # wait for readiness
        log_path = home_dir / "logs" / f"AlphaGSM-IT#{server_name}.log"
        try:
            wait_for_fresh_world_save(install_dir, started_after_ns, START_TIMEOUT)
        except TimeoutError:
            _run_readiness_diagnostic(
                "Frozen Flame startup",
                lambda: _dump_alphagsm_runtime_logs(env, server_name),
            )
            raise

        # status
        run_and_assert_ok(env, server_name, "status")

        # In CI the dedicated query port may never answer A2S even while the
        # game port is live and AlphaGSM's built-in TCP fallback succeeds.
        wait_for_tcp_open("127.0.0.1", port, 600, log_path=log_path)

        # query
        query_result = run_and_assert_ok(env, server_name, "query")
        assert any(
            marker in query_result.stdout
            for marker in ("Server is responding", "Server port is open")
        ), f"Unexpected query output: {query_result.stdout!r}"

        # info
        info_result = run_and_assert_ok(env, server_name, "info")
        assert any(
            marker in info_result.stdout
            for marker in ("Players     : 0/", "Server port is open")
        ), f"Unexpected info output: {info_result.stdout!r}"

        # info --json
        import json as _info_json
        info_json_result = run_and_assert_ok(env, server_name, "info", "--json")
        _info_data = _info_json.loads(info_json_result.stdout.strip())
        assert _info_data["protocol"] in {"a2s", "tcp"}, (
            f"Expected a2s or tcp protocol in info JSON: {_info_data!r}"
        )
        if _info_data["protocol"] == "a2s":
            assert _info_data.get("players") == 0, (
                f"Expected 0 players on fresh server: {_info_data!r}"
            )
    finally:
        # stop
        log_command_result("alphagsm stop", run_alphagsm(env, server_name, "stop"))

    # verify stopped
    wait_for_tcp_closed("127.0.0.1", port, STOP_TIMEOUT)
