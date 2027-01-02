"""Exercise the actual ASA target call and harness; no copied lifecycle logic."""

import importlib
import inspect
import json
from pathlib import Path
import re
import subprocess
import sys

import pytest

from tests.campaign_metadata_fixtures import (
    ASA_CASE, CAMPAIGN, CHECKOUT, TRIAL, asa_install, environment, helpers,
    provenance, records, required,
)
from tests.helpers import load_module_from_repo


def _harness(monkeypatch):
    harness = importlib.import_module('tests.integration_tests.conftest')
    monkeypatch.setattr(helpers(), 'verified_checkout', lambda *_args: CHECKOUT)
    monkeypatch.setattr(helpers(), '_source_identity', lambda _env: provenance())
    return harness


@pytest.mark.parametrize('entrypoint', ['run_alphagsm', 'run_and_assert_ok'])
def test_preallocated_target_command_id_is_used_by_actual_cli_without_mutating_env(tmp_path, monkeypatch, entrypoint):
    harness = _harness(monkeypatch)
    function = getattr(harness, entrypoint)
    assert 'command_id' in inspect.signature(function).parameters, (
        'target query correlation must enter the owning command helper before timing/spawn')
    env = environment(tmp_path, ASA_CASE)
    before = dict(env)
    command_id = 'f' * 32
    required('campaign_event')(env, 'target_query_begin', command_id=command_id)
    observed = []

    def cli(command, **kwargs):
        observed.append(kwargs['env']['ALPHAGSM_DIAGNOSTIC_COMMAND_ID'])
        assert kwargs['env']['ALPHAGSM_DIAGNOSTIC_OPERATION'] == 'query'
        boundary, = records(Path(env['ALPHAGSM_DIAGNOSTICS_DIR']), '.campaign.jsonl')
        assert boundary['command_id'] == command_id, 'boundary must be durable before subprocess spawn'
        return subprocess.CompletedProcess(command, 0, 'normal query output', '')

    monkeypatch.setattr(harness.subprocess, 'run', cli)
    result = function(env, 'alpha', 'query', command_id=command_id)
    assert observed == [command_id]
    assert result.stdout == 'normal query output'
    assert env == before


def test_actual_asa_snapshots_build_before_start_and_marks_post_status_query_with_actual_id(tmp_path, monkeypatch):
    required('capture_asa_build')
    required('campaign_event')
    harness = _harness(monkeypatch)
    monkeypatch.setitem(sys.modules, 'conftest', harness)
    ark = load_module_from_repo('campaign_actual_asa', 'tests/integration_tests/test_arksurvivalascended.py')
    env = environment(tmp_path, ASA_CASE)
    directory = Path(env['ALPHAGSM_DIAGNOSTICS_DIR'])
    for name in ('require_integration_opt_in', 'require_steamcmd_opt_in', 'require_command', 'write_config'):
        monkeypatch.setattr(ark, name, lambda *_args, **_kwargs: None)
    monkeypatch.setattr(ark, 'alphagsm_env', lambda _path: env)
    monkeypatch.setattr(ark, 'resolve_runtime_image', lambda *_args: 'fixture-wine-proton')
    monkeypatch.setattr(ark, 'pick_free_udp_port', lambda: 27015)
    monkeypatch.setattr(ark, 'pick_free_tcp_port', lambda: 27016)
    monkeypatch.setattr(ark, 'wait_for_tcp_closed', lambda *_args: None)
    monkeypatch.setattr(ark, 'wait_for_generic_udp_closed', lambda *_args: None)
    order = []

    def setup(*_args, **_kwargs):
        asa_install(tmp_path)
        order.append('setup')
        return subprocess.CompletedProcess([], 0, '', ''), 27015

    def ready(*_args, **_kwargs):
        order.append('ready')
        assert not any(row['phase'] == 'target_query_begin' for row in records(directory, '.campaign.jsonl'))
        return {'protocol': 'source_rcon', 'port': 27016}

    monkeypatch.setattr(ark, 'run_setup_with_port_retry', setup)
    monkeypatch.setattr(ark, 'wait_for_info_protocol', ready)
    seen_query = []

    def cli(command, **kwargs):
        operation = next(value for value in ('create', 'set', 'dump', 'start', 'status', 'query', 'info', 'stop')
                         if value in command)
        order.append(operation)
        if operation == 'start':
            build, = records(directory, '.installed-build.jsonl')
            assert build['game_identity']['build_id'] == '123456'
            assert order.index('dump') < order.index('start')
        if operation == 'query':
            events = records(directory, '.campaign.jsonl')
            assert [row['phase'] for row in events] == ['readiness_complete', 'status_complete', 'target_query_begin']
            boundary = events[-1]
            actual = kwargs['env']['ALPHAGSM_DIAGNOSTIC_COMMAND_ID']
            assert re.fullmatch('[a-f0-9]{32}', actual)
            assert boundary['command_id'] == actual
            assert boundary['provenance'] == provenance()
            assert kwargs['timeout'] == harness.DEFAULT_TIMEOUT, 'observability cannot extend the query budget'
            seen_query.append(actual)
            event = {'schema_version': 1, 'command_id': actual, 'execution_id': '9' * 32,
                     'protocol': 'source_rcon', 'operation': 'query', 'stage': 'auth_header',
                     'status': 'failed', 'exception_category': 'timeout',
                     'elapsed_seconds': 1.0, 'remaining_seconds': 0.0,
                     'checkout_sha': CHECKOUT,
                     'source_sha256': provenance()['source_sha256']['src/utils/query.py']}
            (directory / 'target.protocol.jsonl').write_text(json.dumps(event) + '\n')
            return subprocess.CompletedProcess(command, 7, 'query failed', '')
        output = json.dumps({'rconport': 27016}) if operation == 'dump' else ''
        return subprocess.CompletedProcess(command, 0, output, '')

    monkeypatch.setattr(harness.subprocess, 'run', cli)
    with pytest.raises(AssertionError, match='query failed'):
        ark.test_arksurvivalascended_lifecycle(tmp_path)
    assert len(seen_query) == 1, 'the campaign must not add automatic target-query testcase retries'
    failures = records(directory, '.failure.jsonl')
    assert any(row['command_id'] == seen_query[0]
               and row['protocol_evidence']['execution_ids'] == ['9' * 32] for row in failures)
    assert order.index('ready') < order.index('status') < order.index('query') < order.index('stop')


