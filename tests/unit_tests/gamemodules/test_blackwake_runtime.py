"""Blackwake's display requirements must survive Docker command unwrapping."""

from importlib import util
from pathlib import Path

import pytest

import utils.proton as proton
from tests.unit_tests.gamemodules.helpers import DummyServer


@pytest.fixture
def blackwake(tmp_path, monkeypatch):
    """Load real hooks independently of the coverage suite's import-time mocks."""
    source = Path(__file__).resolve().parents[3] / "src/gamemodules/blackwakeserver/main.py"
    spec = util.spec_from_file_location("blackwake_runtime_contract", source)
    module = util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "IS_LINUX", True)
    monkeypatch.setattr(proton, "find_wine", lambda: "/usr/bin/wine")
    monkeypatch.setattr(proton, "find_proton", lambda: None)
    server = DummyServer("blackwake-runtime")
    server.data.update({
        "dir": str(tmp_path),
        "exe_name": "BlackwakeServer.exe",
        "port": 34238,
        "queryport": 27016,
        "maxplayers": 54,
        "wineprefix": str(tmp_path / "prefix"),
    })
    (tmp_path / server.data["exe_name"]).write_bytes(b"")
    return module, server


@pytest.mark.parametrize("hook", ["get_runtime_requirements", "get_container_spec"])
@pytest.mark.parametrize("host_has_xvfb", [False, True])
def test_docker_hooks_keep_blackwake_x11_environment(blackwake, monkeypatch, hook, host_has_xvfb):
    """Docker owns Xvfb even when its host has no display/runtime tooling."""
    module, server = blackwake
    monkeypatch.setattr(
        module.shutil, "which",
        lambda name: "/usr/bin/xvfb-run" if name == "xvfb-run" and host_has_xvfb else None,
    )
    if not host_has_xvfb:
        monkeypatch.setattr(proton, "find_wine", lambda: None)
    result = getattr(module, hook)(server)

    assert result["env"].get("ALPHAGSM_XVFB") == "1"
    assert result["env"]["SDL_VIDEODRIVER"] == "x11"
    assert result["env"]["SDL_AUDIODRIVER"] == "dummy"
    # The image entrypoint preserves an explicit empty override; omitting it
    # restores winex11.drv= and disables X11 despite the running Xvfb server.
    assert result["env"]["WINEDLLOVERRIDES"] == ""
    assert result["env"]["OPENSSL_ia32cap"] == ":~0x20000000"
    assert result["env"]["ALPHAGSM_WINEPREFIX"] == "/srv/server/prefix"
    assert result["env"]["ALPHAGSM_PREFER_PROTON"] == "0"
    assert result["ports"] == [
        {"host": port, "container": port, "protocol": protocol}
        for port in (27016, 34238) for protocol in ("udp", "tcp")
    ]
    assert result["mounts"] == [
        {"source": server.data["dir"], "target": "/srv/server", "mode": "rw"},
    ]
    assert "image" not in result  # Keep the shared wine-proton image selection.
    if hook == "get_container_spec":
        assert result["working_dir"] == "/srv/server"
        assert result["command"] == [
            "./BlackwakeServer.exe", "-batchmode", "-nographics", "-port", "34238",
            "-queryport", "27016", "-maxplayers", "54",
        ]
    else:
        assert result["family"] == "wine-proton"
        assert [entry["id"] for entry in result["host_dependencies"]] == [
            "wine-proton", "xvfb-run",
        ]


def test_blackwake_docker_display_does_not_change_shared_headless_defaults(blackwake):
    module, server = blackwake
    module.get_runtime_requirements(server)
    assert proton.HEADLESS_ENV == {"DISPLAY": "", "WINEDLLOVERRIDES": "winex11.drv="}
    generic = proton.get_runtime_requirements(server)
    assert generic["env"]["WINEDLLOVERRIDES"] == "winex11.drv="
    assert generic["env"]["DISPLAY"] == ""
    assert "ALPHAGSM_XVFB" not in generic["env"]
