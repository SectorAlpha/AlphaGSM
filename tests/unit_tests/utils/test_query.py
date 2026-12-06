"""Tests for utils.query — lightweight server query utilities."""

import socket

import pytest

import utils.query as query_module


# ---------------------------------------------------------------------------
# a2s_info
# ---------------------------------------------------------------------------

class _FakeUDPSocket:
    """Minimal socket stub for UDP tests."""

    def __init__(self, response=None, raise_on_send=None):
        self._response = response
        self._raise_on_send = raise_on_send
        self.sent = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def settimeout(self, t):
        pass

    def sendto(self, data, addr):
        if self._raise_on_send:
            raise self._raise_on_send
        self.sent.append((data, addr))

    def connect(self, addr):
        pass

    def send(self, data):
        if self._raise_on_send:
            raise self._raise_on_send

    def recv(self, bufsize):
        return self._response

    def recvfrom(self, bufsize):
        return self._response, ("127.0.0.1", 27015)


def test_a2s_info_returns_response_on_valid_reply(monkeypatch):
    valid = b"\xff\xff\xff\xff\x49" + b"rest of payload"
    monkeypatch.setattr(
        query_module.socket,
        "socket",
        lambda *a, **kw: _FakeUDPSocket(response=valid),
    )
    result = query_module.a2s_info("127.0.0.1", 27015)
    assert result == valid


def test_a2s_info_raises_on_unexpected_header(monkeypatch):
    bad_response = b"\x00\x00\x00\x00garbage"
    monkeypatch.setattr(
        query_module.socket,
        "socket",
        lambda *a, **kw: _FakeUDPSocket(response=bad_response),
    )
    with pytest.raises(query_module.QueryError, match="Unexpected"):
        query_module.a2s_info("127.0.0.1", 27015)


def test_a2s_info_raises_on_socket_error(monkeypatch):
    monkeypatch.setattr(
        query_module.socket,
        "socket",
        lambda *a, **kw: _FakeUDPSocket(raise_on_send=OSError("timeout")),
    )
    with pytest.raises(query_module.QueryError, match="A2S query failed"):
        query_module.a2s_info("127.0.0.1", 27015)


# ---------------------------------------------------------------------------
# tcp_ping
# ---------------------------------------------------------------------------

def test_tcp_ping_returns_positive_latency(monkeypatch):
    class _FakeTCPSocket:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

    monkeypatch.setattr(
        query_module.socket,
        "create_connection",
        lambda addr, timeout: _FakeTCPSocket(),
    )
    ms = query_module.tcp_ping("127.0.0.1", 27015)
    assert ms >= 0.0


def test_tcp_ping_raises_on_connection_error(monkeypatch):
    def _fail(addr, timeout):
        raise OSError("refused")

    monkeypatch.setattr(query_module.socket, "create_connection", _fail)

    with pytest.raises(query_module.QueryError, match="TCP ping failed"):
        query_module.tcp_ping("127.0.0.1", 27015)


def test_terraria_info_sends_framed_handshake_and_reads_response(monkeypatch):
    class _FakeTerrariaSocket:
        def __init__(self):
            self.sent = []
            self.response = bytearray(b"\x03\x00\x02")

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def settimeout(self, _timeout):
            pass

        def sendall(self, payload):
            self.sent.append(payload)

        def recv(self, size):
            chunk = bytes(self.response[:size])
            del self.response[:size]
            return chunk

    sock = _FakeTerrariaSocket()
    monkeypatch.setattr(
        query_module.socket,
        "create_connection",
        lambda addr, timeout: sock,
    )

    result = query_module.terraria_info("127.0.0.1", 7777)

    assert sock.sent == [b"\x0d\x00\x01\x09Terraria0"]
    assert result == {"response": "disconnect"}


@pytest.mark.parametrize("reply, expected", [
    (b"\x0c\x00\xa3\x03\x00\x02banner" + b"\x03\x00\x02", "disconnect"),
    (b"\x03\x00\xa3\x03\x00\x03", "continue"),
    (b"\x03\x00\xa3\x03\x00\x25", "password"),
])
def test_terraria_info_drains_one_crossplay_greeting_before_the_handshake(monkeypatch, reply, expected):
    class GreetingSocket:
        def __init__(self):
            self.reply = bytearray(reply)

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def settimeout(self, _timeout):
            pass

        def sendall(self, _payload):
            pass

        def recv(self, _size):
            # TCP can fragment the greeting and terminal frame at every byte.
            chunk = bytes(self.reply[:1])
            del self.reply[:1]
            return chunk

    monkeypatch.setattr(query_module.socket, "create_connection", lambda *_args, **_kwargs: GreetingSocket())
    assert query_module.terraria_info("127.0.0.1", 7777) == {"response": expected}


