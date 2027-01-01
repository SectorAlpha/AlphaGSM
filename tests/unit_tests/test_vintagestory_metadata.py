"""Vintage Story metadata retries stop before release selection or archive setup."""

import io
import json
import threading
import time
import urllib.error
import urllib.request

import pytest

import gamemodules.vintagestoryserver as vintage
from server import ServerError

CDN = "https://cdn.vintagestory.at/advertised.tar.gz"
STABLE = json.dumps({
    "1.9": {"linuxserver": {"latest": 1, "urls": {"cdn": CDN}}},
    "1.10": {"linuxserver": {"urls": {"cdn": "https://example.org/other.tar.gz"}}},
}).encode()


@pytest.fixture
def transport(monkeypatch):
    requests = []
    outcomes = []

    def acquire(request, timeout=None):
        requests.append((request, timeout))
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(urllib.request, "urlopen", acquire)
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", staticmethod(acquire))
    return requests, outcomes


def test_latest_retries_service_failure_with_one_budget_and_keeps_advertised_url(transport, monkeypatch):
    requests, outcomes = transport
    delays = []
    monkeypatch.setattr(time, "sleep", delays.append)
    outcomes.extend([urllib.error.HTTPError("https://example.org", 503, "busy", {}, None), io.BytesIO(STABLE)])
    assert vintage.resolve_download("latest") == ("1.9", CDN)
    assert len(requests) == 2 and delays == [1]
    assert 28 < requests[1][1] <= requests[0][1] <= 30
    for request, _ in requests:
        assert request.full_url == vintage.VINTAGE_STORY_STABLE_API
        assert request.get_header("User-agent") == vintage.VINTAGE_STORY_USER_AGENT


def test_explicit_version_skips_lookup_and_fallback_sorts_numerically(transport):
    requests, outcomes = transport
    assert vintage.resolve_download("1.7") == ("1.7", vintage.VINTAGE_STORY_DOWNLOAD_TEMPLATE % "1.7")
    assert not requests
    outcomes.append(io.BytesIO(STABLE.replace(b'"latest": 1', b'"latest": 0')))
    assert vintage.resolve_download(None) == ("1.10", "https://example.org/other.tar.gz")


@pytest.mark.parametrize("outcome", [
    urllib.error.HTTPError("https://example.org/?token=private", 404, "private", {}, None),
    io.BytesIO(b"private"),
    io.BytesIO(b'{"1.0": "private"}'),
    io.BytesIO(b'{"1.0": {"linuxserver": {"urls": {"cdn": 42}}}}'),
    io.BytesIO(b"[]"),
])
def test_permanent_metadata_errors_are_safe_and_not_retried(transport, outcome):
    requests, outcomes = transport
    outcomes.append(outcome)
    with pytest.raises(ServerError) as failure:
        vintage.resolve_download("latest")
    assert len(requests) == 1
    message = str(failure.value)
    assert "phase=metadata" in message and "transport_attempts=1" in message
    assert "private" not in message


def test_metadata_deadline_covers_read_and_prevents_fresh_attempt(transport, monkeypatch):
    requests, outcomes = transport
    release = threading.Event()
    readers = []

    class SlowResponse(io.BytesIO):
        def read(self, *args):
            readers.append(threading.current_thread())
            release.wait(2)
            raise ConnectionResetError()

    outcomes.append(SlowResponse())
    monkeypatch.setattr(vintage, "METADATA_TIMEOUT", .25, raising=False)
    started = time.monotonic()
    try:
        with pytest.raises(ServerError, match="transport_attempts=1"):
            vintage.resolve_download("latest")
        assert time.monotonic() - started < 1
        assert len(readers) == 1
    finally:
        release.set()
        for reader in readers:
            if reader is not threading.current_thread():
                reader.join(1)
                assert not reader.is_alive()
    assert len(requests) == 1


def test_backoff_must_fit_remaining_budget(transport, monkeypatch):
    requests, outcomes = transport
    outcomes.append(ConnectionResetError())
    monkeypatch.setattr(vintage, "METADATA_TIMEOUT", .25, raising=False)
    started = time.monotonic()
    with pytest.raises(ServerError, match="transport_attempts=1"):
        vintage.resolve_download("latest")
    assert time.monotonic() - started < 1 and len(requests) == 1


def test_metadata_opener_initialization_failure_is_safe(monkeypatch):
    calls = []

    def fail(*args, **kwargs):
        calls.append(True)
        raise ValueError("private-proxy-config")

    monkeypatch.setattr(urllib.request, "build_opener", fail)
    with pytest.raises(ServerError) as failure:
        vintage.resolve_download("latest")
    assert len(calls) == 1
    assert "phase=metadata transport_attempts=0 reason=initialization" in str(failure.value)
    assert "private-proxy-config" not in str(failure.value)
