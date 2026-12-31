"""Passive greeting evidence must stay local, receive-only, bounded and private."""

from importlib import util
import json
from pathlib import Path
import socket
from types import SimpleNamespace

import pytest

from tests.helpers import REPO_ROOT


spec = util.spec_from_file_location(
    "frozenflame_passive_diagnostics", REPO_ROOT / "tests/smoke_tests/frozenflameserver_diagnostics.py")
diagnostics = util.module_from_spec(spec)
spec.loader.exec_module(diagnostics)
NATIVE = "FrozenFlame/Binaries/Linux/FrozenFlameServer-Linux-Shipping"
GAME_PORT = 22056


class ReceiveOnlySocket:
    def __init__(self, replies, clock, *, connect_elapsed=0.0, connect_error=None):
        self.replies = iter(replies)
        self.clock = clock
        self.connect_elapsed = connect_elapsed
        self.connect_error = connect_error
        self.timeouts = []
        self.receive_limits = []
        self.connected = []
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.closed = True
        return False

    def settimeout(self, timeout):
        assert 0 < timeout <= 2.0
        self.timeouts.append(timeout)

    def connect(self, address):
        self.connected.append(address)
        assert address == ("127.0.0.1", GAME_PORT)
        self.clock[0] += self.connect_elapsed
        if self.connect_error is not None:
            raise self.connect_error

    def recv(self, size):
        assert 0 < size <= 4096
        self.receive_limits.append(size)
        value = next(self.replies)
        if isinstance(value, BaseException):
            self.clock[0] += self.timeouts[-1]
            raise value
        assert len(value) <= size
        return value

    def send(self, *_args):
        pytest.fail("passive diagnostics must send no application bytes")

    sendall = send
    sendto = send


@pytest.fixture
def owned_game(tmp_path):
    install = tmp_path / "install"
    native = install / NATIVE
    native.parent.mkdir(parents=True)
    native.write_bytes(b"not executed")
    proc_root = tmp_path / "proc"
    process = proc_root / "42"
    (process / "fd").mkdir(parents=True)
    (process / "net").mkdir()
    (process / "exe").symlink_to(native)
    (process / "cmdline").write_bytes(b"FrozenFlame\0-Port=22056\0")
    (process / "fd/3").symlink_to("socket:[123]")
    (process / "net/tcp").write_text(
        "header\n0: 0100007F:5628 remote-private 0A 0:0 00:0 0 1001 0 123\n")
    namespace = tmp_path / "namespace"
    namespace.touch()
    for owner in ("42", "self"):
        (proc_root / owner / "ns").mkdir(parents=True)
        (proc_root / owner / "ns/net").symlink_to(namespace)
    row = {"pid": 42, "executable": NATIVE,
           "arguments": {"ports": {"-port": GAME_PORT}},
           "sockets": diagnostics.collect_owned_sockets(process)}
    return install, proc_root, process, row


def collect(monkeypatch, owned_game, replies, **kwargs):
    install, proc_root, _process, row = owned_game
    clock = [0.0]
    native = ReceiveOnlySocket(replies, clock, **kwargs)
    calls = []

    def create_socket(family, kind):
        calls.append((family, kind))
        return native

    monkeypatch.setattr(diagnostics, "socket", SimpleNamespace(
        AF_INET=socket.AF_INET, SOCK_STREAM=socket.SOCK_STREAM, socket=create_socket), raising=False)
    monkeypatch.setattr(diagnostics, "time", SimpleNamespace(monotonic=lambda: clock[0]), raising=False)
    result = diagnostics.collect_passive_game_greeting([row], install, proc_root)
    return native, calls, result


def test_plain_json_fragments_report_only_allowlisted_game_metadata(monkeypatch, owned_game):
    payload = json.dumps({"ServerName": "Arcana Co-op", "MapName": "Heaven", "Version": "1.2.3",
                          "PlayerCount": 0, "MaxPlayers": 10, "password": "private-secret",
                          "address": "192.0.2.1", "path": "/private/world", "unknown": "private"}).encode()
    native, calls, result = collect(monkeypatch, owned_game, [payload[:9], payload[9:], b""])
    assert len(calls) == 1 and native.closed
    assert native.connected == [("127.0.0.1", GAME_PORT)]
    assert result == {"byte_count": len(payload), "framing": "plain-json", "type": "json-object",
                      "metadata": {"server_name": "Arcana Co-op", "map": "Heaven", "version": "1.2.3",
                                   "players": 0, "max_players": 10}}
    assert "private" not in json.dumps(result) and "192.0.2.1" not in json.dumps(result)


@pytest.mark.parametrize("payload", [b"private non-JSON greeting", b"\xffprivate\x00",
                                     b'{"ServerName":"private",', b'{"x": NaN}',
                                     b'{"ServerName":"A","ServerName":"private"}',
                                     b"[" * 2000 + b"]" * 2000])
def test_unknown_malformed_or_deep_payloads_are_never_echoed(monkeypatch, owned_game, payload):
    _native, _calls, result = collect(monkeypatch, owned_game, [payload, b""])
    assert result == {"byte_count": len(payload), "framing": "unrecognized", "type": "unknown"}


