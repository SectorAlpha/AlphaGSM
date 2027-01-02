"""Exercise the real Docker diagnostic producer through campaign consumers."""

from copy import deepcopy
import json
from pathlib import Path
import subprocess

import pytest

from tests.campaign_metadata_fixtures import (
    ASA_CASE, CAMPAIGN, CHECKOUT, NS2_CASE, TRIAL, environment, game,
    provenance, required,
)
from tests.unit_tests.test_diagnostic_packaging_and_container_namespace import sibling_container


SAFE_FIELDS = {'Status', 'Running', 'ExitCode', 'OOMKilled', 'Pid', 'StartedAt', 'FinishedAt'}
TIMESTAMPS = [
    ('2027-01-01T00:00:00Z', '0001-01-01T00:00:00Z'),
    ('2027-01-01T00:00:00.123456789Z', '0001-01-01T00:00:00Z'),
    ('2027-01-01T00:00:00.123Z', '2027-01-01T00:00:04.500000000Z'),
]


def _producer_pipeline(fixture, tmp_path, monkeypatch, *, case=NS2_CASE, timestamps=TIMESTAMPS[0]):
    """Fake Docker inspect/exec only; retain the actual collector and selection."""
    from server import ci_observation

    env = environment(tmp_path, case)
    env['ALPHAGSM_DIAGNOSTICS_DIR'] = str(fixture.directory)
    env['ALPHAGSM_PROTOCOL_DIAGNOSTICS_DIR'] = str(fixture.directory)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(fixture.helpers, '_source_identity', lambda _env: provenance())
    original_docker = fixture.helpers.subprocess.run
    raw_states = []

    def docker(command, **kwargs):
        result = original_docker(command, **kwargs)
        if command[0] == 'docker' and command[1] == 'inspect' and '{{.Image}}' not in command:
            template = command[command.index('--format') + 1]
            assert all('.State.' + key in template for key in SAFE_FIELDS), (
                'the test must use the real complete seven-field inspect projection')
            state = json.loads(result.stdout)
            state.update(StartedAt=timestamps[0], FinishedAt=timestamps[1],
                         Error='private-runtime-error', Health={'Log': ['private-health-log']},
                         Args=['private-launch-argument'], Env=['PRIVATE=private-environment'])
            raw_states.append(deepcopy(state))
            return subprocess.CompletedProcess(command, 0, json.dumps(state), '')
        if command[0] == 'docker' and command[1] == 'exec':
            payload = json.loads(result.stdout)
            payload['resources'] = {'memory_total_kib': 4096, 'memory_available_kib': 2048,
                                    'load_average': [1.0, 0.5, 0.1]}
            return subprocess.CompletedProcess(command, 0, json.dumps(payload), '')
        return result

    monkeypatch.setattr(fixture.helpers.subprocess, 'run', docker)
    if case == NS2_CASE:
        fixture.seed()
    else:
        # ASA uses the real existing launch observer without an NS2 native game.
        ci_observation.observe_launch(container=fixture.selected, family='wine-proton')
    selected = fixture.helpers._selected_runtime(env, {'processes': [], 'resources': {}})
    assert raw_states, 'actual collect_docker_runtime_diagnostics must consume fake inspect output'
    assert set(selected['state']) == SAFE_FIELDS
    assert selected['state']['StartedAt'] == timestamps[0]
    assert selected['state']['FinishedAt'] == timestamps[1]
    assert 'private-' not in json.dumps(selected)
    assert all(kwargs['timeout'] <= 10 for command, kwargs in fixture.calls if command[0] == 'docker')
    return env, selected


@pytest.mark.parametrize('timestamps', TIMESTAMPS)
def test_actual_docker_seven_field_state_enables_ns2_recorder_and_artifact_selection(sibling_container, tmp_path, monkeypatch, timestamps):
    env, selected = _producer_pipeline(sibling_container, tmp_path, monkeypatch, timestamps=timestamps)
    native, = selected['native_processes']
    assert native['pid'] == 271 and native['start_ticks'] == 9001
    assert native['pid_namespace'] == 'pid:[4026533000]' and native['observed_install_root'] == '/server'
    recorder = required('Ns2ProbeRecorder')(env, selected_runtime=selected, game_identity=game())
    assert recorder.enabled, 'the actual safe Docker producer state must satisfy the consumer schema'
    row = recorder.record('maplist', 'failed', probe_id='e' * 32, attempt=1, elapsed=0.1,
                          remaining=299.9, http_status=503, docker_exit=1, exception_category='http')
    assert row is not None and row['selected_runtime']['state'] == selected['state']
    binding = dict(campaign_id=CAMPAIGN, trial_id=TRIAL, logical_case=NS2_CASE, provenance=provenance(),
                   selected_runtime=selected, game_identity=game())
    paths = required('metadata_artifact_paths')(Path(env['ALPHAGSM_DIAGNOSTICS_DIR']), expected=binding)
    assert any(path.name.endswith('.ns2-engine-http.jsonl') for path in paths)
    persisted = [json.loads(line) for path in paths for line in path.read_text().splitlines()]
    assert all(record['selected_runtime']['state'] == selected['state'] for record in persisted)


