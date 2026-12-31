"""Windows-style open-reader contention must not interrupt stopped evidence."""

import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

import screen.supervisor as supervisor
from screen.backend import ProcessError
from screen.managed_subprocess import ManagedSubprocessBackend


def test_endpoint_cleanup_retries_temporary_reader_contention(tmp_path, monkeypatch):
    endpoint = tmp_path / "endpoint.json"
    endpoint.write_text("{}", encoding="utf-8")
    original_unlink = Path.unlink
    attempts = []

    def contended_unlink(path, *args, **kwargs):
        if path == endpoint:
            attempts.append(path)
            if len(attempts) < 3:
                raise PermissionError("endpoint is open in a status reader")
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", contended_unlink)
    monkeypatch.setattr(supervisor.time, "sleep", lambda _delay: None)
    supervisor.publish_stopped_state(endpoint)
    assert len(attempts) == 3
    assert not endpoint.exists()
    assert json.loads((tmp_path / "stopped.json").read_text()) == {
        "stopped": True, "supervisor_pid": os.getpid()}


def test_endpoint_cleanup_contention_is_bounded_and_recorded(tmp_path, monkeypatch):
    endpoint = tmp_path / "endpoint.json"
    endpoint.write_text("{}", encoding="utf-8")
    original_unlink = Path.unlink
    delays = []

    def contended_unlink(path, *args, **kwargs):
        if path == endpoint:
            raise PermissionError("endpoint is still open")
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", contended_unlink)
    monkeypatch.setattr(supervisor.time, "sleep", delays.append)
    supervisor.publish_stopped_state(endpoint)
    assert endpoint.exists()
    assert 0 < sum(delays) <= 1
    stopped = json.loads((tmp_path / "stopped.json").read_text())
    assert stopped["stopped"] is True
    assert "endpoint is still open" in stopped["endpoint_cleanup_error"]


@pytest.mark.native_windows
@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows file sharing semantics")
def test_native_windows_endpoint_reader_can_finish_during_cleanup(tmp_path, monkeypatch):
    endpoint = tmp_path / "endpoint.json"
    endpoint.write_text("{}", encoding="utf-8")
    reader = endpoint.open(encoding="utf-8")
    delays = []

    def release_reader(delay):
        delays.append(delay)
        reader.close()

    monkeypatch.setattr(supervisor.time, "sleep", release_reader)
    try:
        supervisor.publish_stopped_state(endpoint)
    finally:
        reader.close()
    assert delays == [0.05]
    assert not endpoint.exists()
    assert json.loads((tmp_path / "stopped.json").read_text()) == {
        "stopped": True, "supervisor_pid": os.getpid()}


def test_restart_waits_for_supervisor_log_handles_before_rotating(tmp_path, monkeypatch):
    import screen.managed_subprocess as managed

    backend = ManagedSubprocessBackend("Test#", str(tmp_path), 2)
    session = backend._session_path("restart")
    session.mkdir()
    (session / "stopped.json").write_text(json.dumps({"stopped": True, "supervisor_pid": 4321}))
    (session / "launcher.json").write_text(json.dumps({"pid": 7654}))
    log = Path(backend.logpath("restart"))
    log.write_text("last game output", encoding="utf-8")
    Path(str(log) + ".0").write_text("previous game output", encoding="utf-8")
    Path(str(log) + ".1").write_text("oldest output", encoding="utf-8")
    waited = []
    rename = os.rename

    def release_supervisor(pid):
        assert session.exists(), "Keep the old session until its log handles are released"
        assert log.read_text(encoding="utf-8") == "last game output"
        waited.append(pid)

    def windows_rename(source, destination):
        if Path(source) == log and not waited:
            raise PermissionError("The old supervisor still holds the log open")
        return rename(source, destination)

    def launch(*_args, **_kwargs):
        assert waited == [7654]
        (session / "endpoint.json").write_text("{}", encoding="utf-8")
        return SimpleNamespace(pid=8765, poll=lambda: None)

    monkeypatch.setattr(backend, "_wait_for_supervisor_exit", release_supervisor, raising=False)
    monkeypatch.setattr(backend, "_request", lambda *_args: {"running": (session / "endpoint.json").exists()})
    monkeypatch.setattr(managed.os, "rename", windows_rename)
    monkeypatch.setattr(managed.subprocess, "Popen", launch)
    backend.start("restart", ["unused"])
    assert waited == [7654]
    assert json.loads((session / "launcher.json").read_text()) == {"pid": 8765}
    assert Path(str(log) + ".0").read_text(encoding="utf-8") == "last game output"
    assert Path(str(log) + ".1").read_text(encoding="utf-8") == "previous game output"
    assert not Path(str(log) + ".2").exists()


