"""Safe NS2 probe outcomes are independent from raw engine response payloads."""

from copy import deepcopy
import contextlib
import io
import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

from tests.campaign_metadata_fixtures import (
    CAMPAIGN, NS2_CASE, PROBE, TRIAL, child_record, environment,
    expected, game, helpers, provenance, records, required, runtime,
)


PHASES = ['maplist', 'origin_check', 'change_map', 'map_query', 'finalorigin']


def _recorder(tmp_path, monkeypatch):
    factory = required('Ns2ProbeRecorder')
    env = environment(tmp_path)
    monkeypatch.setattr(helpers(), '_source_identity', lambda _env: provenance())
    return factory(env, selected_runtime=runtime(), game_identity=game(),
                   published_revision={'status': 'observed', 'kind': 'published_time_updated', 'value': 12345})


def _record(recorder, phase='maplist', outcome='failed', **changes):
    fields = {'probe_id': PROBE, 'attempt': 1, 'elapsed': 0.5, 'remaining': 299.5,
              'http_status': 503, 'docker_exit': 1, 'exception_category': 'http',
              'map_matches': None, 'item_matches': None}
    fields.update(changes)
    return recorder.record(phase, outcome, **fields)


@pytest.mark.parametrize('phase', PHASES)
def test_ns2_probe_records_fixed_phase_outcome_elapsed_and_runtime_source_identity(tmp_path, monkeypatch, phase):
    recorder = _recorder(tmp_path, monkeypatch)
    row = _record(recorder, phase=phase)
    assert row['schema_version'] == 1 and row['stream'] == 'ns2-engine-http'
    assert row['campaign_id'] == CAMPAIGN and row['trial_id'] == TRIAL
    assert row['logical_case'] == NS2_CASE and row['probe_id'] == PROBE
    assert row['phase'] == phase and row['outcome'] == 'failed'
    assert row['attempt'] == 1 and row['elapsed_seconds'] == 0.5 and row['remaining_seconds'] == 299.5
    assert row['http_status'] == 503 and row['docker_exit'] == 1
    assert row['exception_category'] == 'http'
    assert row['provenance'] == provenance() and row['selected_runtime'] == runtime()
    assert row['game_identity'] == game()
    assert row['published_revision'] == {'status': 'observed', 'kind': 'published_time_updated', 'value': 12345}
    assert row['downloaded_revision'] == {'status': 'unavailable'}
    assert set(row) == set(child_record()) | {'published_revision', 'downloaded_revision'}
    persisted, = records(tmp_path / 'metadata', '.ns2-engine-http.jsonl')
    assert persisted == row


def test_ns2_retains_last_failure_for_every_phase_after_later_success(tmp_path, monkeypatch):
    recorder = _recorder(tmp_path, monkeypatch)
    failures = {}
    for ordinal, phase in enumerate(PHASES, 1):
        failures[phase] = _record(recorder, phase=phase, probe_id=format(ordinal, '032x'), attempt=ordinal)
    for ordinal, phase in enumerate(PHASES, 10):
        _record(recorder, phase=phase, outcome='succeeded', probe_id=format(ordinal, '032x'),
                attempt=ordinal, http_status=200, docker_exit=0,
                exception_category=None, map_matches=True, item_matches=True)
    summary = recorder.snapshot()
    assert summary['last_failure_by_phase'] == failures
    assert len(summary['events']) == 10
    assert [row['outcome'] for row in summary['events'][-5:]] == ['succeeded'] * 5


def test_ns2_probe_history_is_bounded_without_erasing_per_phase_failure(tmp_path, monkeypatch):
    recorder = _recorder(tmp_path, monkeypatch)
    first = _record(recorder, phase='maplist')
    for ordinal in range(1, 100):
        _record(recorder, phase='map_query', outcome='succeeded', probe_id=format(ordinal, '032x'),
                attempt=ordinal, http_status=None, docker_exit=None, exception_category=None,
                map_matches=True, item_matches=None)
    snapshot = recorder.snapshot()
    assert len(snapshot['events']) <= 64
    assert snapshot['last_failure_by_phase']['maplist'] == first
    directory = tmp_path / 'metadata'
    assert sum(path.stat().st_size for path in directory.glob('*.ns2-engine-http.jsonl')) <= 64 * 1024
    assert len(records(directory, '.ns2-engine-http.jsonl')) <= 64


