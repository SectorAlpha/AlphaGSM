"""Observe the existing A2S exchange without changing its bytes or leaking payloads."""

from importlib import util
import json
from pathlib import Path
import socket
import sys

import pytest

from tests.helpers import REPO_ROOT
import utils.query as query


spec = util.spec_from_file_location(
    "frozenflame_wire_diagnostics", REPO_ROOT / "tests/smoke_tests/frozenflameserver_diagnostics.py")
diagnostics = util.module_from_spec(spec)
spec.loader.exec_module(diagnostics)
REQUEST = b"\xff\xff\xff\xffTSource Engine Query\x00"
TOKEN = b"priv"


class DatagramSocket:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.sent = []
        self.timeouts = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def connect(self, address):
        assert address == ("127.0.0.1", 22057)

    def settimeout(self, timeout):
        self.timeouts.append(timeout)
        assert 0 < timeout <= 2.0

    def sendto(self, packet, address):
        self.sent.append((packet, address))
        return len(packet)

    def recv(self, limit):
        assert limit == 65535
        result = next(self.replies)
        if isinstance(result, BaseException):
            raise result
        return result


def collect(monkeypatch, replies):
    native = DatagramSocket(replies)
    monkeypatch.setattr(query.socket, "socket", lambda *_args: native)
    original_module = query.socket
    monkeypatch.setattr(query, "parse_a2s_info", lambda _packet: {"map": "Arcana"})
    rows = diagnostics.collect_a2s_evidence([{"arguments": {"ports": {"-queryport": 22057}}}])
    assert query.socket is original_module  # instrumentation must restore the query module on every outcome
    return native, rows[0]


def test_challenge_roundtrip_keeps_canonical_bytes_socket_deadline_and_payload_private(monkeypatch):
    native, row = collect(monkeypatch, [b"\xff\xff\xff\xffA" + TOKEN,
                                        b"\xff\xff\xff\xffIprivate-response-payload"])
    assert native.sent == [(REQUEST, ("127.0.0.1", 22057)),
                           (REQUEST + TOKEN, ("127.0.0.1", 22057))]
    assert row["protocol"] == "a2s"
    assert row["wire"]["events"] == [
        {"direction": "send", "length": 25, "kind": "canonical-info-request"},
        {"direction": "receive", "length": 9, "kind": "challenge"},
        {"direction": "send", "length": 29, "kind": "canonical-challenge-request"},
        {"direction": "receive", "length": 29, "kind": "info"}]
    assert "priv" not in json.dumps(row)
    assert len(native.timeouts) >= 3


@pytest.mark.parametrize("challenge", [False, True])
def test_timeout_reports_which_response_was_missing_without_raw_error_or_token(monkeypatch, challenge):
    replies = ([b"\xff\xff\xff\xffA" + TOKEN] if challenge else [])
    native, row = collect(monkeypatch, replies + [socket.timeout()])
    assert "error" in row and "protocol" not in row
    assert row["wire"]["timeout_stage"] == ("challenge-reply" if challenge else "initial-reply")
    assert len(native.sent) == (2 if challenge else 1)
    assert "priv" not in json.dumps(row)


def test_malformed_challenge_is_still_rejected_without_exposing_datagram(monkeypatch):
    native, row = collect(monkeypatch, [b"\xff\xff\xff\xffAprivately-malformed"])
    assert "Invalid A2S challenge" in row["error"]
    assert len(native.sent) == 1
    assert "priv" not in json.dumps(row)


def test_wire_events_are_bounded_and_unknown_datagrams_are_never_dumped(monkeypatch):
    native = DatagramSocket([b"unknown-private-wire-payload"] * 20)
    trace = {"events": [], "stage": "not-started"}
    wrapped = diagnostics.WireSocket(native, trace)
    for _index in range(20):
        wrapped.recv(65535)
    assert len(trace["events"]) == diagnostics.MAX_WIRE_EVENTS
    assert trace["events_omitted"] == 20 - diagnostics.MAX_WIRE_EVENTS
    assert {event["kind"] for event in trace["events"]} == {"unknown"}
    assert "private" not in json.dumps(trace)


def test_noncanonical_transmission_is_reported_without_rewriting_or_dumping_it():
    native = DatagramSocket([])
    trace = {"events": [], "stage": "not-started"}
    wrapped = diagnostics.WireSocket(native, trace)
    private = b"private-wrong-request"
    assert wrapped.sendto(private, ("127.0.0.1", 22057)) == len(private)
    assert native.sent == [(private, ("127.0.0.1", 22057))]
    assert trace["events"] == [{"direction": "send", "length": len(private), "kind": "noncanonical-request"}]
    assert "private" not in json.dumps(trace)


