"""CI diagnostic capture preserves the original failure and emits JSON artifacts."""
import importlib
import json
import os
import subprocess

import pytest


@pytest.fixture(autouse=True)
def _verified_fixture_checkout(monkeypatch):
    """These synthetic CLI responses represent a separately verified fixture tree."""
    runtime = importlib.import_module('tests.integration_tests.runtime_diagnostics')
    monkeypatch.setattr(runtime, 'verified_checkout', lambda *_args: 'a' * 40)


@pytest.mark.parametrize('stage', ['create', 'setup', 'start', 'query', 'stop'])
def test_command_failure_emits_diagnostic_artifact_without_masking_exit(tmp_path, monkeypatch, stage):
    helpers = importlib.import_module('tests.integration_tests.conftest')
    initial = subprocess.CompletedProcess([], 7, 'failed', '')
    commands = []
    def run(command, **kwargs):
        commands.append(command)
        if 'doctor' in command:
            return subprocess.CompletedProcess(command, 1, '{"schema_version":1,"status":"failed","checks":[]}', '')
        return initial
    monkeypatch.setattr(helpers.subprocess, 'run', run)
    env = {'ALPHAGSM_DIAGNOSTICS_DIR': str(tmp_path)}
    result = helpers.run_alphagsm(env, 'alpha', stage)
    assert result is initial
    paths = list(tmp_path.glob('*.json'))
    assert len(paths) == 1
    payload = json.loads(paths[0].read_text())
    assert payload['stage'] == stage
    assert payload['status'] == 'failed'
    assert commands[-1][-3:] == ['alpha', 'doctor', '--json']


def test_diagnostic_collection_failure_does_not_replace_command_failure(tmp_path, monkeypatch):
    helpers = importlib.import_module('tests.integration_tests.conftest')
    initial = subprocess.CompletedProcess([], 7, '', '')
    def run(command, **kwargs):
        if 'doctor' in command:
            raise subprocess.TimeoutExpired(command, 30)
        return initial
    monkeypatch.setattr(helpers.subprocess, 'run', run)
    result = helpers.run_alphagsm({'ALPHAGSM_DIAGNOSTICS_DIR': str(tmp_path)}, 'alpha', 'setup')
    assert result is initial
    payload = json.loads(next(tmp_path.glob('*.json')).read_text())
    assert payload['status'] == 'unavailable'


def _failure_records(directory):
    """Read only the new safe metadata stream, independent of doctor artifacts."""
    return [json.loads(line) for path in directory.glob('*.failure.jsonl')
            for line in path.read_text().splitlines()]


def test_failure_metadata_is_persisted_before_doctor_and_keeps_command_correlation(tmp_path, monkeypatch):
    helpers = importlib.import_module('tests.integration_tests.conftest')
    initial = subprocess.CompletedProcess([], 7, 'failed', '')
    command_ids = []
    clock = iter([100.0, 102.0])
    monkeypatch.setattr(helpers.time, 'monotonic', lambda: next(clock, 102.0))

    def run(command, **kwargs):
        command_ids.append(kwargs['env'].get('ALPHAGSM_DIAGNOSTIC_COMMAND_ID'))
        return initial

    def doctor(_env, _server, _stage):
        records = _failure_records(tmp_path)
        assert len(records) == 1, 'failure metadata must be durable before doctor runs'
        assert records[0]['command_id'] == command_ids[0]
        return {'schema_version': 1}

    monkeypatch.setattr(helpers.subprocess, 'run', run)
    monkeypatch.setattr(helpers, '_capture_doctor_json', doctor)
    env = {'ALPHAGSM_DIAGNOSTICS_DIR': str(tmp_path), 'PRIVATE_INPUT': 'never-collect'}
    assert helpers.run_alphagsm(env, 'alpha', 'query', timeout=10) is initial
    record, = _failure_records(tmp_path)
    assert record['operation'] == 'query'
    assert record['phase'] == 'command'
    assert record['exception_category'] == 'exit_status'
    assert record['elapsed_seconds'] == 2.0
    assert record['remaining_seconds'] == 8.0
    assert record['command_id']
    assert 'ALPHAGSM_DIAGNOSTIC_COMMAND_ID' not in env, 'correlation belongs to the call, not caller env'
    assert 'never-collect' not in json.dumps(record)