@pytest.mark.parametrize('field,value', [
    ('phase', 'private-command'), ('outcome', 'private-error-body'),
    ('probe_id', '../private'), ('attempt', True), ('attempt', 0),
    ('elapsed', float('nan')), ('elapsed', -1), ('remaining', float('inf')),
    ('http_status', True), ('http_status', 999), ('docker_exit', 'private-stderr'),
    ('exception_category', 'private-exception-text'), ('map_matches', 'ns2_jambi'),
    ('item_matches', 129599221),
])
def test_ns2_recorder_refuses_unsafe_shapes_and_values(tmp_path, monkeypatch, field, value):
    recorder = _recorder(tmp_path, monkeypatch)
    kwargs = {field: value}
    assert _record(recorder, **kwargs) is None
    assert recorder.snapshot()['events'] == []
    assert not records(tmp_path / 'metadata', '.ns2-engine-http.jsonl')


def test_docker_139_remains_child_exit_metadata_and_never_synthesizes_native_signal(tmp_path, monkeypatch):
    recorder = _recorder(tmp_path, monkeypatch)
    row = _record(recorder, docker_exit=139, http_status=None, exception_category='child_exit')
    assert row['docker_exit'] == 139
    assert row['selected_runtime']['native_exit_signal'] is None
    native, = row['selected_runtime']['native_processes']
    assert native['pid'] == 271 and native['start_ticks'] == 9001
    assert native['pid_namespace'] == 'pid:[4026533000]' and native['observed_install_root'] == '/server'
    assert native['native_exit'] == {'status': 'unavailable', 'signal': None, 'exit_code': None}
    assert native['crash_metadata'] == runtime()['native_processes'][0]['crash_metadata']


def test_ns2_child_record_validation_accepts_only_matching_strict_safe_record():
    validate = required('validate_ns2_child_record')
    row = child_record()
    result = validate(row, expected=expected())
    assert result == row
    assert result is not row, 'the caller cannot mutate an accepted record after validation'


@pytest.mark.parametrize('damage', [
    'campaign', 'trial', 'case', 'source', 'checkout', 'image', 'container', 'game-build',
    'game-app', 'workshop-app', 'item', 'map', 'schema-bool', 'phase', 'outcome',
    'exception', 'elapsed-bool', 'remaining-nan', 'attempt-bool', 'http-bool', 'http-range',
    'docker-string', 'pid-reused', 'namespace', 'root', 'unknown-field', 'array',
])
def test_parent_rejects_wrong_provenance_or_any_unvalidated_child_shape(damage):
    validate = required('validate_ns2_child_record')
    row = child_record()
    if damage in ('campaign', 'trial'):
        row[damage + '_id'] = '0' * 32
    elif damage == 'case':
        row['logical_case'] = 'tests/integration_tests/test_ns2server.py::test_ns2server_lifecycle'
    elif damage == 'source':
        row['provenance']['source_sha256']['tests/smoke_tests/ns2_workshop.py'] = '0' * 64
    elif damage == 'checkout':
        row['provenance']['checkout_sha'] = '0' * 40
    elif damage in ('image', 'container'):
        row['selected_runtime']['game_image_id' if damage == 'image' else 'container_name'] = 'wrong'
    elif damage in ('game-build', 'game-app', 'workshop-app', 'item', 'map'):
        field = {'game-build': 'build_id', 'game-app': 'game_appid', 'workshop-app': 'workshop_appid',
                 'item': 'item_id', 'map': 'map'}[damage]
        row['game_identity'][field] = 'wrong'
    elif damage in ('pid-reused', 'namespace', 'root'):
        field = {'pid-reused': 'start_ticks', 'namespace': 'pid_namespace', 'root': 'observed_install_root'}[damage]
        row['selected_runtime']['native_processes'][0][field] = 'wrong'
    elif damage == 'unknown-field':
        row['response'] = 'private-response'
    elif damage == 'array':
        row = [row]
    else:
        field, value = {
            'schema-bool': ('schema_version', True), 'phase': ('phase', 'private-command'),
            'outcome': ('outcome', 'private-exception'), 'exception': ('exception_category', 'private-error'),
            'elapsed-bool': ('elapsed_seconds', True), 'remaining-nan': ('remaining_seconds', float('nan')),
            'attempt-bool': ('attempt', True), 'http-bool': ('http_status', True),
            'http-range': ('http_status', 999), 'docker-string': ('docker_exit', 'private-stderr'),
        }[damage]
        row[field] = value
    assert validate(row, expected=deepcopy(expected())) is None


