"""Source RCON query framing and response tests."""

import struct

import pytest

from utils import query


def _packet(request_id, packet_type, body):
    payload = struct.pack("<ii", request_id, packet_type) + body.encode() + b"\x00\x00"
    return struct.pack("<i", len(payload)) + payload


class _Socket:
    def __init__(self, responses):
        self.responses = bytearray(b"".join(responses))
        self.sent = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def sendall(self, payload):
        self.sent.append(payload)

    def settimeout(self, timeout):
        self.timeout = timeout

    def recv(self, length):
        if not self.responses:
            return b""
        chunk = bytes(self.responses[:length])
        del self.responses[:length]
        return chunk


def test_source_rcon_list_players_authenticates_and_counts_players(monkeypatch):
    sock = _Socket([
        _packet(1, 0, ""),
        _packet(1, 2, ""),
        _packet(2, 0, "0. Alice, 123\n1. Bob, 456"),
    ])
    monkeypatch.setattr(query.socket, "create_connection", lambda *_args, **_kwargs: sock)

    result = query.source_rcon_info("127.0.0.1", 27020, "secret")

    assert result == {"players": 2}
    assert b"secret\x00\x00" in sock.sent[0]
    assert b"ListPlayers\x00\x00" in sock.sent[1]
    assert len(sock.sent) == 2


def test_source_rcon_list_players_understands_empty_server(monkeypatch):
    sock = _Socket([
        _packet(1, 2, ""),
        _packet(2, 0, "No Players Connected"),
    ])
    monkeypatch.setattr(query.socket, "create_connection", lambda *_args, **_kwargs: sock)

    assert query.source_rcon_info("host", 27020, "secret") == {"players": 0}


def test_source_rcon_rejects_failed_authentication(monkeypatch):
    sock = _Socket([_packet(-1, 2, "")])
    monkeypatch.setattr(query.socket, "create_connection", lambda *_args, **_kwargs: sock)

    with pytest.raises(query.QueryError, match="authentication failed"):
        query.source_rcon_info("host", 27020, "wrong")


def test_source_rcon_rejects_malformed_packet(monkeypatch):
    sock = _Socket([struct.pack("<i", 4) + b"bad!"])
    monkeypatch.setattr(query.socket, "create_connection", lambda *_args, **_kwargs: sock)

    with pytest.raises(query.QueryError, match="invalid packet length"):
        query.source_rcon_info("host", 27020, "secret")


def test_source_rcon_requires_password():
    with pytest.raises(query.QueryError, match="password is not configured"):
        query.source_rcon_info("host", 27020, "")


def test_source_rcon_aggregates_multipart_command_response(monkeypatch):
    sock = _Socket([
        _packet(1, 2, ""),
        _packet(2, 0, "0. Alice, 123\n"),
        _packet(2, 0, "1. Bob, 456\n"),
    ])
    monkeypatch.setattr(query.socket, "create_connection", lambda *_args, **_kwargs: sock)

    assert query.source_rcon_info("host", 27020, "secret") == {"players": 2}
    assert sock.responses == b""


