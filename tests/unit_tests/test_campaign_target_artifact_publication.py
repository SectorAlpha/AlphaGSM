"""Supplemental RED: publish only the actual post-ready query's safe evidence."""

from copy import deepcopy
import json
from pathlib import Path

import pytest

from tests.campaign_metadata_fixtures import (
    ASA_CASE, CAMPAIGN, CHECKOUT, IMAGE, TRIAL, asa_install, child_record,
    environment, expected, helpers, provenance, required, runtime,
)


TARGET = '1' * 32
EXECUTION = '2' * 32


def _event(stage='auth_header'):
    return {'schema_version': 1, 'command_id': TARGET, 'execution_id': EXECUTION,
            'protocol': 'source_rcon', 'operation': 'query', 'stage': stage,
            'status': 'failed', 'exception_category': 'timeout',
            'elapsed_seconds': 1.0, 'remaining_seconds': 0.0,
            'checkout_sha': CHECKOUT,
            'source_sha256': provenance()['source_sha256']['src/utils/query.py']}


def _wine_runtime():
    return {'status': 'observed', 'effective_backend': 'docker', 'family': 'wine-proton',
            'container_name': 'selected-asa-container', 'game_image_id': IMAGE,
            'native_exit_signal': None, 'native_processes': [],
            'state': {'Status': 'running', 'Running': True, 'ExitCode': 0, 'OOMKilled': False},
            'resources': {'memory_total_kib': 4096, 'memory_available_kib': 2048,
                          'load_average': [1.0, 0.5, 0.1]}}


def _failure():
    return {'schema_version': 1, 'command_id': TARGET, 'operation': 'query', 'phase': 'command',
            'exception_category': 'exit_status', 'failure_reason': 'command_failed',
            'elapsed_seconds': 1.0, 'remaining_seconds': 0.0, 'provenance': provenance(),
            'runtime': _wine_runtime(), 'resources': {'memory_total_kib': 4096,
                'memory_available_kib': 2048, 'load_average': [1.0, 0.5, 0.1]},
            'protocol_evidence': {'status': 'observed', 'execution_ids': [EXECUTION], 'server_silence': None},
            'readiness_timeline': []}


def _stage(tmp_path, monkeypatch):
    directory = tmp_path / 'selected'
    directory.mkdir()
    anchor = dict(schema_version=1, stream='campaign', campaign_id=CAMPAIGN, trial_id=TRIAL,
                  logical_case=ASA_CASE, provenance=provenance(), trial=1,
                  phase='target_query_begin', command_id=TARGET)
    anchor_path = directory / 'target.campaign.jsonl'
    anchor_path.write_text(json.dumps(anchor) + '\n')
    protocol = directory / (TARGET + '-' + EXECUTION + '.protocol.jsonl')
    protocol.write_text(json.dumps(_event()) + '\n')
    failure = directory / (TARGET + '-' + '3' * 32 + '.failure.jsonl')
    failure.write_text(json.dumps(_failure()) + '\n')
    binding = dict(campaign_id=CAMPAIGN, trial_id=TRIAL, logical_case=ASA_CASE,
                   provenance=provenance(), selected_runtime=_wine_runtime(), target_command_id=TARGET)
    return directory, anchor_path, protocol, failure, binding


def test_new_asa_build_and_all_boundaries_remain_publishable_before_target_stream_selection(tmp_path, monkeypatch):
    env = environment(tmp_path, ASA_CASE)
    monkeypatch.setattr(helpers(), '_source_identity', lambda _env: provenance())
    root = asa_install(tmp_path)
    build = required('capture_asa_build')(env, root, stock_no_mods=True)
    for phase in ('readiness_complete', 'status_complete', 'target_query_begin'):
        required('campaign_event')(env, phase, command_id=TARGET if phase == 'target_query_begin' else None)
    binding = dict(campaign_id=CAMPAIGN, trial_id=TRIAL, logical_case=ASA_CASE,
                   provenance=provenance(), game_identity=build['game_identity'])
    paths = required('metadata_artifact_paths')(Path(env['ALPHAGSM_DIAGNOSTICS_DIR']), expected=binding)
    rows = [json.loads(line) for path in paths for line in path.read_text().splitlines()]
    assert len(rows) == 4
    assert {row['stream'] for row in rows} == {'campaign', 'installed-build'}
    builds = [row for row in rows if row['stream'] == 'installed-build']
    assert len(builds) == 1 and builds[0]['game_identity'] == build['game_identity']
    boundaries = [row for row in rows if row['stream'] == 'campaign']
    assert [row['phase'] for row in boundaries] == ['readiness_complete', 'status_complete', 'target_query_begin']
    assert boundaries[-1]['command_id'] == TARGET


