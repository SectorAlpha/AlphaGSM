"""Parametrized Workshop paths must produce legal, distinct fixture identities."""

from itertools import count
import re
import sys

import pytest

from core.server_names import valid_local_name
from tests.helpers import load_module_from_repo


class _ReachedCreate(Exception):
    """Stop the real fixture before executing any server command."""


@pytest.mark.parametrize('module_name,prefix,width,entrypoint', [
    ('conanexiles', 'itconan', 8, 'test_conanexiles_lifecycle'),
    ('btserver', 'itbt', 8, 'test_btserver_native_workshop'),
    ('wreckfestserver', 'itwreck', 8, 'test_wreckfestserver_native_workshop'),
    ('stationeersserver', 'itstation', 7, 'test_stationeersserver_native_workshop'),
])
def test_workshop_fixture_preserves_random_suffix_identity(
    tmp_path, monkeypatch, module_name, prefix, width, entrypoint,
):
    from tests.integration_tests import conftest as helpers
    monkeypatch.setitem(sys.modules, 'conftest', helpers)
    for key in (
        'ALPHAGSM_TEST_RUNTIME_BACKEND', 'ALPHAGSM_CONAN_INSTALL_DIR',
        'ALPHAGSM_WRECKFESTSERVER_TEST_INSTALL', 'ALPHAGSM_WRECKFESTSERVER_TEST_CACHE',
        'ALPHAGSM_STATIONEERSSERVER_TEST_INSTALL', 'ALPHAGSM_BTSERVER_TEST_CACHE',
    ):
        monkeypatch.delenv(key, raising=False)
    lifecycle = load_module_from_repo(f'{module_name}_fixture_identity',
                                      f'tests/integration_tests/test_{module_name}.py')
    for helper in ('require_integration_opt_in', 'require_steamcmd_opt_in',
                   'require_command_for_runtime', 'require_command', 'require_proton'):
        if hasattr(lifecycle, helper):
            monkeypatch.setattr(lifecycle, helper, lambda *args, **kwargs: None)
    for helper in ('resolve_runtime_image', 'resolve_steamcmd_linux_runtime_image'):
        if hasattr(lifecycle, helper):
            monkeypatch.setattr(lifecycle, helper, lambda *args: 'fixture-image')
    if hasattr(lifecycle, 'effective_runtime_backend'):
        monkeypatch.setattr(lifecycle, 'effective_runtime_backend', lambda backend, **kwargs: backend)
    monkeypatch.setattr(lifecycle, 'write_config', lambda *args, **kwargs: None)
    monkeypatch.setattr(lifecycle, 'alphagsm_env', lambda *args: {})
    for helper in ('pick_free_tcp_port_group', 'pick_free_tcp_port'):
        if hasattr(lifecycle, helper):
            monkeypatch.setattr(lifecycle, helper, lambda *args: 27015)
    udp_ports = count(27017)
    if hasattr(lifecycle, 'pick_free_udp_port'):
        monkeypatch.setattr(lifecycle, 'pick_free_udp_port', lambda: next(udp_ports))
    names = []

    def capture_create(_env, server_name, *args):
        assert args == ('create', module_name)
        names.append(server_name)
        raise _ReachedCreate

    for helper in ('run_and_assert_ok', 'run_alphagsm'):
        if hasattr(lifecycle, helper):
            monkeypatch.setattr(lifecycle, helper, capture_create)
    fixtures = [
        ('docker', 'byf_w_v9'),  # Actual Conan failure: stripping '_' admits ']-'.
        ('docker', 'byfw__v9'),  # Same alphanumeric text, distinct random identity.
        ('process', 'by_fwv_9'),
        ('process', '________'),  # Also exposes punctuation with a seven-char slice.
        ('docker', 'abcdefgh'),
    ]
    for backend, suffix in fixtures:
        path = tmp_path / f'{entrypoint}[{backend}]-{suffix}'
        path.mkdir()
        with pytest.raises(_ReachedCreate):
            getattr(lifecycle, entrypoint)(path, backend)
    invalid = [name for name in names if not valid_local_name(name)
               or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,14}', name)]
    assert not invalid, f'Illegal fixture IDs: {invalid}'
    assert len(set(names)) == len(fixtures), 'Distinct random suffixes must retain distinct IDs'
    assert names == [(prefix + suffix[-width:])[:15] for _backend, suffix in fixtures]
