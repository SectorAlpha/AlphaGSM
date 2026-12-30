"""Job Object ownership before a suspended Windows child can create descendants."""

import importlib
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


def test_windows_job_assigns_before_resuming_and_closes(monkeypatch):
    module = importlib.import_module("screen.windows_job")
    calls = []
    kernel = Mock()
    kernel.CreateJobObjectW.return_value = 11
    kernel.SetInformationJobObject.return_value = True
    kernel.OpenProcess.return_value = 22
    kernel.AssignProcessToJobObject.side_effect = lambda *_args: calls.append("assign") or True
    monkeypatch.setattr(module, "_kernel32", lambda: kernel)
    monkeypatch.setattr(module, "_resume_suspended_process", lambda *_args: calls.append("resume"))
    job = module.WindowsJob()
    limits = kernel.SetInformationJobObject.call_args.args[2]._obj
    assert limits.BasicLimitInformation.LimitFlags == 0x2000
    job.attach_and_resume(Mock(pid=123))
    assert calls == ["assign", "resume"]
    job.terminate()
    kernel.TerminateJobObject.assert_called_once_with(11, 1)
    job.close()
    job.close()
    assert kernel.CloseHandle.call_count == 2  # process handle and job handle


def test_windows_job_assignment_failure_never_resumes(monkeypatch):
    module = importlib.import_module("screen.windows_job")
    kernel = Mock()
    kernel.CreateJobObjectW.return_value = 11
    kernel.SetInformationJobObject.return_value = True
    kernel.OpenProcess.return_value = 22
    kernel.AssignProcessToJobObject.return_value = False
    resume = Mock()
    monkeypatch.setattr(module, "_kernel32", lambda: kernel)
    monkeypatch.setattr(module, "_resume_suspended_process", resume)
    monkeypatch.setattr(module.ctypes, "get_last_error", lambda: 5, raising=False)
    job = module.WindowsJob()
    try:
        with pytest.raises(OSError, match="assign"):
            job.attach_and_resume(Mock(pid=123))
        resume.assert_not_called()
    finally:
        job.close()


@pytest.mark.parametrize("wait_result", [0, 258, 0xFFFFFFFF])
def test_supervisor_exit_wait_is_bounded_and_never_terminates_pid(monkeypatch, wait_result):
    module = importlib.import_module("screen.windows_job")
    kernel = Mock()
    kernel.OpenProcess.return_value = 22
    kernel.WaitForSingleObject.return_value = wait_result
    monkeypatch.setattr(module, "_kernel32", lambda: kernel)
    monkeypatch.setattr(module.ctypes, "get_last_error", lambda: 5, raising=False)
    if wait_result == 0:
        module.wait_for_process_exit(4321, 5)
    else:
        with pytest.raises(OSError, match="supervisor"):
            module.wait_for_process_exit(4321, 5)
    # SYNCHRONIZE only: a reused PID can at most time out, never be terminated.
    kernel.OpenProcess.assert_called_once_with(0x00100000, False, 4321)
    kernel.WaitForSingleObject.assert_called_once_with(22, 5000)
    kernel.CloseHandle.assert_called_once_with(22)
    kernel.TerminateJobObject.assert_not_called()


@pytest.mark.parametrize("error", [87, 5])
def test_supervisor_exit_wait_handles_exited_or_inaccessible_process(monkeypatch, error):
    module = importlib.import_module("screen.windows_job")
    kernel = Mock()
    kernel.OpenProcess.return_value = None
    monkeypatch.setattr(module, "_kernel32", lambda: kernel)
    monkeypatch.setattr(module.ctypes, "get_last_error", lambda: error, raising=False)
    if error == 87:
        module.wait_for_process_exit(4321, 5)
    else:
        with pytest.raises(OSError, match="supervisor"):
            module.wait_for_process_exit(4321, 5)
    kernel.WaitForSingleObject.assert_not_called()
    kernel.TerminateJobObject.assert_not_called()


@pytest.mark.parametrize("pid", [0, -1, True, "4321"])
def test_supervisor_exit_wait_rejects_invalid_pid_without_opening_process(monkeypatch, pid):
    module = importlib.import_module("screen.windows_job")
    kernel = Mock()
    monkeypatch.setattr(module, "_kernel32", lambda: kernel)
    with pytest.raises(ValueError, match="supervisor PID"):
        module.wait_for_process_exit(pid, 5)
    kernel.OpenProcess.assert_not_called()


@pytest.mark.native_windows
@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows inherited log handle semantics")
def test_native_supervisor_wait_releases_inherited_log(tmp_path, monkeypatch):
    module = importlib.import_module("screen.windows_job")
    log = tmp_path / "server.log"
    rotated = tmp_path / "server.log.0"
    with log.open("w", encoding="utf-8") as output:
        process = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.buffer.read(1); print('finished', flush=True)"],
            stdin=subprocess.PIPE, stdout=output, stderr=output,
        )
    kernel = module._kernel32()
    waits = []

    def release_and_wait(handle, milliseconds):
        waits.append(milliseconds)
        # The worker cannot exit before the native wait path is reached.
        process.stdin.write(b"x")
        process.stdin.flush()
        process.stdin.close()
        return kernel.WaitForSingleObject(handle, milliseconds)

    monkeypatch.setattr(module, "_kernel32", lambda: SimpleNamespace(
        OpenProcess=kernel.OpenProcess, CloseHandle=kernel.CloseHandle,
        WaitForSingleObject=release_and_wait,
    ))
    try:
        with pytest.raises(PermissionError):
            log.rename(rotated)
        module.wait_for_process_exit(process.pid, 5)
        assert waits == [5000]
        log.rename(rotated)
        assert rotated.read_text(encoding="utf-8").strip() == "finished"
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)
        if not process.stdin.closed:
            process.stdin.close()
