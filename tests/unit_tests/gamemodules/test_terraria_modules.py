import pytest
from server import ServerError
import tarfile

import gamemodules.terraria.common as terraria_common
import gamemodules.terraria.tshock as tshock
import gamemodules.terraria.vanilla as vanilla
import utils.gamemodules.terraria.common as terraria_common_impl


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


def test_resolve_terraria_download_uses_explicit_version():
    version, url = terraria_common.resolve_terraria_download("1.4.5.3")

    assert version == "1.4.5.3"
    assert url.endswith("/terraria-server-1453.zip")


def test_resolve_terraria_download_uses_official_latest_metadata(monkeypatch):
    monkeypatch.setattr(
        terraria_common_impl,
        "_read_json",
        lambda url: ["terraria-server-1456.zip", "terraria-server-1456.zip"],
    )
    monkeypatch.setattr(
        terraria_common_impl,
        "_head_ok",
        lambda url: (_ for _ in ()).throw(AssertionError("metadata should avoid probing")),
    )

    version, url = terraria_common.resolve_terraria_download()

    assert version == "1.4.5.6"
    assert url.endswith("/terraria-server-1456.zip")


def test_resolve_terraria_download_finds_latest_from_homepage(monkeypatch):
    monkeypatch.setattr(
        terraria_common_impl,
        "_read_json",
        lambda url: (_ for _ in ()).throw(OSError("metadata unavailable")),
    )
    monkeypatch.setattr(
        terraria_common_impl,
        "_head_ok",
        lambda url: "1457" not in url,
    )

    version, url = terraria_common.resolve_terraria_download()

    assert version == "1.4.5.6"
    assert url.endswith("/terraria-server-1456.zip")


def test_resolve_tshock_download_picks_zip_asset(monkeypatch):
    monkeypatch.setattr(
        terraria_common_impl,
        "_read_json",
        lambda url: {
            "tag_name": "v5.2.3",
            "assets": [
                {"name": "notes.txt", "browser_download_url": "http://invalid"},
                {
                    "name": "TShock-5.2.3-release.zip",
                    "browser_download_url": "http://example.com/tshock.zip",
                },
            ],
        },
    )

    version, url = terraria_common.resolve_tshock_download()

    assert version == "v5.2.3"
    assert url == "http://example.com/tshock.zip"


def test_tshock_release_metadata_uses_shared_authenticated_reader(monkeypatch):
    observed = []
    payload = {"tag_name": "v6.1.0", "assets": []}
    monkeypatch.setattr(
        terraria_common_impl.github_releases,
        "read_json",
        lambda url: observed.append(url) or payload,
    )

    assert terraria_common_impl._read_json(
        terraria_common_impl.TSHOCK_LATEST_RELEASE_API
    ) == payload
    assert observed == [terraria_common_impl.TSHOCK_LATEST_RELEASE_API]


def test_resolve_tshock_download_prefers_linux_x64_asset(monkeypatch):
    monkeypatch.setattr(
        terraria_common_impl,
        "_read_json",
        lambda url: {
            "tag_name": "v6.1.0",
            "assets": [
                {
                    "name": "TShock-6.1.0-for-Terraria-1.4.5.6-linux-arm-Release.zip",
                    "browser_download_url": "http://example.com/tshock-linux-arm.zip",
                },
                {
                    "name": "TShock-6.1.0-for-Terraria-1.4.5.6-linux-x64-Release.zip",
                    "browser_download_url": "http://example.com/tshock-linux-x64.zip",
                },
            ],
        },
    )

    version, url = terraria_common.resolve_tshock_download()

    assert version == "v6.1.0"
    assert url == "http://example.com/tshock-linux-x64.zip"


def test_terraria_vanilla_configure_sets_defaults(tmp_path, monkeypatch):
    server = DummyServer("terra")
    monkeypatch.setattr(
        vanilla, "resolve_terraria_download", lambda version=None: ("1.4.5.6", "http://example.com/terraria.zip")
    )

    args, kwargs = vanilla.configure(server, ask=False, port=7777, dir=str(tmp_path))

    assert args == ()
    assert kwargs == {}
    assert server.data["port"] == 7777
    assert server.data["url"] == "http://example.com/terraria.zip"
    assert server.data["backupfiles"] == ["Worlds", "serverconfig.txt", "banlist.txt"]
    assert server.data["world"] == "terra.wld"
    assert server.data["exe_name"] == "Linux/TerrariaServer.bin.x86_64"


