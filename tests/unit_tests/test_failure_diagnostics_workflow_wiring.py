"""The real workflow must enable and retain the safe diagnostics it advertises."""

from pathlib import Path
import re

import pytest


WORKFLOW = Path('.github/workflows/unittest.yaml')
JOBS = ('smoke-test-standard', 'smoke-test-heavy', 'integration-test-standard',
        'integration-test-heavy', 'integration-flake-recheck')


def _job(name):
    source = WORKFLOW.read_text()
    block = source.split('\n  ' + name + ':', 1)[1]
    return re.split(r'\n  [a-z][a-z-]+:', block, maxsplit=1)[0]


@pytest.mark.parametrize('job', JOBS)
def test_real_workflow_enables_failure_and_protocol_metadata_for_every_game_lane(job):
    block = _job(job)
    for variable in ('ALPHAGSM_DIAGNOSTICS_DIR', 'ALPHAGSM_PROTOCOL_DIAGNOSTICS_DIR'):
        assert re.search(r'^      ' + variable + r':\s*\$\{\{ github.workspace \}\}/diagnostics\s*$', block, re.M), (
            job + ' must opt in to ' + variable + ' under the dedicated metadata directory')
    assert 'ALPHAGSM_CI_OBSERVATIONS' in block


@pytest.mark.parametrize('job', JOBS)
def test_real_workflow_preserves_jsonl_metadata_on_failure_without_widening_collection(job):
    block = _job(job)
    steps = re.split(r'\n      - name:', block)
    uploads = [step for step in steps if 'upload-test-artifact' in step and 'diagnostics/' in step]
    assert uploads, job + ' must upload safe failure/protocol metadata even when the live test fails'
    assert any('if: always()' in step and 'diagnostics/*.jsonl' in step for step in uploads)
    assert any('diagnostics/*.json' in step for step in uploads)
    for step in uploads:
        assert 'immutable: "true"' in step
        assert not any(pattern in step for pattern in ('**/*.log', '**/*.conf', '**/*.dmp', '**/core*', 'diagnostics.zip'))


@pytest.mark.parametrize('job', ['integration-test-standard', 'integration-test-heavy', 'integration-flake-recheck'])
def test_login_shell_receives_only_explicit_safe_runner_and_source_identifiers(job):
    block = _job(job)
    shell = re.search(r'su --whitelist-environment=[^\n]+ - gsmuser -c "(.*?)\n          "', block, re.S)
    assert shell is not None, 'test fixture must find the actual integration login shell'
    body = shell[1]
    for variable in ('GITHUB_SHA', 'GITHUB_RUN_ID', 'GITHUB_RUN_ATTEMPT', 'GITHUB_JOB'):
        line = re.search(r'^            export ' + variable + r'=(.+)$', body, re.M)
        assert line is not None, job + ' loses ' + variable + ' across su -'
        assert line[1].strip() == "'${" + variable + "}'", 'preserve the trusted identifier explicitly'
    assert "export ALPHAGSM_PROTOCOL_DIAGNOSTICS_DIR='${ALPHAGSM_PROTOCOL_DIAGNOSTICS_DIR}'" in body
    assert 'export $(env)' not in body and 'env -0' not in body