@pytest.mark.parametrize('exit_code', [0, 1])
def test_actual_container_http_transport_validates_framed_child_metadata_without_leaking_response(tmp_path, monkeypatch, exit_code):
    from tests.smoke_tests import ns2_workshop

    recorder = _recorder(tmp_path, monkeypatch)
    payload = [{'name': 'ns2_jambi', 'modId': 129599221, 'private': 'private-response'}]
    seen = []

    def run(command, **kwargs):
        seen.append((command, kwargs))
        assert kwargs['timeout'] == 20 and kwargs['check'] is True
        inputs = json.loads(kwargs['input'])
        assert inputs[:4] == [27017, 'admin', 'private-password', {'request': 'getmaplist'}]
        context = inputs[4]
        row = child_record(probe_id=context['probe_id'], http_status=200 if exit_code == 0 else 503,
                           outcome='succeeded' if exit_code == 0 else 'failed',
                           exception_category=None if exit_code == 0 else 'http', docker_exit=exit_code)
        stderr = 'NS2_ENGINE_HTTP_META ' + json.dumps(row) + '\n'
        if exit_code:
            raise subprocess.CalledProcessError(exit_code, command, output='private-child-stdout', stderr=stderr)
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr=stderr)

    monkeypatch.setattr(ns2_workshop.subprocess, 'run', run)
    import inspect
    assert 'observation' in inspect.signature(ns2_workshop.read_map_origins).parameters, (
        'the real NS2 HTTP helper must accept call-local campaign observation context')
    observation = {'recorder': recorder, 'phase': 'maplist', 'attempt': 1, 'remaining': 299.5}
    if exit_code:
        with pytest.raises(subprocess.CalledProcessError) as caught:
            ns2_workshop.read_map_origins('127.0.0.1', 27017, 'admin', 'private-password',
                                         container_name='selected-ns2-container', observation=observation)
        assert caught.value.returncode == 1
    else:
        assert ns2_workshop.read_map_origins('127.0.0.1', 27017, 'admin', 'private-password',
                                           container_name='selected-ns2-container', observation=observation) == payload
    assert len(seen) == 1
    row, = recorder.snapshot()['events']
    assert row['http_status'] == (200 if exit_code == 0 else 503)
    assert row['docker_exit'] == exit_code
    persisted = json.dumps(records(tmp_path / 'metadata', '.ns2-engine-http.jsonl'))
    assert not any(secret in persisted for secret in ('private-password', 'private-response', 'private-child-stdout',
                                                      'Cache-Control', 'http://', 'getmaplist', 'CHANGE_ME'))


@pytest.mark.parametrize('stderr', ['private-stderr', '', 'NS2_ENGINE_HTTP_META {invalid}\n',
                                   'NS2_ENGINE_HTTP_META {}\nprivate-error\n'])
def test_child_diagnostic_garbage_does_not_become_safe_evidence_or_change_success(tmp_path, monkeypatch, stderr):
    from tests.smoke_tests import ns2_workshop
    import inspect

    recorder = _recorder(tmp_path, monkeypatch)
    assert 'observation' in inspect.signature(ns2_workshop.read_map_origins).parameters
    monkeypatch.setattr(ns2_workshop.subprocess, 'run', lambda *_args, **_kwargs:
                        SimpleNamespace(returncode=0, stdout='[]', stderr=stderr))
    result = ns2_workshop.read_map_origins('127.0.0.1', 27017, 'admin', 'private-password',
        container_name='selected-ns2-container',
        observation={'recorder': recorder, 'phase': 'maplist', 'attempt': 1, 'remaining': 299.5})
    assert result == []
    assert recorder.snapshot()['events'] == [], 'untrusted child text cannot be promoted to safe probe evidence'
    assert not records(tmp_path / 'metadata', '.ns2-engine-http.jsonl')