@pytest.mark.parametrize('imported_alias', [False, True])
def test_lifecycle_failure_snapshot_precedes_stop_even_through_imported_alias(tmp_path, monkeypatch, imported_alias):
    helpers = importlib.import_module('tests.integration_tests.conftest')
    from tests.integration_tests.conftest import capture_alphagsm_stop as cleanup_alias

    stop_calls = []
    records_at_stop = []

    def run(_env, _server, operation, **_kwargs):
        records_at_stop.append(_failure_records(tmp_path))
        stop_calls.append(operation)
        return subprocess.CompletedProcess([], 0, '', '')

    monkeypatch.setattr(helpers, 'run_alphagsm', run)
    cleanup = cleanup_alias if imported_alias else helpers.capture_alphagsm_stop
    original = AssertionError('password=never-collect')
    result = cleanup({'ALPHAGSM_DIAGNOSTICS_DIR': str(tmp_path)}, 'alpha', original)
    assert result.returncode == 0
    assert stop_calls == ['stop']
    records, = records_at_stop
    assert records, 'cleanup must capture live evidence before invoking stop'
    assert records[0]['phase'] == 'before_cleanup'
    assert records[0]['exception_category'] == 'assertion'
    assert str(original) == 'password=never-collect'
    assert 'never-collect' not in json.dumps(_failure_records(tmp_path))


def test_readiness_snapshot_precedes_supplied_logs_and_runtime_doctor(tmp_path, monkeypatch):
    helpers = importlib.import_module('tests.integration_tests.conftest')
    observations = []

    def log_probe():
        observations.append(('logs', _failure_records(tmp_path)))

    def runtime_probe(*_args):
        observations.append(('doctor', _failure_records(tmp_path)))

    monkeypatch.setattr(helpers, '_dump_alphagsm_runtime_logs', runtime_probe)
    with pytest.raises(pytest.fail.Exception, match='original readiness failure'):
        helpers.fail_readiness_timeout(
            {'ALPHAGSM_DIAGNOSTICS_DIR': str(tmp_path)}, 'alpha',
            'original readiness failure', diagnostics=(('log', log_probe),))
    assert [label for label, _records in observations] == ['logs', 'doctor']
    assert all(records for _label, records in observations), 'snapshot must precede every diagnostic'
    assert all(records[0]['phase'] == 'readiness' for _label, records in observations)