@pytest.mark.parametrize("wait_fails", [False, True])
def test_kill_waits_for_supervisor_exit_before_removing_session(tmp_path, monkeypatch, wait_fails):
    backend = ManagedSubprocessBackend("Test#", str(tmp_path), 2)
    session = backend._session_path("stop")
    session.mkdir()
    stopped = session / "stopped.json"
    stopped.write_text(json.dumps({"stopped": True, "supervisor_pid": 4321}))
    requests, waited = [], []

    def wait_for_exit(pid):
        assert stopped.exists(), "Shutdown evidence must survive until process exit"
        waited.append(pid)
        if wait_fails:
            raise ProcessError("Supervisor did not finish shutdown")

    monkeypatch.setattr(backend, "_request", lambda name, action: requests.append((name, action)))
    monkeypatch.setattr(backend, "_wait_for_supervisor_exit", wait_for_exit, raising=False)
    monkeypatch.setattr(backend, "_force_kill_process_group", lambda _pid: pytest.fail("Do not kill an unverified PID"))
    if wait_fails:
        with pytest.raises(ProcessError, match="did not finish shutdown"):
            backend.kill("stop")
        assert stopped.exists()
    else:
        backend.kill("stop")
        assert not session.exists()
    assert requests == [("stop", "kill")]
    assert waited == [4321]


def test_windows_shutdown_timeout_keeps_session_evidence(tmp_path, monkeypatch):
    import screen.managed_subprocess as managed
    import screen.windows_job as windows_job

    backend = ManagedSubprocessBackend("Test#", str(tmp_path), 2)
    session = backend._session_path("timeout")
    session.mkdir()
    stopped = session / "stopped.json"
    stopped.write_text(json.dumps({"stopped": True, "supervisor_pid": 4321}))

    def timeout(pid, seconds):
        assert (pid, seconds) == (4321, 5)
        raise TimeoutError("Server supervisor is still releasing its log")

    monkeypatch.setattr(managed, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(windows_job, "wait_for_process_exit", timeout)
    monkeypatch.setattr(backend, "_request", lambda *_args: None)
    with pytest.raises(ProcessError, match="Supervisor did not finish shutdown"):
        backend.kill("timeout")
    assert stopped.exists()


@pytest.mark.parametrize("supervisor_pid", [None, 4321])
def test_legacy_endpoint_cleanup_uses_available_supervisor_identity(tmp_path, monkeypatch, supervisor_pid):
    backend = ManagedSubprocessBackend("Test#", str(tmp_path), 2)
    session = backend._session_path("old")
    session.mkdir()
    endpoint = {"pid": 1234}
    if supervisor_pid is not None:
        endpoint["supervisor_pid"] = supervisor_pid
    (session / "endpoint.json").write_text(json.dumps(endpoint))
    waited = []
    monkeypatch.setattr(backend, "_is_pid_alive", lambda _pid: False)
    monkeypatch.setattr(backend, "_wait_for_supervisor_exit", waited.append, raising=False)
    backend._remove_stale_session(session)
    assert waited == ([] if supervisor_pid is None else [supervisor_pid])
    assert not session.exists()


def test_live_game_still_prevents_stale_cleanup(tmp_path, monkeypatch):
    backend = ManagedSubprocessBackend("Test#", str(tmp_path), 2)
    session = backend._session_path("live")
    session.mkdir()
    endpoint = session / "endpoint.json"
    endpoint.write_text(json.dumps({"pid": 1234, "supervisor_pid": 4321}))
    monkeypatch.setattr(backend, "_is_pid_alive", lambda _pid: True)
    monkeypatch.setattr(backend, "_wait_for_supervisor_exit", lambda _pid: pytest.fail("A live game must block cleanup"), raising=False)
    with pytest.raises(ProcessError, match="server may still be running"):
        backend._remove_stale_session(session)
    assert endpoint.exists()


def test_old_stopped_evidence_without_supervisor_pid_remains_compatible(tmp_path, monkeypatch):
    backend = ManagedSubprocessBackend("Test#", str(tmp_path), 2)
    session = backend._session_path("old-stopped")
    session.mkdir()
    (session / "stopped.json").write_text('{"stopped": true}')
    monkeypatch.setattr(backend, "_wait_for_supervisor_exit", lambda _pid: pytest.fail("Do not guess an old worker PID"), raising=False)
    backend._remove_stale_session(session)
    assert not session.exists()


def test_relative_windows_executable_uses_game_directory_and_preserves_arguments(monkeypatch):
    import ntpath
    from types import SimpleNamespace

    monkeypatch.setattr(supervisor, "os", SimpleNamespace(name="nt", path=ntpath))
    working = r"C:\My Server"
    arguments = ["-world", "World with spaces.wld"]
    assert supervisor._process_command(["./Windows/TerrariaServer.exe", *arguments], working) == [
        r"C:\My Server\Windows\TerrariaServer.exe", *arguments]
    for command in ("server", r"D:\server.exe", r"D:relative.exe", r"\\server\share\game.exe"):
        assert supervisor._process_command([command, *arguments], working) == [command, *arguments]