def test_tshock_configure_sets_native_defaults(tmp_path, monkeypatch):
    server = DummyServer("shock")
    monkeypatch.setattr(
        tshock, "resolve_tshock_download", lambda version=None: ("v5.2.3", "http://example.com/tshock.zip")
    )

    tshock.configure(server, ask=False, port=7778, dir=str(tmp_path))

    assert server.data["port"] == 7778
    assert server.data["url"] == "http://example.com/tshock.zip"
    assert server.data["exe_name"] == "TShock.Server"
    assert server.data["dotnetpath"] == "dotnet"
    assert server.data["backupfiles"] == ["Worlds", "serverconfig.txt", "tshock"]
    assert server.data["mods"]["desired"]["url"] == []


def test_terraria_install_archive_copies_downloaded_tree(tmp_path, monkeypatch):
    server = DummyServer("terra")
    server.data.update(
        {
            "dir": str(tmp_path / "server"),
            "exe_name": "Linux/TerrariaServer.bin.x86_64",
            "url": "http://example.com/terraria.zip",
            "download_name": "terraria-server.zip",
        }
    )
    download_root = tmp_path / "download"
    extracted_root = download_root / "1400"
    executable = extracted_root / "Linux" / "TerrariaServer.bin.x86_64"
    executable.parent.mkdir(parents=True)
    executable.write_text("")
    monkeypatch.setattr(terraria_common.downloader, "getpath", lambda module, args: str(download_root))

    terraria_common.install_archive(server)

    assert (tmp_path / "server" / "Linux" / "TerrariaServer.bin.x86_64").exists()
    assert server.data["current_url"] == "http://example.com/terraria.zip"


def test_tshock_install_archive_unpacks_nested_tarball(tmp_path, monkeypatch):
    server = DummyServer("shock")
    server.data.update(
        {
            "dir": str(tmp_path / "server"),
            "exe_name": "TShock.Server",
            "url": "http://example.com/tshock.zip",
            "download_name": "tshock.zip",
        }
    )
    download_root = tmp_path / "download"
    extracted_root = download_root / "release"
    extracted_root.mkdir(parents=True)
    (extracted_root / "tshock.zip").write_text("")
    payload_root = tmp_path / "payload"
    payload_root.mkdir()
    executable = payload_root / "TShock.Server"
    executable.write_text("")
    executable.chmod(0o755)
    (payload_root / "ServerPlugins").mkdir()
    (payload_root / "ServerPlugins" / "TShockAPI.dll").write_text("")
    tar_path = extracted_root / "TShock-Beta-linux-x64-Release.tar"
    with tarfile.open(tar_path, "w") as archive:
        archive.add(payload_root / "TShock.Server", arcname="TShock.Server")
        archive.add(payload_root / "ServerPlugins", arcname="ServerPlugins")
    monkeypatch.setattr(terraria_common.downloader, "getpath", lambda module, args: str(download_root))

    terraria_common.install_archive(server)

    assert (tmp_path / "server" / "TShock.Server").exists()
    assert (tmp_path / "server" / "ServerPlugins" / "TShockAPI.dll").exists()
    assert server.data["current_url"] == "http://example.com/tshock.zip"


def test_terraria_vanilla_start_command_autocreates_missing_world(tmp_path):
    server = DummyServer("terra")
    exe_path = tmp_path / "Linux" / "TerrariaServer.bin.x86_64"
    exe_path.parent.mkdir(parents=True)
    exe_path.write_text("")
    server.data.update(
        {
            "dir": str(tmp_path),
            "exe_name": "Linux/TerrariaServer.bin.x86_64",
            "port": 7777,
            "maxplayers": "8",
            "worldname": "terra",
            "world": "terra.wld",
            "worldsize": "2",
        }
    )

    cmd, cwd = vanilla.get_start_command(server, autocreate=True)

    assert cmd[0] == "./Linux/TerrariaServer.bin.x86_64"
    assert "-autocreate" in cmd
    assert "2" in cmd
    assert cwd == str(tmp_path)


def test_terraria_vanilla_start_command_maps_paths_through_docker_mounts(tmp_path):
    server = DummyServer("terra")
    exe_path = tmp_path / "Linux" / "TerrariaServer.bin.x86_64"
    exe_path.parent.mkdir(parents=True)
    exe_path.write_text("")
    server.data.update(
        {
            "dir": str(tmp_path),
            "exe_name": "Linux/TerrariaServer.bin.x86_64",
            "port": 7777,
            "maxplayers": "8",
            "worldname": "terra",
            "world": "terra.wld",
            "worldsize": "2",
            "runtime": "docker",
        }
    )

    spec = vanilla.get_container_spec(server, autocreate=True)
    cmd = spec["command"]

    assert cmd == [
        "./Linux/TerrariaServer.bin.x86_64",
        "-noupnp",
        "-port",
        "7777",
        "-maxplayers",
        "8",
        "-worldpath",
        "/srv/server/Worlds",
        "-autocreate",
        "2",
        "-world",
        "/srv/server/Worlds/terra.wld",
        "-worldname",
        "terra",
    ]
    assert spec["working_dir"] == "/srv/server"


