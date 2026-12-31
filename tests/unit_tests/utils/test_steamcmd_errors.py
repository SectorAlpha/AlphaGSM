"""SteamCMD failures report SteamCMD's own error and stream output live."""

import pytest

import utils.steamcmd as steamcmd_module
from server import ServerError

# pylint: disable=missing-function-docstring


def _fake_steamcmd(tmp_path, monkeypatch, body):
    exe = tmp_path / "steamcmd.sh"
    exe.write_text("#!/bin/sh\n" + body)
    exe.chmod(0o755)
    monkeypatch.setattr(steamcmd_module, "STEAMCMD_EXE", str(exe))
    monkeypatch.setattr(steamcmd_module, "install_steamcmd", lambda: None)
    monkeypatch.setattr(steamcmd_module.time, "sleep", lambda seconds: None)


def test_steamcmd_failure_raises_server_error_with_last_error_line(tmp_path, monkeypatch, capsys):
    _fake_steamcmd(tmp_path, monkeypatch, (
        "echo 'ERROR: ld.so: object cannot be preloaded'\n"
        "echo \"ERROR! Failed to install app '222860' (No subscription)\"\n"
        "echo 'Unloading Steam API...OK'\n"
        "exit 8\n"
    ))

    with pytest.raises(ServerError) as error:
        steamcmd_module.download(str(tmp_path / "game"), 222860, True)

    assert str(error.value) == (
        "Can't download Steam app 222860: "
        "ERROR! Failed to install app '222860' (No subscription)"
    )
    assert "account that owns" in error.value.hint
    assert error.value.returncode == 8
    assert "Unloading Steam API" in capsys.readouterr().out


def test_steamcmd_silent_failure_names_exit_code(tmp_path, monkeypatch):
    _fake_steamcmd(tmp_path, monkeypatch, "exit 5\n")

    with pytest.raises(ServerError, match="SteamCMD exited with code 5 without any output"):
        steamcmd_module.download(str(tmp_path / "game"), 222860, True)


def test_steamcmd_lines_are_printed_as_they_arrive(tmp_path, monkeypatch):
    seen = tmp_path / "seen"
    _fake_steamcmd(tmp_path, monkeypatch, (
        "echo first\n"
        "i=0\n"
        f"while [ ! -f '{seen}' ] && [ $i -lt 100 ]; do sleep 0.1; i=$((i+1)); done\n"
        f"[ -f '{seen}' ] || {{ echo 'ERROR! output was buffered'; exit 1; }}\n"
        "echo \"Success! App '222860' fully installed.\"\n"
    ))
    monkeypatch.setattr(steamcmd_module, "_ensure_steamclient_symlinks", lambda: None)

    def fake_print(*args, **kwargs):
        if args and "first" in str(args[0]):
            assert kwargs.get("flush")
            seen.touch()

    monkeypatch.setattr("builtins.print", fake_print)

    steamcmd_module.download(str(tmp_path / "game"), 222860, True)

    assert seen.exists()
