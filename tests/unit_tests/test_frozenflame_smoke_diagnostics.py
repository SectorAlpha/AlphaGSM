"""Failure diagnostics must stay bounded, scoped to the game and redacted."""

from importlib import util
import hashlib
import json
from pathlib import Path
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
    assert rows[0]["path"] == "install/FrozenFlame/Saved/Logs/FrozenFlame.log"
    assert rows[0]["tail"].endswith("LogNet: listening")
    assert len(rows[0]["tail"].splitlines()) <= 40
    assert len(rows[0]["tail"].encode()) <= diagnostics.MAX_BYTES
    assert "outside private data" not in str(rows)


def test_report_redacts_engine_and_cli_credentials(tmp_path, monkeypatch, capsys):
    config = tmp_path / "fixture.conf"
    config.write_text("[core]\n")
    monkeypatch.setenv("GITHUB_ACTIONS", "false")
    monkeypatch.setenv("ALPHAGSM_CONFIG_LOCATION", str(config))
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(sys, "argv", ["diagnostics", str(REPO_ROOT), "fixture", str(config), str(tmp_path)])
    monkeypatch.setattr(diagnostics, "collect_engine_logs", lambda install, **kwargs: [
        {"path": "FrozenFlame/Saved/Logs/FrozenFlame.log",
         "tail": 'Password="engine-secret"\nLogNet: listening'}])
    monkeypatch.setattr(diagnostics, "collect_process_state", lambda install, **kwargs: [])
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
                     "wait_channel": "ep_poll", "exit_code": None,
                     "arguments": {"logging_switches": [], "ports": {}},
                     "sockets": [], "steam_libraries": []}]
    assert "private" not in str(rows)


def test_child_arguments_only_expose_documented_switches_and_numeric_ports(tmp_path):
    (tmp_path / "cmdline").write_bytes(b"\0".join([
        b"/private/program", b"-log", b"-StdOut", b"-FullStdOutLogOutput", b"-log",
        b"-Port=22056", b"-QueryPort", b"22057", b"-Password=argv-secret",
        b"-stdout=argv-secret", b"-QueryPort=bad-secret", b"-Port=999999",
        b"https://private.invalid/?token=argv-secret", b"-RconPassword", b"credential",
    ]))

    result = diagnostics.collect_safe_arguments(tmp_path)

    assert result == {"logging_switches": ["-log", "-stdout", "-fullstdoutlogoutput"],
                      "ports": {"-port": 22056, "-queryport": 22057}}
    assert "secret" not in str(result)
    assert "private" not in str(result)
    (tmp_path / "cmdline").write_bytes(b"ignored\0" * 128 + b"-Port=12345")
    assert not diagnostics.collect_safe_arguments(tmp_path)["ports"]


@pytest.mark.skipif(sys.platform == "win32", reason="Linux socket FDs use symlinks")
def test_socket_evidence_requires_child_inode_and_excludes_remote_data(tmp_path):
    (tmp_path / "fd").mkdir()
    (tmp_path / "net").mkdir()
    (tmp_path / "fd/3").symlink_to("socket:[123]")
    (tmp_path / "fd/4").symlink_to("socket:[124]")
    (tmp_path / "net/tcp").write_text(
        "header\n0: 0100007F:5628 remote-private:4444 0A 0:0 00:0 0 1001 0 123\n"
        "1: 0100007F:5628 other-private:5555 0A 0:0 00:0 0 1001 0 999\n")
    (tmp_path / "net/udp").write_text(
        "header\n0: 00000000:5629 remote-private:4444 07 0:0 00:0 0 1001 0 124\n")

    assert diagnostics.collect_owned_sockets(tmp_path) == [
        {"protocol": "tcp", "inode": 123, "local_port": 22056, "state": "0A",
         "family": "ipv4", "bind_category": "loopback", "tx_queue_bytes": 0, "rx_queue_bytes": 0},
        {"protocol": "udp", "inode": 124, "local_port": 22057, "state": "07",
         "family": "ipv4", "bind_category": "any", "tx_queue_bytes": 0, "rx_queue_bytes": 0}]
    (tmp_path / "net/tcp").write_text("header\n" + "".join(
        f"{index}: 0100007F:{index + 1:04X} ignored 0A 0:0 00:0 0 1001 0 123\n"
        for index in range(diagnostics.MAX_SOCKETS + 10)))
    assert len(diagnostics.collect_owned_sockets(tmp_path)) == diagnostics.MAX_SOCKETS


