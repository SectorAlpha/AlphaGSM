"""The download cache follows $HOME for the account running AlphaGSM."""

import importlib
import os
from types import SimpleNamespace

import pytest


@pytest.fixture
def downloader(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    return importlib.import_module("downloader.downloader")


def fake_pwd(downloader, monkeypatch, home):
    monkeypatch.setattr(downloader, "IS_WINDOWS", False)
    monkeypatch.setattr(downloader, "current_user", lambda: "me")
    monkeypatch.setattr(downloader, "pwd", SimpleNamespace(
        getpwnam=lambda user: SimpleNamespace(pw_dir=home)))


@pytest.mark.parametrize("user", ["me", None])
def test_cache_path_follows_HOME_for_current_user(downloader, monkeypatch, tmp_path, user):
    fake_pwd(downloader, monkeypatch, "/home/from-passwd")

    path = downloader.expandcustomuser("~/.alphagsm/downloads/downloads", user)

    assert path == os.path.join(str(tmp_path), ".alphagsm/downloads/downloads")


def test_cache_path_for_another_user_uses_their_passwd_home(downloader, monkeypatch):
    fake_pwd(downloader, monkeypatch, "/home/shared")

    assert downloader.expandcustomuser("~/downloads", "shared") == "/home/shared/downloads"
