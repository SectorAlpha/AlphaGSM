"""CI diagnostic bridges stay out of binaries and bind sibling-container identity."""

import ast
from copy import deepcopy
import importlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from tests.helpers import REPO_ROOT


NAMESPACE = 'pid:[4026533000]'
CONTAINER_ROOT = '/server'
GAME = {'module': 'ns2server', 'build_id': '123456', 'map': 'ns2_summit',
        'mod_ids': ['7b9a2'], 'map_mod_validation': 'unavailable'}


def test_collected_server_import_graph_has_no_static_test_harness_dependency():
    build = ast.parse((REPO_ROOT / 'scripts/build_binary.py').read_text())
    packages = next(node.value for node in build.body if isinstance(node, ast.Assign)
                    and any(isinstance(name, ast.Name) and name.id == 'PACKAGES' for name in node.targets))
    assert 'server' in ast.literal_eval(packages), 'fixture must cover the actual collected binary package'
    forbidden = []
    for path in (REPO_ROOT / 'src/server').rglob('*.py'):
        for node in ast.walk(ast.parse(path.read_text())):
            names = ([node.module] if isinstance(node, ast.ImportFrom) and node.module else
                     [alias.name for alias in node.names] if isinstance(node, ast.Import) else [])
            for name in names:
                if name.split('.')[0] in ('tests', 'pytest'):
                    forbidden.append((str(path.relative_to(REPO_ROOT)), name))
    assert forbidden == [], 'PyInstaller follows static imports even under a frozen runtime guard: ' + str(forbidden)


@pytest.mark.parametrize('frozen,diagnostics_enabled', [(True, True), (False, False)])
def test_native_bridge_remains_source_only_and_explicitly_opted_in(tmp_path, monkeypatch, frozen, diagnostics_enabled):
    from server import ci_observation

    helpers = importlib.import_module('tests.integration_tests.runtime_diagnostics')
    calls = []
    monkeypatch.setattr(helpers, 'observe_native_install', lambda *_args, **_kwargs: calls.append(True))
    monkeypatch.setattr(sys, 'frozen', frozen, raising=False)
    monkeypatch.setenv('GITHUB_ACTIONS', 'true')
    monkeypatch.setenv('ALPHAGSM_CI_OBSERVATIONS', str(tmp_path / 'ledger'))
    monkeypatch.setenv('PYTEST_CURRENT_TEST', 'tests/integration_tests/test_ns2server.py::test_ns2server_lifecycle (call)')
    monkeypatch.delenv('ALPHAGSM_CI_SCRIPT', raising=False)
    if diagnostics_enabled:
        monkeypatch.setenv('ALPHAGSM_DIAGNOSTICS_DIR', str(tmp_path / 'diagnostics'))
    else:
        monkeypatch.delenv('ALPHAGSM_DIAGNOSTICS_DIR', raising=False)
    backend = type('ManagedSubprocessBackend', (), {})()
    ci_observation.observe_launch(process_backend=lambda: backend,
                                  command=['./x64/server_linux'], install_root='/unavailable')
    assert calls == []
    path, = (tmp_path / 'ledger').glob('*.launch')
    record = json.loads(path.read_text())
    assert set(record) == {'effective_backend', 'family', 'game_image_id', 'process_adapter',
                           'os', 'architecture', 'python_version'}
    assert record['effective_backend'] == 'process'
    if diagnostics_enabled:
        sidecar, = (tmp_path / 'diagnostics').glob('launch-runtime-*.json')
        assert json.loads(sidecar.read_text()).get('native_identity') is None


def test_embedded_process_collector_observes_native_pid_namespace(tmp_path):
    from tests.unit_tests.test_runtime_failure_diagnostics import _ns2_process_fixture

    helpers = importlib.import_module('tests.integration_tests.runtime_diagnostics')
    proc, process, install = _ns2_process_fixture(tmp_path)
    fields = ['S'] + ['0'] * 49
    fields[19] = '9001'
    (process / 'stat').write_text('31 (server_linux) ' + ' '.join(fields))
    (process / 'ns').mkdir()
    (process / 'ns/pid').symlink_to(NAMESPACE)
    evidence = helpers.collect_process_diagnostics(proc_root=proc, home_roots=[])
    row, = evidence['processes']
    assert row.get('pid_namespace') == NAMESPACE, 'the same self-contained collector must observe its target PID namespace'
    assert row['start_ticks'] == 9001
    assert row['observed_install_root'] == str(install)
    assert row['game_identity'] == GAME