@pytest.mark.parametrize('stage', ['connect', 'auth_header', 'auth_body', 'auth_confirmation',
                                   'command_send', 'response_completion'])
def test_valid_post_ready_target_protocol_and_call_failure_are_retained(tmp_path, monkeypatch, stage):
    directory, anchor, protocol, failure, binding = _stage(tmp_path, monkeypatch)
    protocol.write_text(json.dumps(_event(stage)) + '\n')
    assert set(required('metadata_artifact_paths')(directory, expected=binding)) == {anchor, protocol, failure}


@pytest.mark.parametrize('status,executions', [('observed', [EXECUTION]), ('unavailable', [])])
def test_call_failure_keeps_honest_protocol_availability_without_inferring_silence(tmp_path, monkeypatch, status, executions):
    directory, anchor, protocol, failure, binding = _stage(tmp_path, monkeypatch)
    row = _failure()
    row['protocol_evidence'] = {'status': status, 'execution_ids': executions, 'server_silence': None}
    failure.write_text(json.dumps(row) + '\n')
    assert failure in required('metadata_artifact_paths')(directory, expected=binding)
    assert json.loads(failure.read_text())['protocol_evidence']['server_silence'] is None


@pytest.mark.parametrize('damage', ['command', 'operation', 'source', 'checkout', 'execution',
    'stage', 'status', 'category', 'schema-bool', 'elapsed-bool', 'remaining-nan',
    'unknown-packet', 'unknown-password', 'duplicate-field', 'array', 'symlink',
    'too-large', 'seventeen-events', 'wrong-filename'])
def test_target_protocol_publication_refuses_wrong_identity_or_raw_unknown_fields(tmp_path, monkeypatch, damage):
    directory, anchor, protocol, failure, binding = _stage(tmp_path, monkeypatch)
    row = _event()
    field_values = {'command': ('command_id', '4' * 32), 'operation': ('operation', 'info'),
        'source': ('source_sha256', '0' * 64), 'checkout': ('checkout_sha', '0' * 40),
        'execution': ('execution_id', 'private-execution'), 'stage': ('stage', 'private-stage'),
        'status': ('status', 'private-status'), 'category': ('exception_category', 'private-exception'),
        'schema-bool': ('schema_version', True), 'elapsed-bool': ('elapsed_seconds', True),
        'remaining-nan': ('remaining_seconds', float('nan'))}
    if damage in field_values:
        key, value = field_values[damage]
        row[key] = value
    if damage.startswith('unknown-'):
        row[damage.removeprefix('unknown-')] = 'private-do-not-publish'
    if damage == 'array':
        row = [row]
    text = json.dumps(row) + '\n'
    if damage == 'duplicate-field':
        text = text.rstrip()[:-1] + ',"command_id":"' + TARGET + '"}\n'
    if damage == 'too-large':
        text += ' ' * 16385
    if damage == 'seventeen-events':
        text *= 17
    protocol.write_text(text)
    if damage == 'symlink':
        target = tmp_path / 'outside.protocol'
        protocol.rename(target)
        protocol.symlink_to(target)
    if damage == 'wrong-filename':
        renamed = directory / 'arbitrary.protocol.jsonl'
        protocol.rename(renamed)
        protocol = renamed
    assert protocol not in required('metadata_artifact_paths')(directory, expected=binding)


