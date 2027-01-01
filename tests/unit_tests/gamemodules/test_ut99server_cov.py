"""Full coverage tests for ut99server."""

import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from tests.unit_tests.gamemodules.helpers import DummyServer

sys.modules.pop('gamemodules.ut99server', None)
with patch.dict('sys.modules', {'downloader': MagicMock(), 'screen': MagicMock(), 'utils.archive_install': MagicMock(), 'utils.backups': MagicMock(), 'utils.backups.backups': MagicMock()}):
    import gamemodules.ut99server as mod
    from server import ServerError
    mod.runtime_module.send_to_server = MagicMock()


@pytest.fixture(autouse=True)
def fresh_downloader(monkeypatch):
    """Give each test its own explicit downloader attributes."""
    monkeypatch.setattr(mod, "downloader", SimpleNamespace(getpath=MagicMock()))


def test_configure_basic(tmp_path):
    server = DummyServer()
    mod.configure(server, ask=False, port=7777, dir=str(tmp_path), url="https://example.com/test.zip", download_name="test.zip")
    assert server.data['port'] == 7777

def test_configure_ask_defaults(tmp_path, monkeypatch):
    monkeypatch.setattr("builtins.input", lambda prompt: "")
    server = DummyServer()
    server.data["port"] = 7777
    server.data["dir"] = str(tmp_path) + "/"
    server.data["url"] = "https://example.com/test.zip"
    server.data["download_name"] = "test.zip"
    server.data["configfile"] = "test"
    server.data["download_mode"] = "test"
    server.data["gametype"] = "test"
    server.data["maxplayers"] = 27015
    server.data["startmap"] = "test"
    mod.configure(server, ask=True)

def test_configure_ask_custom(tmp_path, monkeypatch):
    inputs = iter(["7778", str(tmp_path / 'custom'), "https://example.com/new.tar.gz"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(inputs))
    server = DummyServer()
    server.data["url"] = "https://example.com/test.zip"
    server.data["download_name"] = "test.zip"
    mod.configure(server, ask=True)

def test_install(tmp_path):
    server = DummyServer()
    server.data["dir"] = str(tmp_path) + "/"
    server.data["exe_name"] = "System/ucc-bin"
    server.data["url"] = "https://example.com/test.zip"
    server.data["download_name"] = "test.zip"
    server.data["current_url"] = "test"
    server.data["download_mode"] = "test"
    mod.install(server)

def test_install_installer_requires_7z(tmp_path, monkeypatch):
    server = DummyServer()
    server.data["dir"] = str(tmp_path) + "/"
    server.data["exe_name"] = "System/ucc-bin"
    server.data["url"] = mod.UT99_INSTALLER_URL
    server.data["download_name"] = mod.UT99_INSTALLER_NAME
    server.data["download_mode"] = "installer"

    monkeypatch.setattr(mod.shutil, "which", lambda name: None)

    with pytest.raises(ServerError, match="7z"):
        mod.install(server)

def test_install_installer_accepts_terms_non_interactively(tmp_path, monkeypatch):
    server = DummyServer()
    server.data["dir"] = str(tmp_path) + "/"
    server.data["exe_name"] = "System/ucc-bin"
    server.data["url"] = mod.UT99_INSTALLER_URL
    server.data["download_name"] = mod.UT99_INSTALLER_NAME
    server.data["download_mode"] = "installer"

    installer_root = tmp_path / "downloads"
    installer_root.mkdir()
    installer_path = installer_root / mod.UT99_INSTALLER_NAME
    installer_path.write_text("#!/bin/sh\n")

    monkeypatch.setattr(mod.shutil, "which", lambda name: "/usr/bin/7z")
    monkeypatch.setattr(mod.downloader, "getpath", lambda *_args: str(installer_root))
    monkeypatch.setattr(mod.os, "chmod", lambda *_args, **_kwargs: None)
    monkeypatch.setenv("ALPHAGSM_GITHUB_TOKEN", "ci-token")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)

    calls = []
    monkeypatch.setattr(mod.sp, "Popen", _fake_popen_factory(calls, ["ok"]))

    mod.install(server)

    assert calls, "Expected installer subprocess to run"
    process = calls[0]
    assert process.inputs == ["y\n"]
    assert process.kwargs["text"] is True
    assert process.kwargs["stdin"] == mod.sp.PIPE
    assert process.kwargs["start_new_session"] is True
    assert process.kwargs["env"]["GITHUB_TOKEN"] == "ci-token"
    assert process.timeouts == [mod.UT99_INSTALLER_TIMEOUT_SECONDS]

