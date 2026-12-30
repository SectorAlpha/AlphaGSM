"""Contracts for the real TF2 standalone-artifact acceptance controller."""

import configparser
import json
from pathlib import Path
import socket
import struct
import subprocess
import threading
import tempfile
from types import SimpleNamespace

import pytest

from scripts import verify_binary, verify_tf2_binary


def info_packet(*, appid=440, folder="tf", name="owned TF2", map_name="cp_dustbowl"):
    strings = "\0".join((name, map_name, folder, "Team Fortress")) + "\0"
    return b"\xff\xff\xff\xffI\x11" + strings.encode() + struct.pack("<H", appid) + b"\0\x10\0dl\0\x01" + b"1.0.0\0"


def test_a2s_decoder_requires_real_tf2_identity():
    result = verify_tf2_binary.parse_tf2_info(info_packet())
    assert result == {"name": "owned TF2", "map": "cp_dustbowl", "folder": "tf",
                      "game": "Team Fortress", "appid": 440, "version": "1.0.0"}


@pytest.mark.parametrize("packet", [b"", b"\xff\xff\xff\xffAabcd", info_packet(appid=730),
                                   info_packet(folder="csgo"), info_packet()[:15]])
def test_a2s_decoder_rejects_non_tf2_and_truncated_responses(packet):
    with pytest.raises(ValueError):
        verify_tf2_binary.parse_tf2_info(packet)


def test_a2s_probe_performs_actual_udp_challenge_exchange():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as server:
        server.bind(("127.0.0.1", 0))
        server.settimeout(2)
        observed = []

        def respond():
            first, peer = server.recvfrom(4096)
            observed.append(first)
            server.sendto(b"\xff\xff\xff\xffA1234", peer)
            second, peer = server.recvfrom(4096)
            observed.append(second)
            server.sendto(info_packet(), peer)

        thread = threading.Thread(target=respond)
        thread.start()
        result = verify_tf2_binary.query_tf2("127.0.0.1", server.getsockname()[1], timeout=2)
        thread.join(timeout=2)
    assert not thread.is_alive()
    assert result["appid"] == 440
    assert observed == [verify_tf2_binary.INFO_REQUEST, verify_tf2_binary.INFO_REQUEST + b"1234"]


def test_tf2_configuration_scopes_screen_and_steamcmd_in_both_configs():
    with tempfile.TemporaryDirectory(prefix="bt-") as temporary:
        root = Path(temporary)
        artifact = root / "release"
        artifact.write_bytes(b"owned artifact")
        runner = verify_binary.BinaryRunner(artifact, root / "w")
        name, session_tag = verify_tf2_binary.configure_tf2(runner)
        assert name.startswith("tf2-")
        assert session_tag.startswith("BT-")
        for location in (runner.userconf / "alphagsm.conf", runner.binary.parent / "alphagsm.conf"):
            config = configparser.ConfigParser()
            config.read(location)
            assert config["screen"]["sessiontag"] == session_tag
            assert config["downloader.steamcmd"]["steamcmd_path"] == str(runner.work / "steamcmd")
        assert runner.env["HOME"] == str(runner.home)
        assert runner.env["SCREENDIR"] == str(runner.work / "s")
        assert Path(runner.env["SCREENDIR"]).stat().st_mode & 0o777 == 0o700
        assert len(str(Path(runner.env["SCREENDIR"]) / ("9" * 10 + "." + session_tag + name)).encode()) <= 107


def test_screen_socket_length_accounts_for_worst_case_gha_pid_and_unicode_bytes():
    name, tag = "tf2-12345678", "BT-12345678#"
    verify_tf2_binary.require_screen_socket_path(Path("/home/runner/work/_temp/alphagsm-binary-tf2/s"), tag, name)
    with pytest.raises(ValueError, match="shorter --work-dir"):
        verify_tf2_binary.require_screen_socket_path(Path("/tmp/" + "é" * 40 + "/s"), tag, name)


def test_console_marker_excludes_tty_input_echo_and_requires_standalone_output():
    assert not verify_tf2_binary.has_console_marker("echo unique-café\r\n", "unique-café")
    assert not verify_tf2_binary.has_console_marker('echo "unique-café"\r\n', "unique-café")
    assert not verify_tf2_binary.has_console_marker("old-unique-café-tail\n", "unique-café")
    assert verify_tf2_binary.has_console_marker("echo unique-café\r\n\x1b[0munique-café\r\n", "unique-café")