def test_unknown_length_prefix_is_not_guessed(monkeypatch, owned_game):
    payload = b'{"ServerName":"private"}'
    _native, _calls, result = collect(
        monkeypatch, owned_game, [len(payload).to_bytes(4, "little") + payload, b""])
    assert result["framing"] == "unrecognized" and "metadata" not in result
    assert "private" not in json.dumps(result)


@pytest.mark.parametrize("value", ["/private/world", "C:\\private\\world", "../private", "192.0.2.1",
                                    "token=private", "Bearer private", "Secret", "bad\nprivate",
                                    {"token": "private"}, ["private"], "x" * 129])
def test_allowlisted_names_do_not_leak_paths_addresses_or_credentials(monkeypatch, owned_game, value):
    payload = json.dumps({"ServerName": value, "players": True, "MaxPlayers": -1}).encode()
    _native, _calls, result = collect(monkeypatch, owned_game, [payload, b""])
    assert result == {"byte_count": len(payload), "framing": "plain-json", "type": "json-object"}


def test_arrays_are_classified_without_exposing_their_values(monkeypatch, owned_game):
    payload = b'[{"ServerName":"private"}]'
    _native, _calls, result = collect(monkeypatch, owned_game, [payload, b""])
    assert result == {"byte_count": len(payload), "framing": "plain-json", "type": "json-array"}


@pytest.mark.parametrize("ending", [b"", socket.timeout("private path/address"), OSError("private")])
def test_no_data_is_only_no_passive_greeting_and_errors_stay_private(monkeypatch, owned_game, ending):
    _native, _calls, result = collect(monkeypatch, owned_game, [ending])
    expected = "receive-unavailable" if isinstance(ending, OSError) and not isinstance(ending, TimeoutError) else "no-passive-greeting"
    assert result == {"byte_count": 0, "framing": "none", "type": expected}


def test_connect_and_receive_share_one_two_second_deadline(monkeypatch, owned_game):
    native, _calls, result = collect(monkeypatch, owned_game, [socket.timeout("private")], connect_elapsed=1.5)
    assert native.timeouts == [2.0, 0.5]
    assert native.clock[0] == 2.0 and native.closed
    assert result["type"] == "no-passive-greeting"


def test_expired_connect_budget_does_not_start_receive(monkeypatch, owned_game):
    native, _calls, result = collect(monkeypatch, owned_game, [], connect_elapsed=2.0)
    assert native.receive_limits == [] and native.closed
    assert result["type"] == "no-passive-greeting"


def test_connect_error_is_categorized_without_error_text(monkeypatch, owned_game):
    native, _calls, result = collect(monkeypatch, owned_game, [], connect_error=OSError("private-host"))
    assert native.closed and native.receive_limits == []
    assert result == {"byte_count": 0, "framing": "none", "type": "connection-unavailable"}


def test_receive_limit_does_not_decode_a_potentially_truncated_message(monkeypatch, owned_game):
    native, _calls, result = collect(monkeypatch, owned_game, [b"private" + b"x" * (4096 - 7)])
    assert native.receive_limits == [4096] and native.closed
    assert result == {"byte_count": 4096, "framing": "unrecognized", "type": "byte-limit"}


@pytest.mark.parametrize("change", ["wrapper", "invalid-pid", "wrong-exe", "wrong-namespace",
                                     "nonloopback", "ipv6", "not-listening", "wrong-port",
                                     "stale-inode", "missing-socket", "changed-arguments"])
def test_only_fresh_exact_native_child_listener_may_be_connected(monkeypatch, owned_game, change):
    _install, proc_root, process, row = owned_game
    if change == "wrapper":
        row["executable"] = "dash"
    elif change == "invalid-pid":
        row["pid"] = True
    elif change == "wrong-exe":
        (process / "exe").unlink()
        (process / "exe").symlink_to(Path(__file__))
    elif change == "wrong-namespace":
        (process / "ns/net").unlink()
        (process / "ns/net").touch()
    elif change == "nonloopback":
        row["sockets"][0]["bind_category"] = "other"
    elif change == "ipv6":
        row["sockets"][0]["family"] = "ipv6"
    elif change == "not-listening":
        (process / "net/tcp").write_text("header\n0: 0100007F:5628 other 01 0:0 00:0 0 1001 0 123\n")
    elif change == "wrong-port":
        row["arguments"]["ports"]["-port"] = GAME_PORT + 1
    elif change == "stale-inode":
        row["sockets"][0]["inode"] = 999
    elif change == "missing-socket":
        (process / "fd/3").unlink()
    elif change == "changed-arguments":
        (process / "cmdline").write_bytes(b"FrozenFlame\0-Port=22057\0")
    native, calls, result = collect(monkeypatch, owned_game, [])
    assert calls == [] and native.connected == []
    assert result == {"byte_count": 0, "framing": "none", "type": "not-attempted"}


def test_failure_diagnostic_is_explicitly_opt_in_after_readiness_failure():
    script = (REPO_ROOT / "tests/smoke_tests/run_frozenflameserver.sh").read_text()
    failure, remainder = script.split('if ! wait_for_ready "$LOG_PATH" "$START_TIMEOUT_SECONDS"; then', 1)[1].split("\nfi", 1)
    assert '--passive-game-greeting' in failure
    assert 'exit 1' in failure
    assert '--passive-game-greeting' not in remainder
