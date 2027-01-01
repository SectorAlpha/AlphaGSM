"""Native evidence survives the loss of live /proc links and container exec."""

import importlib
import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from tests.unit_tests.test_runtime_failure_diagnostics import _ns2_process_fixture


@pytest.mark.parametrize('backend,dead', [('process', False), ('process', True), ('docker', True)])
def test_observed_ns2_install_identity_survives_native_exit(tmp_path, monkeypatch, backend, dead):
    from server import ci_observation
    import server.runtime as runtime

    diagnostics = importlib.import_module('tests.integration_tests.runtime_diagnostics')
    proc, process, install = _ns2_process_fixture(tmp_path)
    live_stat = ['S'] + ['0'] * 49
    live_stat[19] = '42'  # Stable kernel start time binds the launch PID through exit.
    (process / 'stat').write_text('31 (server_linux) ' + ' '.join(live_stat))
    directory = tmp_path / 'diagnostics'
    monkeypatch.setenv('GITHUB_ACTIONS', 'true')
    monkeypatch.setenv('ALPHAGSM_CI_OBSERVATIONS', str(tmp_path / 'launches'))
    monkeypatch.setenv('ALPHAGSM_DIAGNOSTICS_DIR', str(directory))
    monkeypatch.setenv('PYTEST_CURRENT_TEST', 'tests/integration_tests/test_ns2server.py::test_ns2server_lifecycle (call)')
    monkeypatch.delenv('ALPHAGSM_CI_SCRIPT', raising=False)
    original_collect = diagnostics.collect_process_diagnostics
    monkeypatch.setattr(diagnostics, 'collect_process_diagnostics', lambda *args, **kwargs:
                        original_collect(proc_root=proc, home_roots=[]))
    commands = []
    original_run = subprocess.run

    def docker(command, **_kwargs):
        if Path(command[0]).name == 'git':
            return original_run(command, **_kwargs)
        commands.append(command)
        assert 'exec' not in command, 'an exited container cannot supply native metadata through exec'
        output = 'sha256:' + 'b' * 64 if '{{.Image}}' in command else json.dumps({
            'Running': False, 'Status': 'exited', 'ExitCode': 139, 'OOMKilled': False})
        return subprocess.CompletedProcess(command, 0, output, '')

    monkeypatch.setattr(ci_observation.subprocess, 'run', docker)
    command = ['./x64/server_linux', '-map', 'ns2_summit', '-mods', '7b9a2',
               '-webpassword', 'credential-never-collect']
    if backend == 'process':
        module = SimpleNamespace(__name__='gamemodules.ns2server',
                                 get_start_command=lambda *_args, **_kwargs: (command, str(install)))
        server = SimpleNamespace(name='ns2fixture', module=module,
                                 data={'dir': str(install), 'exe_name': 'x64/server_linux', 'startmap': 'ns2_summit'})
        monkeypatch.setattr(runtime, 'assert_host_install_requirements', lambda *_args, **_kwargs: None)
        monkeypatch.setattr(runtime.platform_support, 'validate_process_command', lambda *_args, **_kwargs: None)
        monkeypatch.setattr(runtime.screen, 'start_screen', lambda *_args, **_kwargs: None)
        adapter = type('ManagedSubprocessBackend', (), {})()
        monkeypatch.setattr(runtime.screen, 'get_backend', lambda: adapter)
        runtime.ProcessRuntime().start(server)
    else:
        # This is the real successful container-launch observation entrypoint,
        # with the actual mount identity and command, before the container dies.
        runtime._observe_ci_launch({'container_name': 'actual-ns2-container',
                                   'runtime_family': 'steamcmd-linux', 'command': command,
                                   'working_dir': '/server', 'image': 'fixture-image',
                                   'mounts': [{'source': str(install), 'target': '/server', 'mode': 'rw'}],
                                   'env': {'PRIVATE_VALUE': 'credential-never-collect'}})
    crash = install / 'core.31'
    stack = install / 'server.stackdump'
    crash.write_text('raw-memory-never-open')
    stack.write_text('raw-stack-never-open')
    if dead:
        (process / 'exe').unlink()
        (process / 'cwd').unlink()
        (process / 'cmdline').write_bytes(b'')
        fields = ['Z'] + ['0'] * 48 + ['11']
        fields[19] = '42'
        (process / 'stat').write_text('31 (server_linux) ' + ' '.join(fields))
    original_open = Path.open

    def no_memory_reads(path, *args, **kwargs):
        assert path not in (crash, stack), 'native diagnostics may stat crash files, never open them'
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'open', no_memory_reads)
    payload = diagnostics.capture_failure_evidence(dict(os.environ), 'readiness', 'before_cleanup', 'exit_status')
    assert payload is not None
    native = payload['runtime'].get('native_processes', [])
    assert native, 'selected process and exited Docker runtimes must retain observed native identity'
    row = native[0]
    assert row['game_identity']['module'] == 'ns2server'
    assert row['game_identity']['build_id'] == '123456'
    assert row['game_identity']['map'] == 'ns2_summit'
    assert row['game_identity']['mod_ids'] == ['7b9a2']
    assert row['game_identity']['map_mod_validation'] == 'unavailable'
    assert {item['kind'] for item in row['crash_metadata']} == {'core', 'stack'}
    if dead and backend == 'process':
        assert row['native_exit']['status'] == 'observed'
        assert row['native_exit']['signal'] == 11
    if backend == 'docker':
        assert payload['runtime']['state']['ExitCode'] == 139
        assert payload['runtime']['native_exit_signal'] is None
        assert not any('exec' in command for command in commands)
    serialized = json.dumps(payload)
    assert 'credential-never-collect' not in serialized
    assert 'raw-memory-never-open' not in serialized
    assert 'raw-stack-never-open' not in serialized
