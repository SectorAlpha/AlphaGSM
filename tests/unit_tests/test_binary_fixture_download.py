"""The binary acceptance fixture must be complete, verified and acquired on time."""

import errno
import hashlib
import io
import os
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

import pytest

from scripts import fetch_binary_fixture as fixture

PAYLOAD = b"verified fixture"


@pytest.fixture
def target(tmp_path, monkeypatch):
    monkeypatch.setattr(fixture, "SHA1", hashlib.sha1(PAYLOAD).hexdigest())
    return tmp_path / "server.jar"


def intercept(monkeypatch, acquire):
    """Exercise both the original urlopen entry point and custom HTTPS openers."""
    monkeypatch.setattr(urllib.request, "urlopen", acquire)
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", staticmethod(acquire))


def test_immutable_fixture_and_standalone_cache_verification(tmp_path):
    assert fixture.SHA1 == "64bb6d763bed0a9f1d632ec347938594144943ed"
    assert fixture.URL == f"https://piston-data.mojang.com/v1/objects/{fixture.SHA1}/server.jar"
    target = tmp_path / "server.jar"
    target.write_bytes(b"corrupt")
    result = subprocess.run(
        [sys.executable, "-I", str(Path(fixture.__file__).resolve()), str(target)],
        cwd=tmp_path, capture_output=True, text=True, check=False, timeout=5,
    )
    assert result.returncode != 0 and "checksum" in result.stderr
    assert target.read_bytes() == b"corrupt"


def test_cache_hit_rechecks_bytes_without_network(target, monkeypatch):
    intercept(monkeypatch, lambda *a, **kw: pytest.fail("cache hit contacted network"))
    target.write_bytes(PAYLOAD)
    fixture.main(target)
    target.write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="checksum"):
        fixture.main(target)


def test_transient_failures_share_budget_then_promote_verified_file(target, monkeypatch):
    timeouts, delays, promotions = [], [], []
    replace = os.replace

    def acquire(request, timeout):
        timeouts.append(timeout)
        if len(timeouts) == 1:
            raise urllib.error.URLError(socket.gaierror(socket.EAI_AGAIN, "retry"))
        if len(timeouts) == 2:
            raise ConnectionResetError()
        return io.BytesIO(PAYLOAD)

    def promote(src, dst):
        assert Path(src).parent == target.parent and Path(dst) == target
        assert not target.exists()
        promotions.append(Path(src).read_bytes())
        replace(src, dst)

    intercept(monkeypatch, acquire)
    now = time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: now + sum(delays))
    monkeypatch.setattr(time, "sleep", delays.append)
    monkeypatch.setattr(os, "replace", promote)
    fixture.main(target)
    assert delays == [1, 2] and len(timeouts) == 3
    assert timeouts == pytest.approx([120, 119, 117])
    assert promotions == [PAYLOAD] and target.read_bytes() == PAYLOAD
    assert list(target.parent.iterdir()) == [target]


def test_persistent_unreachable_stops_after_three_attempts(target, monkeypatch):
    calls, delays = [], []

    def acquire(request, timeout):
        calls.append(timeout)
        raise urllib.error.URLError(OSError(errno.ENETUNREACH, "?token=private"))

    intercept(monkeypatch, acquire)
    monkeypatch.setattr(time, "sleep", delays.append)
    with pytest.raises(OSError) as failure:
        fixture.main(target)
    assert len(calls) == 3 and delays == [1, 2]
    assert "transport_attempts=3" in str(failure.value) and "private" not in str(failure.value)
    assert not list(target.parent.iterdir())


def test_bad_checksum_is_permanent(target, monkeypatch):
    calls = []

    def acquire(request, timeout):
        calls.append(timeout)
        return io.BytesIO(b"bad")

    intercept(monkeypatch, acquire)
    with pytest.raises(ValueError, match="checksum"):
        fixture.main(target)
    assert len(calls) == 1 and not list(target.parent.iterdir())