@pytest.fixture
def sibling_container(tmp_path, monkeypatch):
    from server import ci_observation
    import server.runtime as runtime
    from tests.unit_tests.test_runtime_failure_diagnostics import _ns2_process_fixture

    helpers = importlib.import_module('tests.integration_tests.runtime_diagnostics')
    _proc, caller_process, install = _ns2_process_fixture(tmp_path)
    shutil.rmtree(caller_process)
    directory = tmp_path / 'diagnostics'
    monkeypatch.setenv('GITHUB_ACTIONS', 'true')
    monkeypatch.setenv('ALPHAGSM_CI_OBSERVATIONS', str(tmp_path / 'ledger'))
    monkeypatch.setenv('ALPHAGSM_DIAGNOSTICS_DIR', str(directory))
    monkeypatch.setenv('PYTEST_CURRENT_TEST', 'tests/integration_tests/test_ns2server.py::test_ns2server_lifecycle (call)')
    monkeypatch.delenv('ALPHAGSM_CI_SCRIPT', raising=False)
    monkeypatch.setattr(helpers, 'collect_process_diagnostics', lambda *_args, **_kwargs:
                        {'processes': [], 'resources': {}})
    state = {'mode': 'live', 'damage': None}
    calls = []
    real_run = subprocess.run
    selected = 'actual-sibling-ns2'

    def docker(command, **kwargs):
        if Path(command[0]).name == 'git':
            return real_run(command, **kwargs)
        calls.append((command, kwargs))
        assert selected in command, 'all native observations must address the actual selected sibling container'
        if '{{.Image}}' in command:
            output = 'sha256:' + 'b' * 64
        elif command[1] == 'exec':
            row = {'pid': 271, 'comm': 'server_linux', 'start_ticks': 9001,
                   'pid_namespace': NAMESPACE, 'observed_install_root': CONTAINER_ROOT,
                   'game_identity': deepcopy(GAME), 'crash_metadata': [],
                   'native_exit': {'status': 'unavailable', 'signal': None, 'exit_code': None}}
            if state['mode'] == 'zombie':
                row['native_exit'] = {'status': 'observed', 'signal': 11, 'exit_code': None}
            if state['damage'] == 'pid':
                row['pid'] = 999
            if state['damage'] == 'start_ticks':
                row['start_ticks'] = 9002
            if state['damage'] == 'root':
                row['observed_install_root'] = '/other-server'
            if state['damage'] == 'namespace':
                row['pid_namespace'] = 'pid:[4026533999]'
            output = json.dumps({'processes': [] if state['mode'] == 'empty' else [row],
                                 'pid_namespace': row['pid_namespace'], 'resources': {}})
        else:
            running = state['mode'] != 'exited'
            output = json.dumps({'Running': running, 'Status': 'running' if running else 'exited',
                                 'Pid': 998877 if running else 0, 'ExitCode': 0 if running else 139,
                                 'OOMKilled': False})
        return subprocess.CompletedProcess(command, 0, output, '')

    monkeypatch.setattr(ci_observation.subprocess, 'run', docker)
    spec = {'container_name': selected, 'runtime_family': 'steamcmd-linux',
            'command': ['./x64/server_linux', '-map', 'ns2_summit', '-mods', '7b9a2'],
            'working_dir': CONTAINER_ROOT, 'image': 'fixture-image',
            'mounts': [{'source': str(install), 'target': CONTAINER_ROOT, 'mode': 'rw'}]}

    def observe():
        runtime._observe_ci_launch(spec)
        return next(directory.glob('launch-runtime-*.json'))

    def seed():
        path = observe()
        launch = json.loads(path.read_text())
        identity = launch['native_identity']
        # Previously authenticated selected-container observation. Caller /proc
        # deliberately contains no game and cannot supply this namespace proof.
        identity.update(pid_namespace=NAMESPACE, container_root=CONTAINER_ROOT,
                        processes=[{'pid': 271, 'start_ticks': 9001, 'pid_namespace': NAMESPACE,
                                    'observed_install_root': CONTAINER_ROOT}])
        path.write_text(json.dumps(launch))
        return path

    def capture():
        return helpers.capture_failure_evidence(dict(os.environ), 'readiness', 'before_cleanup', 'exit_status')

    return SimpleNamespace(helpers=helpers, state=state, calls=calls, selected=selected,
                           directory=directory, install=install, observe=observe, seed=seed, capture=capture)


def test_launch_observation_gets_native_identity_from_selected_container_namespace(sibling_container):
    fixture = sibling_container
    path = fixture.observe()
    launch = json.loads(path.read_text())
    processes = launch['native_identity'].get('processes', [])
    assert processes, 'a manager/job container cannot observe the sibling game through its own /proc'
    assert any(row['pid'] == 271 and row['start_ticks'] == 9001 for row in processes)
    assert launch['native_identity'].get('pid_namespace') == NAMESPACE
    assert any(command[1] == 'exec' for command, _kwargs in fixture.calls)
    assert all(kwargs.get('timeout', 0) <= 10 for command, kwargs in fixture.calls if command[1] == 'exec')


