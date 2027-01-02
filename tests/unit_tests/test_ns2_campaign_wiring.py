"""Replay the owning NS2 Workshop loop with fake engine and CLI responses."""

import importlib
import json
from pathlib import Path
import subprocess
import sys

import pytest

from tests.campaign_metadata_fixtures import (
    child_record, environment, game, helpers, provenance, records, required, runtime,
)
from tests.helpers import load_module_from_repo


def _actual_loop(tmp_path, monkeypatch):
    recorder_class = required('Ns2ProbeRecorder')
    harness = importlib.import_module('tests.integration_tests.conftest')
    monkeypatch.setitem(sys.modules, 'conftest', harness)
    ns2 = load_module_from_repo('campaign_actual_ns2', 'tests/integration_tests/test_ns2server.py')
    env = environment(tmp_path)
    monkeypatch.setattr(helpers(), '_source_identity', lambda _env: provenance())
    selected = runtime()
    selected['native_processes'][0]['game_identity'] = {
        'module': 'ns2server', 'build_id': '123456', 'map': 'ns2_jambi',
        'mod_ids': [format(129599221, 'x')], 'map_mod_validation': 'unavailable'}
    monkeypatch.setattr(helpers(), '_selected_runtime', lambda *_args, **_kwargs: selected)
    monkeypatch.setattr(helpers(), 'collect_process_diagnostics', lambda *_args, **_kwargs:
                        {'processes': [], 'resources': {}})
    clock = [100.0]
    sleeps = []
    monkeypatch.setattr(ns2.time, 'monotonic', lambda: clock[0])

    def sleep(seconds):
        sleeps.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(ns2.time, 'sleep', sleep)
    assert getattr(ns2, 'Ns2ProbeRecorder', None) is recorder_class, (
        'the actual NS2 loop must use the owning recorder, not parallel diagnostic-only loop logic')
    return ns2, env, clock, sleeps


@pytest.mark.parametrize('failed_phase', ['maplist', 'origin_check', 'change_map', 'map_query', 'finalorigin'])
def test_actual_loop_retains_failed_phase_then_success_without_extending_budget(tmp_path, monkeypatch, failed_phase):
    from tests.smoke_tests import ns2_workshop

    ns2, env, clock, sleeps = _actual_loop(tmp_path, monkeypatch)
    failures = [False]
    transported = []
    origin_checks = [0]

    def fail_once(phase):
        if phase == failed_phase and not failures[0]:
            failures[0] = True
            raise OSError('private-probe-failure')

    def transport(command, **kwargs):
        assert command[:5] == ['docker', 'exec', '-i', 'selected-ns2-container', 'python3']
        context = json.loads(kwargs['input'])[4]
        phase = context['phase']
        assert phase in ('maplist', 'change_map', 'finalorigin')
        transported.append(context)
        assert 0 <= context['remaining_seconds'] <= 300
        failed = phase == failed_phase and not failures[0]
        if failed:
            failures[0] = True
        row = child_record(phase=phase, probe_id=context['probe_id'], attempt=context['attempt'],
                           elapsed_seconds=0.1, remaining_seconds=context['remaining_seconds'],
                           outcome='failed' if failed else 'succeeded',
                           exception_category='http' if failed else None,
                           http_status=503 if failed else 200, docker_exit=1 if failed else 0)
        stdout = json.dumps({} if phase == 'change_map' else [{'name': 'ns2_jambi', 'modId': 129599221}])
        stderr = 'NS2_ENGINE_HTTP_META ' + json.dumps(row) + '\n'
        if failed:
            raise subprocess.CalledProcessError(1, command, output='private-child-output', stderr=stderr)
        return subprocess.CompletedProcess(command, 0, stdout, stderr)

    def origin(payload, map_name, item):
        origin_checks[0] += 1
        assert map_name == 'ns2_jambi' and item == '129599221'
        # The first attribution check is distinct from HTTP maplist and finalorigin.
        if origin_checks[0] == 1:
            fail_once('origin_check')
        assert payload[0]['modId'] == 129599221

    def info(_env, _server, operation, *_args, **_kwargs):
        assert operation == 'info', 'a successful campaign must not add doctor/log or testcase retry commands'
        if failed_phase == 'map_query' and not failures[0]:
            failures[0] = True
            return subprocess.CompletedProcess([], 1, 'private-cli-output', '')
        return subprocess.CompletedProcess([], 0,
            json.dumps({'protocol': 'a2s', 'port': 27016, 'map': 'ns2_jambi'}), '')

    monkeypatch.setattr(ns2_workshop.subprocess, 'run', transport)
    monkeypatch.setattr(ns2, 'read_map_origins', ns2_workshop.read_map_origins)
    monkeypatch.setattr(ns2, 'assert_map_origin', origin)
    monkeypatch.setattr(ns2, 'change_map', ns2_workshop.change_map)
    monkeypatch.setattr(ns2, 'run_alphagsm', info)
    ns2._verify_workshop_execution(env, 'alpha', ['129599221'], 27016, 27017,
                                   host='127.0.0.1', container_name='selected-ns2-container')
    assert failures[0], 'fixture must actually exercise its named failed phase'
    rows = records(Path(env['ALPHAGSM_DIAGNOSTICS_DIR']), '.ns2-engine-http.jsonl')
    failures = [row for row in rows if row['phase'] == failed_phase and row['outcome'] == 'failed']
    assert failures, 'the real loop must preserve each distinct failed phase'
    assert any(row['phase'] == 'finalorigin' and row['outcome'] == 'succeeded' for row in rows)
    assert all(row['game_identity'] == game() for row in rows)
    assert all(row['selected_runtime']['container_name'] == 'selected-ns2-container' for row in rows)
    assert all(row['provenance'] == provenance() for row in rows)
    assert not sleeps or all(seconds == 2 for seconds in sleeps), 'existing poll delay remains exactly two seconds'
    assert clock[0] <= 104, 'only the existing loop, without added readiness/backoff budgets'
    assert not any('private-' in json.dumps(row) for row in rows)


def test_actual_ns2_campaign_deadline_keeps_300s_and_suppresses_raw_failure_logs(tmp_path, monkeypatch):
    ns2, env, clock, sleeps = _actual_loop(tmp_path, monkeypatch)
    commands = []

    def origins(*_args, **_kwargs):
        raise OSError('private-http-error')

    def info(_env, _server, operation, *_args, **_kwargs):
        commands.append(operation)
        if operation == 'logs':
            return subprocess.CompletedProcess([], 0, 'private-raw-game-log', '')
        return subprocess.CompletedProcess([], 1, 'private-info-output', '')

    monkeypatch.setattr(ns2, 'read_map_origins', origins)
    monkeypatch.setattr(ns2, 'run_alphagsm', info)
    with pytest.raises(pytest.fail.Exception) as caught:
        ns2._verify_workshop_execution(env, 'alpha', ['129599221'], 27016, 27017,
                                       host='127.0.0.1', container_name='selected-ns2-container')
    assert clock[0] == 400.0 and sum(sleeps) == 300.0
    assert commands == ['info'] * 150
    assert 'private-' not in str(caught.value), 'metadata-only failure must not embed exception text or log bodies'
    rows = records(Path(env['ALPHAGSM_DIAGNOSTICS_DIR']), '.ns2-engine-http.jsonl')
    assert rows and len(rows) <= 64
    assert any(row['phase'] == 'maplist' and row['outcome'] == 'failed' for row in rows)
