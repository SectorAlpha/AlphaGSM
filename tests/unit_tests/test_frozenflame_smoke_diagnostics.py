"""Failure diagnostics must stay bounded, scoped to the game and redacted."""

from importlib import util
import json
import sys

import pytest

from tests.helpers import REPO_ROOT


spec = util.spec_from_file_location(
    "frozenflame_smoke_diagnostics", REPO_ROOT / "tests/smoke_tests/frozenflameserver_diagnostics.py")
diagnostics = util.module_from_spec(spec)
spec.loader.exec_module(diagnostics)


def test_engine_logs_use_bounded_tails_and_skip_links_outside_install(tmp_path):
    install = tmp_path / "server"
    logs = install / "FrozenFlame/Saved/Logs"
    logs.mkdir(parents=True)
    (logs / "FrozenFlame.log").write_bytes(b"old\n" * 5000 + b"LogNet: listening\n")
    outside = tmp_path / "outside.log"
    outside.write_text("outside private data")
    # A symlink inside the server's tree must not broaden diagnostic read scope.
    if sys.platform != "win32":
        (logs / "outside.log").symlink_to(outside)

    rows = diagnostics.collect_engine_logs(install)

    assert len(rows) == 1
    assert rows[0]["path"] == "FrozenFlame/Saved/Logs/FrozenFlame.log"
    assert rows[0]["tail"].endswith("LogNet: listening")
    assert len(rows[0]["tail"].splitlines()) <= 40
    assert len(rows[0]["tail"].encode()) <= diagnostics.MAX_BYTES
    assert "outside private data" not in str(rows)


def test_report_redacts_engine_and_cli_credentials(tmp_path, monkeypatch, capsys):
    config = tmp_path / "fixture.conf"
    config.write_text("[core]\n")
    monkeypatch.setenv("ALPHAGSM_CONFIG_LOCATION", str(config))
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(sys, "argv", ["diagnostics", str(REPO_ROOT), "fixture", str(config), str(tmp_path)])
    monkeypatch.setattr(diagnostics, "collect_engine_logs", lambda install: [
        {"path": "FrozenFlame/Saved/Logs/FrozenFlame.log",
         "tail": 'Password="engine-secret"\nLogNet: listening'}])
    monkeypatch.setattr(diagnostics, "collect_process_state", lambda install: [])
    calls = []

    def command(args):
        calls.append(args[-1])
        return {"returncode": 1, "output": 'auth_token="cli-secret"\nServer not responding'}

    monkeypatch.setattr(diagnostics, "collect_command", command)
    diagnostics.main()
    output = capsys.readouterr().out

    assert "engine-secret" not in output
    assert "cli-secret" not in output
    assert "LogNet: listening" in output
    report = json.loads(output.splitlines()[-1])
    assert calls == ["status", "query", "--json", "--json"]
    assert set(report["commands"]) == {"status", "query", "info --json", "doctor --json"}
    assert report["commands"]["query"]["returncode"] == 1
    assert "exit" in report["process_note"]


@pytest.mark.skipif(sys.platform == "win32", reason="Linux /proc identity uses symlinks")
def test_process_identity_does_not_report_running_exit_codes_or_private_arguments(tmp_path):
    install = tmp_path / "server"
    install.mkdir()
    binary = install / "FrozenFlame/Binaries/Linux/FrozenFlameServer-Linux-Shipping"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"fixture")
    proc_root = tmp_path / "proc"
    process = proc_root / "42"
    process.mkdir(parents=True)
    (process / "cwd").symlink_to(install, target_is_directory=True)
    (process / "exe").symlink_to(binary)
    (process / "comm").write_text("FrozenFlameServ\n")
    (process / "wchan").write_text("ep_poll\n")
    (process / "stat").write_text("42 (FrozenFlameServ) " + " ".join(["S", "1"] + ["0"] * 48))
    (process / "cmdline").write_bytes(b"--password=private-argument")
    (process / "environ").write_bytes(b"TOKEN=private-environment")

    rows = diagnostics.collect_process_state(install, proc_root)

    assert rows == [{"pid": 42, "state": "S", "parent_pid": 1,
                     "comm": "FrozenFlameServ",
                     "executable": "FrozenFlame/Binaries/Linux/FrozenFlameServer-Linux-Shipping",
                     "wait_channel": "ep_poll", "exit_code": None}]
    assert "private" not in str(rows)