def test_matching_container_observation_retains_root_namespace_and_native_signal(sibling_container):
    fixture = sibling_container
    fixture.seed()
    fixture.state['mode'] = 'zombie'
    payload = fixture.capture()
    assert payload is not None
    rows = payload['runtime']['native_processes']
    assert rows
    row = rows[0]
    assert row.get('start_ticks') == 9001, 'do not discard the selected process start-time binding'
    assert row.get('pid_namespace') == NAMESPACE
    assert row.get('observed_install_root') == CONTAINER_ROOT
    assert row['pid'] == 271
    assert row['native_exit'] == {'status': 'observed', 'signal': 11, 'exit_code': None}
    assert row['game_identity'] == GAME


@pytest.mark.parametrize('mode', ['empty', 'exited'])
def test_container_namespace_binding_survives_empty_or_exited_probe(sibling_container, mode, monkeypatch):
    fixture = sibling_container
    fixture.seed()
    crash = fixture.install / 'core.271'
    crash.write_text('raw-memory-never-open')
    real_open = Path.open

    def guarded_open(path, *args, **kwargs):
        assert path != crash, 'crash presence/stat metadata must never open raw memory'
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'open', guarded_open)
    fixture.state['mode'] = mode
    payload = fixture.capture()
    assert payload is not None
    rows = payload['runtime']['native_processes']
    assert rows
    row = rows[0]
    assert row.get('start_ticks') == 9001, 'retain the previously observed container process identity after loss of visibility'
    assert row.get('pid_namespace') == NAMESPACE
    assert row.get('observed_install_root') == CONTAINER_ROOT
    assert row['pid'] == 271
    assert row['game_identity'] == GAME
    assert row['native_exit']['status'] == 'unavailable'
    assert payload['runtime']['native_exit_signal'] is None
    assert {item['kind'] for item in row['crash_metadata']} == {'core'}
    assert 'raw-memory-never-open' not in json.dumps(payload)


@pytest.mark.parametrize('damage', ['pid', 'start_ticks', 'root', 'namespace'])
def test_unrelated_or_reused_container_process_cannot_supply_native_exit(sibling_container, damage):
    fixture = sibling_container
    fixture.seed()
    fixture.state.update(mode='zombie', damage=damage)
    payload = fixture.capture()
    assert payload is not None
    rows = payload['runtime']['native_processes']
    assert rows
    assert all(row.get('native_exit', {}).get('status') == 'unavailable' for row in rows), (
        'reject an observed native exit whose selected-container ' + damage + ' binding changed')
    assert all(row.get('native_exit', {}).get('signal') is None for row in rows)
    assert payload['runtime']['native_exit_signal'] is None
    assert rows[0].get('start_ticks') == 9001
    assert rows[0].get('pid_namespace') == NAMESPACE
    assert rows[0].get('observed_install_root') == CONTAINER_ROOT


def test_native_process_not_yet_visible_is_unavailable_without_observation_retry(sibling_container):
    fixture = sibling_container
    fixture.state['mode'] = 'empty'
    fixture.observe()
    launch_execs = [call for call in fixture.calls if call[0][1] == 'exec']
    assert len(launch_execs) <= 1, 'observability cannot add readiness waits or repeated game probes'
    payload = fixture.capture()
    assert payload is not None
    rows = payload['runtime'].get('native_processes', [])
    assert all(row.get('native_exit', {}).get('status') == 'unavailable' for row in rows)
    assert all(row.get('native_exit', {}).get('signal') is None for row in rows)
    assert payload['runtime']['native_exit_signal'] is None


@pytest.mark.parametrize('field', ['install_device', 'install_inode'])
def test_selected_container_exit_rejects_invalid_retained_install_root(sibling_container, field):
    fixture = sibling_container
    path = fixture.seed()
    launch = json.loads(path.read_text())
    # These retained numbers describe the caller-visible selected mount source.
    # Validate them against that same source, never against container st_dev/ino.
    launch['native_identity'][field] += 1
    path.write_text(json.dumps(launch))
    fixture.state['mode'] = 'zombie'
    payload = fixture.capture()
    assert payload is not None
    assert payload['runtime']['container_name'] == fixture.selected
    assert payload['runtime']['state']['Running'] is True
    rows = payload['runtime'].get('native_processes', [])
    assert all(row.get('native_exit', {}).get('status') == 'unavailable' for row in rows), (
        'matching container PID/namespace/path cannot override invalid retained root ' + field)
    assert all(row.get('native_exit', {}).get('signal') is None for row in rows)
    assert payload['runtime']['native_exit_signal'] is None
