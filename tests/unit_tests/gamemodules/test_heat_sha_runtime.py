"""Heat's shipped legacy Steam crypto needs the verified scoped SHA workaround."""
import importlib


def test_heat_masks_legacy_steam_sha_in_container_and_host(monkeypatch):
    heat = importlib.import_module("gamemodules.heatserver.main")
    assert heat._container_runtime_env(None)["OPENSSL_ia32cap"] == ":~0x20000000"
    monkeypatch.setattr(heat.proton, "wrap_command", lambda command, **_kwargs: ["wine", *command])
    monkeypatch.setattr(heat.shutil, "which", lambda _name: None)
    assert "OPENSSL_ia32cap=:~0x20000000" in heat._wrap_linux_command(["Server.exe"])