def test_tshock_start_command_uses_native_binary(tmp_path):
    server = DummyServer("shock")
    binary_path = tmp_path / "TShock.Server"
    binary_path.write_text("")
    server.data.update(
        {
            "dir": str(tmp_path),
            "exe_name": "TShock.Server",
            "port": 7777,
        }
    )

    cmd, cwd = tshock.get_start_command(server)

    assert cmd[:3] == ["./TShock.Server", "-port", "7777"]
    assert "-world" not in cmd
    assert cwd == str(tmp_path)


def test_tshock_start_command_uses_dotnet_for_legacy_dll(tmp_path):
    server = DummyServer("shock")
    dll_path = tmp_path / "TShock.Server.dll"
    dll_path.write_text("")
    server.data.update(
        {
            "dir": str(tmp_path),
            "exe_name": "TShock.Server.dll",
            "dotnetpath": "/usr/bin/dotnet",
            "port": 7777,
        }
    )

    cmd, cwd = tshock.get_start_command(server)

    assert cmd[:4] == ["/usr/bin/dotnet", "TShock.Server.dll", "-port", "7777"]
    assert "-world" not in cmd
    assert cwd == str(tmp_path)


def test_terraria_vanilla_runtime_wrappers_use_steamcmd_linux_family(tmp_path):
    server = DummyServer("terra")
    exe_path = tmp_path / "Linux" / "TerrariaServer.bin.x86_64"
    exe_path.parent.mkdir()
    exe_path.write_text("")
    server.data.update(
        {
            "dir": str(tmp_path),
            "exe_name": "Linux/TerrariaServer.bin.x86_64",
            "port": 7777,
            "maxplayers": "8",
            "worldname": "terra",
            "world": "terra.wld",
            "worldsize": "2",
        }
    )

    requirements = vanilla.get_runtime_requirements(server)
    spec = vanilla.get_container_spec(server)

    assert requirements["engine"] == "docker"
    assert requirements["family"] == "steamcmd-linux"
    assert requirements["ports"] == [
        {"host": 7777, "container": 7777, "protocol": "udp"},
        {"host": 7777, "container": 7777, "protocol": "tcp"},
    ]
    assert spec["working_dir"] == "/srv/server"
    assert spec["command"][0] == "./Linux/TerrariaServer.bin.x86_64"


def test_vanilla_query_uses_terraria_handshake(monkeypatch):
    server = DummyServer("terraria")
    server.data["port"] = 7777
    monkeypatch.setattr(
        vanilla.runtime_module,
        "resolve_query_host",
        lambda _server: "172.18.0.9",
    )

    assert vanilla.get_query_address(server) == (
        "172.18.0.9",
        7777,
        "terraria",
    )
    assert vanilla.get_info_address(server) == (
        "172.18.0.9",
        7777,
        "terraria",
    )


def test_tshock_runtime_wrappers_use_steamcmd_linux_family(tmp_path):
    server = DummyServer("shock")
    binary_path = tmp_path / "TShock.Server"
    binary_path.write_text("")
    server.data.update(
        {
            "dir": str(tmp_path),
            "exe_name": "TShock.Server",
            "port": 7778,
        }
    )

    requirements = tshock.get_runtime_requirements(server)
    spec = tshock.get_container_spec(server)

    assert requirements["engine"] == "docker"
    assert requirements["family"] == "steamcmd-linux"
    assert requirements["ports"] == [
        {"host": 7778, "container": 7778, "protocol": "udp"},
        {"host": 7778, "container": 7778, "protocol": "tcp"},
    ]
    assert spec["working_dir"] == "/srv/server"
    assert requirements["host_dependencies"] == (
        {"id": "dotnet", "display_name": ".NET", "command_key": "dotnetpath", "command": "dotnet"},
    )
    assert spec["command"][:3] == ["./TShock.Server", "-port", "7778"]
    assert "-world" not in spec["command"]


def test_tshock_runtime_wrappers_keep_dotnet_dependency_for_legacy_dll(tmp_path):
    server = DummyServer("shock")
    dll_path = tmp_path / "TShock.Server.dll"
    dll_path.write_text("")
    server.data.update(
        {
            "dir": str(tmp_path),
            "exe_name": "TShock.Server.dll",
            "dotnetpath": "/usr/bin/dotnet",
            "port": 7778,
        }
    )

    requirements = tshock.get_runtime_requirements(server)
    spec = tshock.get_container_spec(server)

    assert requirements["host_dependencies"] == (
        {"id": "dotnet", "display_name": ".NET", "command_key": "dotnetpath", "command": "dotnet"},
    )
    assert spec["command"][:4] == ["/usr/bin/dotnet", "TShock.Server.dll", "-port", "7778"]