def test_install_installer_updates_exe_name_to_installed_binary(tmp_path, monkeypatch):
    server = DummyServer()
    server.data["dir"] = str(tmp_path) + "/"
    server.data["exe_name"] = "System/ucc-bin"
    server.data["configfile"] = "System/UnrealTournament.ini"
    server.data["url"] = mod.UT99_INSTALLER_URL
    server.data["download_name"] = mod.UT99_INSTALLER_NAME
    server.data["download_mode"] = "installer"

    installer_root = tmp_path / "downloads"
    installer_root.mkdir()
    installer_path = installer_root / mod.UT99_INSTALLER_NAME
    installer_path.write_text("#!/bin/sh\n")

    monkeypatch.setattr(mod.shutil, "which", lambda name: "/usr/bin/7z")
    monkeypatch.setattr(mod.downloader, "getpath", lambda *_args: str(installer_root))
    monkeypatch.setattr(mod.os, "chmod", lambda *_args, **_kwargs: None)

    def _install_files():
        installed = tmp_path / "System64" / "ucc-bin-amd64"
        installed.parent.mkdir(parents=True, exist_ok=True)
        installed.write_text("")
        (tmp_path / "System64" / "UnrealTournament.ini").write_text("")

    monkeypatch.setattr(mod.sp, "Popen", _fake_popen_factory([], ["ok"], on_success=_install_files))

    mod.install(server)

    assert server.data["exe_name"] == "System64/ucc-bin-amd64"
    assert server.data["configfile"] == "System64/UnrealTournament.ini"


def _fake_popen_factory(calls, outcomes, on_success=None):
    """Build a Popen stand-in whose runs follow outcomes: ok, fail or hang."""

    class _FakePopen:
        def __init__(self, argv, **kwargs):
            self.argv, self.kwargs = argv, kwargs
            self.pid = 4000 + len(calls)
            self.outcome = outcomes[len(calls)]
            self.inputs, self.timeouts, self.returncode, self.killed = [], [], None, False
            calls.append(self)

        def communicate(self, input=None, timeout=None):
            self.inputs.append(input)
            self.timeouts.append(timeout)
            if self.outcome == "hang":
                raise mod.sp.TimeoutExpired(self.argv, timeout)
            self.returncode = 0 if self.outcome == "ok" else 2
            if self.outcome == "ok" and on_success:
                on_success()
            return None, None

        def kill(self):
            self.killed = True

        def wait(self, timeout=None):
            self.returncode = -9 if self.returncode is None else self.returncode
            return self.returncode

    return _FakePopen


def _installer_server(tmp_path, monkeypatch):
    server = DummyServer()
    server.data["dir"] = str(tmp_path) + "/"
    server.data["exe_name"] = "System/ucc-bin"
    server.data["url"] = mod.UT99_INSTALLER_URL
    server.data["download_name"] = mod.UT99_INSTALLER_NAME
    server.data["download_mode"] = "installer"
    installer_root = tmp_path / "downloads"
    installer_root.mkdir()
    (installer_root / mod.UT99_INSTALLER_NAME).write_text("#!/bin/sh\n")
    monkeypatch.setattr(mod.shutil, "which", lambda name: "/usr/bin/7z")
    monkeypatch.setattr(mod.downloader, "getpath", lambda *_args: str(installer_root))
    monkeypatch.setattr(mod.os, "chmod", lambda *_args, **_kwargs: None)
    return server


def test_install_installer_kills_a_stalled_process_group_and_retries(tmp_path, monkeypatch):
    server = _installer_server(tmp_path, monkeypatch)
    calls, killed = [], []
    monkeypatch.setattr(mod.sp, "Popen", _fake_popen_factory(calls, ["hang", "ok"]))
    monkeypatch.setattr(mod, "_kill_installer_session", killed.append)

    mod.install(server)

    assert len(calls) == 2
    assert killed == [calls[0]]
    assert server.data["current_url"] == mod.UT99_INSTALLER_URL


def test_install_installer_reports_repeated_stalls_without_recording_an_install(tmp_path, monkeypatch):
    server = _installer_server(tmp_path, monkeypatch)
    calls, killed = [], []
    monkeypatch.setattr(mod.sp, "Popen", _fake_popen_factory(calls, ["hang"] * mod.UT99_INSTALLER_ATTEMPTS))
    monkeypatch.setattr(mod, "_kill_installer_session", killed.append)

    with pytest.raises(ServerError, match="did not finish"):
        mod.install(server)

    assert len(calls) == mod.UT99_INSTALLER_ATTEMPTS
    assert killed == calls
    assert "current_url" not in server.data