def test_source_rcon_enforces_one_deadline_across_fragmented_reads(monkeypatch):
    response = [
        _packet(1, 2, ""),
        _packet(2, 0, "0. Alice, 123\n"),
    ]

    class SlowSocket(_Socket):
        def recv(self, length):
            return super().recv(1 if length else length)

    sock = SlowSocket(response)
    clock = iter(index * 0.3 for index in range(100))
    monkeypatch.setattr(query.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(query.socket, "create_connection", lambda *_args, **_kwargs: sock)

    with pytest.raises(query.QueryError, match="timed out"):
        query.source_rcon_info("host", 27020, "secret", timeout=1.0)


def test_source_rcon_rejects_oversized_multipart_response(monkeypatch):
    responses = [_packet(1, 2, "")]
    responses.extend(_packet(2, 0, "x" * 4096) for _ in range(256))
    responses.append(_packet(2, 0, "overflow"))
    sock = _Socket(responses)
    monkeypatch.setattr(query.socket, "create_connection", lambda *_args, **_kwargs: sock)

    with pytest.raises(query.QueryError, match="1 MiB"):
        query.source_rcon_info("host", 27020, "secret")


def test_source_rcon_retries_transient_socket_failures_within_one_deadline(monkeypatch):
    class ResetSocket(_Socket):
        def recv(self, _length):
            raise ConnectionResetError("peer is still starting")

    sockets = iter(
        [
            ResetSocket([]),
            _Socket(
                [
                    _packet(1, 2, ""),
                    _packet(2, 0, "No Players Connected"),
                ]
            ),
        ]
    )
    sleeps = []
    monkeypatch.setattr(
        query.socket,
        "create_connection",
        lambda *_args, **_kwargs: next(sockets),
    )
    monkeypatch.setattr(query.time, "sleep", sleeps.append)

    result = query.source_rcon_info(
        "host",
        27020,
        "secret",
        timeout=30.0,
        retries=2,
        retry_delay=2.0,
    )

    assert result == {"players": 0}
    assert sleeps == [2.0]


def test_source_rcon_does_not_retry_authentication_failures(monkeypatch):
    calls = []

    def connect(*_args, **_kwargs):
        calls.append(True)
        return _Socket([_packet(-1, 2, "")])

    monkeypatch.setattr(query.socket, "create_connection", connect)

    with pytest.raises(query.QueryError, match="authentication failed"):
        query.source_rcon_info(
            "host", 27020, "wrong", retries=2, retry_delay=2.0
        )
    assert len(calls) == 1


def _protocol_records(directory):
    import json

    return [json.loads(line) for path in directory.glob('*.protocol.jsonl')
            for line in path.read_text().splitlines()]


def _enable_protocol_evidence(monkeypatch, directory, operation='info'):
    monkeypatch.setenv('ALPHAGSM_PROTOCOL_DIAGNOSTICS_DIR', str(directory))
    monkeypatch.setenv('ALPHAGSM_DIAGNOSTIC_COMMAND_ID', 'c' * 32)
    monkeypatch.setenv('ALPHAGSM_DIAGNOSTIC_OPERATION', operation)
    monkeypatch.setenv('GITHUB_SHA', 'a' * 40)
    monkeypatch.setenv('ALPHAGSM_DIAGNOSTIC_CHECKOUT_SHA', 'a' * 40)


def test_opt_in_protocol_evidence_captures_stages_without_credentials_command_or_response(tmp_path, monkeypatch):
    import hashlib
    import json
    from pathlib import Path

    _enable_protocol_evidence(monkeypatch, tmp_path)
    sock = _Socket([_packet(1, 2, ''), _packet(2, 0, '0. private-player-body, private-player-id')])
    monkeypatch.setattr(query.socket, 'create_connection', lambda *_args, **_kwargs: sock)
    result = query.source_rcon_info('private-endpoint', 27020, 'private-password')
    assert result == {'players': 1}
    records = _protocol_records(tmp_path)
    assert records, 'opt-in instrumentation must record the actual protocol execution'
    completed = [row['stage'] for row in records if row['status'] == 'completed']
    expected = ['connect', 'auth_header', 'auth_body', 'auth_confirmation', 'command_send', 'response_completion']
    assert all(stage in completed for stage in expected)
    assert [completed.index(stage) for stage in expected] == sorted(completed.index(stage) for stage in expected)
    assert {row['command_id'] for row in records} == {'c' * 32}
    assert len({row['execution_id'] for row in records}) == 1
    expected_hash = hashlib.sha256(Path(query.__file__).read_bytes()).hexdigest()
    assert all(row['source_sha256'] == expected_hash and row['checkout_sha'] == 'a' * 40 for row in records)
    assert all(row['operation'] == 'info' and row['protocol'] == 'source_rcon' for row in records)
    assert all(0 <= row['elapsed_seconds'] <= 5 and 0 <= row['remaining_seconds'] <= 5 for row in records)
    assert [row['elapsed_seconds'] for row in records] == sorted(row['elapsed_seconds'] for row in records)
    assert all(set(row) <= {'schema_version', 'command_id', 'execution_id', 'protocol', 'operation',
                            'stage', 'status', 'exception_category', 'elapsed_seconds', 'remaining_seconds',
                            'source_sha256', 'checkout_sha'} for row in records)
    serialized = json.dumps(records)
    for excluded in ('private-endpoint', 'private-password', 'ListPlayers', 'private-player-body', 'private-player-id'):
        assert excluded not in serialized
    assert len(sock.sent) == 2, 'instrumentation must not add protocol traffic'


@pytest.mark.parametrize('stage', ['connect', 'auth_header', 'auth_body', 'command_send', 'response_completion'])
def test_protocol_evidence_identifies_the_incomplete_stage_without_packet_content(tmp_path, monkeypatch, stage):
    import json
    import socket

    _enable_protocol_evidence(monkeypatch, tmp_path, operation='query')
    auth = _packet(1, 2, '')

    class FailingSocket(_Socket):
        def __init__(self):
            super().__init__([auth, _packet(2, 0, 'private-response')])
            self.received = 0

        def recv(self, length):
            threshold = {'auth_header': 0, 'auth_body': 4, 'response_completion': len(auth)}.get(stage)
            if threshold is not None and self.received >= threshold:
                raise socket.timeout('private-socket-error-body')
            chunk = super().recv(length)
            self.received += len(chunk)
            return chunk

        def sendall(self, payload):
            if stage == 'command_send' and self.sent:
                raise ConnectionResetError('private-command-error-body')
            super().sendall(payload)

    sock = FailingSocket()

    def connect(*_args, **_kwargs):
        if stage == 'connect':
            raise socket.timeout('private-connect-error-body')
        return sock

    monkeypatch.setattr(query.socket, 'create_connection', connect)
    with pytest.raises(query.QueryError):
        query.source_rcon_info('private-host', 27020, 'private-password', timeout=1.0)
    failures = [row for row in _protocol_records(tmp_path) if row['status'] == 'failed']
    assert failures, 'an executed query failure must retain its safe protocol stage'
    assert failures[-1]['stage'] == stage
    assert failures[-1]['exception_category'] == ('transport' if stage == 'command_send' else 'timeout')
    assert failures[-1]['operation'] == 'query'
    serialized = json.dumps(_protocol_records(tmp_path))
    for excluded in ('private-host', 'private-password', 'private-response', 'private-socket-error-body',
                     'private-connect-error-body', 'private-command-error-body', 'ListPlayers'):
        assert excluded not in serialized


def test_opt_in_auth_rejection_records_confirmation_failure_without_retry_or_command_send(tmp_path, monkeypatch):
    _enable_protocol_evidence(monkeypatch, tmp_path)
    connections = []
    sock = _Socket([_packet(-1, 2, '')])

    def connect(*_args, **_kwargs):
        connections.append(True)
        return sock

    monkeypatch.setattr(query.socket, 'create_connection', connect)
    with pytest.raises(query.QueryError, match='authentication failed'):
        query.source_rcon_info('host', 27020, 'wrong', retries=2, retry_delay=2)
    failures = [row for row in _protocol_records(tmp_path) if row['status'] == 'failed']
    assert failures
    assert failures[-1]['stage'] == 'auth_confirmation'
    assert failures[-1]['exception_category'] == 'authentication'
    assert len(connections) == 1
    assert len(sock.sent) == 1


@pytest.mark.parametrize('response,match,category', [
    (struct.pack('<i', 4) + b'bad!', 'invalid packet length', 'framing'),
    (_packet(99, 0, 'not-the-request'), 'unexpected command response', 'request_id'),
    (_packet(2, 2, 'wrong-type'), 'unexpected command response', 'request_id'),
])
def test_instrumentation_retains_framing_and_request_identity_checks(tmp_path, monkeypatch, response, match, category):
    _enable_protocol_evidence(monkeypatch, tmp_path)
    sock = _Socket([_packet(1, 2, ''), response])
    monkeypatch.setattr(query.socket, 'create_connection', lambda *_args, **_kwargs: sock)
    with pytest.raises(query.QueryError, match=match):
        query.source_rcon_info('host', 27020, 'secret')
    failures = [row for row in _protocol_records(tmp_path) if row['status'] == 'failed']
    assert failures
    assert failures[-1]['exception_category'] == category


def test_instrumented_response_limit_remains_one_mib(tmp_path, monkeypatch):
    _enable_protocol_evidence(monkeypatch, tmp_path)
    sock = _Socket([_packet(1, 2, '')] + [_packet(2, 0, 'x' * 4096) for _ in range(256)])
    monkeypatch.setattr(query.socket, 'create_connection', lambda *_args, **_kwargs: sock)
    with pytest.raises(query.QueryError, match='1 MiB'):
        query.source_rcon_info('host', 27020, 'secret')
    failures = [row for row in _protocol_records(tmp_path) if row['status'] == 'failed']
    assert failures
    assert failures[-1]['exception_category'] == 'response_limit'


def test_instrumentation_does_not_extend_total_deadline_for_slow_fragmented_reads(tmp_path, monkeypatch):
    _enable_protocol_evidence(monkeypatch, tmp_path)

    class SlowSocket(_Socket):
        def recv(self, length):
            return super().recv(min(length, 1))

    sock = SlowSocket([_packet(1, 2, ''), _packet(2, 0, 'No Players Connected')])
    clock = iter(index * 0.05 for index in range(1000))
    monkeypatch.setattr(query.time, 'monotonic', lambda: next(clock))
    monkeypatch.setattr(query.socket, 'create_connection', lambda *_args, **_kwargs: sock)
    with pytest.raises(query.QueryError, match='timed out'):
        query.source_rcon_info('host', 27020, 'secret', timeout=1.0)
    failures = [row for row in _protocol_records(tmp_path) if row['status'] == 'failed']
    assert failures
    assert failures[-1]['exception_category'] == 'timeout'
    assert failures[-1]['remaining_seconds'] == 0
    assert len(sock.sent) == 1, 'no command may be sent after the original total deadline'


def test_protocol_executions_have_distinct_ids_with_shared_cli_correlation(tmp_path, monkeypatch):
    _enable_protocol_evidence(monkeypatch, tmp_path)
    monkeypatch.setattr(query.socket, 'create_connection', lambda *_args, **_kwargs:
                        _Socket([_packet(1, 2, ''), _packet(2, 0, 'No Players Connected')]))
    for _ in range(2):
        assert query.source_rcon_info('host', 27020, 'secret') == {'players': 0}
    records = _protocol_records(tmp_path)
    assert len({row['execution_id'] for row in records}) == 2
    assert {row['command_id'] for row in records} == {'c' * 32}


def test_protocol_evidence_requires_explicit_opt_in_and_sink_failure_preserves_query(tmp_path, monkeypatch):
    monkeypatch.delenv('ALPHAGSM_PROTOCOL_DIAGNOSTICS_DIR', raising=False)
    monkeypatch.setenv('ALPHAGSM_DIAGNOSTICS_DIR', str(tmp_path))
    monkeypatch.setattr(query.socket, 'create_connection', lambda *_args, **_kwargs:
                        _Socket([_packet(1, 2, ''), _packet(2, 0, 'No Players Connected')]))
    assert query.source_rcon_info('host', 27020, 'secret') == {'players': 0}
    assert list(tmp_path.iterdir()) == []
    blocked = tmp_path / 'occupied'
    blocked.write_text('occupied')
    _enable_protocol_evidence(monkeypatch, blocked)
    assert query.source_rcon_info('host', 27020, 'secret') == {'players': 0}


def test_protocol_metadata_does_not_trust_arbitrary_operation_or_missing_checkout(tmp_path, monkeypatch):
    _enable_protocol_evidence(monkeypatch, tmp_path, operation='private-operation')
    monkeypatch.delenv('GITHUB_SHA', raising=False)
    monkeypatch.delenv('ALPHAGSM_DIAGNOSTIC_CHECKOUT_SHA', raising=False)
    monkeypatch.setattr(query.socket, 'create_connection', lambda *_args, **_kwargs:
                        _Socket([_packet(1, 2, ''), _packet(2, 0, 'No Players Connected')]))
    assert query.source_rcon_info('host', 27020, 'secret') == {'players': 0}
    records = _protocol_records(tmp_path)
    assert records
    assert all(row['operation'] == 'unknown' and row['checkout_sha'] is None for row in records)
    assert 'private-operation' not in str(records)
