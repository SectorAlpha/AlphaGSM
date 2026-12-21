import gamemodules.chivalryserver as chivalryserver
import gamemodules.exfilserver as exfilserver
import gamemodules.hellletlooseserver as hellletlooseserver
import os


class DummyData(dict):
    def __init__(self):
        super().__init__()
        self.saved = 0

    def save(self):
        self.saved += 1


class DummyServer:
    def __init__(self, name="alpha"):
        self.name = name
        self.data = DummyData()
        self.stop_calls = 0
        self.start_calls = 0

    def stop(self):
        self.stop_calls += 1

    def start(self):
        self.start_calls += 1


def test_exfil_get_start_command_builds_expected_args(tmp_path):
    server = DummyServer("exfil")
    exe = tmp_path / "ExfilServer.sh"
    exe.write_text("")
    server.data.update(
        {
            "dir": str(tmp_path) + "/",
            "exe_name": "ExfilServer.sh",
            "port": 7777,
            "queryport": 27015,
            "maxplayers": 32,
        }
    )

    cmd, cwd = exfilserver.get_start_command(server)

    assert cmd[0] == "./ExfilServer.sh"
    assert "-QueryPort=27015" in cmd
    assert cwd == server.data["dir"]


def test_exfil_docker_uses_a_terminal_for_line_buffered_listener_logs(tmp_path, monkeypatch):
    monkeypatch.setattr(exfilserver.runtime_module, "_running_inside_container", lambda: False)
    monkeypatch.setattr(exfilserver.runtime_module, "_current_container_bind_mounts", lambda: [])
    server = DummyServer("exfil")
    exfilserver.configure(server, False, port=13290, dir=str(tmp_path))
    (tmp_path / "ExfilServer.sh").touch()

    spec = exfilserver.get_container_spec(server)

    assert spec["tty"] is True
    assert spec["stdin_open"] is True
    assert spec["command"] == exfilserver.get_start_command(server)[0]


def test_hellletloose_get_start_command_builds_expected_args(tmp_path, monkeypatch):
    monkeypatch.setattr(hellletlooseserver.proton, "wrap_command", lambda cmd, wineprefix=None, prefer_proton=False: list(cmd))
    server = DummyServer("hll")
    exe = tmp_path / "HLLServer.exe"
    exe.write_text("")
    server.data.update(
        {
            "dir": str(tmp_path) + "/",
            "exe_name": "HLLServer.exe",
            "startmap": "/Game/Maps/hurtgenforest_warfare",
        }
    )

    cmd, cwd = hellletlooseserver.get_start_command(server)

    assert cmd == ["HLLServer.exe", "/Game/Maps/hurtgenforest_warfare", "-log"]
    assert cwd == server.data["dir"]


def test_chivalry_get_start_command_builds_expected_args(tmp_path, monkeypatch):
    server = DummyServer("chiv")
    exe_dir = tmp_path / "Binaries" / "Linux"
    exe_dir.mkdir(parents=True)
    (exe_dir / "lib").mkdir()
    exe = exe_dir / "UDKGameServer-Linux"
    exe.write_text("")
    loader_target = exe_dir / "lib" / "libPhysXLoader.so.1"
    loader_target.write_text("")
    server.data.update(
        {
            "dir": str(tmp_path) + "/",
            "exe_name": "Binaries/Linux/UDKGameServer-Linux",
            "startmap": "AOCTO-Battlegrounds_V3_P",
            "port": 7777,
            "queryport": 27015,
        }
    )
    monkeypatch.setenv("LD_LIBRARY_PATH", "/existing/lib")

    cmd, cwd = chivalryserver.get_start_command(server)

    assert cmd[0] == "env"
    assert cmd[1] == (
        "LD_LIBRARY_PATH=%s:%s:%s:%s:%s:/existing/lib"
        % (
            os.path.join(chivalryserver.steamcmd.STEAMCMD_DIR, "linux32"),
            str(tmp_path),
            str(tmp_path / "linux64"),
            str(tmp_path / "Binaries" / "Linux"),
            str(tmp_path / "Binaries" / "Linux" / "lib"),
        )
    )
    assert cmd[2] == "./UDKGameServer-Linux"
    assert "AOCTO-Battlegrounds_V3_P?Port=7777?QueryPort=27015?steamsockets" in cmd
    assert "-Port=7777" in cmd
    assert "-PeerPort=7778" in cmd
    assert "-QueryPort=27015" in cmd
    assert cwd == str(tmp_path / "Binaries" / "Linux")
    assert os.path.islink(exe_dir / "lib" / "PhysXUpdateLoader.so")
    assert os.readlink(exe_dir / "lib" / "PhysXUpdateLoader.so") == "libPhysXLoader.so.1"


def test_exfil_and_hll_update_downloads_and_optionally_restart(monkeypatch):
    exfil = DummyServer("exfil")
    exfil.data["dir"] = "/srv/exfil/"
    hll = DummyServer("hll")
    hll.data["dir"] = "/srv/hll/"
    calls = []

    monkeypatch.setattr(
        exfilserver.steamcmd,
        "download",
        lambda path, app_id, anon, validate=True, force_windows=False: calls.append((path, app_id, anon, validate)),
    )

    exfilserver.update(exfil, validate=True, restart=True)
    hellletlooseserver.update(hll, validate=False, restart=False)

    assert ("/srv/exfil/", 3093190, True, True) in calls
    assert ("/srv/hll/", 822500, False, False) in calls
    assert exfil.start_calls == 1
