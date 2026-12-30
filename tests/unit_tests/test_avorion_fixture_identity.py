"""Parametrized temporary paths must not become invalid Avorion galaxies."""

from pathlib import Path
import re
import sys

from gamemodules import avserver
from gamemodules.avserver import workshop
from tests.helpers import load_module_from_repo
from tests.unit_tests.gamemodules.helpers import DummyServer


def test_underscore_bearing_parameter_paths_get_distinct_safe_configured_galaxies(tmp_path, monkeypatch):
    from tests.integration_tests import conftest as helpers  # pylint: disable=import-outside-toplevel
    monkeypatch.setitem(sys.modules, 'conftest', helpers)
    lifecycle = load_module_from_repo('avorion_fixture_identity',
                                      'tests/integration_tests/test_avserver.py')
    leaf = 'test_avserver_native_workshop[docker]-za_ey5_k'
    paths = [tmp_path / 'first' / leaf, tmp_path / 'second' / leaf,
             tmp_path / 'test_avserver_native_workshop[docker]-zaey5_k_',
             tmp_path / 'test_avserver_native_workshop[process]-café__A_b']
    names = []
    for index, path in enumerate(paths):
        name = lifecycle._fixture_server_name(path)  # pylint: disable=protected-access
        assert re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,14}', name), name
        assert lifecycle._fixture_server_name(path) == name  # pylint: disable=protected-access
        server = DummyServer(name)
        avserver.configure(server, ask=False, port=27000 + index * 25, dir=str(path / 'server'))
        assert server.data['galaxy'] == name
        config = Path(workshop._config_path(server))  # pylint: disable=protected-access
        assert config == Path('galaxies') / name / 'modconfig.lua'
        names.append(name)
    assert len(set(names)) == len(paths), 'Independent fixtures must have independent galaxies'
