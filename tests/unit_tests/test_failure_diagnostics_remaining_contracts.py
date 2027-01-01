"""Regression controls for diagnostic publication and retained failure identity."""

import importlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys

import pytest

from tests.helpers import REPO_ROOT, load_module_from_repo


@pytest.mark.parametrize('lane', ['standard', 'heavy'])
def test_actual_smoke_diagnostic_upload_names_use_attempt_scoped_prepare_cli(tmp_path, lane):
    workflow = (REPO_ROOT / '.github/workflows/unittest.yaml').read_text()
    block = workflow.split('\n  smoke-test-' + lane + ':', 1)[1]
    block = re.split(r'\n  [a-z][a-z-]+:', block, maxsplit=1)[0]
    match = re.search(r'^          name: (smoke-diagnostics-[^\n]+)$', block, re.M)
    assert match is not None, 'fixture must exercise the actual immutable workflow upload name'
    rendered = match[1].replace('${{ matrix.label }}', 'batch-1-of-1')
    assert '${{' not in rendered
    physical = []
    for attempt in (1, 2):
        output = tmp_path / ('output-' + str(attempt))
        output.write_text('')
        env = dict(os.environ, GITHUB_RUN_ID='102', GITHUB_RUN_ATTEMPT=str(attempt),
                   GITHUB_JOB='smoke-test-' + lane, GITHUB_OUTPUT=str(output))
        result = subprocess.run([sys.executable, str(REPO_ROOT / 'scripts/ci_execution_ledger.py'),
                                 'prepare', '--name', rendered], cwd=tmp_path, env=env,
                                capture_output=True, text=True, check=False, timeout=10)
        assert result.returncode == 0, 'actual smoke diagnostics upload must pass prepare: ' + result.stderr
        values = dict(line.split('=', 1) for line in output.read_text().splitlines())
        assert values == {'name': rendered + '-r102-a' + str(attempt)}
        physical.append(values['name'])
    assert len(set(physical)) == 2
    assert list(tmp_path.glob('ci-meta-*.json')) == [], 'diagnostics must not masquerade as result evidence'


def test_diagnostic_upload_support_keeps_strict_result_contracts():
    ledger = load_module_from_repo('diagnostic_result_contract_control', 'scripts/ci_execution_ledger.py')
    assert ledger.contract('smoke-results-standard-batch-1-of-1') == ('smoke-test-standard', ['smoke-results.txt'])
    assert ledger.contract('integration-results-heavy-batch-1-of-1-docker') == (
        'integration-test-heavy', ['results.xml', 'exit-code.txt'])
    for name in ('smoke-diagnostics-smoke-test-standard-batch-1-of-1',
                 'integration-diagnostics-integration-test-heavy-batch-1-of-1',
                 'smoke-results-standard-', 'other-unrecognized-artifact'):
        with pytest.raises(ValueError, match='invalid canonical artifact'):
            ledger.contract(name)


def _records(directory):
    return [json.loads(line) for path in directory.glob('*.failure.jsonl')
            for line in path.read_text().splitlines()]


