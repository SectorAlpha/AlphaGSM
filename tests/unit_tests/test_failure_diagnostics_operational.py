"""Replay actual lifecycle and smoke call sites with isolated CI-only fixtures."""

import hashlib
import importlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
from types import SimpleNamespace

import pytest

from tests.helpers import REPO_ROOT, load_module_from_repo


def _records(directory):
    return [json.loads(line) for path in directory.glob('*.failure.jsonl')
            for line in path.read_text().splitlines()]


def _integration(monkeypatch, game):
    helpers = importlib.import_module('tests.integration_tests.conftest')
    monkeypatch.setitem(sys.modules, 'conftest', helpers)
    return helpers, load_module_from_repo('diagnostic_actual_' + game,
                                         'tests/integration_tests/test_' + game + '.py')


def _event(command_id, operation='info', checkout='a' * 40):
    return {'schema_version': 1, 'command_id': command_id, 'execution_id': 'd' * 32,
            'protocol': 'source_rcon', 'operation': operation, 'stage': 'auth_header',
            'status': 'failed', 'exception_category': 'timeout', 'elapsed_seconds': 1.0,
            'remaining_seconds': 0.0, 'checkout_sha': checkout,
            'source_sha256': hashlib.sha256((REPO_ROOT / 'src/utils/query.py').read_bytes()).hexdigest()}


def test_actual_ark_output_assertion_captures_failure_before_its_imported_stop(tmp_path, monkeypatch):
    helpers, ark = _integration(monkeypatch, 'arksurvivalascended')
    env = {'ALPHAGSM_DIAGNOSTICS_DIR': str(tmp_path / 'diagnostics')}
    for name in ('require_integration_opt_in', 'require_steamcmd_opt_in', 'require_command', 'write_config'):
        monkeypatch.setattr(ark, name, lambda *_args, **_kwargs: None)
    monkeypatch.setattr(ark, 'alphagsm_env', lambda _path: env)
    monkeypatch.setattr(ark, 'resolve_runtime_image', lambda *_args: 'fixture-image')
    monkeypatch.setattr(ark, 'pick_free_udp_port', lambda: 27015)
    monkeypatch.setattr(ark, 'pick_free_tcp_port', lambda: 27016)
    monkeypatch.setattr(ark, 'run_setup_with_port_retry', lambda *_args, **_kwargs:
                        (subprocess.CompletedProcess([], 0, '', ''), 27015))
    monkeypatch.setattr(ark, 'wait_for_info_protocol', lambda *_args, **_kwargs:
                        {'protocol': 'source_rcon', 'port': 27016})
    records_at_stop = []

    def cli(command, **_kwargs):
        if 'stop' in command:
            records_at_stop.append(_records(Path(env['ALPHAGSM_DIAGNOSTICS_DIR'])))
        output = json.dumps({'rconport': 27016}) if 'dump' in command else 'successful CLI, wrong query text'
        return subprocess.CompletedProcess(command, 0, output, '')

    monkeypatch.setattr(helpers.subprocess, 'run', cli)
    with pytest.raises(AssertionError, match='Unexpected query output'):
        ark.test_arksurvivalascended_lifecycle(tmp_path)
    captured, = records_at_stop
    assert captured, 'actual ARK finally must snapshot before its imported stop alias'
    assert captured[0]['exception_category'] == 'assertion'
    assert captured[0]['phase'] == 'before_cleanup'


def test_readiness_expiry_retains_the_final_info_command_protocol_identity(tmp_path, monkeypatch):
    helpers = importlib.import_module('tests.integration_tests.conftest')
    checkout = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=REPO_ROOT, text=True).strip()
    original_run = subprocess.run
    env = {'ALPHAGSM_DIAGNOSTICS_DIR': str(tmp_path),
           'ALPHAGSM_PROTOCOL_DIAGNOSTICS_DIR': str(tmp_path), 'GITHUB_SHA': checkout}
    now = [100.0]
    polled = []
    monkeypatch.setattr(helpers.time, 'monotonic', lambda: now[0])

    def cli(command, **kwargs):
        if Path(command[0]).name == 'git':
            return original_run(command, **kwargs)
        operation = command[command.index('alpha') + 1]
        assert operation == 'info', 'expiry fixture must not reach a doctor poll'
        identifier = kwargs['env'].get('ALPHAGSM_DIAGNOSTIC_COMMAND_ID')
        polled.append(identifier)
        (tmp_path / 'poll.protocol.jsonl').write_text(json.dumps(_event(identifier, checkout=checkout)) + '\n')
        now[0] += 2.0
        return subprocess.CompletedProcess(command, 7, '', '')

    monkeypatch.setattr(helpers.subprocess, 'run', cli)
    monkeypatch.setattr(helpers, '_dump_alphagsm_runtime_logs', lambda *_args: None)
    with pytest.raises(pytest.fail.Exception, match='never returned protocol'):
        helpers.wait_for_info_protocol(env, 'alpha', 'source_rcon', 1)
    record, = _records(tmp_path)
    assert len(polled) == 1 and polled[0]
    assert record['command_id'] == polled[0], 'readiness must join the final actual info execution'
    assert record['protocol_evidence']['status'] == 'observed'
    assert record['protocol_evidence']['execution_ids'] == ['d' * 32]
    assert record['exception_category'] == 'timeout'
    assert record['failure_reason'] == 'deadline_expired'


