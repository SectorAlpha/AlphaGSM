"""Minecraft picks port 25565 when setup is not asked and no port was given."""

from types import SimpleNamespace

import pytest

import server.port_manager as port_manager
import server.server as server_module
from gamemodules.minecraft import custom


@pytest.fixture(name="managed")
def fixture_managed(monkeypatch, tmp_path):
    """A new minecraft.custom server in a temporary datastore with setup side effects stubbed."""

    port_manager.reset_skip_warnings()
    monkeypatch.setattr(server_module, "DATAPATH", str(tmp_path))
    monkeypatch.setattr(port_manager, "probe_live_listener", lambda ip, port: False)
    for name in ("assert_platform_requirements", "assert_host_install_requirements"):
        monkeypatch.setattr(server_module.runtime_module, name, lambda *a, **k: None)
    monkeypatch.setattr(server_module.assets_module, "prepare_for_setup", lambda *a, **k: None)
    monkeypatch.setattr(
        server_module.diagnostics_module, "record_installation_provenance", lambda *a, **k: None
    )
    monkeypatch.setattr(custom, "install", lambda server, **kwargs: None)
    return server_module.Server("mc", "minecraft.custom")


def _claim_25565(tmp_path):
    (tmp_path / "other.json").write_text('{"module": "minecraft.custom", "port": 25565}')


def test_noask_without_port_uses_25565(tmp_path):
    class Data(dict):
        def save(self):
            pass

    server = SimpleNamespace(name="mc", data=Data())

    custom.configure(server, False, dir=str(tmp_path))

    assert server.data["port"] == 25565


def test_noask_default_port_shifts_when_taken(managed, tmp_path, capsys):
    _claim_25565(tmp_path)

    managed.setup(ask=False, dir=str(tmp_path / "install"))

    assert managed.data["port"] != 25565
    assert managed.data["port_claim_policy"]["port"] == "default"
    assert "shifted claimed port set" in capsys.readouterr().out


def test_explicit_conflicting_port_still_refused(managed, tmp_path):
    _claim_25565(tmp_path)

    with pytest.raises(server_module.ServerError, match="explicit port choices conflict"):
        managed.setup(25565, str(tmp_path / "install"), ask=False)

    assert managed.data["port"] == 25565