@pytest.mark.parametrize('error,category', [
    (subprocess.TimeoutExpired(['query', 'private-command-body'], 3, output='private-packet-body'), 'timeout'),
    (OSError('private-os-details'), 'os_error'),
])
def test_failure_metadata_has_fixed_exception_category_and_no_exception_body(tmp_path, monkeypatch, error, category):
    helpers = importlib.import_module('tests.integration_tests.conftest')

    def run(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(helpers.subprocess, 'run', run)
    monkeypatch.setattr(helpers, '_capture_doctor_json', lambda *_args: None)
    with pytest.raises(type(error)):
        helpers.run_alphagsm({'ALPHAGSM_DIAGNOSTICS_DIR': str(tmp_path)}, 'alpha', 'query', timeout=3)
    records = _failure_records(tmp_path)
    assert len(records) == 1
    assert records[0]['exception_category'] == category
    text = json.dumps(records)
    assert 'private-command-body' not in text
    assert 'private-packet-body' not in text
    assert 'private-os-details' not in text
    assert records[0]['remaining_seconds'] >= 0


def test_failure_provenance_hashes_actual_sources_and_marks_missing_runtime_unavailable(tmp_path, monkeypatch):
    import hashlib
    from pathlib import Path

    helpers = importlib.import_module('tests.integration_tests.conftest')
    monkeypatch.setattr(helpers.subprocess, 'run', lambda *_args, **_kwargs:
                        subprocess.CompletedProcess([], 7, '', ''))
    monkeypatch.setattr(helpers, '_capture_doctor_json', lambda *_args: None)
    env = {'ALPHAGSM_DIAGNOSTICS_DIR': str(tmp_path), 'GITHUB_RUN_ID': '123',
           'GITHUB_RUN_ATTEMPT': '2', 'GITHUB_JOB': 'integration-test-heavy',
           'GITHUB_SHA': 'a' * 40, 'ALPHAGSM_TEST_RUNTIME_BACKEND': 'docker',
           'ALPHAGSM_BACKEND_DOCKER_IMAGE': 'configured-is-not-observed:latest'}
    helpers.run_alphagsm(env, 'alpha', 'info', '--json')
    records = _failure_records(tmp_path)
    assert len(records) == 1
    record = records[0]
    provenance = record['provenance']
    root = Path(helpers.REPO_ROOT)
    assert provenance['source_sha256']['src/utils/query.py'] == hashlib.sha256(
        (root / 'src/utils/query.py').read_bytes()).hexdigest()
    assert provenance['source_sha256']['alphagsm'] == hashlib.sha256((root / 'alphagsm').read_bytes()).hexdigest()
    assert provenance['runner']['run_id'] == '123'
    assert provenance['runner']['run_attempt'] == '2'
    assert provenance['runner']['job'] == 'integration-test-heavy'
    assert provenance['checkout_sha'] == 'a' * 40
    assert record['runtime']['status'] == 'unavailable'
    assert record['runtime']['container_name'] is None
    assert 'configured-is-not-observed' not in json.dumps(record)
    assert 'alphagsm-alpha' not in json.dumps(record), 'never infer a container name from server ID'


def test_failure_metadata_observes_selected_container_before_doctor(tmp_path, monkeypatch):
    """The real launch observer knows the selected name; doctor is too late."""
    from server import ci_observation

    helpers = importlib.import_module('tests.integration_tests.conftest')
    monkeypatch.setenv('GITHUB_ACTIONS', 'true')
    monkeypatch.setenv('ALPHAGSM_CI_OBSERVATIONS', str(tmp_path / 'launch'))
    monkeypatch.setenv('ALPHAGSM_DIAGNOSTICS_DIR', str(tmp_path))
    monkeypatch.setenv('PYTEST_CURRENT_TEST', 'tests/integration_tests/test_ns2server.py::test_ns2server_lifecycle (call)')
    selected = 'actual-selected-container-42'
    image_id = 'sha256:' + 'b' * 64
    calls = []

    def run(command, **_kwargs):
        calls.append(command)
        if command[0] != 'docker':
            return subprocess.CompletedProcess(command, 7, '', '')
        assert selected in command, 'diagnostics must use the observed launch identity'
        if '{{.Image}}' in command:
            return subprocess.CompletedProcess(command, 0, image_id, '')
        return subprocess.CompletedProcess(command, 0, json.dumps({
            'Status': 'exited', 'Running': False, 'ExitCode': 139, 'OOMKilled': False,
            'Error': 'private-runtime-error', 'Health': {'Log': ['private-health-body']}}), '')

    monkeypatch.setattr(ci_observation.subprocess, 'run', run)
    ci_observation.observe_launch(container=selected, family='steamcmd-linux')
    monkeypatch.setattr(helpers, '_capture_doctor_json', lambda *_args: None)
    env = dict(os.environ)
    helpers.run_alphagsm(env, 'alpha', 'query')
    records = _failure_records(tmp_path)
    assert len(records) == 1
    runtime = records[0]['runtime']
    assert runtime['container_name'] == selected
    assert runtime['game_image_id'] == image_id
    assert runtime['state']['ExitCode'] == 139
    assert runtime['native_exit_signal'] is None, 'Docker exit code 139 alone does not prove signal 11'
    assert len([call for call in calls if call[0] == 'docker']) >= 2
    assert 'private-runtime-error' not in json.dumps(records)
    assert 'private-health-body' not in json.dumps(records)


def test_unwritable_failure_sink_never_masks_original_cli_result(tmp_path, monkeypatch):
    helpers = importlib.import_module('tests.integration_tests.conftest')
    blocked = tmp_path / 'not-a-directory'
    blocked.write_text('occupied')
    initial = subprocess.CompletedProcess([], 7, '', '')
    monkeypatch.setattr(helpers.subprocess, 'run', lambda *_args, **_kwargs: initial)
    monkeypatch.setattr(helpers, '_capture_doctor_json', lambda *_args: None)
    assert helpers.run_alphagsm({'ALPHAGSM_DIAGNOSTICS_DIR': str(blocked)}, 'alpha', 'query') is initial


def test_failure_metadata_is_opt_in_and_does_not_mutate_successful_output(tmp_path, monkeypatch):
    helpers = importlib.import_module('tests.integration_tests.conftest')
    initial = subprocess.CompletedProcess([], 0, '{"protocol":"source_rcon","players":0}', '')
    env = {'PRIVATE_SETTING': 'never-collect'}
    monkeypatch.setattr(helpers.subprocess, 'run', lambda *_args, **_kwargs: initial)
    assert helpers.run_alphagsm(env, 'alpha', 'info', '--json') is initial
    assert env == {'PRIVATE_SETTING': 'never-collect'}
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize('damage,expected_status', [
    ('none', 'observed'), ('missing', 'unavailable'),
    ('different-command', 'unavailable'), ('different-source', 'unavailable'),
])
def test_protocol_evidence_requires_matching_actual_execution_and_source(tmp_path, monkeypatch, damage, expected_status):
    import hashlib
    from pathlib import Path

    helpers = importlib.import_module('tests.integration_tests.conftest')
    source_hash = hashlib.sha256((Path(helpers.REPO_ROOT) / 'src/utils/query.py').read_bytes()).hexdigest()
    execution = 'd' * 32

    def run(command, **kwargs):
        if damage != 'missing':
            event = {'schema_version': 1, 'protocol': 'source_rcon', 'operation': 'query',
                     'command_id': kwargs['env'].get('ALPHAGSM_DIAGNOSTIC_COMMAND_ID'),
                     'execution_id': execution, 'source_sha256': source_hash,
                     'checkout_sha': 'a' * 40, 'stage': 'auth_header', 'status': 'failed',
                     'exception_category': 'timeout', 'elapsed_seconds': 1, 'remaining_seconds': 0}
            if damage == 'different-command':
                event['command_id'] = 'e' * 32
            if damage == 'different-source':
                event['source_sha256'] = '0' * 64
            (tmp_path / 'fixture.protocol.jsonl').write_text(json.dumps(event) + '\n')
        return subprocess.CompletedProcess(command, 7, '', '')

    monkeypatch.setattr(helpers.subprocess, 'run', run)
    monkeypatch.setattr(helpers, '_capture_doctor_json', lambda *_args: None)
    helpers.run_alphagsm({'ALPHAGSM_DIAGNOSTICS_DIR': str(tmp_path),
                         'ALPHAGSM_PROTOCOL_DIAGNOSTICS_DIR': str(tmp_path),
                         'GITHUB_SHA': 'a' * 40}, 'alpha', 'query')
    records = _failure_records(tmp_path)
    assert len(records) == 1
    protocol = records[0]['protocol_evidence']
    assert protocol['status'] == expected_status
    assert protocol['execution_ids'] == ([execution] if damage == 'none' else [])
    if expected_status == 'unavailable':
        assert protocol['server_silence'] is None, 'missing or mismatched instrumentation cannot establish server silence'


def test_readiness_failure_retains_safe_poll_timeline_before_runtime_diagnostics(tmp_path, monkeypatch):
    helpers = importlib.import_module('tests.integration_tests.conftest')
    clock = [100.0]

    def now():
        clock[0] += 0.1
        return clock[0]

    def run(_env, _server, operation, *_args, **_kwargs):
        if operation == 'doctor':
            payload = {'schema_version': 1, 'runtime': {'resolved_runtime': 'process', 'running': False}}
            return subprocess.CompletedProcess([], 0, json.dumps(payload), '')
        return subprocess.CompletedProcess([], 7, 'password=never-collect', '')

    monkeypatch.setattr(helpers.time, 'monotonic', now)
    monkeypatch.setattr(helpers.time, 'sleep', lambda _seconds: None)
    monkeypatch.setattr(helpers, 'run_alphagsm', run)
    monkeypatch.setattr(helpers, '_dump_alphagsm_runtime_logs', lambda *_args: None)
    with pytest.raises(pytest.fail.Exception):
        helpers.wait_for_info_protocol({'ALPHAGSM_DIAGNOSTICS_DIR': str(tmp_path)}, 'alpha', 'a2s', 5)
    records = _failure_records(tmp_path)
    assert records
    timeline = records[0]['readiness_timeline']
    assert timeline, 'failed polls and stopped confirmations must survive teardown'
    assert any(row['operation'] == 'info' and row['outcome'] == 'failed' for row in timeline)
    assert any(row['operation'] == 'doctor' and row['outcome'] == 'stopped' for row in timeline)
    assert [row['elapsed_seconds'] for row in timeline] == sorted(row['elapsed_seconds'] for row in timeline)
    assert 'never-collect' not in json.dumps(records)


@pytest.mark.parametrize('operation,arguments,expected', [
    ('send', ['private-console-body'], 'send'),
    ('private-operation-name', ['private-argument'], 'unknown'),
])
def test_failure_operation_is_allowlisted_and_never_serializes_arbitrary_arguments(tmp_path, monkeypatch, operation, arguments, expected):
    helpers = importlib.import_module('tests.integration_tests.conftest')
    monkeypatch.setattr(helpers.subprocess, 'run', lambda *_args, **_kwargs:
                        subprocess.CompletedProcess([], 7, '', ''))
    monkeypatch.setattr(helpers, '_capture_doctor_json', lambda *_args: None)
    helpers.run_alphagsm({'ALPHAGSM_DIAGNOSTICS_DIR': str(tmp_path)}, 'alpha', operation, *arguments)
    records = _failure_records(tmp_path)
    assert records
    assert records[0]['operation'] == expected
    serialized = json.dumps(records)
    assert 'private-console-body' not in serialized
    assert 'private-operation-name' not in serialized
    assert 'private-argument' not in serialized