def test_tshock_query_and_info_use_tcp(tmp_path):
    server = DummyServer("shock")
    server.data.update(
        {
            "dir": str(tmp_path),
            "port": 7779,
        }
    )

    assert tshock.get_query_address(server) == ("127.0.0.1", 7779, "tcp")
    assert tshock.get_info_address(server) == ("127.0.0.1", 7779, "tcp")


def test_vanilla_process_existing_world_uses_native_path_without_autocreate(tmp_path):
    server = DummyServer("saved")
    server.data.update(dir=str(tmp_path), exe_name="TerrariaServer", port=7777, maxplayers=8)
    (tmp_path / "TerrariaServer").touch()
    world = tmp_path / "Worlds" / "saved.wld"
    world.parent.mkdir()
    world.write_bytes(b"existing world")
    for autocreate in (False, True):
        cmd, cwd = vanilla.get_start_command(server, autocreate=autocreate)
        assert cmd[cmd.index("-world") + 1] == str(world)
        assert cmd[cmd.index("-worldpath") + 1] == str(world.parent)
        assert cwd == str(tmp_path)
        assert "-autocreate" not in cmd
        assert "-noupnp" in cmd
    assert world.read_bytes() == b"existing world"


def test_windows_vanilla_config_selects_native_executable_and_input(tmp_path, monkeypatch):
    monkeypatch.setattr(vanilla, "PLATFORM", "windows", raising=False)
    server = DummyServer("windows")
    vanilla.configure(server, False, 7777, str(tmp_path), url="https://example.invalid/terraria.zip")
    assert server.data["exe_name"] == "Windows/TerrariaServer.exe"
    assert vanilla.get_process_input_encoding(server) == "utf-16-le"


@pytest.mark.parametrize("requested", [None, "latest", "v5.2.3"])
def test_tshock_configure_resolves_the_selected_release(tmp_path, monkeypatch, requested):
    calls = []
    def release(url):
        calls.append(url)
        version = "v5.2.3" if "/tags/" in url else "v6.1.0"
        return {"tag_name": version, "assets": [{"name": "TShock-linux-x64-release.zip",
                "browser_download_url": "https://example.com/" + version + ".zip"}]}
    monkeypatch.setattr(terraria_common_impl, "_read_json", release)
    server = DummyServer("shock")
    tshock.configure(server, False, port=7778, dir=str(tmp_path), version=requested)
    expected = "v5.2.3" if requested == "v5.2.3" else "v6.1.0"
    assert server.data["version"] == expected
    assert server.data["url"] == "https://example.com/" + expected + ".zip"
    assert calls == [terraria_common_impl.TSHOCK_LATEST_RELEASE_API.replace(
        "/latest", "/tags/v5.2.3") if requested == "v5.2.3" else terraria_common_impl.TSHOCK_LATEST_RELEASE_API]


@pytest.mark.parametrize("failure", ["not-found", "wrong-tag", "no-assets"])
def test_tshock_unavailable_pinned_version_never_falls_back_to_latest(tmp_path, monkeypatch, failure):
    calls = []
    def release(url):
        calls.append(url)
        if failure == "not-found":
            raise OSError("HTTP 404")
        return {"tag_name": "v6.1.0" if failure == "wrong-tag" else "v5.2.3", "assets": []}
    monkeypatch.setattr(terraria_common_impl, "_read_json", release)
    server = DummyServer("shock")
    with pytest.raises(ServerError):
        tshock.configure(server, False, port=7778, dir=str(tmp_path), version="v5.2.3")
    assert len(calls) == 1
    assert calls[0].endswith("/tags/v5.2.3")
    assert not server.data


def _nested_tar(tmp_path, members):
    import io

    root = tmp_path / "download"
    (root / "TShock").mkdir(parents=True)
    with tarfile.open(root / "TShock" / "TShock.tar", "w") as archive:
        for name, data, mode in members:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = mode
            archive.addfile(info, io.BytesIO(data))
    return root


def test_nested_tshock_tar_refuses_members_outside_the_download(tmp_path):
    root = _nested_tar(tmp_path, [("../../escaped", b"x", 0o644)])
    with pytest.raises(ServerError, match="archive"):
        terraria_common_impl._resolve_install_source(str(root))
    assert not (tmp_path / "escaped").exists()


def test_nested_tshock_tar_keeps_the_server_executable(tmp_path):
    import os

    root = _nested_tar(tmp_path, [("TShock.Server", b"#!/bin/sh\n", 0o755)])
    source = terraria_common_impl._resolve_install_source(str(root))
    assert os.access(os.path.join(source, "TShock.Server"), os.X_OK)