def test_confirmed_early_runtime_exit_is_not_labeled_deadline_timeout(tmp_path, monkeypatch):
    helpers = importlib.import_module('tests.integration_tests.conftest')
    now = [100.0]

    def clock():
        now[0] += 0.1
        return now[0]

    def cli(_env, _server, operation, *_args, **_kwargs):
        if operation == 'doctor':
            payload = {'schema_version': 1, 'runtime': {'resolved_runtime': 'process', 'running': False}}
            return subprocess.CompletedProcess([], 0, json.dumps(payload), '')
        return subprocess.CompletedProcess([], 7, '', '')

    monkeypatch.setattr(helpers.time, 'monotonic', clock)
    monkeypatch.setattr(helpers.time, 'sleep', lambda _seconds: None)
    monkeypatch.setattr(helpers, 'run_alphagsm', cli)
    monkeypatch.setattr(helpers, '_dump_alphagsm_runtime_logs', lambda *_args: None)
    with pytest.raises(pytest.fail.Exception, match='exited before readiness'):
        helpers.wait_for_info_protocol({'ALPHAGSM_DIAGNOSTICS_DIR': str(tmp_path)}, 'alpha', 'a2s', 10)
    record, = _records(tmp_path)
    assert record['remaining_seconds'] > 0
    assert record['exception_category'] == 'exit_status', 'confirmed death before the deadline is not a timeout'
    assert record['failure_reason'] == 'runtime_stopped'


def test_actual_ns2_workshop_failure_snapshots_before_reading_logs(tmp_path, monkeypatch):
    helpers, ns2 = _integration(monkeypatch, 'ns2server')
    env = {'ALPHAGSM_DIAGNOSTICS_DIR': str(tmp_path)}
    clock = iter([0.0, 301.0])
    monkeypatch.setattr(ns2.time, 'monotonic', lambda: next(clock, 301.0))
    seen = []

    def cli(command, **_kwargs):
        if 'logs' in command:
            seen.append(_records(tmp_path))
        return subprocess.CompletedProcess(command, 0, 'bounded native log', '')

    monkeypatch.setattr(helpers.subprocess, 'run', cli)
    with pytest.raises(pytest.fail.Exception, match='NS2 engine did not execute Workshop map'):
        ns2._verify_workshop_execution(env, 'alpha', ['129599221'], 27016, 27017, host='127.0.0.1')
    captured, = seen
    assert captured, 'actual NS2 Workshop timeout must preserve evidence before fetching logs'
    assert captured[0]['phase'] == 'readiness'