@pytest.mark.parametrize('phase', ['readiness_complete', 'status_complete', 'target_query_begin'])
def test_campaign_boundaries_have_fixed_identity_and_no_caller_data(tmp_path, monkeypatch, phase):
    emit = required('campaign_event')
    env = environment(tmp_path, ASA_CASE)
    env['PRIVATE_INPUT'] = 'private-environment'
    monkeypatch.setattr(helpers(), '_source_identity', lambda _env: provenance())
    result = emit(env, phase, command_id='f' * 32 if phase == 'target_query_begin' else None)
    assert result['campaign_id'] == CAMPAIGN and result['trial_id'] == TRIAL
    assert result['logical_case'] == ASA_CASE and result['phase'] == phase
    assert result['provenance'] == provenance()
    assert set(result) == {'schema_version', 'stream', 'campaign_id', 'trial_id', 'trial',
                           'logical_case', 'phase', 'command_id', 'provenance'}
    assert result['trial'] == 1
    assert 'private-environment' not in json.dumps(result)


@pytest.mark.parametrize('key,value', [
    ('ALPHAGSM_CAMPAIGN_TRIAL', '0'), ('ALPHAGSM_CAMPAIGN_TRIAL', '4'),
    ('ALPHAGSM_CAMPAIGN_TRIAL', 'true'), ('ALPHAGSM_CAMPAIGN_ID', '../private'),
    ('ALPHAGSM_CAMPAIGN_TRIAL_ID', ''), ('ALPHAGSM_CAMPAIGN_METADATA_ONLY', '0'),
])
def test_invalid_or_unenabled_campaign_never_emits_a_boundary(tmp_path, monkeypatch, key, value):
    emit = required('campaign_event')
    env = environment(tmp_path, ASA_CASE)
    env[key] = value
    monkeypatch.setattr(helpers(), '_source_identity', lambda _env: provenance())
    assert emit(env, 'target_query_begin', command_id='f' * 32) is None
    assert list(Path(env['ALPHAGSM_DIAGNOSTICS_DIR']).iterdir()) == []


def test_metadata_only_cli_failure_skips_rich_doctor_and_runtime_logs_preserving_exit(tmp_path, monkeypatch):
    harness = _harness(monkeypatch)
    env = environment(tmp_path, ASA_CASE)
    monkeypatch.setattr(harness.subprocess, 'run', lambda *_args, **_kwargs:
                        subprocess.CompletedProcess([], 7, 'original query failed', ''))
    rich = []
    monkeypatch.setattr(harness, '_capture_doctor_json', lambda *_args: rich.append('doctor-json'))
    monkeypatch.setattr(harness, '_dump_alphagsm_runtime_logs', lambda *_args: rich.append('runtime-logs'))
    with pytest.raises(AssertionError, match='original query failed'):
        harness.run_and_assert_ok(env, 'alpha', 'query')
    assert rich == [], 'metadata campaign must not collect rich doctor or application/runtime logs'
    assert records(Path(env['ALPHAGSM_DIAGNOSTICS_DIR']), '.failure.jsonl')


def test_metadata_only_readiness_failure_skips_every_rich_callback_but_still_fails(tmp_path, monkeypatch):
    harness = _harness(monkeypatch)
    env = environment(tmp_path, ASA_CASE)
    rich = []
    monkeypatch.setattr(harness, '_dump_alphagsm_runtime_logs', lambda *_args: rich.append('runtime'))
    with pytest.raises(pytest.fail.Exception, match='original readiness deadline'):
        harness.fail_readiness_timeout(env, 'alpha', 'original readiness deadline',
                                       diagnostics=(('raw log', lambda: rich.append('log')),))
    assert rich == []
    assert records(Path(env['ALPHAGSM_DIAGNOSTICS_DIR']), '.failure.jsonl')


def test_metadata_only_keeps_functional_doctor_stop_confirmation_without_printing_payload(tmp_path, monkeypatch, capsys):
    harness = _harness(monkeypatch)
    env = environment(tmp_path, ASA_CASE)
    calls = []

    def cli(_env, _server, operation, *args, **kwargs):
        calls.append((operation, args, kwargs))
        return subprocess.CompletedProcess([], 0, json.dumps({'schema_version': 1,
            'runtime': {'resolved_runtime': 'docker', 'running': False,
                        'container_state': 'stopped', 'container_name': 'selected-asa'},
            'checks': [{'private': 'private-readiness-doctor'}]}), '')

    monkeypatch.setattr(harness, 'run_alphagsm', cli)
    state = harness._ReadinessRuntimeState()
    assert state.poll(env, 'alpha', 9) is False
    assert state.poll(env, 'alpha', 8) is True
    state.dump()
    assert [entry[0] for entry in calls] == ['doctor', 'doctor']
    assert [entry[2]['timeout'] for entry in calls] == [9, 8]
    assert 'private-readiness-doctor' not in capsys.readouterr().out