@pytest.mark.parametrize('scenario,http_status,category', [
    ('success', 200, None), ('http-error', 503, 'http'),
    ('transport', None, 'transport'), ('invalid-json', 200, 'decode'),
])
def test_actual_embedded_child_emits_safe_http_result_without_traceback_or_response(tmp_path, monkeypatch, scenario, http_status, category):
    """Run the actual generated child body with a fake urllib opener, on GitHub only."""
    from tests.smoke_tests import ns2_workshop
    import inspect
    import urllib.error
    import urllib.request

    recorder = _recorder(tmp_path, monkeypatch)
    assert 'observation' in inspect.signature(ns2_workshop.read_map_origins).parameters
    captured = []

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self, limit):
            assert limit == 1024 * 1024 + 1
            return b'{private-invalid-response' if scenario == 'invalid-json' else b'[]'

    class Opener:
        def open(self, _request, *, timeout):
            assert timeout == 10
            if scenario == 'http-error':
                raise urllib.error.HTTPError('http://private-url/', 503, 'private-http-body',
                                             {'Authorization': 'private-header'}, None)
            if scenario == 'transport':
                raise OSError('private-transport-exception')
            return Response()

    monkeypatch.setattr(urllib.request, 'build_opener', lambda *_args: Opener())

    def run(command, **kwargs):
        assert command[:6] == ['docker', 'exec', '-i', 'selected-ns2-container', 'python3', '-c']
        stdout, stderr = io.StringIO(), io.StringIO()
        code = command[6]
        with monkeypatch.context() as child:
            child.setattr(sys, 'stdin', io.StringIO(kwargs['input']))
            child.setattr(sys, 'argv', ['python3', '-c'])
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                try:
                    exec(compile(code, '<actual-ns2-child>', 'exec'), {'__name__': '__main__'})
                    exit_code = 0
                except SystemExit as exc:
                    exit_code = exc.code or 0
        captured.append((stdout.getvalue(), stderr.getvalue(), exit_code))
        if exit_code:
            raise subprocess.CalledProcessError(exit_code, command, output=stdout.getvalue(), stderr=stderr.getvalue())
        return SimpleNamespace(returncode=0, stdout=stdout.getvalue(), stderr=stderr.getvalue())

    monkeypatch.setattr(ns2_workshop.subprocess, 'run', run)
    observation = {'recorder': recorder, 'phase': 'maplist', 'attempt': 1, 'remaining': 299.5}
    if scenario == 'success':
        assert ns2_workshop.read_map_origins('127.0.0.1', 27017, 'admin', 'private-password',
            container_name='selected-ns2-container', observation=observation) == []
    else:
        with pytest.raises(subprocess.CalledProcessError) as caught:
            ns2_workshop.read_map_origins('127.0.0.1', 27017, 'admin', 'private-password',
                container_name='selected-ns2-container', observation=observation)
        assert caught.value.returncode == 1
    output, metadata, child_exit = captured[0]
    assert child_exit == (0 if scenario == 'success' else 1)
    assert metadata.startswith('NS2_ENGINE_HTTP_META ') and len(metadata.splitlines()) == 1
    safe = json.loads(metadata.removeprefix('NS2_ENGINE_HTTP_META '))
    assert safe['http_status'] == http_status and safe['exception_category'] == category
    assert safe['phase'] == 'maplist' and safe['attempt'] == 1
    assert safe['elapsed_seconds'] >= 0 and 0 <= safe['remaining_seconds'] <= 299.5
    assert not any(secret in metadata for secret in ('private-', 'http://', 'Authorization', 'Traceback'))
    row, = recorder.snapshot()['events']
    assert row['http_status'] == http_status and row['docker_exit'] == child_exit
    assert output == ('[]\n' if scenario == 'success' else '')
