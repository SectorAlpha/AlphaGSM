"""Replay the real fixture when startup logs precede its native query service."""
import importlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest


@pytest.mark.parametrize("backend", ["process", "docker"])
@pytest.mark.parametrize("native_ready", [True, False], ids=["delayed-a2s", "never-a2s"])
def test_dayofdragons_waits_for_its_native_query_port(tmp_path, monkeypatch, backend, native_ready):
    helpers = importlib.import_module("tests.integration_tests.conftest")
    monkeypatch.setitem(sys.modules, "conftest", helpers)
    fixture = Path(__file__).resolve().parents[1] / "integration_tests/test_dayofdragonsserver.py"
    spec = importlib.util.spec_from_file_location("dayofdragons_readiness_fixture", fixture)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setenv("ALPHAGSM_TEST_RUNTIME_BACKEND", backend)
    for hook in ("require_integration_opt_in", "require_steamcmd_opt_in", "require_command_for_runtime"):
        monkeypatch.setattr(module, hook, lambda *_args, **_kwargs: None)
    monkeypatch.setattr(module, "write_config", lambda *_args, **kwargs: (
        pytest.fail("Wrong runtime selected") if kwargs["runtime_backend"] != backend else None))
    monkeypatch.setattr(module, "alphagsm_env", lambda _path: {})
    monkeypatch.setattr(module, "pick_free_tcp_port", lambda: 28000)
    udp_ports = iter((28000, 28015))
    monkeypatch.setattr(module, "pick_free_udp_port", lambda: next(udp_ports), raising=False)
    clock = [0]
    monkeypatch.setattr(helpers, "time", SimpleNamespace(
        monotonic=lambda: clock[0], sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds)))
    calls = []
    state = {"polls": 0, "ready": False, "configured_port": None}

    def run(_env, _server, command, *args, **_kwargs):
        calls.append(command)
        if command == "set" and args[0] == "queryport":
            state["configured_port"] = int(args[1])
        if command == "info" and args == ("--json",):
            state["polls"] += 1
            # The port first answers only TCP, then an unrelated A2S endpoint.
            # Neither proves the selected game server's native query readiness.
            state["ready"] = native_ready and state["polls"] >= 3
            output = json.dumps({"protocol": "a2s" if native_ready and state["polls"] >= 2 else "tcp",
                                 "port": 28015 if state["ready"] else 28000, "players": 0})
        elif command == "doctor":
            output = json.dumps({"schema_version": 1, "server": "itdayofdragons",
                                 "runtime": {"resolved_runtime": backend, "running": True}})
        elif command == "query":
            output = "Server is responding (A2S on port 28015)" if state["ready"] else "Server port is open (TCP ping on port 28000)"
        elif command == "info":
            output = "Players     : 0/16" if state["ready"] else "TCP ping on port 28000"
        else:
            output = "ok"
        return subprocess.CompletedProcess([command], 0, output, "")

    monkeypatch.setattr(helpers, "run_alphagsm", run)
    monkeypatch.setattr(module, "run_alphagsm", run)
    monkeypatch.setattr(module, "wait_for_runtime_log_marker", lambda *_args: calls.append("bootstrap-log"), raising=False)
    closed = []
    monkeypatch.setattr(module, "wait_for_tcp_closed", lambda *args: closed.append(("tcp", *args)))
    monkeypatch.setattr(module, "wait_for_udp_closed", lambda *args: closed.append(("udp", *args)))
    monkeypatch.setattr(helpers, "_dump_alphagsm_runtime_logs", lambda *_args: None)

    def wait(env, name, protocol, timeout, expected_port=None):
        assert (name, protocol, timeout, expected_port) == ("itdayofdragons", "a2s", 600, 28015)
        return helpers.wait_for_info_protocol(env, name, protocol, timeout, expected_port=expected_port)

    monkeypatch.setattr(module, "wait_for_info_protocol", wait, raising=False)
    if native_ready:
        module.test_dayofdragonsserver_lifecycle(tmp_path)
        assert calls.index("start") < calls.index("info") < calls.index("query") < calls.index("stop")
        assert state["polls"] >= 3
        assert state["configured_port"] == 28015
        assert closed == [("tcp", "127.0.0.1", 28000, 90), ("udp", "127.0.0.1", 28015, 90)]
    else:
        with pytest.raises(pytest.fail.Exception, match="a2s"):
            module.test_dayofdragonsserver_lifecycle(tmp_path)
        assert clock[0] >= 600
        assert "query" not in calls
        assert calls[-1] == "stop"