@pytest.mark.parametrize('timestamps', TIMESTAMPS[:2])
def test_asa_actual_docker_state_survives_call_failure_capture_and_target_selection(sibling_container, tmp_path, monkeypatch, timestamps):
    env, selected = _producer_pipeline(sibling_container, tmp_path, monkeypatch, case=ASA_CASE, timestamps=timestamps)
    target, execution = '1' * 32, '2' * 32
    required('campaign_event')(env, 'target_query_begin', command_id=target)
    event = {'schema_version': 1, 'command_id': target, 'execution_id': execution, 'protocol': 'source_rcon',
             'operation': 'query', 'stage': 'auth_header', 'status': 'failed', 'exception_category': 'timeout',
             'elapsed_seconds': 1.0, 'remaining_seconds': 0.0, 'checkout_sha': CHECKOUT,
             'source_sha256': provenance()['source_sha256']['src/utils/query.py']}
    directory = Path(env['ALPHAGSM_DIAGNOSTICS_DIR'])
    protocol = directory / (target + '-' + execution + '.protocol.jsonl')
    protocol.write_text(json.dumps(event) + '\n')
    failure = sibling_container.helpers.capture_failure_evidence(env, 'query', 'command', 'exit_status',
        command_id=target, elapsed=1.0, remaining=0.0, failure_reason='command_failed')
    assert failure is not None and failure['runtime']['state'] == selected['state']
    assert failure['runtime']['family'] == 'wine-proton' and failure['runtime']['native_processes'] == []
    assert failure['protocol_evidence']['execution_ids'] == [execution]
    binding = dict(campaign_id=CAMPAIGN, trial_id=TRIAL, logical_case=ASA_CASE, provenance=provenance(),
                   selected_runtime=selected, target_command_id=target)
    paths = required('metadata_artifact_paths')(directory, expected=binding)
    assert protocol in paths
    assert any(path.name.endswith('.failure.jsonl') for path in paths), (
        'actual safe StartedAt/FinishedAt must not discard the validated target call failure')


@pytest.mark.parametrize('field,value', [
    ('Error', 'private-runtime-error'), ('Health', {'Log': ['private-health-log']}),
    ('Args', ['private-launch-argument']), ('Env', ['PRIVATE=private-environment']),
    ('Status', {'private': 'state'}), ('Running', 'true'), ('ExitCode', True),
    ('Pid', '271'), ('OOMKilled', 0),
])
def test_campaign_consumers_reject_raw_unknown_state_fields_and_wrong_types_after_real_projection(sibling_container, tmp_path, monkeypatch, field, value):
    env, selected = _producer_pipeline(sibling_container, tmp_path, monkeypatch)
    selected['state'][field] = value
    recorder = required('Ns2ProbeRecorder')(env, selected_runtime=selected, game_identity=game())
    assert not recorder.enabled
    assert recorder.record('maplist', 'failed', probe_id='e' * 32, attempt=1,
        elapsed=0.1, remaining=299.9, exception_category='transport') is None


@pytest.mark.parametrize('field,value', [
    ('StartedAt', None), ('StartedAt', True), ('StartedAt', []), ('StartedAt', 'private-timestamp'),
    ('StartedAt', '2027-99-01T00:00:00Z'), ('FinishedAt', False),
    ('FinishedAt', '0001-01-01T00:00:00'), ('FinishedAt', '2027-01-01T00:00:00Zprivate'),
])
def test_campaign_consumers_reject_malformed_docker_timestamps_after_real_projection(sibling_container, tmp_path, monkeypatch, field, value):
    env, selected = _producer_pipeline(sibling_container, tmp_path, monkeypatch)
    selected['state'][field] = value
    recorder = required('Ns2ProbeRecorder')(env, selected_runtime=selected, game_identity=game())
    assert not recorder.enabled
    assert recorder.record('maplist', 'failed', probe_id='e' * 32, attempt=1,
        elapsed=0.1, remaining=299.9, exception_category='transport') is None
