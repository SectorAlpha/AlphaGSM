"""Minecraft download failures name their cause and never wait forever."""

import io
import sys
import urllib.error
import urllib.request

import pytest

import downloader
import downloadermodules.url
import gamemodules.minecraft.vanilla as vanilla
from server import ServerError

# pylint: disable=missing-function-docstring,too-few-public-methods

# Captured before conftest blocks the network; only used against a closed local port.
REAL_URLOPEN = urllib.request.urlopen


class FakeData(dict):
    def save(self):
        pass


class FakeServer:
    name = "mc"

    def __init__(self, **data):
        self.data = FakeData(data)


@pytest.fixture(name="download_cache")
def fixture_download_cache(tmp_path, monkeypatch):
    impl = sys.modules[downloader.getpath.__module__]
    monkeypatch.setattr(impl, "DB_PATH", str(tmp_path / "db" / "downloads.txt"))
    monkeypatch.setattr(impl, "TARGET_PATH", str(tmp_path / "cache"))
    monkeypatch.setattr(impl, "USER", None)
    monkeypatch.setattr(urllib.request, "urlopen", REAL_URLOPEN)
    monkeypatch.setattr(downloadermodules.url.time, "sleep", lambda seconds: None)
    for name in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)


def test_unreachable_url_error_names_cause(tmp_path, download_cache, capsys):
    server = FakeServer(
        dir=str(tmp_path / "game"), url="http://127.0.0.1:9/x",
        exe_name="minecraft_server.jar", download_name="minecraft_server.jar",
    )

    with pytest.raises(ServerError) as error:
        vanilla.install(server)

    assert "http://127.0.0.1:9/x" in str(error.value)
    assert "Connection refused" in str(error.value)
    assert "setup -u" in error.value.hint
    assert ".jar" not in capsys.readouterr().out.splitlines()
    assert "current_url" not in server.data


def test_manifest_fetch_uses_timeout(tmp_path, monkeypatch):
    calls = []
    manifest = (b'{"latest": {"release": "1.0"}, "versions": '
                b'[{"id": "1.0", "type": "release", "url": "u"}]}')
    details = b'{"downloads": {"server": {"url": "http://127.0.0.1:9/server.jar"}}}'

    def urlopen(url, **kwargs):
        calls.append(kwargs.get("timeout"))
        return io.BytesIO(manifest if url == vanilla.VERSION_MANIFEST_URL else details)

    monkeypatch.setattr(vanilla.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(vanilla.cust, "configure", lambda *a, **kw: ((), {}))

    vanilla.configure(FakeServer(), False, 25565, str(tmp_path), version="1.0")
    vanilla.configure(FakeServer(), False, 25565, str(tmp_path), version="missing")

    assert calls and all(timeout == 30 for timeout in calls)
    assert len(calls) == 4


def test_unreachable_manifest_without_url_says_why(tmp_path, monkeypatch):
    def urlopen(url, **kwargs):
        raise urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))

    monkeypatch.setattr(vanilla.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(vanilla.cust, "configure", lambda *a, **kw: ((), {}))

    with pytest.raises(ServerError) as error:
        vanilla.configure(FakeServer(), False, 25565, str(tmp_path))

    assert "Connection refused" in str(error.value)
    assert "setup -u" in error.value.hint