def test_failed_promotion_cleans_partial_file(target, monkeypatch):
    intercept(monkeypatch, lambda *a, **kw: io.BytesIO(PAYLOAD))

    def fail(src, dst):
        assert Path(src).read_bytes() == PAYLOAD
        raise PermissionError("target locked")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(PermissionError):
        fixture.main(target)
    assert not list(target.parent.iterdir())


def test_timed_out_read_cannot_write_even_when_it_returns_valid_bytes(target, monkeypatch):
    release = threading.Event()
    readers = []

    class Stalled(io.BytesIO):
        def read(self, *args):
            readers.append(threading.current_thread())
            release.wait(2)
            return super().read(*args)

    intercept(monkeypatch, lambda *a, **kw: Stalled(PAYLOAD))
    monkeypatch.setattr(fixture, "FIXTURE_TIMEOUT", .25, raising=False)
    started = time.monotonic()
    try:
        with pytest.raises(OSError, match="transport_attempts=1"):
            fixture.main(target)
        assert time.monotonic() - started < 1
        assert len(readers) == 1 and not list(target.parent.iterdir())
    finally:
        release.set()
        for reader in readers:
            if reader is not threading.current_thread():
                reader.join(1)
                assert not reader.is_alive()
    assert not list(target.parent.iterdir())


def test_stalled_dns_is_bounded_and_cannot_connect_late(target, monkeypatch):
    release = threading.Event()
    resolvers, connections = [], []

    def resolve(*args, **kwargs):
        resolvers.append(threading.current_thread())
        release.wait(2)
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", 443))]

    def connect(sock, destination):
        connections.append(destination)
        raise ConnectionRefusedError()

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(urllib.request, "urlopen", urllib.request.build_opener().open)
    monkeypatch.setattr(fixture, "FIXTURE_TIMEOUT", .25, raising=False)
    started = time.monotonic()
    try:
        for _ in range(5):
            with pytest.raises(OSError):
                fixture.main(target)
            assert not connections
        assert time.monotonic() - started < 1.5
        assert 1 <= len(resolvers) <= 2
    finally:
        release.set()
        for resolver in resolvers:
            if resolver is not threading.current_thread():
                resolver.join(1)
                assert not resolver.is_alive()
    assert not connections and not list(target.parent.iterdir())


def test_certificate_failure_is_permanent_and_verified(target, monkeypatch):
    contexts = []

    def reject(handler, connection, request, **kwargs):
        contexts.append(kwargs.get("context"))
        raise urllib.error.URLError(ssl.SSLCertVerificationError("private"))

    monkeypatch.setattr(urllib.request, "urlopen", urllib.request.build_opener().open)
    monkeypatch.setattr(urllib.request.HTTPSHandler, "do_open", reject)
    with pytest.raises(OSError) as failure:
        fixture.main(target)
    assert len(contexts) == 1
    assert contexts[0].check_hostname and contexts[0].verify_mode == ssl.CERT_REQUIRED
    assert "private" not in str(failure.value)
    assert not list(target.parent.iterdir())


def test_standalone_filesystem_failure_hides_destination(tmp_path):
    destination = tmp_path / "private-destination"
    destination.mkdir()
    result = subprocess.run(
        [sys.executable, "-I", str(Path(fixture.__file__).resolve()), str(destination)],
        cwd=tmp_path, capture_output=True, text=True, check=False, timeout=5,
    )
    assert result.returncode != 0
    assert "private-destination" not in result.stdout + result.stderr
    assert "Traceback" not in result.stdout + result.stderr
    assert "phase=fixture transport_attempts=0 reason=filesystem" in result.stderr


def test_fixture_tls_initialization_failure_is_safe(target, monkeypatch):
    calls = []

    def fail(*args, **kwargs):
        calls.append(True)
        raise OSError("private-certificate-path")

    monkeypatch.setattr(ssl, "create_default_context", fail)
    with pytest.raises(OSError) as failure:
        fixture.main(target)
    assert len(calls) == 1 and not target.exists()
    assert str(failure.value) == "phase=fixture transport_attempts=0 reason=initialization"
