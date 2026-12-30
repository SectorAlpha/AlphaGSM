"""Blackwake must prepare native files before exposing its game service."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from gamemodules.blackwakeserver import bootstrap
from server import ServerError


@pytest.fixture
def fresh(tmp_path):
    (tmp_path / "BlackwakeServer.exe").touch()
    (tmp_path / "BlackwakeServer_Data").mkdir()
    (tmp_path / "Blackwake.cfg").write_bytes(b"operator graphics settings")
    return SimpleNamespace(name="first", data={"dir": str(tmp_path), "exe_name": "BlackwakeServer.exe"})


def generated(_server, _install, stage):
    (stage / "Server.cfg").write_text("serverName=my server\nport=25001\nsport=27015\npassword=\nfriendlyFire=1\n")
    for name, data in (("Admin.txt", b""), ("Mod.txt", b""), ("ServerAnnouncements.txt", b"announcements"),
                       ("ServerMessage.txt", b"welcome\r\n")):
        (stage / name).write_bytes(data)


def test_private_generation_publishes_managed_config_last_and_preserves_operator_files(fresh, monkeypatch):
    root = Path(fresh.data["dir"])
    (root / "Admin.txt").write_bytes(b"keep operator data\r\n")
    monkeypatch.setattr(bootstrap, "generate_docker_files", generated)
    monkeypatch.setattr(bootstrap.runtime, "resolve_runtime_metadata", lambda _: {"runtime": "docker"})
    bootstrap.ensure_native_config(fresh, {"serverName": "My server", "port": 21456, "password": "private"})
    assert (root / "Server.cfg").read_text().splitlines() == [
        "serverName=My server", "port=21456", "sport=27015", "password=private", "friendlyFire=1"]
    assert (root / "Server.cfg").stat().st_mode & 0o077 == 0
    assert (root / "Admin.txt").read_bytes() == b"keep operator data\r\n"
    assert (root / "Blackwake.cfg").read_bytes() == b"operator graphics settings"
    assert (root / "ServerMessage.txt").read_bytes() == b"welcome\r\n"
    monkeypatch.setattr(bootstrap, "generate_docker_files", lambda *_: pytest.fail("regenerated existing config"))
    bootstrap.ensure_native_config(fresh, {"serverName": "Updated"})
    assert "serverName=Updated" in (root / "Server.cfg").read_text()


def test_incomplete_generation_is_retryable_without_publishing_partial_state(fresh, monkeypatch):
    root = Path(fresh.data["dir"])
    monkeypatch.setattr(bootstrap.runtime, "resolve_runtime_metadata", lambda _: {"runtime": "docker"})
    monkeypatch.setattr(bootstrap, "generate_docker_files", lambda _s, _i, stage: (stage / "Server.cfg").touch())
    with pytest.raises(ServerError):
        bootstrap.ensure_native_config(fresh, {"port": 19000})
    assert not (root / "Server.cfg").exists() and not (root / "Admin.txt").exists()
    monkeypatch.setattr(bootstrap, "generate_docker_files", generated)
    bootstrap.ensure_native_config(fresh, {"port": 19000})
    assert (root / "Server.cfg").is_file()


def test_generator_uses_selected_image_read_only_inputs_and_no_published_ports(fresh, monkeypatch, tmp_path):
    install = Path(fresh.data["dir"])
    (install / "steam_api.dll").touch()
    (install / "operator_extension.dll").touch()
    (install / "saves").mkdir()
    (install / ".alphagsm-wineprefix").mkdir()
    (install / "backups.zip").touch()
    spec = {"working_dir": "/srv/server", "mounts": [{"source": "/host/install", "target": "/srv/server"}],
            "image": "custom-wine:managed", "command": ["./BlackwakeServer.exe", "-batchmode", "-nographics"],
            "env": {"ALPHAGSM_XVFB": "1", "OPENSSL_ia32cap": ":~0x20000000"}, "user": "1000:1000"}
    monkeypatch.setattr(bootstrap.runtime.ContainerRuntime, "prepare_setup_spec", lambda _self, _server: spec)
    calls = []

    def docker(args, **options):
        calls.append((args, options))
        return "0"

    monkeypatch.setattr(bootstrap, "_docker", docker)
    monkeypatch.setattr(bootstrap.subprocess, "run", lambda args, **_options: calls.append((args, {})))
    bootstrap.generate_docker_files(fresh, install, tmp_path / "stage")
    create = calls[0][0]
    assert create[create.index("--network") + 1] == "none"
    assert create[create.index("--user") + 1] == "1000:1000"
    assert "custom-wine:managed" in create and "-p" not in create and "--publish" not in create
    assert set(arg for flag, arg in zip(create, create[1:]) if flag == "--volume") == {
        "/host/install/BlackwakeServer.exe:/srv/server/BlackwakeServer.exe:ro",
        "/host/install/BlackwakeServer_Data:/srv/server/BlackwakeServer_Data:ro",
        "/host/install/steam_api.dll:/srv/server/steam_api.dll:ro",
    }
    assert "OPENSSL_ia32cap=:~0x20000000" in create
    assert next(options for args, options in calls if args[0] == "wait")["timeout"] == bootstrap.GENERATION_TIMEOUT
    assert calls[-1][0][:4] == ["docker", "rm", "--force", "--volumes"]


def test_process_mode_preserves_prepared_configs_and_never_generates_on_exposed_ports(fresh, monkeypatch):
    root = Path(fresh.data["dir"])
    monkeypatch.setattr(bootstrap.runtime, "resolve_runtime_metadata", lambda _: {"runtime": "process"})
    monkeypatch.setattr(bootstrap, "generate_docker_files", lambda *_: pytest.fail("wrong runtime selected"))
    with pytest.raises(ServerError, match="isolated"):
        bootstrap.ensure_native_config(fresh, {"port": 12234})
    (root / "Server.cfg").write_text("port=11111\nfriendlyFire=1\n")
    bootstrap.ensure_native_config(fresh, {"port": 12234})
    assert (root / "Server.cfg").read_text() == "port=12234\nfriendlyFire=1\n"


def test_existing_config_recovers_missing_companions_without_losing_operator_entries(fresh, monkeypatch):
    root = Path(fresh.data["dir"])
    (root / "Server.cfg").write_text("serverName=old\nprivateVoteSetting=42\n")
    (root / "ServerMessage.txt").write_bytes(b"owned welcome message")
    monkeypatch.setattr(bootstrap.runtime, "resolve_runtime_metadata", lambda _: {"runtime": "docker"})
    monkeypatch.setattr(bootstrap, "generate_docker_files", generated)
    bootstrap.ensure_native_config(fresh, {"serverName": "updated"})
    assert (root / "Server.cfg").read_text() == "serverName=updated\nprivateVoteSetting=42\n"
    assert (root / "ServerMessage.txt").read_bytes() == b"owned welcome message"
    assert (root / "ServerAnnouncements.txt").read_bytes() == b"announcements"


@pytest.mark.parametrize(("entry", "kind"), [("Server.cfg", "link"), ("Server.cfg", "dir"),
                                             ("Admin.txt", "link"), ("Mod.txt", "dir"),
                                             ("Server.cfg.lock", "link"), ("Blackwake.cfg", "link")])
def test_refuses_invalid_native_targets_without_following_links(fresh, monkeypatch, entry, kind):
    root = Path(fresh.data["dir"])
    outside = root.parent / (root.name + "-outside.txt")
    outside.write_bytes(b"untouched")
    path = root / entry
    if path.is_file():
        path.unlink()
    if kind == "dir":
        path.mkdir()
    else:
        path.symlink_to(outside)
    monkeypatch.setattr(bootstrap, "generate_docker_files", lambda *_: pytest.fail("invalid destination"))
    with pytest.raises(ServerError, match="regular"):
        bootstrap.ensure_native_config(fresh, {"port": 12000})
    assert outside.read_bytes() == b"untouched"


def test_racing_companion_symlink_prevents_completion_marker(fresh, monkeypatch):
    root = Path(fresh.data["dir"])
    outside = root / "outside"
    outside.write_bytes(b"sentinel")

    def racing_writer(server, install, stage):
        generated(server, install, stage)
        (install / "ServerMessage.txt").symlink_to(outside)

    monkeypatch.setattr(bootstrap.runtime, "resolve_runtime_metadata", lambda _: {"runtime": "docker"})
    monkeypatch.setattr(bootstrap, "generate_docker_files", racing_writer)
    with pytest.raises(ServerError, match="regular"):
        bootstrap.ensure_native_config(fresh, {"port": 12000})
    assert outside.read_bytes() == b"sentinel" and not (root / "Server.cfg").exists()