def test_known_nonloopback_bind_remains_evidence_only_when_resample_is_unavailable(monkeypatch, tmp_path):
    monkeypatch.setattr(query, "a2s_info", lambda *_args, **_kwargs: pytest.fail("must not probe another bind"))
    game = {"pid": 42, "executable": "FrozenFlame/Binaries/Linux/FrozenFlameServer-Linux-Shipping",
            "arguments": {"ports": {"-queryport": 22057}}, "sockets": [
                {"inode": 123, "protocol": "udp", "local_port": 22057,
                 "family": "ipv4", "bind_category": "other"}]}
    row = diagnostics.collect_a2s_evidence([game], proc_root=tmp_path)[0]
    assert "probe_skipped" in row
    assert row["wire"] == {"events": [], "stage": "not-started"}
    assert row["query_sockets_before"] == row["query_sockets_after"] == []


@pytest.mark.skipif(sys.platform != "linux", reason="Linux child socket inode join")
def test_oversized_or_malformed_numeric_socket_fields_are_omitted(tmp_path):
    (tmp_path / "fd").mkdir()
    (tmp_path / "net").mkdir()
    (tmp_path / "fd/3").symlink_to("socket:[123]")
    (tmp_path / "net/udp").write_text(
        "header\n0: 0100007F:5629 secret 07 " + "F" * 1000 + ":secret 00:0 0 1001 0 123 2 ptr "
        + "9" * 1000 + "\n")
    row = diagnostics.collect_owned_sockets(tmp_path)[0]
    assert "rx_queue_bytes" not in row and "tx_queue_bytes" not in row and "drops" not in row
    assert "secret" not in json.dumps(row)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux child socket inode join")
@pytest.mark.parametrize("address,protocol,category,family", [
    ("00000000", "udp", "any", "ipv4"), ("0100007F", "udp", "loopback", "ipv4"),
    ("0500000A", "udp", "other", "ipv4"),
    ("00000000000000000000000000000000", "udp6", "any", "ipv6"),
    ("00000000000000000000000001000000", "udp6", "loopback", "ipv6")])
def test_child_socket_bind_scope_and_queue_snapshots_are_private(
        tmp_path, monkeypatch, address, protocol, category, family):
    process = tmp_path / "42"
    (process / "fd").mkdir(parents=True)
    (process / "net").mkdir()
    (process / "fd/3").symlink_to("socket:[123]")
    table = process / "net" / protocol
    table.write_text(f"header\n0: {address}:5629 remote-private 07 10:20 00:0 0 1001 0 123 2 pointer-private 3\n"
                     f"1: {address}:5629 unrelated-private 07 FF:FF 00:0 0 1001 0 999 2 ptr 999\n")
    initial = diagnostics.collect_owned_sockets(process)
    game = {"pid": 42, "executable": "FrozenFlame/Binaries/Linux/FrozenFlameServer-Linux-Shipping",
            "arguments": {"ports": {"-queryport": 22057}}, "sockets": initial}
    calls = []

    def a2s(host, port, timeout):
        calls.append((host, port, timeout))
        table.write_text(f"header\n0: {address}:5629 secret 07 0:8 00:0 0 1001 0 123 2 pointer 4\n")
        raise query.QueryError("diagnostic timeout")

    monkeypatch.setattr(query, "a2s_info", a2s)
    row = diagnostics.collect_a2s_evidence([game], proc_root=tmp_path)[0]
    before, after = row["query_sockets_before"][0], row["query_sockets_after"][0]
    assert before["bind_category"] == category and before["family"] == family
    assert (before["tx_queue_bytes"], before["rx_queue_bytes"], before["drops"]) == (16, 32, 3)
    if family == "ipv4" and category != "other":
        assert calls == [("127.0.0.1", 22057, 2.0)]
        assert (after["tx_queue_bytes"], after["rx_queue_bytes"], after["drops"]) == (0, 8, 4)
    else:
        assert calls == []
        assert row["probe_skipped"] == "owned query bind is not observed IPv4 loopback-compatible"
    assert "private" not in json.dumps(row)
    assert address not in json.dumps(row)
    assert 999 not in [entry["inode"] for entry in row["query_sockets_before"]]