@pytest.mark.parametrize('stage,exit_code', [('query', 9), ('setup', 7)])
def test_actual_ark_smoke_correlates_failed_cli_before_trap_diagnostics(tmp_path, stage, exit_code):
    """Every external executable is fake; metadata collection uses synthetic state."""
    tools = tmp_path / 'tools'
    tools.mkdir()
    calls = tmp_path / 'calls.jsonl'
    diagnostics = tmp_path / 'diagnostics'
    diagnostics.mkdir()
    fake_python = tools / 'fixture-python'
    fake_python.write_text('#!' + sys.executable + '\n' + r'''
import hashlib, json, os, pathlib, sys, time, uuid
args = sys.argv[1:]
if args and pathlib.Path(args[0]).name == 'alphagsm':
    operation = args[2]
    directory = pathlib.Path(os.environ['ALPHAGSM_DIAGNOSTICS_DIR'])
    failures = [json.loads(line) for path in directory.glob('*.failure.jsonl') for line in path.read_text().splitlines()]
    call = {'operation': operation, 'command_id': os.environ.get('ALPHAGSM_DIAGNOSTIC_COMMAND_ID'),
            'diagnostic_operation': os.environ.get('ALPHAGSM_DIAGNOSTIC_OPERATION'),
            'records_before_call': failures}
    with open(os.environ['FIXTURE_CALLS'], 'a') as target:
        target.write(json.dumps(call) + '\n')
    if operation in ('info', 'query'):
        event = {'schema_version': 1, 'command_id': call['command_id'], 'execution_id': uuid.uuid4().hex,
                 'protocol': 'source_rcon', 'operation': operation, 'stage': 'response_completion',
                 'status': 'failed' if operation == os.environ['FIXTURE_FAIL_STAGE'] else 'completed',
                 'exception_category': 'timeout' if operation == os.environ['FIXTURE_FAIL_STAGE'] else None,
                 'elapsed_seconds': 0.02, 'remaining_seconds': 4.98, 'checkout_sha': os.environ['GITHUB_SHA'],
                 'source_sha256': hashlib.sha256((pathlib.Path(os.environ['FIXTURE_REPO']) / 'src/utils/query.py').read_bytes()).hexdigest()}
        protocol = pathlib.Path(os.environ['ALPHAGSM_PROTOCOL_DIAGNOSTICS_DIR']) / ('fixture-' + event['execution_id'] + '.protocol.jsonl')
        protocol.write_text(json.dumps(event) + '\n')
    if operation == 'info':
        print(json.dumps({'protocol': 'source_rcon', 'port': 27016, 'players': 0}))
    time.sleep(0.02)
    sys.exit(int(os.environ['FIXTURE_EXIT']) if operation == os.environ['FIXTURE_FAIL_STAGE'] else 0)
if args and pathlib.Path(args[0]).name == 'select_test_port.py':
    counter = pathlib.Path(os.environ['FIXTURE_PORT_COUNTER'])
    value = int(counter.read_text()) + 1 if counter.exists() else 27015
    counter.write_text(str(value)); print(value); sys.exit(0)
os.execv(sys.executable, [sys.executable, *args])
''')
    fake_python.chmod(0o755)
    docker = tools / 'docker'
    docker.write_text('#!' + sys.executable + '\nimport sys\nsys.exit(0)\n')
    docker.chmod(0o755)
    checkout = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=REPO_ROOT, text=True).strip()
    env = dict(os.environ, PATH=str(tools) + os.pathsep + os.environ['PATH'], PYTHON_BIN=str(fake_python),
               FIXTURE_CALLS=str(calls), FIXTURE_PORT_COUNTER=str(tmp_path / 'port-counter'),
               FIXTURE_REPO=str(REPO_ROOT), FIXTURE_FAIL_STAGE=stage, FIXTURE_EXIT=str(exit_code),
               ALPHAGSM_WORK_DIR=str(tmp_path / 'work'), ALPHAGSM_DIAGNOSTICS_DIR=str(diagnostics),
               ALPHAGSM_PROTOCOL_DIAGNOSTICS_DIR=str(diagnostics), GITHUB_SHA=checkout,
               GITHUB_RUN_ID='123', GITHUB_RUN_ATTEMPT='2', GITHUB_JOB='smoke-test-heavy',
               PRIVATE_INPUT='credential-never-collect')
    result = subprocess.run(['bash', str(REPO_ROOT / 'tests/smoke_tests/run_arksurvivalascended.sh')],
                            cwd=REPO_ROOT, env=env, capture_output=True, text=True, check=False, timeout=20)
    assert result.returncode == exit_code, result.stdout + result.stderr
    observed = [json.loads(line) for line in calls.read_text().splitlines()]
    failed, = [call for call in observed if call['operation'] == stage]
    assert failed['command_id'] and re.fullmatch('[a-f0-9]{32}', failed['command_id']), 'actual ARK CLI needs call-local correlation'
    assert failed['diagnostic_operation'] == stage
    records = _records(diagnostics)
    matching = [row for row in records if row['command_id'] == failed['command_id'] and row['operation'] == stage]
    assert matching, 'trap metadata must identify the command that failed, including setup'
    assert all(row['elapsed_seconds'] is None or row['elapsed_seconds'] > 0 for row in matching), 'unmeasured elapsed time must be unknown, not zero'
    assert all(row['remaining_seconds'] is None or row['remaining_seconds'] >= 0 for row in matching)
    cleanup_calls = [call for call in observed if call['operation'] in ('doctor', 'logs', 'stop')]
    assert cleanup_calls
    assert all(any(row['command_id'] == failed['command_id'] for row in call['records_before_call']) for call in cleanup_calls)
    if stage == 'query':
        assert matching[0]['protocol_evidence']['status'] == 'observed'
    assert 'credential-never-collect' not in json.dumps(records)
