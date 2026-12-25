"""Fixtures for the game module tests."""

import sys

import pytest


@pytest.fixture(autouse=True)
def operator_terminal(monkeypatch):
    """These tests answer setup prompts by mocking input(), so they stand in for a terminal."""

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