@pytest.mark.parametrize("reply, error", [
    (b"\x03\x00\xa3", "ended unexpectedly"),
    (b"\x03\x00\xa3\x03\x00\xa3\x03\x00\x02", "unexpected response type"),
])
def test_terraria_info_does_not_accept_a_greeting_without_a_terminal_handshake(monkeypatch, reply, error):
    class GreetingSocket:
        def __init__(self):
            self.reply = bytearray(reply)

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def settimeout(self, _timeout):
            pass

        def sendall(self, _payload):
            pass

        def recv(self, size):
            chunk = bytes(self.reply[:size])
            del self.reply[:size]
            return chunk

    monkeypatch.setattr(query_module.socket, "create_connection", lambda *_args, **_kwargs: GreetingSocket())
    with pytest.raises(query_module.QueryError, match=error):
        query_module.terraria_info("127.0.0.1", 7777)


def test_terraria_info_rejects_unexpected_response(monkeypatch):
    class _FakeTerrariaSocket:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def settimeout(self, _timeout):
            pass

        def sendall(self, _payload):
            pass

        def recv(self, size):
            return b"\x03\x00\xff"[:size]

    monkeypatch.setattr(
        query_module.socket,
        "create_connection",
        lambda addr, timeout: _FakeTerrariaSocket(),
    )

    with pytest.raises(query_module.QueryError, match="unexpected response type"):
        query_module.terraria_info("127.0.0.1", 7777)


def test_udp_ping_returns_positive_latency_on_silent_listener(monkeypatch):
    class _SilentUDPSocket(_FakeUDPSocket):
        def recv(self, bufsize):
            raise socket.timeout()

    monkeypatch.setattr(
        query_module.socket,
        "socket",
        lambda *a, **kw: _SilentUDPSocket(),
    )

    ms = query_module.udp_ping("127.0.0.1", 27015)
    assert ms >= 0.0


def test_udp_ping_raises_on_socket_error(monkeypatch):
    monkeypatch.setattr(
        query_module.socket,
        "socket",
        lambda *a, **kw: _FakeUDPSocket(raise_on_send=OSError("refused")),
    )

    with pytest.raises(query_module.QueryError, match="UDP ping failed"):
        query_module.udp_ping("127.0.0.1", 27015)


def test_ut3_status_returns_response_on_valid_reply(monkeypatch):
    valid = b"\x00\x01\x02\x03\x04response"
    monkeypatch.setattr(
        query_module.socket,
        "socket",
        lambda *a, **kw: _FakeUDPSocket(response=valid),
    )

    result = query_module.ut3_status("127.0.0.1", 6500)
    assert result == valid


def test_ut3_status_raises_on_short_reply(monkeypatch):
    monkeypatch.setattr(
        query_module.socket,
        "socket",
        lambda *a, **kw: _FakeUDPSocket(response=b"bad"),
    )

    with pytest.raises(query_module.QueryError, match="Unexpected UT3 response"):
        query_module.ut3_status("127.0.0.1", 6500)


def test_ut3_status_raises_on_socket_error(monkeypatch):
    monkeypatch.setattr(
        query_module.socket,
        "socket",
        lambda *a, **kw: _FakeUDPSocket(raise_on_send=OSError("refused")),
    )

    with pytest.raises(query_module.QueryError, match="UT3 query failed"):
        query_module.ut3_status("127.0.0.1", 6500)


# ---------------------------------------------------------------------------
# parse_a2s_info
# ---------------------------------------------------------------------------

def _build_a2s_response(name="My Server", map_="de_dust2", folder="cstrike",
                         game="Counter-Strike", appid=240, players=5,
                         max_players=16, bots=0):
    """Build a minimal A2S_INFO response packet for testing."""
    import struct

    def cstr(s):
        return s.encode("utf-8") + b"\x00"

    payload = (
        b"\xff\xff\xff\xff\x49"   # header + type
        + b"\x11"                  # protocol version
        + cstr(name)
        + cstr(map_)
        + cstr(folder)
        + cstr(game)
        + struct.pack("<H", appid)
        + bytes([players, max_players, bots])
        + b"\x64\x6c\x00\x00"     # server_type, os, visibility, vac
    )
    return payload


def test_parse_a2s_info_extracts_all_fields():
    data = _build_a2s_response(
        name="Test Server", map_="de_nuke", folder="cstrike",
        game="CS:GO", appid=730, players=3, max_players=10, bots=1,
    )
    result = query_module.parse_a2s_info(data)
    assert result is not None
    assert result["name"] == "Test Server"
    assert result["map"] == "de_nuke"
    assert result["game"] == "CS:GO"
    assert result["appid"] == 730
    assert result["players"] == 3
    assert result["max_players"] == 10
    assert result["bots"] == 1