@pytest.mark.parametrize('damage', ['command', 'operation', 'source', 'checkout', 'image', 'container',
    'category', 'reason', 'schema-bool', 'elapsed-bool', 'unknown-config', 'unknown-stdout',
    'runtime-argv', 'resource-env', 'native-stack', 'signal-from-docker139',
    'false-silence', 'execution-shape', 'readiness-body', 'symlink', 'oversize'])
def test_call_failure_publication_refuses_raw_or_wrong_context(tmp_path, monkeypatch, damage):
    directory, anchor, protocol, failure, binding = _stage(tmp_path, monkeypatch)
    row = _failure()
    if damage == 'command': row['command_id'] = '4' * 32
    if damage == 'operation': row['operation'] = 'info'
    if damage == 'source': row['provenance']['source_sha256']['src/utils/query.py'] = '0' * 64
    if damage == 'checkout': row['provenance']['checkout_sha'] = '0' * 40
    if damage == 'image': row['runtime']['game_image_id'] = 'sha256:' + '0' * 64
    if damage == 'container': row['runtime']['container_name'] = 'wrong-container'
    if damage == 'category': row['exception_category'] = 'private-error'
    if damage == 'reason': row['failure_reason'] = 'private-error'
    if damage == 'schema-bool': row['schema_version'] = True
    if damage == 'elapsed-bool': row['elapsed_seconds'] = True
    if damage.startswith('unknown-'): row[damage.removeprefix('unknown-')] = 'private-data'
    if damage == 'runtime-argv': row['runtime']['argv'] = ['private-launch-credential']
    if damage == 'resource-env': row['resources']['env'] = {'PRIVATE': 'private-environment'}
    if damage == 'native-stack': row['runtime']['native_processes'] = [{'stack': 'private-stack-content'}]
    if damage == 'signal-from-docker139':
        row['runtime']['state']['ExitCode'] = 139
        row['runtime']['native_exit_signal'] = 11
    if damage == 'false-silence': row['protocol_evidence']['server_silence'] = True
    if damage == 'execution-shape': row['protocol_evidence']['execution_ids'] = ['private-execution']
    if damage == 'readiness-body': row['readiness_timeline'] = [{'operation': 'info', 'body': 'private-response'}]
    text = json.dumps(row) + '\n'
    if damage == 'oversize': text += ' ' * 65537
    failure.write_text(text)
    if damage == 'symlink':
        outside = tmp_path / 'outside.failure'
        failure.rename(outside)
        failure.symlink_to(outside)
    assert failure not in required('metadata_artifact_paths')(directory, expected=binding)


@pytest.mark.parametrize('damage', ['missing', 'readiness-only', 'trial', 'campaign', 'source',
                                   'command', 'extra-raw', 'expected-target-absent'])
def test_legacy_streams_need_matching_trial_bound_target_query_anchor(tmp_path, monkeypatch, damage):
    directory, anchor, protocol, failure, binding = _stage(tmp_path, monkeypatch)
    row = json.loads(anchor.read_text())
    if damage == 'missing': anchor.unlink()
    if damage == 'readiness-only': row['phase'], row['command_id'] = 'readiness_complete', None
    if damage == 'trial': row['trial_id'] = '0' * 32
    if damage == 'campaign': row['campaign_id'] = '0' * 32
    if damage == 'source': row['provenance']['checkout_sha'] = '0' * 40
    if damage == 'command': row['command_id'] = '4' * 32
    if damage == 'extra-raw': row['doctor'] = 'private-doctor-json'
    if damage == 'expected-target-absent': del binding['target_command_id']
    if anchor.exists(): anchor.write_text(json.dumps(row) + '\n')
    selected = required('metadata_artifact_paths')(directory, expected=binding)
    assert protocol not in selected and failure not in selected