@pytest.mark.parametrize("mismatch", [{"protocol": "tcp"}, {"appid": 730}, {"name": "unrelated TF2"}, {"map": "cp_other"}])
def test_readiness_rejects_cli_fallback_or_another_server(monkeypatch, mismatch):
    clock = [0]
    info = {"appid": 440, "map": "cp_dustbowl", "name": "owned", "folder": "tf", "protocol": "a2s", "port": 15000}
    monkeypatch.setattr(verify_tf2_binary.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(verify_tf2_binary.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    monkeypatch.setattr(verify_tf2_binary, "query_tf2", lambda *args, **kwargs: info)
    runner = SimpleNamespace(run=lambda *args, **kwargs: subprocess.CompletedProcess(args, 0, json.dumps({**info, **mismatch}), ""))
    with pytest.raises(RuntimeError, match="real A2S"):
        verify_tf2_binary.wait_for_tf2(runner, "owned", "127.0.0.1", 15000, "owned", 2)


def test_console_control_fails_when_only_the_input_line_is_echoed(monkeypatch):
    clock = [0]
    sent = []
    monkeypatch.setattr(verify_tf2_binary.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(verify_tf2_binary.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))

    def run(*args, **kwargs):
        if args[1] == "send":
            sent.append(args[2])
        return subprocess.CompletedProcess(args, 0, "\n".join(sent), "")

    with pytest.raises(RuntimeError, match="standalone console response"):
        verify_tf2_binary.verify_console(SimpleNamespace(run=run), "owned", "start")
    assert len(sent) == 1


def test_console_control_quotes_unicode_as_one_source_argument(monkeypatch):
    clock = [0]
    sent = []
    monkeypatch.setattr(verify_tf2_binary.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(verify_tf2_binary.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))

    def run(*args, **kwargs):
        if args[1] == "send":
            sent.append(args[2])
            return subprocess.CompletedProcess(args, 0, "", "")
        command = sent[-1]
        quoted = command.startswith('echo "') and command.endswith('"')
        # Source's tokenizer preserves a quoted string; bare UTF-8 bytes split
        # into separate arguments, matching the observed real engine failure.
        marker = command[len('echo "'):-1] if quoted else command.removeprefix("echo ").replace("é", "\ufffd \ufffd")
        return subprocess.CompletedProcess(args, 0, command + "\r\n" + marker + "\r\n", "")

    verify_tf2_binary.verify_console(SimpleNamespace(run=run), "owned", "start")
    assert len(sent) == 1
    assert sent[0].startswith('echo "binary-tf2-start-') and sent[0].endswith('-café"')


def test_shutdown_needs_a2s_absence_and_all_six_ports_released(monkeypatch):
    clock = [0]
    bound = []
    monkeypatch.setattr(verify_tf2_binary.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(verify_tf2_binary.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    monkeypatch.setattr(verify_tf2_binary, "query_tf2", lambda *args, **kwargs: (_ for _ in ()).throw(TimeoutError()))
    monkeypatch.setattr(verify_tf2_binary.select_test_port, "port_free_for_both", lambda port: bound.append(port) or port != 15005)
    with pytest.raises(RuntimeError, match="ports remain owned"):
        verify_tf2_binary.verify_shutdown("127.0.0.1", 15000, timeout=2)
    assert 15005 in bound


def test_shutdown_rejects_live_a2s_even_when_bind_probe_claims_free(monkeypatch):
    clock = [0]
    monkeypatch.setattr(verify_tf2_binary.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(verify_tf2_binary.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    monkeypatch.setattr(verify_tf2_binary, "query_tf2", lambda *args, **kwargs: {"appid": 440})
    monkeypatch.setattr(verify_tf2_binary.select_test_port, "port_free_for_both", lambda port: True)
    with pytest.raises(RuntimeError, match="ports remain owned"):
        verify_tf2_binary.verify_shutdown("127.0.0.1", 15000, timeout=2)


def test_shutdown_requires_all_port_protocol_probes(monkeypatch):
    monkeypatch.setattr(verify_tf2_binary, "query_tf2", lambda *args, **kwargs: (_ for _ in ()).throw(TimeoutError()))
    ports = []
    monkeypatch.setattr(verify_tf2_binary.select_test_port, "port_free_for_both", lambda port: ports.append(port) or True)
    verify_tf2_binary.verify_shutdown("127.0.0.1", 15000, timeout=2)
    assert ports == list(range(15000, 15006))


def test_lifecycle_uses_binary_setup_protocol_console_restart_and_stop(tmp_path, monkeypatch):
    calls = []
    markers = []
    shutdown = []

    def run(*args, **kwargs):
        calls.append(args)
        if args[1] == "setup":
            install = Path(args[-1])
            (install / "tf/cfg").mkdir(parents=True)
            (install / "tf/cfg/server.cfg").write_text("// owned fixture\n")
            (install / "srcds_run_64").touch()
        if args[1] == "send":
            markers.append(args[2].removeprefix("echo ").strip('"'))
        stdout = {"status": "Server is running", "query": "Server is responding",
                  "info": "Server info (A2S on port 15000)", "logs": "\n".join(markers),
                  "restart": "Killing Server", "stop": "stopped"}.get(args[1], "")
        if args[1] == "status" and any(call[1] == "stop" for call in calls):
            stdout = "Server isn't running"
        return subprocess.CompletedProcess(args, 0, stdout, "")

    runner = SimpleNamespace(work=tmp_path, run=run, capture_installation=lambda name: None,
                             capture_failure=lambda: pytest.fail("Unexpected failure capture"))
    monkeypatch.setattr(verify_tf2_binary.select_test_port, "pick_free_port_group", lambda count: 15000 if count == 6 else pytest.fail("Need six ports"))
    monkeypatch.setattr(verify_tf2_binary, "query_host", lambda: "192.0.2.3")
    monkeypatch.setattr(verify_tf2_binary, "wait_for_tf2", lambda *args, **kwargs: {"appid": 440, "map": "cp_dustbowl"})
    monkeypatch.setattr(verify_tf2_binary, "verify_shutdown", lambda *args, **kwargs: shutdown.append(args))
    report = verify_tf2_binary.verify_lifecycle(runner, "owned-name", timeout=240, setup_timeout=1800)
    assert [call[1] for call in calls if call[1] in ("create", "setup", "start", "restart", "stop")] == ["create", "setup", "start", "restart", "stop"]
    assert calls[0] == ("owned-name", "create", "teamfortress2")
    assert ("owned-name", "setup", "-n", 15000, tmp_path / "tf2-server") in calls
    assert len(set(markers)) == 2 and all("café" in marker for marker in markers)
    assert report["restartVerified"] and report["shutdownVerified"]
    assert report["restartForcedStopFallback"] is True
    assert report["forcedStopFallback"] is False
    assert shutdown == [("192.0.2.3", 15000)]
    assert "tf_allow_server_hibernation 0" in (tmp_path / "tf2-server/tf/cfg/server.cfg").read_text()


def test_tf2_controller_help_does_not_require_checkout_python_path(tmp_path):
    script = Path(verify_tf2_binary.__file__).resolve()
    env = verify_binary.clean_environment(tmp_path)
    result = subprocess.run([verify_binary.sys.executable, str(script), "--help"], cwd=tmp_path,
                            env=env, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert "--setup-timeout" in result.stdout


def test_tf2_controller_rejects_non_x64_artifact_before_any_cli_operation(tmp_path, monkeypatch):
    artifact = tmp_path / "alphagsm-linux-ARM64"
    header = bytearray(64)
    header[:6] = b"\x7fELF\x02\x01"
    struct.pack_into("<H", header, 18, 183)
    artifact.write_bytes(header)
    work = tmp_path / "acceptance"
    monkeypatch.setattr(verify_tf2_binary.sys, "platform", "linux")
    monkeypatch.setattr(verify_tf2_binary.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(verify_tf2_binary.shutil, "which", lambda command: "/usr/bin/screen")
    monkeypatch.setattr(verify_binary.BinaryRunner, "run", lambda *args, **kwargs: pytest.fail("Non-native artifact must not run"))
    monkeypatch.setattr(verify_tf2_binary.sys, "argv", ["verify_tf2_binary.py", str(artifact), "--work-dir", str(work)])
    with pytest.raises(ValueError, match="Expected X64"):
        verify_tf2_binary.main()
    report = json.loads((work / "evidence/acceptance.json").read_text())
    assert report["result"] == "failed" and report["stage"] == "binary-identity"
    assert report["runtime"] == "process" and report["backend"] == "screen"
    assert report["lifecycle"] is None
