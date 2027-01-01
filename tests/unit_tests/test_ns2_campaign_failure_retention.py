"""Keep the actual child failure after the bounded recent history rolls over."""

import json
from pathlib import Path
import subprocess

import pytest

from tests.campaign_metadata_fixtures import child_record, records
from tests.unit_tests.test_ns2_campaign_wiring import _actual_loop


@pytest.mark.parametrize('scenario', ['validated-first', 'raw-second', 'malformed-second'])
def test_actual_loop_retains_detailed_http_failure_and_uses_fallback_only_for_its_call(tmp_path, monkeypatch, scenario):
    """Replay real parent transport, recorder and loop; only Docker/CLI are fake."""
    from tests.smoke_tests import ns2_workshop

    ns2, env, clock, sleeps = _actual_loop(tmp_path, monkeypatch)
    actual_recorder_class = ns2.Ns2ProbeRecorder
    recorders = []
    transport_calls = []
    maplist_calls = []
    info_calls = []

    def capture_recorder(*args, **kwargs):
        recorder = actual_recorder_class(*args, **kwargs)
        recorders.append(recorder)
        return recorder

    def transport(command, **kwargs):
        assert command[:6] == ['docker', 'exec', '-i', 'selected-ns2-container', 'python3', '-c']
        assert kwargs['timeout'] == 20 and kwargs['check'] is True
        context = json.loads(kwargs['input'])[4]
        transport_calls.append(context)
        phase = context['phase']
        if phase == 'maplist':
            maplist_calls.append(context)
        first_failure = phase == 'maplist' and len(maplist_calls) == 1
        unobserved_second_failure = (scenario != 'validated-first' and phase == 'maplist'
                                    and len(maplist_calls) == 2)
        row = child_record(phase=phase, probe_id=context['probe_id'], attempt=context['attempt'],
                           elapsed_seconds=0.1, remaining_seconds=context['remaining_seconds'],
                           outcome='failed' if first_failure else 'succeeded',
                           exception_category='http' if first_failure else None,
                           http_status=503 if first_failure else 200, docker_exit=1 if first_failure else 0)
        stderr = 'NS2_ENGINE_HTTP_META ' + json.dumps(row) + '\n'
        if unobserved_second_failure:
            stderr = ('private-raw-child-diagnostic' if scenario == 'raw-second'
                      else 'NS2_ENGINE_HTTP_META {private-malformed}\n')
        if first_failure or unobserved_second_failure:
            raise subprocess.CalledProcessError(1, command, output='private-child-response', stderr=stderr)
        output = {} if phase == 'change_map' else [{'name': 'ns2_jambi', 'modId': 129599221}]
        return subprocess.CompletedProcess(command, 0, json.dumps(output), stderr)

    def info(_env, _server, operation, *_args, **_kwargs):
        assert operation == 'info', 'the regression must not introduce extra queries or rich diagnostics'
        info_calls.append(operation)
        # Seventy-five existing polling iterations give >64 later successful
        # native probes and force eviction from the recorder's recent history.
        loaded = len(info_calls) == 75
        return subprocess.CompletedProcess([], 0,
            json.dumps({'protocol': 'a2s', 'port': 27016, 'map': 'ns2_jambi' if loaded else 'ns2_summit'}), '')

    monkeypatch.setattr(ns2, 'Ns2ProbeRecorder', capture_recorder)
    monkeypatch.setattr(ns2_workshop.subprocess, 'run', transport)
    monkeypatch.setattr(ns2, 'read_map_origins', ns2_workshop.read_map_origins)
    monkeypatch.setattr(ns2, 'change_map', ns2_workshop.change_map)
    monkeypatch.setattr(ns2, 'run_alphagsm', info)
    ns2._verify_workshop_execution(env, 'alpha', ['129599221'], 27016, 27017,
                                   host='127.0.0.1', container_name='selected-ns2-container')

    assert len(recorders) == 1 and len(maplist_calls) == 75 and len(info_calls) == 75
    assert len(sleeps) == 74 and all(delay == 2 for delay in sleeps)
    assert sum(sleeps) == 148 and clock[0] == 248.0, 'the existing 300s loop budget remains unchanged'
    assert len([call for call in transport_calls if call['phase'] == 'finalorigin']) == 1
    original_probe = maplist_calls[0]['probe_id']
    recent = recorders[0].snapshot()['events']
    assert len(recent) <= 64 and all(row['probe_id'] != original_probe for row in recent), (
        'the fixture must evict the original child event from bounded recent history')
    retained = recorders[0].snapshot()['last_failure_by_phase']['maplist']
    persisted = records(Path(env['ALPHAGSM_DIAGNOSTICS_DIR']), '.ns2-engine-http.jsonl')
    persisted_failures = [row for row in persisted if row['phase'] == 'maplist' and row['outcome'] == 'failed']
    assert len(persisted) <= 64 and persisted_failures, 'the phase failure must survive actual stream rollover'
    assert 'private-' not in json.dumps(persisted)
    if scenario == 'validated-first':
        assert (retained['http_status'], retained['docker_exit'], retained['probe_id']) == (503, 1, original_probe), (
            'a generic catch record must not overwrite the accepted HTTP503/childexit1 for the same call')
        assert retained in persisted_failures
    else:
        assert retained['attempt'] == 2 and retained['outcome'] == 'failed'
        assert retained['exception_category'] == 'child_exit' and retained['http_status'] is None
        assert retained in persisted_failures, (
            'accepted metadata from a previous call must not suppress fallback for this raw/malformed call')
