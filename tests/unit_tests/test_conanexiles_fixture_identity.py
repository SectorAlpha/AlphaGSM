"""Parametrized paths must produce legal, distinct Conan integration identities."""

import re
import sys

import pytest

from core.server_names import valid_local_name
from tests.helpers import load_module_from_repo


class _ReachedCreate(Exception):
    """Stop the real fixture before executing any server command."""


def test_conan_fixture_preserves_underscore_bearing_random_suffixes(tmp_path, monkeypatch):
    from tests.integration_tests import conftest as helpers
    monkeypatch.setitem(sys.modules, 'conftest', helpers)
    lifecycle = load_module_from_repo('conan_fixture_identity',
                                      'tests/integration_tests/test_conanexiles.py')
    monkeypatch.setattr(lifecycle, 'require_integration_opt_in', lambda: None)
    monkeypatch.setattr(lifecycle, 'require_steamcmd_opt_in', lambda: None)
    monkeypatch.setattr(lifecycle, 'require_command_for_runtime', lambda *args, **kwargs: None)
    monkeypatch.setattr(lifecycle, 'resolve_runtime_image', lambda *args: 'fixture-image')
    monkeypatch.setattr(lifecycle, 'write_config', lambda *args, **kwargs: None)
    monkeypatch.setattr(lifecycle, 'alphagsm_env', lambda *args: {})
    monkeypatch.setattr(lifecycle, 'pick_free_tcp_port_group', lambda *args: 27015)
    monkeypatch.setattr(lifecycle, 'pick_free_udp_port', lambda: 27017)
    names = []

    def capture_create(_env, server_name, *args):
        assert args == ('create', 'conanexiles')
        names.append(server_name)
        raise _ReachedCreate

    monkeypatch.setattr(lifecycle, 'run_and_assert_ok', capture_create)
    fixtures = [
        ('docker', 'byf_w_v9'),  # Actual failing CI suffix; stripping '_' admits ']-'.
        ('docker', 'byfw__v9'),
        ('process', 'by_fwv_9'),
        ('process', '________'),
        ('docker', 'abcdefgh'),
    ]
    for backend, suffix in fixtures:
        path = tmp_path / f'test_conanexiles_lifecycle[{backend}]-{suffix}'
        path.mkdir()
        with pytest.raises(_ReachedCreate):
            lifecycle.test_conanexiles_lifecycle(path, backend)
        name = names[-1]
        assert name == 'itconan' + suffix
        assert valid_local_name(name)
        assert re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,14}', name), name
    assert len(set(names)) == len(fixtures), 'Distinct random suffixes must retain distinct IDs'