def _smoke_fixture(tmp_path, scenario):
    diagnostics = tmp_path / 'diagnostics'
    diagnostics.mkdir()
    calls = tmp_path / 'calls.jsonl'
    fake = tmp_path / 'fake_cli.py'
    fake.write_text(r'''
import hashlib, json, os, pathlib, sys, time, uuid
operation = sys.argv[2]
calls = pathlib.Path(os.environ['FIXTURE_CALLS'])
previous = [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []
info_count = sum(row['operation'] == 'info' for row in previous)
status = 0
if os.environ['FIXTURE_SCENARIO'] == 'recovered-info-then-query-failure':
    if operation == 'info' and info_count == 0: status = 7
    if operation == 'query': status = 9
identifier = os.environ.get('ALPHAGSM_DIAGNOSTIC_COMMAND_ID')
with calls.open('a') as handle:
    handle.write(json.dumps({'operation': operation, 'command_id': identifier, 'exit': status}) + '\n')
if operation in ('info', 'query'):
    execution = uuid.uuid4().hex
    event = {'schema_version': 1, 'command_id': identifier, 'execution_id': execution,
             'protocol': 'source_rcon', 'operation': operation, 'stage': 'response_completion',
             'status': 'failed' if status else 'completed', 'exception_category': 'timeout' if status else None,
             'elapsed_seconds': 0.01, 'remaining_seconds': 4.99,
             'checkout_sha': os.environ.get('ALPHAGSM_DIAGNOSTIC_CHECKOUT_SHA'),
             'source_sha256': hashlib.sha256((pathlib.Path(os.environ['FIXTURE_REPO']) / 'src/utils/query.py').read_bytes()).hexdigest()}
    target = pathlib.Path(os.environ['ALPHAGSM_PROTOCOL_DIAGNOSTICS_DIR']) / (execution + '.protocol.jsonl')
    target.write_text(json.dumps(event) + '\n')
if operation == 'info':
    print(json.dumps({'protocol': 'tcp' if os.environ['FIXTURE_SCENARIO'] == 'predicate-only' else 'source_rcon', 'port': 27016}))
time.sleep(0.01)
sys.exit(status)
''')
    env = dict(os.environ, REPO_ROOT=str(REPO_ROOT), PYTHON_BIN=sys.executable,
               ALPHAGSM_SCRIPT=str(fake), CONFIG_PATH=str(tmp_path / 'unused.conf'),
               ALPHAGSM_DIAGNOSTICS_DIR=str(diagnostics), ALPHAGSM_PROTOCOL_DIAGNOSTICS_DIR=str(diagnostics),
               ALPHAGSM_CI_SCRIPT='tests/smoke_tests/run_arksurvivalascended.sh',
               FIXTURE_CALLS=str(calls), FIXTURE_REPO=str(REPO_ROOT), FIXTURE_SCENARIO=scenario)
    prefix = 'set -Eeuo pipefail\nsource ' + shlex.quote(str(REPO_ROOT / 'tests/smoke_tests/steamcmd_helpers.sh')) + '\n'
    return diagnostics, calls, env, prefix


