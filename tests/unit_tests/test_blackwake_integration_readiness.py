"""Replay Blackwake readiness and bounded diagnostics without a game download."""

import importlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest


@pytest.fixture
def lifecycle(tmp_path, monkeypatch):
    helpers = importlib.import_module("tests.integration_tests.conftest")
    monkeypatch.setitem(sys.modules, "conftest", helpers)
    fixture = Path(__file__).resolve().parents[1] / "integration_tests/test_blackwakeserver.py"
    spec = importlib.util.spec_from_file_location("blackwake_readiness_fixture", fixture)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for hook in ("require_integration_opt_in", "require_steamcmd_opt_in", "require_command",
                 "require_command_for_runtime", "write_config"):
        monkeypatch.setattr(module, hook, lambda *_args, **_kwargs: None)
    monkeypatch.setattr(module, "_docker_bridge_gateway", lambda: None)
    monkeypatch.setattr(module, "runtime_backend", "docker")
    monkeypatch.setattr(module, "effective_runtime_backend", lambda *_args, **_kwargs: "docker")
    monkeypatch.setattr(module, "resolve_runtime_image", lambda *_args: "fixture-image")
    monkeypatch.setattr(module, "alphagsm_env", lambda _path: {})
    monkeypatch.setattr(module, "pick_free_tcp_port", lambda: 28000)
    clock = [0.0]
    fake_time = SimpleNamespace(monotonic=lambda: clock[0],
                                sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    monkeypatch.setattr(module, "time", fake_time, raising=False)
    calls = []
    state = {"exit_at": None, "protocol_delay": 0, "bad_doctor": None}

    def run(_env, server, command, *args, **kwargs):
        calls.append((command, clock[0], kwargs))
        if command == "start":
            path = tmp_path / "server/BlackwakeServer_Data/output_log.txt"
            path.parent.mkdir(parents=True)
            path.write_text("Initialize engine\npassword=never-print-secret\nX11 driver unavailable\n")
        if command == "stop":
            # Runtime cleanup must happen after native diagnostics are captured.
            (tmp_path / "server/BlackwakeServer_Data/output_log.txt").unlink()
        if command == "doctor":
            state["server"] = server
            running = state["exit_at"] is None or clock[0] < state["exit_at"]
            payload = {"schema_version": 1, "server": server, "module": "blackwakeserver",
                       "runtime": {"resolved_runtime": "docker", "running": running,
                                   "container_state": "running" if running else "stopped",
                                   "command": ["./BlackwakeServer.exe", "-batchmode", "-queryport", "27123"]}}
            if state["bad_doctor"]:
                payload["runtime"].update(state["bad_doctor"])
            output = json.dumps(payload)
        elif command == "info":
            output = json.dumps({"protocol": "tcp", "port": 28000}) if args else "No further details available."
        elif command == "query":
            output = "TCP ping on port 28000"
        else:
            output = "ok"
        return subprocess.CompletedProcess([command], 0, output, "")

    from utils import query

    def native_a2s(host, port, **_options):
        assert port == 27123
        name = state.get("advertised_name", state["server"])
        return (b"\xff\xff\xff\xffI\x11" + ("|3.9|a " + name).encode() +
                b"\0Open Water\0blackwake\0TDM_3v3\0\x00\x00\x00\x36\x00")

    monkeypatch.setattr(query, "a2s_info", native_a2s)

    def ready(_env, _server, protocol, timeout, expected_port=None):
        assert protocol == "tcp"
        assert timeout <= 600
        clock[0] += state["protocol_delay"]
        calls.append(("readiness", clock[0], {}))
        return {"protocol": "tcp", "port": 28000}

    monkeypatch.setattr(module, "run_alphagsm", run)
    monkeypatch.setattr(helpers, "run_alphagsm", run)
    monkeypatch.setattr(module, "run_setup_with_port_retry",
                        lambda env, name, port, *_args: (run(env, name, "setup"), port))
    monkeypatch.setattr(module, "wait_for_info_protocol", ready)
    monkeypatch.setattr(module, "wait_for_tcp_closed",
                        lambda host, port, timeout: calls.append(("closed", clock[0], {"timeout": timeout})))
    monkeypatch.setattr(helpers, "_dump_alphagsm_runtime_logs", lambda *_args: None)
    return module, calls, state, clock


def test_transient_docker_proxy_cannot_pass_after_native_exit(lifecycle, tmp_path, capsys):
    module, calls, state, clock = lifecycle
    state["exit_at"] = 1.5
    with pytest.raises(pytest.fail.Exception, match="running"):
        module.test_blackwakeserver_lifecycle(tmp_path)
    assert clock[0] < 5
    assert not any(command == "query" for command, *_rest in calls)
    assert calls[-1][0] == "stop"
    output = capsys.readouterr().out
    assert "X11 driver unavailable" in output
    assert "before start" in output and "after failure" in output
    assert "Server.cfg" in output and "Blackwake.cfg" in output
    assert "never-print-secret" not in output


def test_stable_native_runtime_keeps_all_lifecycle_assertions(lifecycle, tmp_path):
    module, calls, _state, clock = lifecycle
    module.test_blackwakeserver_lifecycle(tmp_path)
    commands = [command for command, *_rest in calls]
    assert clock[0] >= 5
    assert commands.index("readiness") < commands.index("doctor") < commands.index("query")
    assert commands.count("info") == 2
    assert commands[-2:] == ["stop", "closed"]
    assert calls[-1][2]["timeout"] == 90


def test_first_start_cannot_pass_the_native_bootstrap_exit(lifecycle, tmp_path):
    module, calls, state, _clock = lifecycle
    state["exit_at"] = 65
    with pytest.raises(pytest.fail.Exception, match="running"):
        module.test_blackwakeserver_lifecycle(tmp_path)
    assert [entry[0] for entry in calls].count("start") == 1


def test_docker_readiness_requires_managed_a2s_identity(lifecycle, tmp_path):
    module, _calls, state, _clock = lifecycle
    state["advertised_name"] = "Blackwake server"
    with pytest.raises(pytest.fail.Exception, match="600|budget"):
        module.test_blackwakeserver_lifecycle(tmp_path)


def test_stability_window_uses_remaining_startup_budget(lifecycle, tmp_path):
    module, calls, state, clock = lifecycle
    state["protocol_delay"] = 598
    with pytest.raises(pytest.fail.Exception, match="600|budget|stability"):
        module.test_blackwakeserver_lifecycle(tmp_path)
    assert clock[0] <= 600
    assert not any(command == "query" for command, *_rest in calls)


@pytest.mark.parametrize("invalid", [{"running": False}, {"container_state": "missing"},
                                     {"inspect_error": "daemon unavailable"},
                                     {"command": ["python3", "fake_tcp_server.py"]}])
def test_stability_rejects_unknown_or_substituted_runtime(lifecycle, tmp_path, invalid):
    module, _calls, state, _clock = lifecycle
    state["bad_doctor"] = invalid
    with pytest.raises(pytest.fail.Exception, match="running|native"):
        module.test_blackwakeserver_lifecycle(tmp_path)


def test_native_log_tail_is_bounded_and_redacted(lifecycle, tmp_path, capsys):
    module, _calls, _state, _clock = lifecycle
    root = tmp_path / "server"
    log = root / "BlackwakeServer_Data/output_log.txt"
    log.parent.mkdir(parents=True)
    # A secret whose key is outside the tail must not leak its suffix.
    log.write_text("password=" + "never-print-" * 1000 + "\n" + "old-line\n" * 100
                   + "token=another-secret\n" + "engine ready\n" * 60)
    module.dump_blackwake_native_logs(root)
    output = capsys.readouterr().out
    assert "engine ready" in output
    assert "never-print" not in output
    assert "another-secret" not in output
    assert "old-line" not in output
    assert len(output.splitlines()) <= 51
    assert len(output.encode()) <= 8192 + 200


@pytest.mark.parametrize("escape", ["file", "directory", "install"])
def test_native_diagnostics_never_follow_symlinks(lifecycle, tmp_path, capsys, escape):
    module, _calls, _state, _clock = lifecycle
    outside = tmp_path / "outside"
    (outside / "BlackwakeServer_Data").mkdir(parents=True)
    outside_log = outside / "BlackwakeServer_Data/output_log.txt"
    outside_log.write_text("outside-owned-log-never-read")
    root = tmp_path / "server"
    if escape == "install":
        root.symlink_to(outside, target_is_directory=True)
    else:
        root.mkdir()
        if escape == "directory":
            (root / "BlackwakeServer_Data").symlink_to(outside_log.parent, target_is_directory=True)
        else:
            (root / "BlackwakeServer_Data").mkdir()
            (root / "BlackwakeServer_Data/output_log.txt").symlink_to(outside_log)
    module.dump_blackwake_native_logs(root)
    output = capsys.readouterr().out
    assert "outside-owned-log-never-read" not in output
    assert "symlink" in output


def test_native_diagnostics_do_not_scan_other_logs_or_game_assets(lifecycle, tmp_path, capsys):
    module, _calls, _state, _clock = lifecycle
    root = tmp_path / "server"
    root.mkdir()
    for relative in ("Server.cfg", "other/output_log.txt", ".alphagsm-wineprefix/drive_c/secret.log"):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("unrelated-content-never-read")
    module.dump_blackwake_native_logs(root)
    output = capsys.readouterr().out
    assert "unrelated-content-never-read" not in output
    assert "unavailable" in output


def test_native_log_diagnostic_failure_preserves_readiness_failure(lifecycle, tmp_path, monkeypatch):
    module, _calls, state, _clock = lifecycle
    state["exit_at"] = 1.5
    monkeypatch.setattr(module, "dump_blackwake_native_logs",
                        lambda *_args: (_ for _ in ()).throw(PermissionError("unreadable log")))
    with pytest.raises(pytest.fail.Exception, match="running"):
        module.test_blackwakeserver_lifecycle(tmp_path)


def test_failed_stop_cannot_hide_successful_readiness(lifecycle, tmp_path, monkeypatch):
    module, _calls, _state, _clock = lifecycle
    helpers = importlib.import_module("tests.integration_tests.conftest")
    original = helpers.run_alphagsm

    def failed_stop(*args, **kwargs):
        if args[2] == "stop":
            return subprocess.CompletedProcess(["stop"], 1, "", "shutdown failed")
        return original(*args, **kwargs)

    monkeypatch.setattr(helpers, "run_alphagsm", failed_stop)
    with pytest.raises(AssertionError, match="shutdown failed"):
        module.test_blackwakeserver_lifecycle(tmp_path)


@pytest.mark.parametrize("payload", [None, [], "unexpected"])
def test_non_object_doctor_json_fails_as_readiness(lifecycle, tmp_path, monkeypatch, payload):
    module, _calls, _state, _clock = lifecycle
    original = module.run_alphagsm

    def run(*args, **kwargs):
        if args[2] == "doctor":
            return subprocess.CompletedProcess(["doctor"], 0, json.dumps(payload), "")
        return original(*args, **kwargs)

    monkeypatch.setattr(module, "run_alphagsm", run)
    with pytest.raises(pytest.fail.Exception, match="running"):
        module.test_blackwakeserver_lifecycle(tmp_path)


def test_process_runtime_stability_does_not_require_docker_only_fields(lifecycle, tmp_path, monkeypatch):
    module, _calls, _state, clock = lifecycle
    monkeypatch.setattr(module, "effective_runtime_backend", lambda *_args, **_kwargs: "process")
    original = module.run_alphagsm

    def run(*args, **kwargs):
        result = original(*args, **kwargs)
        if args[2] == "doctor":
            payload = json.loads(result.stdout)
            payload["runtime"]["resolved_runtime"] = "process"
            del payload["runtime"]["container_state"]
            del payload["runtime"]["command"]
            result.stdout = json.dumps(payload)
        return result

    monkeypatch.setattr(module, "run_alphagsm", run)
    module.test_blackwakeserver_lifecycle(tmp_path)
    assert clock[0] >= 5


def test_config_diagnostics_hash_only_owned_bounded_files_and_whitelist_settings(lifecycle, tmp_path, capsys):
    import hashlib
    module, _calls, _state, _clock = lifecycle
    root = tmp_path / "server"
    root.mkdir()
    content = "port=7777\nsport=27015\ngamemode=7\nuseBots=0\nmaxplayers=54\nserverName=Replay\npassword=hidden-value\nother=hidden-other\n"
    for name in ("Server.cfg", "Blackwake.cfg"):
        (root / name).write_text(content)
    guide = b"First launch creates Blackwake.cfg. Old Server.cfg. PRIVATE unrelated guide content."
    (root / "SERVER GUIDE.txt").write_bytes(guide)
    module.dump_blackwake_config_state(root, "before start")
    output = capsys.readouterr().out
    assert hashlib.sha256(content.encode()).hexdigest() in output
    assert hashlib.sha256(guide).hexdigest() in output
    assert '"port": "7777"' in output and '"sport": "27015"' in output
    assert '"gamemode": "7"' in output and '"useBots": "0"' in output
    assert '"maxplayers": "54"' in output and '"serverName": "Replay"' in output
    assert "config_filenames" in output
    assert "hidden-value" not in output and "hidden-other" not in output
    assert "PRIVATE" not in output


def test_config_diagnostics_omit_oversized_and_symlinked_files(lifecycle, tmp_path, capsys):
    module, _calls, _state, _clock = lifecycle
    root = tmp_path / "server"
    root.mkdir()
    (root / "Server.cfg").write_bytes(b"x" * 65537)
    outside = tmp_path / "outside.cfg"
    outside.write_text("port=never-read")
    (root / "Blackwake.cfg").symlink_to(outside)
    module.dump_blackwake_config_state(root, "after failure")
    output = capsys.readouterr().out
    assert "exceeds 64 KiB" in output and "symlink" in output
    assert "never-read" not in output


def test_a2s_diagnostic_parses_one_response_at_managed_queryport(lifecycle, monkeypatch, capsys):
    module, _calls, _state, _clock = lifecycle
    monkeypatch.setattr(module, "_docker_bridge_gateway", lambda: "172.18.0.1")
    from utils import query
    calls = []
    packet = (b"\xff\xff\xff\xffI\x11Replay\0Map\0blackwake\0Blackwake\0"
              b"\x52\x06\x00\x36\x00")

    def run(*_args, **_kwargs):
        return subprocess.CompletedProcess([], 0, json.dumps({"runtime": {
            "resolved_runtime": "docker", "command": ["./BlackwakeServer.exe", "-queryport", "27123"]}}), "")

    def probe(host, port, **kwargs):
        calls.append((host, port, kwargs))
        return packet

    monkeypatch.setattr(module, "run_alphagsm", run)
    monkeypatch.setattr(query, "a2s_info", probe)
    module.dump_blackwake_a2s({}, "replay")
    output = capsys.readouterr().out
    assert calls == [("172.18.0.1", 27123, {"timeout": 1, "phase2_timeout": 1})]
    assert '"players": 0' in output and '"max_players": 54' in output
    assert "Replay" in output


def test_a2s_diagnostic_does_not_guess_ports_or_hide_query_failure(lifecycle, monkeypatch, capsys):
    module, _calls, _state, _clock = lifecycle
    from utils import query
    monkeypatch.setattr(module, "run_alphagsm", lambda *_args, **_kwargs:
                        subprocess.CompletedProcess([], 0, '{"runtime":{"command":[]}}', ""))
    monkeypatch.setattr(query, "a2s_info", lambda *_args, **_kwargs: pytest.fail("guessed a query port"))
    module.dump_blackwake_a2s({}, "replay")
    assert "unavailable" in capsys.readouterr().out


def test_stability_window_starts_at_first_trustworthy_running_observation(lifecycle, tmp_path, monkeypatch):
    module, _calls, _state, clock = lifecycle
    original = module.run_alphagsm
    first_poll = [True]

    def run(*args, **kwargs):
        if args[2] == "doctor" and first_poll[0]:
            clock[0] += 5
            first_poll[0] = False
        return original(*args, **kwargs)

    monkeypatch.setattr(module, "run_alphagsm", run)
    module.test_blackwakeserver_lifecycle(tmp_path)
    assert clock[0] >= 10


def test_native_crash_evidence_logs_only_exception_module_and_version(lifecycle, tmp_path, capsys):
    module, _calls, _state, _clock = lifecycle
    install = tmp_path / "server"
    crash = install / "2026-12-06_164012"
    crash.mkdir(parents=True)
    (crash / "error.log").write_text(
        "BlackwakeServer.exe caused an Access Violation (0xc0000005)\n"
        "  in module steam_api64.dll at 0033:12340000.\n"
        "Registers: secret-dump-contents\n")
    (install / "BlackwakeServer.exe").write_bytes(b"stub\0OpenSSL 1.0.2k 26 Jan 2017\0private")
    module.dump_blackwake_crash_evidence(install)
    out = capsys.readouterr().out
    assert "0xc0000005" in out and "steam_api64.dll" in out and "OpenSSL 1.0.2k" in out
    assert all(word not in out for word in ("secret-dump", "12340000", "private"))