def test_parse_a2s_info_returns_none_on_truncated_data():
    result = query_module.parse_a2s_info(b"\xff\xff\xff\xff\x49\x11")
    assert result is None


def _build_bedrock_pong(
    name="AlphaGSM Bedrock",
    map_name="Bedrock level",
    version="1.21.80",
    players_online=0,
    players_max=10,
    protocol_version=776,
    gamemode="Survival",
    gamemode_numeric=1,
    port_v4=19132,
    port_v6=19133,
):
    motd = ";".join(
        [
            "MCPE",
            name,
            str(protocol_version),
            version,
            str(players_online),
            str(players_max),
            "13253860892328930865",
            map_name,
            gamemode,
            str(gamemode_numeric),
            str(port_v4),
            str(port_v6),
            "",
        ]
    ).encode("utf-8")
    return (
        b"\x1c"
        + (123456789).to_bytes(8, "big")
        + (987654321).to_bytes(8, "big")
        + bytes.fromhex("00ffff00fefefefefdfdfdfd12345678")
        + len(motd).to_bytes(2, "big")
        + motd
    )


def test_bedrock_info_extracts_all_fields(monkeypatch):
    packet = _build_bedrock_pong(players_online=3, players_max=25)

    monkeypatch.setattr(
        query_module.socket,
        "socket",
        lambda *a, **kw: _FakeUDPSocket(response=packet),
    )

    result = query_module.bedrock_info("127.0.0.1", 19132)

    assert result["edition"] == "MCPE"
    assert result["name"] == "AlphaGSM Bedrock"
    assert result["map"] == "Bedrock level"
    assert result["version"] == "1.21.80"
    assert result["players_online"] == 3
    assert result["players_max"] == 25
    assert result["protocol_version"] == 776
    assert result["gamemode"] == "Survival"
    assert result["port_v4"] == 19132
    assert result["port_v6"] == 19133


def test_bedrock_info_raises_on_unexpected_header(monkeypatch):
    monkeypatch.setattr(
        query_module.socket,
        "socket",
        lambda *a, **kw: _FakeUDPSocket(response=b"\x00not-a-bedrock-pong"),
    )

    with pytest.raises(query_module.QueryError, match="Unexpected Bedrock"):
        query_module.bedrock_info("127.0.0.1", 19132)


# ---------------------------------------------------------------------------
# slp_info
# ---------------------------------------------------------------------------

def _build_slp_response(
    description="A Minecraft Server",
    players_online=3,
    players_max=20,
    version_name="1.20.1",
    sample=None,
):
    """Build a minimal Minecraft SLP JSON status payload as bytes."""
    import json, struct

    payload_dict = {
        "description": {"text": description},
        "players": {"online": players_online, "max": players_max},
        "version": {"name": version_name, "protocol": 763},
    }
    if sample is not None:
        payload_dict["players"]["sample"] = sample
    payload_bytes = json.dumps(payload_dict).encode("utf-8")

    def _encode_varint(value):
        buf = bytearray()
        while True:
            temp = value & 0x7F
            value >>= 7
            if value != 0:
                temp |= 0x80
            buf.append(temp)
            if value == 0:
                return bytes(buf)

    # packet: length(varint) + packet_id(varint 0) + string_length(varint) + payload
    inner = _encode_varint(0) + _encode_varint(len(payload_bytes)) + payload_bytes
    packet = _encode_varint(len(inner)) + inner
    return packet


def test_slp_info_extracts_all_fields(monkeypatch):
    import socket as _socket

    packet = _build_slp_response(
        description="Hello World",
        players_online=5,
        players_max=25,
        version_name="1.20.4",
        sample=[{"name": "Alice", "id": "uuid1"}, {"name": "Bob", "id": "uuid2"}],
    )

    class _FakeSock:
        def __init__(self):
            self._data = packet
            self._pos = 0
            self._sent = []

        def settimeout(self, timeout):
            pass

        def sendall(self, data):
            self._sent.append(data)

        def recv(self, n):
            chunk = self._data[self._pos:self._pos + n]
            self._pos += n
            return chunk

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    monkeypatch.setattr(
        _socket,
        "create_connection",
        lambda addr, timeout=None: _FakeSock(),
    )

    result = query_module.slp_info("127.0.0.1", 25565)
    assert result["description"] == "Hello World"
    assert result["players_online"] == 5
    assert result["players_max"] == 25
    assert result["version"] == "1.20.4"
    assert result["player_names"] == ["Alice", "Bob"]