def test_smoke_cleanup_uses_failed_query_after_transient_info_recovery(tmp_path):
    diagnostics, calls, env, prefix = _smoke_fixture(tmp_path, 'recovered-info-then-query-failure')
    body = '''if run_observed_alphagsm fixture info --json; then :; fi
run_observed_alphagsm fixture info --json
if run_observed_alphagsm fixture query; then :; fi
capture_container_process_diagnostics fixture
'''
    result = subprocess.run(['bash', '-c', prefix + body], env=env, cwd=REPO_ROOT,
                            capture_output=True, text=True, check=False, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr
    observed = [json.loads(line) for line in calls.read_text().splitlines()]
    assert [row['exit'] for row in observed] == [7, 0, 9]
    query = observed[-1]
    records = _records(diagnostics)
    cleanup = [row for row in records if row['phase'] == 'before_cleanup']
    assert cleanup
    assert cleanup[-1]['command_id'] == query['command_id'], 'a recovered info poll must not remain the cleanup cause'
    assert cleanup[-1]['operation'] == 'query'
    assert cleanup[-1]['protocol_evidence']['status'] == 'observed'
    # Replacing active context must preserve all earlier observations as evidence.
    assert any(row['command_id'] == observed[0]['command_id'] and row['phase'] == 'command' for row in records)
    assert any(row['command_id'] == query['command_id'] and row['phase'] == 'command' for row in records)
    protocol = [json.loads(line) for path in diagnostics.glob('*.protocol.jsonl') for line in path.read_text().splitlines()]
    assert any(row['command_id'] == observed[1]['command_id'] and row['status'] == 'completed' for row in protocol)


def test_smoke_predicate_failure_without_nonzero_cli_has_unknown_cause(tmp_path):
    diagnostics, calls, env, prefix = _smoke_fixture(tmp_path, 'predicate-only')
    body = '''sleep() { SECONDS=$((SECONDS + 10)); }
run_alphagsm() { run_observed_alphagsm "$@"; }
wait_for_info_protocol fixture source_rcon 5
'''
    result = subprocess.run(['bash', '-c', prefix + body], env=env, cwd=REPO_ROOT,
                            capture_output=True, text=True, check=False, timeout=20)
    assert result.returncode == 1, result.stdout + result.stderr
    observed = [json.loads(line) for line in calls.read_text().splitlines()]
    assert observed and all(row['exit'] == 0 for row in observed)
    assert list(diagnostics.glob('failed-command-*.json')) == []
    records = _records(diagnostics)
    assert records
    assert all(row['exception_category'] == 'unknown' for row in records), 'predicate failure does not prove a CLI exit failure'
    assert all(row['failure_reason'] == 'unknown' for row in records)


def test_running_docker_wrapper_without_game_rows_retains_native_crash_identity(tmp_path, monkeypatch):
    from server import ci_observation
    import server.runtime as runtime
    from tests.unit_tests.test_runtime_failure_diagnostics import _ns2_process_fixture

    helpers = importlib.import_module('tests.integration_tests.runtime_diagnostics')
    proc, process, install = _ns2_process_fixture(tmp_path)
    fields = ['S'] + ['0'] * 49
    fields[19] = '42'
    (process / 'stat').write_text('31 (server_linux) ' + ' '.join(fields))
    directory = tmp_path / 'diagnostics'
    monkeypatch.setenv('GITHUB_ACTIONS', 'true')
    monkeypatch.setenv('ALPHAGSM_CI_OBSERVATIONS', str(tmp_path / 'launches'))
    monkeypatch.setenv('ALPHAGSM_DIAGNOSTICS_DIR', str(directory))
    monkeypatch.setenv('PYTEST_CURRENT_TEST', 'tests/integration_tests/test_ns2server.py::test_ns2server_lifecycle (call)')
    monkeypatch.delenv('ALPHAGSM_CI_SCRIPT', raising=False)
    collect = helpers.collect_process_diagnostics
    monkeypatch.setattr(helpers, 'collect_process_diagnostics', lambda *args, **kwargs:
                        collect(proc_root=proc, home_roots=[]))
    commands = []
    original_run = subprocess.run

    def docker(command, **kwargs):
        if Path(command[0]).name == 'git':
            return original_run(command, **kwargs)
        commands.append(command)
        if '{{.Image}}' in command:
            output = 'sha256:' + 'b' * 64
        elif command[1] == 'exec':
            output = json.dumps({'processes': [], 'resources': {'memory_available_kib': 2048}})
        else:
            output = json.dumps({'Running': True, 'Status': 'running', 'ExitCode': 0, 'OOMKilled': False})
        return subprocess.CompletedProcess(command, 0, output, '')

    monkeypatch.setattr(ci_observation.subprocess, 'run', docker)
    runtime._observe_ci_launch({'container_name': 'actual-ns2-container', 'runtime_family': 'steamcmd-linux',
                               'command': ['./x64/server_linux', '-map', 'ns2_summit', '-mods', '7b9a2'],
                               'working_dir': '/server', 'image': 'fixture-image',
                               'mounts': [{'source': str(install), 'target': '/server', 'mode': 'rw'}]})
    shutil.rmtree(process)
    crash, stack = install / 'core.31', install / 'server.stackdump'
    crash.write_text('raw-memory-never-open')
    stack.write_text('raw-stack-never-open')
    original_open = Path.open

    def no_memory_reads(path, *args, **kwargs):
        assert path not in (crash, stack), 'crash and stack content must never be opened'
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'open', no_memory_reads)
    payload = helpers.capture_failure_evidence(dict(os.environ), 'readiness', 'before_cleanup', 'exit_status')
    assert payload is not None
    assert payload['runtime']['state']['Running'] is True
    native = payload['runtime'].get('native_processes', [])
    assert native, 'an empty successful wrapper exec must not erase retained game identity and crash metadata'
    assert native[0]['game_identity']['build_id'] == '123456'
    assert native[0]['game_identity']['map'] == 'ns2_summit'
    assert native[0]['game_identity']['mod_ids'] == ['7b9a2']
    assert {row['kind'] for row in native[0]['crash_metadata']} == {'core', 'stack'}
    assert native[0]['native_exit']['status'] == 'unavailable'
    assert payload['runtime']['native_exit_signal'] is None
    assert any(command[1] == 'exec' for command in commands)
    assert 'raw-memory-never-open' not in json.dumps(payload)
    assert 'raw-stack-never-open' not in json.dumps(payload)
