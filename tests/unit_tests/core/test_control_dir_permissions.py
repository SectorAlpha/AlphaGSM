"""Control daemon folders never leave group-writable parents behind."""

# pylint: disable=protected-access

import os

import pytest

from core.control import cli
from core.control.store import Store

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits")


@pytest.fixture(autouse=True)
def _group_umask():
    previous = os.umask(0o002)
    yield
    os.umask(previous)


@pytest.mark.parametrize("create", [
    cli._private_directory,
    lambda path: Store(path / "control.sqlite3"),
])
def test_new_control_parents_are_not_group_writable(tmp_path, create):
    leaf = tmp_path / "state" / "alphagsm" / "control"

    create(leaf)

    assert leaf.stat().st_mode & 0o777 == 0o700
    assert not leaf.parent.stat().st_mode & 0o022
    assert not leaf.parent.parent.stat().st_mode & 0o022
