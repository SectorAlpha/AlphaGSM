"""Setup only saves choices that pass its checks, and undoes them if installing fails."""

import json
import ntpath
import socket
from types import SimpleNamespace

import pytest

import server.port_manager as port_manager
import server.server as server_module


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    # The atomic writes are not under test, and fsync can take seconds on a busy disk.
    monkeypatch.setattr("os.fsync", lambda fd: None)
    port_manager.reset_skip_warnings()
    monkeypatch.setattr(server_module, "DATAPATH", str(tmp_path / "conf"))
    for name in ("assert_platform_requirements", "assert_host_install_requirements"):
        monkeypatch.setattr(server_module.runtime_module, name, lambda server, phase="run": None)
    monkeypatch.setattr(port_manager, "probe_live_listener", lambda ip, port: False)


def _definition(tmp_path, name):
    return (tmp_path / "conf" / (name + ".json")).read_bytes()


def _server(name="a"):
    server_module.Server(name, "minecraft.custom")
    return server_module.Server(name)


def _install_dir(tmp_path, name):
    path = tmp_path / name
    path.mkdir(parents=True)
    (path / "minecraft_server.jar").write_bytes(b"jar")
    return str(path)


def test_rejected_port_is_not_saved(monkeypatch, tmp_path):
    server = _server()
    before = _definition(tmp_path, "a")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        monkeypatch.setattr(port_manager, "probe_live_listener", lambda ip, value: value == port)

        with pytest.raises(server_module.ServerError, match="explicit port choices conflict"):
            server.setup(port, _install_dir(tmp_path, "files"), ask=False)

    assert _definition(tmp_path, "a") == before
    assert "port" not in server_module.Server("a").data


@pytest.mark.parametrize("sibling_dir, chosen", [
    ("shared", "shared"),
    ("shared", "shared/"),
    ("shared", "link"),
    ("shared", "shared/inner"),
    ("shared/inner", "shared"),
])
def test_install_dir_owned_by_other_server_rejected(tmp_path, sibling_dir, chosen):
    _server("other").setup(25600, _install_dir(tmp_path, sibling_dir), ask=False)
    (tmp_path / "link").symlink_to(tmp_path / "shared")
    server = _server()
    before = _definition(tmp_path, "a")
    target = str(tmp_path) + "/" + chosen

    with pytest.raises(server_module.ServerError) as caught:
        server.setup(25601, target, ask=False)

    assert str(caught.value) == "Can't use {}: it's the install folder of server 'other'".format(target)
    assert caught.value.hint == "Choose a different folder, e.g. alphagsm a setup -n PORT DIR"
    assert _definition(tmp_path, "a") == before


def test_folder_with_a_shared_name_prefix_is_allowed(tmp_path):
    _server("other").setup(25600, _install_dir(tmp_path, "srv"), ask=False)

    _server().setup(25601, _install_dir(tmp_path, "srv2"), ask=False)


def test_setup_can_be_run_again_with_its_own_folder(tmp_path):
    folder = _install_dir(tmp_path, "files")
    _server().setup(25600, folder, ask=False)

    server_module.Server("a").setup(ask=False)

    assert server_module.Server("a").data["dir"] == folder


def test_corrupt_sibling_is_skipped_by_the_folder_check(tmp_path, capsys):
    server = _server()
    (tmp_path / "conf" / "broken.json").write_text("{")
    (tmp_path / "conf" / "odd.json").write_text(json.dumps({"module": "minecraft.custom", "dir": 7}))

    server.setup(25600, _install_dir(tmp_path, "files"), ask=False)

    assert "Warning: Skipping server 'broken': " in capsys.readouterr().err


@pytest.mark.parametrize("failure", [server_module.ServerError("Download failed"), KeyboardInterrupt()])
def test_failed_download_leaves_definition_unchanged(monkeypatch, tmp_path, failure):
    server = _server()
    before = _definition(tmp_path, "a")
    seen = {}

    def install(current, **_kwargs):
        seen.update(json.loads(_definition(tmp_path, "a")))
        current.data["downloaded"] = "partial"
        current.data.save()
        raise failure

    monkeypatch.setattr(server.module, "install", install)

    with pytest.raises(type(failure)):
        server.setup(25600, str(tmp_path / "files"), ask=False)

    # Other servers can see the claim while the download runs.
    assert seen["port"] == 25600
    assert _definition(tmp_path, "a") == before
    assert "dir" not in server.data


def test_failed_repeat_setup_keeps_the_previous_choices(monkeypatch, tmp_path):
    _server().setup(25600, _install_dir(tmp_path, "files"), ask=False)
    server = server_module.Server("a")
    before = _definition(tmp_path, "a")

    def install(_server_object, **_kwargs):
        raise server_module.ServerError("Download failed")

    monkeypatch.setattr(server.module, "install", install)

    with pytest.raises(server_module.ServerError, match="Download failed"):
        server.setup(25700, str(tmp_path / "elsewhere"), ask=False)

    assert _definition(tmp_path, "a") == before


@pytest.mark.parametrize("first, second, overlap", [
    (r"C:\servers\a", r"D:\servers\a", False),
    (r"C:\Srv\a", r"c:\srv", True),
    (r"c:\srv", "C:/SRV/a", True),
    (r"C:\Srv", r"c:\srv", True),
    (r"C:\srv", r"C:\srv2", False),
])
def test_windows_folder_overlap(first, second, overlap):
    assert server_module._folders_overlap(first, second, ntpath) is overlap


def test_importing_assets_without_a_folder_says_how_to_set_one(monkeypatch, tmp_path):
    server = _server()
    monkeypatch.setattr(
        server_module.runtime_module, "get_runtime",
        lambda current: SimpleNamespace(is_running=lambda _server: False),
    )

    with pytest.raises(server_module.ServerError, match="before importing assets") as caught:
        server_module.assets_module._guard_stopped(server)

    assert caught.value.hint == "Run alphagsm a setup --assets PATH"