def test_target_selection_ignores_earlier_info_polls_without_hiding_target_trace(tmp_path, monkeypatch):
    directory, anchor, protocol, failure, binding = _stage(tmp_path, monkeypatch)
    for ordinal in range(70):
        poll = dict(_event(), command_id=format(ordinal + 100, '032x'), operation='info')
        (directory / (poll['command_id'] + '-' + EXECUTION + '.protocol.jsonl')).write_text(json.dumps(poll) + '\n')
    assert set(required('metadata_artifact_paths')(directory, expected=binding)) == {anchor, protocol, failure}


def test_target_protocol_accepts_existing_sixteen_event_limit(tmp_path, monkeypatch):
    directory, anchor, protocol, failure, binding = _stage(tmp_path, monkeypatch)
    protocol.write_text((json.dumps(_event()) + '\n') * 16)
    assert protocol in required('metadata_artifact_paths')(directory, expected=binding)


@pytest.mark.parametrize('bound', ['files', 'rows'])
def test_target_selection_is_fail_closed_when_total_target_bound_is_exceeded(tmp_path, monkeypatch, bound):
    directory, anchor, protocol, failure, binding = _stage(tmp_path, monkeypatch)
    if bound == 'files':
        for ordinal in range(65):
            (directory / (TARGET + '-' + format(ordinal + 100, '032x') + '.protocol.jsonl')).write_text(json.dumps(_event()) + '\n')
    else:
        for ordinal in range(5):
            row = dict(_event(), execution_id=format(ordinal + 100, '032x'))
            (directory / (TARGET + '-' + row['execution_id'] + '.protocol.jsonl')).write_text((json.dumps(row) + '\n') * 16)
    selected = required('metadata_artifact_paths')(directory, expected=binding)
    assert not any(path.name.endswith(('.protocol.jsonl', '.failure.jsonl')) for path in selected)


@pytest.mark.parametrize('resources', [
    {'memory_total_kib': 4096, 'memory_available_kib': 2048, 'load_average': [1.0, 0.5, 0.1]},
    {'memory_total_kib': None, 'memory_available_kib': None, 'load_average': None},
])
def test_ns2_recorder_accepts_exact_existing_task4_resource_snapshot_schema(tmp_path, monkeypatch, resources):
    env = environment(tmp_path)
    monkeypatch.setattr(helpers(), '_source_identity', lambda _env: provenance())
    selected = runtime()
    selected['resources'] = resources
    recorder = required('Ns2ProbeRecorder')(env, selected_runtime=selected,
        game_identity=child_record()['game_identity'])
    row = recorder.record('maplist', 'failed', probe_id='e' * 32, attempt=1,
                          elapsed=0.1, remaining=299.9, exception_category='transport')
    assert row is not None
    assert row['selected_runtime']['resources'] == resources


@pytest.mark.parametrize('damage', ['none', 'pid', 'start', 'namespace', 'root', 'image'])
def test_ns2_artifacts_bind_stable_native_identity_across_post_cleanup_dynamic_changes(tmp_path, damage):
    row = child_record()
    path = tmp_path / 'probe.ns2-engine-http.jsonl'
    path.write_text(json.dumps(row) + '\n')
    binding = deepcopy(expected())
    selected = binding['selected_runtime']
    selected['state'] = {'Status': 'exited', 'Running': False, 'ExitCode': 139, 'OOMKilled': False}
    selected['resources'] = {'memory_total_kib': 8192, 'memory_available_kib': 4096, 'load_average': [0.1, 0.1, 0.1]}
    selected['native_processes'][0]['crash_metadata'] = []
    if damage == 'pid': selected['native_processes'][0]['pid'] = 999
    if damage == 'start': selected['native_processes'][0]['start_ticks'] = 999
    if damage == 'namespace': selected['native_processes'][0]['pid_namespace'] = 'pid:[999]'
    if damage == 'root': selected['native_processes'][0]['observed_install_root'] = '/other'
    if damage == 'image': selected['game_image_id'] = 'sha256:' + '0' * 64
    assert (path in required('metadata_artifact_paths')(tmp_path, expected=binding)) is (damage == 'none')