def test_install_installer_failure_is_not_retried(tmp_path, monkeypatch):
    server = _installer_server(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(mod.sp, "Popen", _fake_popen_factory(calls, ["fail", "ok"]))

    with pytest.raises(mod.sp.CalledProcessError):
        mod.install(server)

    assert len(calls) == 1


@pytest.mark.skipif(not hasattr(mod.os, "getsid"), reason="POSIX sessions only")
def test_installer_session_kill_returns_once_only_unreaped_processes_remain():
    """A killed installer stays a zombie until it is reaped; it must not hold the kill loop open."""
    import time

    process = mod.sp.Popen(["sleep", "100"], start_new_session=True)
    started = time.monotonic()
    mod._kill_installer_session(process)
    assert process.returncode is not None
    assert time.monotonic() - started < 2


def test_installer_timeout_kills_step_process_groups_left_in_its_session(tmp_path, monkeypatch):
    """OldUnreal runs steps under set -m, so a stalled helper is in another group of the session."""
    import time

    pid_file = tmp_path / "helper.pid"
    script = tmp_path / "installer.sh"
    script.write_text(
        "#!/bin/bash\nset -m\nsleep 1000 &\necho $! > '%s'\nset +m\nwait\n" % pid_file
    )
    script.chmod(0o755)
    monkeypatch.setattr(mod, "UT99_INSTALLER_TIMEOUT_SECONDS", 2)
    monkeypatch.setattr(mod, "UT99_INSTALLER_ATTEMPTS", 1)

    with pytest.raises(ServerError, match="did not finish"):
        mod._run_ut99_installer([str(script)], dict(mod.os.environ))

    helper = int(pid_file.read_text())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            mod.os.kill(helper, 0)
        except ProcessLookupError:
            break
        with open("/proc/%d/stat" % helper) if mod.os.path.isdir("/proc") else open(mod.os.devnull) as stat_file:
            if ") Z " in stat_file.read():
                break
        time.sleep(0.1)
    else:
        mod.os.kill(helper, mod.signal.SIGKILL)
        pytest.fail("stalled installer helper survived the timeout")


def test_installer_is_killed_when_setup_is_interrupted(tmp_path, monkeypatch):
    server = _installer_server(tmp_path, monkeypatch)
    calls, killed = [], []

    class _Interrupted(_fake_popen_factory(calls, ["ok"])):
        def communicate(self, input=None, timeout=None):
            raise KeyboardInterrupt

    monkeypatch.setattr(mod.sp, "Popen", _Interrupted)
    monkeypatch.setattr(mod, "_kill_installer_session", killed.append)

    with pytest.raises(KeyboardInterrupt):
        mod.install(server)

    assert killed == calls


def test_get_runtime_requirements_declares_7z_host_dependency_for_installer(tmp_path):
    server = DummyServer()
    server.data.update(
        {
            "dir": str(tmp_path) + "/",
            "port": 7777,
            "download_mode": "installer",
            "exe_name": "System/ucc-bin",
        }
    )

    requirements = mod.get_runtime_requirements(server)
    dependency = requirements["host_dependencies"][0]

    assert dependency["id"] == "7z"
    assert dependency["display_name"] == "7z-compatible extractor"
    assert dependency["command"] == (
        {"label": "7zz", "command": "7zz"},
        {"label": "7z", "command": "7z"},
    )
    assert "p7zip-full" in dependency["install_hints"]["linux"]


def test_get_start_command(tmp_path):
    server = DummyServer()
    server.data["dir"] = str(tmp_path) + "/"
    server.data["exe_name"] = "System/ucc-bin"
    exe_path = tmp_path / "System/ucc-bin"
    exe_path.parent.mkdir(parents=True, exist_ok=True)
    exe_path.write_text("")
    server.data["configfile"] = "test"
    server.data["gametype"] = "test"
    server.data["maxplayers"] = 27015
    server.data["port"] = 27015
    server.data["startmap"] = "test"
    cmd, cwd = mod.get_start_command(server)
    assert isinstance(cmd, list)

def test_get_start_command_missing_exe(tmp_path):
    server = DummyServer()
    server.data["dir"] = str(tmp_path) + "/"
    server.data["exe_name"] = "nonexistent"
    server.data["configfile"] = "test"
    server.data["gametype"] = "test"
    server.data["maxplayers"] = 27015
    server.data["port"] = 27015
    server.data["startmap"] = "test"
    with pytest.raises(ServerError):
        mod.get_start_command(server)

def test_get_container_spec_does_not_require_installed_executable(tmp_path):
    server = DummyServer()
    server.data["dir"] = str(tmp_path) + "/"
    server.data["exe_name"] = "System/ucc-bin"
    server.data["configfile"] = "System/UnrealTournament.ini"
    server.data["gametype"] = "Botpack.DeathMatchPlus"
    server.data["maxplayers"] = "16"
    server.data["port"] = 7777
    server.data["startmap"] = "DM-Deck16]["

    spec = mod.get_container_spec(server)

    assert spec["working_dir"] == mod.runtime_module.DEFAULT_CONTAINER_WORKDIR
    assert spec["command"][0] == "./System/ucc-bin"
    assert spec["ports"] == [
        {"host": 7777, "container": 7777, "protocol": "udp"},
        {"host": 7777, "container": 7777, "protocol": "tcp"},
    ]

def test_do_stop():
    server = DummyServer()
    mod.do_stop(server, 0)
    mod.runtime_module.send_to_server.assert_called()

def test_get_query_address_uses_udp_protocol():
    server = DummyServer()
    server.data["port"] = 7777

    assert mod.get_query_address(server) == ("127.0.0.1", 7777, "udp")

def test_get_info_address_uses_udp_protocol():
    server = DummyServer()
    server.data["port"] = 7777

    assert mod.get_info_address(server) == ("127.0.0.1", 7777, "udp")

def test_status():
    server = DummyServer()
    mod.status(server, verbose=True)

def test_message():
    server = DummyServer()
    mod.message(server, "hello")

def test_backup():
    server = DummyServer()
    server.data["dir"] = "/tmp/test/"
    server.data["backup"] = {"profiles": {"default": {"targets": ["saves"]}}, "schedule": [("default", 0, "days")]}
    mod.backup(server)

def test_checkvalue_empty_key():
    server = DummyServer()
    with pytest.raises(ServerError):
        mod.checkvalue(server, ())

def test_checkvalue_unsupported_key():
    server = DummyServer()
    with pytest.raises(ServerError):
        mod.checkvalue(server, ("totally_invalid_key_xyz",), "val")

def test_checkvalue_no_value():
    server = DummyServer()
    with pytest.raises(ServerError):
        mod.checkvalue(server, ("port",))

def test_checkvalue_port():
    server = DummyServer()
    result = mod.checkvalue(server, ("port",), "12345")
    assert result == 12345

def test_checkvalue_url():
    server = DummyServer()
    result = mod.checkvalue(server, ("url",), "/test/value")
    assert result == "/test/value"

def test_checkvalue_download_name():
    server = DummyServer()
    result = mod.checkvalue(server, ("download_name",), "/test/value")
    assert result == "/test/value"

def test_checkvalue_exe_name():
    server = DummyServer()
    result = mod.checkvalue(server, ("exe_name",), "/test/value")
    assert result == "/test/value"

def test_checkvalue_dir():
    server = DummyServer()
    result = mod.checkvalue(server, ("dir",), "/test/value")
    assert result == "/test/value"

def test_checkvalue_startmap():
    server = DummyServer()
    result = mod.checkvalue(server, ("startmap",), "/test/value")
    assert result == "/test/value"

def test_checkvalue_gametype():
    server = DummyServer()
    result = mod.checkvalue(server, ("gametype",), "/test/value")
    assert result == "/test/value"

def test_checkvalue_maxplayers():
    server = DummyServer()
    result = mod.checkvalue(server, ("maxplayers",), "/test/value")
    assert result == "/test/value"

def test_checkvalue_configfile():
    server = DummyServer()
    result = mod.checkvalue(server, ("configfile",), "/test/value")
    assert result == "/test/value"

def test_checkvalue_download_mode():
    server = DummyServer()
    result = mod.checkvalue(server, ("download_mode",), "/test/value")
    assert result == "/test/value"

def test_checkvalue_backup():
    server = DummyServer()
    server.data["backup"] = {"profiles": {"default": {"targets": ["saves"]}}, "schedule": [("default", 0, "days")]}
    mod.checkvalue(server, ("backup", "profiles", "default", "targets"), "newsave")