def test_ci_home_logs_only_read_project_leaves_and_respect_limits(tmp_path, monkeypatch):
    install = tmp_path / "server"
    home = tmp_path / "home"
    logs = home / "custom-xdg/Epic/FrozenFlame/Saved/Logs"
    logs.mkdir(parents=True)
    for index in range(diagnostics.MAX_LOGS + 2):
        (logs / f"game-{index}.log").write_text("LogNet: game-specific")
    unrelated = home / "custom-xdg/OtherGame/Saved/Logs"
    unrelated.mkdir(parents=True)
    (unrelated / "private.log").write_text("unrelated home secret")
    outside = tmp_path / "external/FrozenFlame/Saved/Logs"
    outside.mkdir(parents=True)
    (outside / "private.log").write_text("external XDG secret")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "custom-xdg"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "external"))
    monkeypatch.setenv("GITHUB_ACTIONS", "false")
    assert diagnostics.ci_game_home() is None
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert diagnostics.ci_game_home() == home

    rows = diagnostics.collect_engine_logs(install, game_home=home)

    assert len(rows) == diagnostics.MAX_LOGS
    assert all(row["path"].startswith("game-home/custom-xdg/Epic/FrozenFlame/Saved/Logs/") for row in rows)
    assert "secret" not in str(rows)


def test_mapped_sdk_identities_are_bounded_and_never_read_unrelated_paths(tmp_path, monkeypatch):
    install = tmp_path / "server"
    install.mkdir()
    process = tmp_path / "proc"
    process.mkdir()
    mapped = install / "FrozenFlame/Binaries/Linux/steamclient.so"
    mapped.parent.mkdir(parents=True)
    mapped.write_bytes(b"bundled steam fixture")
    home = tmp_path / "home"
    outside = home / "private/steamclient.so"
    outside.parent.mkdir(parents=True)
    outside.write_bytes(b"unrelated home data")
    sdk = home / "Steam/linux64/steamclient.so"
    sdk.parent.mkdir(parents=True)
    sdk.write_bytes(b"SteamCMD SDK fixture")
    (process / "maps").write_text(
        f"0000-1000 r-xp 00000000 00:00 1 {mapped}\n"
        f"1000-2000 r-xp 00000000 00:00 2 {outside}\n"
        f"2000-3000 r-xp 00000000 00:00 3 {sdk}\n"
        "3000-4000 r-xp 00000000 00:00 4 /private/password-file\n")
    original_open = Path.open

    def scoped_open(path, *args, **kwargs):
        assert path != outside, "Unrelated mapped paths must never be read"
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", scoped_open)
    rows = diagnostics.collect_mapped_libraries(process, install, game_home=home)
    bundled = next(row for row in rows if row.get("path", "").startswith("install/"))
    sdk_row = next(row for row in rows if row.get("path", "").startswith("game-home/Steam/"))
    assert sdk_row["sha256"] == hashlib.sha256(b"SteamCMD SDK fixture").hexdigest()
    assert bundled["sha256"] == hashlib.sha256(b"bundled steam fixture").hexdigest()
    assert bundled["path"] == "install/FrozenFlame/Binaries/Linux/steamclient.so"
    assert any(row.get("unavailable") == "outside approved library roots" for row in rows)
    assert "unrelated home data" not in str(rows)
    monkeypatch.setattr(diagnostics, "MAX_LIBRARY_BYTES", 1)
    assert diagnostics.library_identity(mapped, install)["hash_skipped"] == "library exceeds byte limit"
    (process / "maps").write_text("".join(
        f"0000-1000 r-xp 00000000 00:00 1 {install / str(index) / 'steamclient.so'}\n"
        for index in range(diagnostics.MAX_LIBRARIES + 3)))
    assert len(diagnostics.collect_mapped_libraries(process, install)) == diagnostics.MAX_LIBRARIES