def test_slp_info_raises_on_connection_error(monkeypatch):
    import socket as _socket

    monkeypatch.setattr(
        _socket,
        "create_connection",
        lambda addr, timeout=None: (_ for _ in ()).throw(OSError("refused")),
    )
    with pytest.raises(query_module.QueryError, match="SLP query failed"):
        query_module.slp_info("127.0.0.1", 25565)


# ---------------------------------------------------------------------------
# quake_status
# ---------------------------------------------------------------------------


def test_quake_status_parses_q3_style_cvars(monkeypatch):
    payload = (
        b"\xff\xff\xff\xffstatusResponse\n"
        b"\\sv_hostname\\AlphaGSM Q3\\mapname\\q3dm17\\sv_maxclients\\16\n"
        b"0 50 \"Player1\"\n"
    )
    monkeypatch.setattr(
        query_module.socket,
        "socket",
        lambda *a, **kw: _FakeUDPSocket(response=payload),
    )

    result = query_module.quake_status("127.0.0.1", 27960)

    assert result == {
        "name": "AlphaGSM Q3",
        "map": "q3dm17",
        "players": 1,
        "max_players": 16,
    }


def test_quake_status_parses_legacy_cvar_aliases(monkeypatch):
    payload = (
        b"\xff\xff\xff\xffstatusResponse\n"
        b"\\hostname\\AlphaGSM Q2\\map\\q2dm1\\maxclients\\12\n"
    )
    monkeypatch.setattr(
        query_module.socket,
        "socket",
        lambda *a, **kw: _FakeUDPSocket(response=payload),
    )

    result = query_module.quake_status("127.0.0.1", 27910)

    assert result == {
        "name": "AlphaGSM Q2",
        "map": "q2dm1",
        "players": 0,
        "max_players": 12,
    }


def test_quake_status_parses_q4_style_cvar_aliases(monkeypatch):
    payload = (
        b"\xff\xff\xff\xffstatusResponse\n"
        b"\\si_name\\AlphaGSM Q4\\map\\q4dm1\\si_maxPlayers\\8\n"
    )
    monkeypatch.setattr(
        query_module.socket,
        "socket",
        lambda *a, **kw: _FakeUDPSocket(response=payload),
    )

    result = query_module.quake_status("127.0.0.1", 28004)

    assert result == {
        "name": "AlphaGSM Q4",
        "map": "q4dm1",
        "players": 0,
        "max_players": 8,
    }


def test_quakeworld_status_parses_qw_cvars(monkeypatch):
    payload = (
        b"\xff\xff\xff\xffn\\maxfps\\77\\*version\\MVDSV 1.11\\maxclients\\32"
        b"\\hostname\\AlphaGSM QW\\map\\dm2\\status\\Standby\n\x00"
    )
    monkeypatch.setattr(
        query_module.socket,
        "socket",
        lambda *a, **kw: _FakeUDPSocket(response=payload),
    )

    result = query_module.quakeworld_status("127.0.0.1", 27500)

    assert result == {
        "name": "AlphaGSM QW",
        "map": "dm2",
        "players": 0,
        "max_players": 32,
    }


def test_quakeworld_status_raises_on_unexpected_payload(monkeypatch):
    payload = b"\xff\xff\xff\xffstatusResponse\n\\hostname\\Wrong\n"
    monkeypatch.setattr(
        query_module.socket,
        "socket",
        lambda *a, **kw: _FakeUDPSocket(response=payload),
    )

    with pytest.raises(query_module.QueryError, match="Unexpected QuakeWorld status response payload"):
        query_module.quakeworld_status("127.0.0.1", 27500)


def test_quake2_status_parses_q2_print_response(monkeypatch):
    payload = (
        b"\xff\xff\xff\xffprint\n"
        b"\\hostname\\AlphaGSM Q2\\mapname\\demo1\\maxclients\\8\n"
        b"0 50 \"Player1\"\n"
    )
    monkeypatch.setattr(
        query_module.socket,
        "socket",
        lambda *a, **kw: _FakeUDPSocket(response=payload),
    )

    result = query_module.quake2_status("127.0.0.1", 27910)

    assert result == {
        "name": "AlphaGSM Q2",
        "map": "demo1",
        "players": 1,
        "max_players": 8,
    }


def test_quake2_status_raises_on_unexpected_payload(monkeypatch):
    payload = b"\xff\xff\xff\xffstatusResponse\n\\hostname\\Wrong\n"
    monkeypatch.setattr(
        query_module.socket,
        "socket",
        lambda *a, **kw: _FakeUDPSocket(response=payload),
    )

    with pytest.raises(query_module.QueryError, match="Unexpected Quake II status response payload"):
        query_module.quake2_status("127.0.0.1", 27910)
