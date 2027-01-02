"""Only complete, independently verified protocol identities join a CLI failure."""

import hashlib
import importlib
import json
import os
from pathlib import Path
import subprocess

import pytest

from tests.helpers import REPO_ROOT
from tests.unit_tests.utils.test_source_rcon import _Socket, _packet


@pytest.mark.parametrize('damage', ['none', 'null-source', 'null-checkout', 'wrong-operation',
                                  'missing-stage', 'missing-status', 'unknown-stage', 'unknown-status'])
def test_protocol_join_fails_closed_on_incomplete_or_wrong_identity(tmp_path, monkeypatch, damage):
    helpers = importlib.import_module('tests.integration_tests.runtime_diagnostics')
    source = hashlib.sha256((REPO_ROOT / 'src/utils/query.py').read_bytes()).hexdigest()
    provenance = {'checkout_sha': 'a' * 40, 'source_sha256': {'src/utils/query.py': source}, 'runner': {}}
    event = {'schema_version': 1, 'command_id': 'c' * 32, 'execution_id': 'd' * 32,
             'source_sha256': source, 'checkout_sha': 'a' * 40, 'protocol': 'source_rcon',
             'operation': 'query', 'stage': 'auth_header', 'status': 'failed',
             'exception_category': 'timeout', 'elapsed_seconds': 1.0, 'remaining_seconds': 0.0}
    if damage == 'null-source':
        provenance['source_sha256']['src/utils/query.py'] = event['source_sha256'] = None
    if damage == 'null-checkout':
        provenance['checkout_sha'] = event['checkout_sha'] = None
    if damage == 'wrong-operation':
        event['operation'] = 'info'
    if damage.startswith('missing-'):
        del event[damage.removeprefix('missing-')]
    if damage.startswith('unknown-'):
        event[damage.removeprefix('unknown-')] = 'private-untrusted-value'
    (tmp_path / 'fixture.protocol.jsonl').write_text(json.dumps(event) + '\n')
    monkeypatch.setattr(helpers, '_source_identity', lambda _env: provenance)
    payload = helpers.capture_failure_evidence(
        {'ALPHAGSM_DIAGNOSTICS_DIR': str(tmp_path), 'ALPHAGSM_PROTOCOL_DIAGNOSTICS_DIR': str(tmp_path)},
        'query', 'command', 'exit_status', command_id='c' * 32)
    assert payload is not None
    evidence = payload['protocol_evidence']
    assert evidence['status'] == ('observed' if damage == 'none' else 'unavailable'), damage
    assert evidence['execution_ids'] == (['d' * 32] if damage == 'none' else [])
    assert evidence['server_silence'] is None
    assert 'private-untrusted-value' not in json.dumps(payload)


@pytest.mark.parametrize('trace_head', ['actual-checkout', 'workflow-run-head'])
def test_harness_and_real_protocol_writer_use_verified_checkout_not_workflow_head(tmp_path, monkeypatch, trace_head):
    from utils import query

    helpers = importlib.import_module('tests.integration_tests.conftest')
    metadata = importlib.import_module('tests.integration_tests.runtime_diagnostics')
    checkout = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=REPO_ROOT, text=True).strip()
    workflow_head = ('a' if checkout[0] != 'a' else 'b') * 40
    original_run = subprocess.run
    monkeypatch.setattr(query.socket, 'create_connection', lambda *_args, **_kwargs:
                        _Socket([_packet(1, 2, ''), _packet(2, 0, 'No Players Connected')]))
    monkeypatch.setattr(helpers, '_capture_doctor_json', lambda *_args: None)
    invoked = []

    def cli(command, **kwargs):
        if Path(command[0]).name == 'git':
            return original_run(command, **kwargs)
        invoked.append(kwargs['env'])
        # The actual protocol writer receives only the child harness context.
        with monkeypatch.context() as child:
            for name in ('ALPHAGSM_PROTOCOL_DIAGNOSTICS_DIR', 'ALPHAGSM_DIAGNOSTIC_COMMAND_ID',
                         'ALPHAGSM_DIAGNOSTIC_OPERATION', 'GITHUB_SHA',
                         'ALPHAGSM_DIAGNOSTIC_CHECKOUT_SHA'):
                if name in kwargs['env']:
                    child.setenv(name, kwargs['env'][name])
                else:
                    child.delenv(name, raising=False)
            assert query.source_rcon_info('fake-host', 27020, 'fake-secret') == {'players': 0}
        if trace_head == 'workflow-run-head':
            for path in tmp_path.glob('*.protocol.jsonl'):
                rows = [dict(json.loads(line), checkout_sha=workflow_head) for line in path.read_text().splitlines()]
                path.write_text(''.join(json.dumps(row) + '\n' for row in rows))
        return subprocess.CompletedProcess(command, 7, '', '')

    monkeypatch.setattr(helpers.subprocess, 'run', cli)
    env = {'ALPHAGSM_DIAGNOSTICS_DIR': str(tmp_path), 'ALPHAGSM_PROTOCOL_DIAGNOSTICS_DIR': str(tmp_path),
           'GITHUB_SHA': workflow_head, 'GITHUB_RUN_ID': '123', 'GITHUB_RUN_ATTEMPT': '2',
           'GITHUB_JOB': 'contract-proof'}
    helpers.run_alphagsm(env, 'alpha', 'query', timeout=5)
    records = [json.loads(line) for path in tmp_path.glob('*.failure.jsonl') for line in path.read_text().splitlines()]
    record, = records
    assert record['provenance']['checkout_sha'] == checkout, 'event/run head is not proof of checked-out source'
    assert record['provenance']['run_head_sha'] == workflow_head
    protocol = [json.loads(line) for path in tmp_path.glob('*.protocol.jsonl') for line in path.read_text().splitlines()]
    assert protocol
    if trace_head == 'actual-checkout':
        assert all(row['checkout_sha'] == checkout for row in protocol)
        assert record['protocol_evidence']['status'] == 'observed'
    else:
        assert record['protocol_evidence']['status'] == 'unavailable'
        assert record['protocol_evidence']['execution_ids'] == []
    assert invoked[0]['ALPHAGSM_DIAGNOSTIC_COMMAND_ID'] == record['command_id']


def test_protocol_writer_marks_unverified_checkout_unavailable_without_running_git_in_exchange(tmp_path, monkeypatch):
    from utils import query

    monkeypatch.setenv('ALPHAGSM_PROTOCOL_DIAGNOSTICS_DIR', str(tmp_path))
    monkeypatch.setenv('GITHUB_SHA', 'a' * 40)
    monkeypatch.delenv('ALPHAGSM_DIAGNOSTIC_CHECKOUT_SHA', raising=False)
    monkeypatch.setattr(query.socket, 'create_connection', lambda *_args, **_kwargs:
                        _Socket([_packet(1, 2, ''), _packet(2, 0, 'No Players Connected')]))

    subprocess_calls = []

    def no_subprocess(command, **_kwargs):
        subprocess_calls.append(command)
        return subprocess.CompletedProcess(command, 1, '', '')

    monkeypatch.setattr(subprocess, 'run', no_subprocess)
    assert query.source_rcon_info('fake-host', 27020, 'fake-secret') == {'players': 0}
    records = [json.loads(line) for path in tmp_path.glob('*.protocol.jsonl') for line in path.read_text().splitlines()]
    assert records
    assert subprocess_calls == [], 'resolve Git identity in the harness before timed protocol work'
    assert all(row['checkout_sha'] is None for row in records), 'unverified GITHUB_SHA cannot stand in for checked-out source'