@pytest.mark.parametrize("responds", [False, True])
def test_direct_steam_query_never_falls_back_to_a_tcp_connect(monkeypatch, responds):
    import utils.query as query

    observed = []

    def a2s(host, port, timeout):
        observed.append((host, port, timeout))
        if not responds:
            raise query.QueryError("A2S timeout")
        return b"validated-by-the-existing-library"

    monkeypatch.setattr(query, "a2s_info", a2s)
    monkeypatch.setattr(query, "parse_a2s_info", lambda packet: {"map": "Arcana", "players": 0})
    monkeypatch.setattr(query, "tcp_ping", lambda *args, **kwargs: pytest.fail("TCP fallback is forbidden"))
    rows = diagnostics.collect_a2s_evidence([{"arguments": {"ports": {"-queryport": 22057}}}])

    assert observed == [("127.0.0.1", 22057, 2.0)]
    assert rows[0].pop("wire") == {"events": [], "stage": "not-started"}
    assert rows[0].pop("query_sockets_before") == []
    assert rows[0].pop("query_sockets_after") == []
    assert rows == ([{"port": 22057, "protocol": "a2s", "response": {"map": "Arcana", "players": 0}}]
                    if responds else [{"port": 22057, "error": "A2S timeout"}])


@pytest.mark.parametrize("owner", ["unowned", "wrapper", "tcp-only", "game-udp"])
def test_default_steam_port_requires_the_game_childs_owned_udp_socket(monkeypatch, owner):
    import utils.query as query

    attempted = []

    def a2s(host, port, timeout):
        attempted.append(port)
        raise query.QueryError("diagnostic timeout")

    monkeypatch.setattr(query, "a2s_info", a2s)
    game = {"executable": "FrozenFlame/Binaries/Linux/FrozenFlameServer-Linux-Shipping",
            "arguments": {"ports": {"-queryport": 22057}}, "sockets": []}
    wrapper = {"executable": "dash", "sockets": []}
    socket = {"local_port": 27015, "protocol": "tcp" if owner == "tcp-only" else "udp"}
    if owner == "wrapper":
        wrapper["sockets"].append(socket)
    elif owner != "unowned":
        game["sockets"].append(socket)
    diagnostics.collect_a2s_evidence([game, wrapper])

    assert attempted == ([22057, 27015] if owner == "game-udp" else [22057])


def test_direct_steam_targets_deduplicate_and_stay_within_the_fixed_budget(monkeypatch):
    import utils.query as query

    attempted = []

    def a2s(host, port, timeout):
        attempted.append(port)
        raise query.QueryError("diagnostic timeout")

    monkeypatch.setattr(query, "a2s_info", a2s)
    game = {"executable": "FrozenFlame/Binaries/Linux/FrozenFlameServer-Linux-Shipping",
            "arguments": {"ports": {"-queryport": 27015}},
            "sockets": [{"local_port": 27015, "protocol": "udp"}]}
    processes = [game] + [{"arguments": {"ports": {"-queryport": port}}}
                          for port in (27015, 27016, 27017)]
    diagnostics.collect_a2s_evidence(processes)

    assert attempted == [27015, 27016]
    assert len(attempted) == diagnostics.MAX_A2S_TARGETS
    attempted.clear()
    game["arguments"]["ports"]["-queryport"] = 22057
    diagnostics.collect_a2s_evidence([game, {"arguments": {"ports": {"-queryport": 22058}}}])
    assert attempted == [22057, 27015]  # observed default replaces a second forwarded target



def test_client_marker_presence_is_bounded_handles_chunk_edges_and_never_dumps_binary(tmp_path, monkeypatch):
    install = tmp_path / "server"
    old = install / "FrozenFlame/Binaries/Linux/steamclient.so"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"private-binary-old;SteamClient022")
    home = tmp_path / "home"
    new = home / "Steam/linux64/steamclient.so"
    new.parent.mkdir(parents=True)
    new.write_bytes(b"x" * ((1 << 20) - 5) + b"SteamClient023;private-binary-new")

    old_identity = diagnostics.library_identity(old, install, game_home=home)
    new_identity = diagnostics.library_identity(new, install, game_home=home)

    assert old_identity["steamclient023_marker_present"] is False
    assert new_identity["steamclient023_marker_present"] is True
    assert "private-binary" not in repr([old_identity, new_identity])
    monkeypatch.setattr(diagnostics, "MAX_LIBRARY_BYTES", 1)
    oversized = diagnostics.library_identity(new, install, game_home=home)
    assert "steamclient023_marker_present" not in oversized  # unexamined is not absence
    assert oversized["hash_skipped"] == "library exceeds byte limit"
