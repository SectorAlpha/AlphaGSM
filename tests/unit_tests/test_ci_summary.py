"""Exercise the required CI gate with real artifact files and needs outcomes."""
import errno
import hashlib
import json
import os
import re
from pathlib import Path
import subprocess
import sys

import pytest

from tests.ci_execution_fixtures import job_record, write_index
from tests.helpers import REPO_ROOT


REQUIRED = (
    'build lint unit-test windows-native-unit coverage system-install-test binary-build-smoke classify-changes '
    'discover-smoke-tests discover-integration-tests build-integration-image '
    'build-java-runtime build-quake-linux-runtime build-simple-tcp-runtime '
    'build-steamcmd-linux-runtime build-wine-proton-runtime backend-smoke-test '
    'backend-integration-test '
    'windows-minecraft-integration macos-minecraft-integration collect-integration-rechecks'
).split()
LANES = ('smoke_standard', 'smoke_heavy', 'integration_standard', 'integration_heavy')
CASE = '<testcase classname="tests.integration_tests.test_alpha" name="test_lifecycle">{}</testcase>'
WINDOWS_CASES = (
    ('tests.unit_tests.core.test_binary_update', 'test_wait_for_real_windows_process_exit'),
    ('tests.unit_tests.screen.test_supervisor_cleanup',
     'test_native_windows_endpoint_reader_can_finish_during_cleanup'),
    ('tests.unit_tests.screen.test_managed_subprocess', 'test_windows_job_cleans_descendant_after_parent_exits'),
    ('tests.unit_tests.screen.test_managed_subprocess', 'test_windows_console_break_reaches_server'),
)
WINDOWS_ARTIFACT = 'windows-native-unit-results-windows'
WINDOWS_REPORT = 'windows-native-unit-results.xml'


def context():
    needs = {name: {'result': 'success', 'outputs': {}} for name in REQUIRED}
    outputs = {'game_test_mode': 'skip'}
    for lane in LANES:
        outputs[lane + '_matrix'] = json.dumps({'include': []})
        outputs['has_' + lane + '_tests'] = 'false'
        needs[lane.replace('_', '-test-')] = {'result': 'skipped'}
    needs['classify-changes']['outputs'] = outputs
    needs['collect-integration-rechecks']['outputs'] = {
        'matrix': '{"include":[]}', 'has_rechecks': 'false'}
    needs['integration-flake-recheck'] = {'result': 'skipped'}
    return needs


def report(root, artifact, filename='results.xml', content=None):
    path = root / artifact / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content if content is not None else '<testsuite>' + CASE.format('') + '</testsuite>')


def backend(root):
    for filename in ('backend-process-results.xml', 'backend-docker-results.xml'):
        report(root, 'backend-integration-results-linux', filename)
    windows_report(root)


def windows_report(root, cases=WINDOWS_CASES, outcome=''):
    content = '<testsuite>' + ''.join(
        f'<testcase classname="{classname}" name="{name}">{outcome if index == 0 else ""}</testcase>'
        for index, (classname, name) in enumerate(cases)
    ) + '</testsuite>'
    report(root, WINDOWS_ARTIFACT, WINDOWS_REPORT, content)


def select_integration(needs):
    outputs = needs['classify-changes']['outputs']
    outputs.update(game_test_mode='targeted', has_integration_standard_tests='true')
    outputs['integration_standard_matrix'] = json.dumps({'include': [
        {'label': 'alpha-process', 'files': 'tests/integration_tests/test_alpha.py', 'runtime_backend': 'process'}]})
    needs['integration-test-standard']['result'] = 'success'
    return 'integration-results-standard-alpha-process'


def manifests(root, needs):
    routing = root / 'ci-routing.json'
    rechecks = root / 'ci-rechecks.json'
    routing.write_text(json.dumps({'schema_version': 1, 'outputs': needs['classify-changes']['outputs']}))
    rechecks.write_text(json.dumps({'schema_version': 1, 'outputs': needs['collect-integration-rechecks']['outputs']}))
    return routing, rechecks


def file_gate(root, needs, routing, rechecks):
    workflow = (REPO_ROOT / '.github/workflows/unittest.yaml').read_text()
    template = workflow.split('CI_JOB_RESULTS_JSON: >-\n', 1)[1].split('        run:', 1)[0]
    compact = re.sub(r'\$\{\{ needs\.([a-z-]+)\.result \}\}',
                     lambda match: needs.get(match[1], {}).get('result', 'missing'), template)
    assert '${{' not in compact
    assert len(compact.encode()) < 4096
    env = dict(os.environ, CI_JOB_RESULTS_JSON=compact)
    env.pop('CI_NEEDS_JSON', None)
    env.pop('CI_ROUTING_JSON', None)
    return subprocess.run([sys.executable, str(REPO_ROOT / 'scripts/summarize_tests.py'), str(root),
                           '--routing-manifest', str(routing), '--recheck-manifest', str(rechecks)],
                          text=True, capture_output=True, env=env, check=False)


def gate(root, needs):
    return file_gate(root, needs, *manifests(root, needs))


def test_gate_allows_explicit_docs_routing_with_required_jobs_and_backend_reports(tmp_path):
    backend(tmp_path)
    assert gate(tmp_path, context()).returncode == 0


@pytest.mark.parametrize('damage', [
    'missing-job', 'missing-report', 'skipped', 'failed', 'error', 'empty', 'partial',
    'extra', 'wrong-case', 'wrong-module', 'duplicate', 'malformed', 'unexpected-report',
])
def test_native_windows_coverage_cannot_be_omitted_or_replaced_with_skips(tmp_path, damage):
    needs = context()
    backend(tmp_path)
    if damage == 'missing-job':
        del needs['windows-native-unit']
    elif damage == 'missing-report':
        (tmp_path / WINDOWS_ARTIFACT / WINDOWS_REPORT).unlink()
    elif damage in ('skipped', 'failed', 'error'):
        outcome = {'skipped': '<skipped/>', 'failed': '<failure/>', 'error': '<error/>'}[damage]
        windows_report(tmp_path, outcome=outcome)
    elif damage == 'empty':
        windows_report(tmp_path, cases=())
    elif damage == 'partial':
        windows_report(tmp_path, cases=WINDOWS_CASES[:3])
    elif damage == 'extra':
        windows_report(tmp_path, cases=WINDOWS_CASES + (('tests.unit_tests.test_other', 'test_unrelated'),))
    elif damage == 'wrong-case':
        windows_report(tmp_path, cases=WINDOWS_CASES[:3] + ((WINDOWS_CASES[3][0], 'test_unrelated'),))
    elif damage == 'wrong-module':
        windows_report(tmp_path, cases=tuple(('tests.unit_tests.test_other', name) for _, name in WINDOWS_CASES))
    elif damage == 'duplicate':
        windows_report(tmp_path, cases=WINDOWS_CASES[:3] + (WINDOWS_CASES[0],))
    elif damage == 'unexpected-report':
        report(tmp_path, WINDOWS_ARTIFACT, 'unexpected.xml')
    else:
        report(tmp_path, WINDOWS_ARTIFACT, WINDOWS_REPORT, 'not xml')
    result = gate(tmp_path, needs)
    assert result.returncode == 1, result.stdout + result.stderr
    assert 'windows-native-unit' in result.stdout, result.stdout


@pytest.mark.parametrize('outcome', ['skipped', 'cancelled', 'failure'])
def test_native_windows_required_job_must_succeed_even_with_passing_report(tmp_path, outcome):
    needs = context()
    backend(tmp_path)
    needs['windows-native-unit']['result'] = outcome
    result = gate(tmp_path, needs)
    assert result.returncode == 1, result.stdout + result.stderr
    assert f'windows-native-unit: expected success, got {outcome}' in result.stdout


@pytest.mark.parametrize('damage', ['missing-artifacts', 'malformed', 'empty', 'missing-job',
                                    'cancelled-job', 'skipped-job', 'failed-binary', 'missing-backend-report'])
def test_gate_fails_closed(tmp_path, damage):
    needs = context()
    backend(tmp_path)
    if damage == 'missing-artifacts':
        for path in tmp_path.rglob('*.xml'):
            path.unlink()
    elif damage in ('malformed', 'empty'):
        report(tmp_path, 'backend-integration-results-linux', 'backend-process-results.xml',
               'not xml' if damage == 'malformed' else '<testsuite/>')
    elif damage == 'missing-job':
        del needs['lint']
    elif damage == 'cancelled-job':
        needs['unit-test']['result'] = 'cancelled'
    elif damage == 'skipped-job':
        needs['backend-smoke-test']['result'] = 'skipped'
    elif damage == 'failed-binary':
        needs['binary-build-smoke']['result'] = 'failure'
    else:
        (tmp_path / 'backend-integration-results-linux/backend-docker-results.xml').unlink()
    result = gate(tmp_path, needs)
    assert result.returncode == 1, result.stdout + result.stderr


@pytest.mark.parametrize('collector_result', ['cancelled', 'failure', 'skipped', 'success'])
def test_missing_recheck_output_preserves_required_job_diagnostics(tmp_path, collector_result):
    needs = context()
    backend(tmp_path)
    needs['lint']['result'] = 'failure'
    needs['collect-integration-rechecks'] = {'result': collector_result, 'outputs': {}}

    result = gate(tmp_path, needs)

    assert result.returncode == 1
    assert 'lint: expected success, got failure' in result.stdout
    assert 'collect-integration-rechecks: missing or invalid recheck matrix output' in result.stdout
    assert "Invalid or missing CI evidence: 'matrix'" not in result.stdout
    if collector_result != 'success':
        assert f'collect-integration-rechecks: expected success, got {collector_result}' in result.stdout


@pytest.mark.parametrize('matrix', ['not json', 'null', '[]', '{}', '{"include":null}',
                                  '{"include":{}}', '{"include":[{}]}'])
def test_malformed_recheck_output_is_a_named_blocking_error(tmp_path, matrix):
    needs = context()
    backend(tmp_path)
    needs['collect-integration-rechecks']['outputs']['matrix'] = matrix
    result = gate(tmp_path, needs)
    assert result.returncode == 1
    assert 'collect-integration-rechecks: missing or invalid recheck matrix output' in result.stdout


@pytest.mark.parametrize('damage', ['missing-report', 'missing-exit-code', 'collection-error', 'missing-test-file'])
def test_selected_integration_requires_complete_reports(tmp_path, damage):
    needs = context()
    backend(tmp_path)
    artifact = select_integration(needs)
    if damage != 'missing-report':
        report(tmp_path, artifact)
        if damage != 'missing-exit-code':
            report(tmp_path, artifact, 'exit-code.txt', '2' if damage == 'collection-error' else '0')
        if damage == 'missing-test-file':
            outputs = needs['classify-changes']['outputs']
            matrix = json.loads(outputs['integration_standard_matrix'])
            matrix['include'][0]['files'] += ' tests/integration_tests/test_beta.py'
            outputs['integration_standard_matrix'] = json.dumps(matrix)
    assert gate(tmp_path, needs).returncode == 1


@pytest.mark.parametrize('recheck', ['pass', 'fail', 'skip', 'missing', 'wrong-lane', 'duplicate', 'fixture-error',
                                    'missing-exit', 'nonzero-exit'])
def test_one_matching_recheck_can_recover_initial_failure(tmp_path, recheck):
    needs = context()
    backend(tmp_path)
    artifact = select_integration(needs)
    outcome = 'error' if recheck == 'fixture-error' else 'failure'
    suite = f'<testsuite tests="1" errors="{int(outcome == "error")}" failures="{int(outcome == "failure")}">'
    report(tmp_path, artifact, content=suite + CASE.format(f'<{outcome} message="timeout"/>') + '</testsuite>')
    report(tmp_path, artifact, 'exit-code.txt', '1')
    entry = {'source_artifact': artifact, 'nodeid': 'tests/integration_tests/test_alpha.py::test_lifecycle',
             'runtime_backend': 'process', 'runner_class': 'standard'}
    entry['original_report_sha256'] = hashlib.sha256((tmp_path / artifact / 'results.xml').read_bytes()).hexdigest()
    needs['collect-integration-rechecks']['outputs'] = {'has_rechecks': 'true', 'matrix': json.dumps({'include': [entry]})}
    needs['integration-flake-recheck']['result'] = 'success' if recheck != 'fail' else 'failure'
    if recheck != 'missing':
        source = artifact.replace('process', 'docker') if recheck == 'wrong-lane' else artifact
        payload = {'fail': '<failure/>', 'skip': '<skipped/>'}.get(recheck, '')
        report(tmp_path, 'integration-recheck-results-' + source + '-0', 'recheck-results.xml',
               '<testsuite>' + CASE.format(payload) + '</testsuite>')
        if recheck != 'missing-exit':
            report(tmp_path, 'integration-recheck-results-' + source + '-0', 'exit-code.txt',
                   '1' if recheck in ('nonzero-exit', 'fail') else '0')
        if recheck == 'duplicate':
            report(tmp_path, 'integration-recheck-results-' + source + '-1', 'recheck-results.xml')
    if recheck == 'pass':
        write_index(tmp_path, needs['classify-changes']['outputs'], *manifests(tmp_path, needs))
    result = gate(tmp_path, needs)
    assert result.returncode == (0 if recheck == 'pass' else 1), result.stdout + result.stderr
    if recheck == 'pass':
        assert 'initial failure retained' in result.stdout


@pytest.mark.parametrize('damage', ['empty', 'partial', 'duplicate', 'malformed', 'failed'])
def test_selected_smoke_artifact_must_account_for_every_script(tmp_path, damage):
    needs = context()
    backend(tmp_path)
    outputs = needs['classify-changes']['outputs']
    outputs.update(game_test_mode='targeted', has_smoke_standard_tests='true')
    outputs['smoke_standard_matrix'] = json.dumps({'include': [
        {'label': 'batch', 'scripts': 'tests/smoke_tests/run_a.sh tests/smoke_tests/run_b.sh'}]})
    needs['smoke-test-standard']['result'] = 'success'
    passed = 'PASSED: tests/smoke_tests/run_a.sh\n'
    contents = {'empty': '', 'partial': passed, 'duplicate': passed + passed,
                'malformed': 'garbage\n', 'failed': passed + 'FAILED: tests/smoke_tests/run_b.sh\n'}
    report(tmp_path, 'smoke-results-standard-batch', 'smoke-results.txt', contents[damage])
    assert gate(tmp_path, needs).returncode == 1


def test_summary_rejects_inconsistent_junit_counts(tmp_path):
    backend(tmp_path)
    report(tmp_path, 'backend-integration-results-linux', 'backend-process-results.xml',
           '<testsuite tests="1" failures="1">' + CASE.format('') + '</testsuite>')
    assert gate(tmp_path, context()).returncode == 1


@pytest.mark.parametrize('module', ['ark', 'squad44server', 'gmodserver'])
def test_summary_rejects_required_workshop_smoke_skip_even_when_job_succeeded(tmp_path, module):
    needs = context()
    backend(tmp_path)
    script = f'tests/smoke_tests/run_{module}.sh'
    outputs = needs['classify-changes']['outputs']
    outputs.update(game_test_mode='targeted', has_smoke_standard_tests='true')
    outputs['smoke_standard_matrix'] = json.dumps({'include': [{'label': module, 'scripts': script}]})
    needs['smoke-test-standard']['result'] = 'success'
    report(tmp_path, f'smoke-results-standard-{module}', 'smoke-results.txt', f'SKIPPED: {script}\n')
    result = gate(tmp_path, needs)
    assert result.returncode == 1, result.stdout + result.stderr
    assert f'required Workshop smoke skipped: {script}' in result.stdout


@pytest.mark.parametrize('module', ['ark', 'squad44server', 'gmodserver'])
def test_summary_rejects_required_workshop_integration_skip_in_successful_report(tmp_path, module):
    needs = context()
    backend(tmp_path)
    path = f'tests/integration_tests/test_{module}.py'
    outputs = needs['classify-changes']['outputs']
    outputs.update(game_test_mode='targeted', has_integration_standard_tests='true')
    outputs['integration_standard_matrix'] = json.dumps({'include': [
        {'label': module + '-process', 'files': path, 'runtime_backend': 'process'}]})
    needs['integration-test-standard']['result'] = 'success'
    artifact = 'integration-results-standard-' + module + '-process'
    report(tmp_path, artifact, content=(
        '<testsuite><testcase classname="tests.integration_tests.test_' + module +
        '" name="test_native_workshop[process]"><skipped message="fixture unavailable"/>'
        '</testcase></testsuite>'))
    report(tmp_path, artifact, 'exit-code.txt', '0')
    result = gate(tmp_path, needs)
    assert result.returncode == 1, result.stdout + result.stderr
    assert f'required Workshop integration skipped: {path}::test_native_workshop[process]' in result.stdout


@pytest.mark.parametrize('module', ['dayzserver', 'foundryserver'])
def test_summary_preserves_unrelated_auth_byo_smoke_and_integration_skips(tmp_path, module):
    needs = context()
    backend(tmp_path)
    script = f'tests/smoke_tests/run_{module}.sh'
    path = f'tests/integration_tests/test_{module}.py'
    outputs = needs['classify-changes']['outputs']
    outputs.update(game_test_mode='targeted', has_smoke_standard_tests='true',
                   has_integration_standard_tests='true')
    outputs['smoke_standard_matrix'] = json.dumps({'include': [{'label': module, 'scripts': script}]})
    outputs['integration_standard_matrix'] = json.dumps({'include': [
        {'label': module, 'files': path, 'runtime_backend': 'docker'}]})
    needs['smoke-test-standard']['result'] = 'success'
    needs['integration-test-standard']['result'] = 'success'
    report(tmp_path, f'smoke-results-standard-{module}', 'smoke-results.txt', f'SKIPPED: {script}\n')
    report(tmp_path, f'integration-results-standard-{module}', content=(
        '<testsuite><testcase classname="tests.integration_tests.test_' + module +
        '" name="test_lifecycle"><skipped message="operator prerequisite"/></testcase></testsuite>'))
    report(tmp_path, f'integration-results-standard-{module}', 'exit-code.txt', '0')
    result = gate(tmp_path, needs)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize('manifest_name', ['routing', 'rechecks'])
@pytest.mark.parametrize('damage', ['missing', 'malformed', 'version', 'shape'])
def test_manifest_transport_fails_closed(tmp_path, manifest_name, damage):
    needs = context()
    backend(tmp_path)
    routing, rechecks = manifests(tmp_path, needs)
    path = routing if manifest_name == 'routing' else rechecks
    if damage == 'missing':
        path.unlink()
    else:
        path.write_text({'malformed': '{', 'version': '{"schema_version":2,"outputs":{}}',
                         'shape': '{"schema_version":1,"outputs":[]}' }[damage])
    result = file_gate(tmp_path, needs, routing, rechecks)
    assert result.returncode == 1, result.stdout + result.stderr
    assert 'Invalid or missing CI evidence' in result.stdout


def scheduled_context(root):
    needs = context()
    backend(root)
    artifact = select_integration(needs)
    needs['classify-changes']['outputs']['game_test_mode'] = 'all'
    # Scheduled matrices aggregate hundreds of parameterized native failures.
    names = ['test_lifecycle[' + str(index).zfill(3) + '-' + 'runtime-detail-' * 31 + ']'
             for index in range(264)]
    cases = ''.join('<testcase classname="tests.integration_tests.test_alpha" name="' +
                    name + '"><failure/></testcase>' for name in names)
    report(root, artifact, content='<testsuite>' + cases + '</testsuite>')
    report(root, artifact, 'exit-code.txt', '1')
    digest = hashlib.sha256((root / artifact / "results.xml").read_bytes()).hexdigest()
    rows = []
    for index, name in enumerate(names):
        rows.append({'nodeid': 'tests/integration_tests/test_alpha.py::' + name,
                     'source_artifact': artifact, 'runtime_backend': 'process', 'runner_class': 'standard',
                     'original_report_sha256': digest})
        report(root, f'integration-recheck-results-{artifact}-{index}', 'exit-code.txt', '0')
        report(root, f'integration-recheck-results-{artifact}-{index}', 'recheck-results.xml',
               '<testsuite><testcase classname="tests.integration_tests.test_alpha" name="' +
               name + '"/></testsuite>')
    needs['collect-integration-rechecks']['outputs'] = {
        'matrix': json.dumps({'include': rows}), 'has_rechecks': 'true'}
    needs['integration-flake-recheck']['result'] = 'success'
    write_index(root, needs['classify-changes']['outputs'], *manifests(root, needs))
    return needs, artifact


@pytest.mark.skipif(sys.platform != 'linux', reason='Linux per-entry environment limit')
def test_scheduled_metadata_reproduces_old_e2big_before_file_handoff(tmp_path):
    needs, _ = scheduled_context(tmp_path)
    payload = json.dumps(needs)
    assert len(payload.encode()) > 156_000
    with pytest.raises(OSError) as failure:
        subprocess.run([sys.executable, '-c', 'pass'], env=dict(os.environ, CI_NEEDS_JSON=payload), check=False)
    assert failure.value.errno == errno.E2BIG
    result = gate(tmp_path, needs)
    assert result.returncode == 0, result.stdout + result.stderr
    assert '264 recovered by one recheck' in result.stdout


@pytest.mark.parametrize('damage', ['missing', 'duplicate', 'unexpected', 'truncated', 'dependency', 'unrecovered'])
def test_scheduled_file_handoff_preserves_strict_gate(tmp_path, damage):
    needs, artifact = scheduled_context(tmp_path)
    path = tmp_path / f'integration-recheck-results-{artifact}-263' / 'recheck-results.xml'
    if damage == 'missing':
        path.unlink()
    elif damage == 'duplicate':
        case = path.read_text().removeprefix('<testsuite>').removesuffix('</testsuite>')
        path.write_text('<testsuite>' + case + case + '</testsuite>')
    elif damage == 'unexpected':
        report(tmp_path, f'integration-recheck-results-{artifact}-264', 'recheck-results.xml', path.read_text())
    elif damage == 'truncated':
        path.write_text('<testsuite>')
    elif damage == 'dependency':
        needs['build-quake-linux-runtime']['result'] = 'failure'
    else:
        path.write_text(path.read_text().replace('/>', '><failure/></testcase>'))
    result = gate(tmp_path, needs)
    assert result.returncode == 1, result.stdout + result.stderr


@pytest.mark.parametrize('outcome', ['missing', 'skipped', 'cancelled', 'failure'])
def test_system_install_required_job_must_succeed(tmp_path, outcome):
    needs = context()
    backend(tmp_path)
    if outcome == 'missing':
        del needs['system-install-test']
    else:
        needs['system-install-test']['result'] = outcome
    result = gate(tmp_path, needs)
    assert result.returncode == 1, result.stdout + result.stderr
    assert 'system-install-test' in result.stdout, result.stdout


@pytest.mark.parametrize("damage", ["missing", "malformed"])
def test_unreadable_recheck_manifest_retains_original_failure_and_job_diagnostics(tmp_path, damage):
    needs = context()
    backend(tmp_path)
    source = select_integration(needs)
    report(tmp_path, source, content="<testsuite>" + CASE.format("<failure/>") + "</testsuite>")
    report(tmp_path, source, "exit-code.txt", "1")
    needs["lint"]["result"] = "failure"
    needs["collect-integration-rechecks"]["result"] = "failure"
    routing, rechecks = manifests(tmp_path, needs)
    if damage == "missing":
        rechecks.unlink()
    else:
        rechecks.write_text("{")

    result = file_gate(tmp_path, needs, routing, rechecks)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "Invalid or missing CI evidence" in result.stdout
    assert "lint: expected success, got failure" in result.stdout
    assert "collect-integration-rechecks: expected success, got failure" in result.stdout
    assert f"FAILED tests/integration_tests/test_alpha.py::test_lifecycle [{source}] (initial failure retained)" in result.stdout
    assert "0 recovered by one recheck" in result.stdout


@pytest.mark.parametrize("lint_result", ["success", "failure"])
def test_unindexed_recheck_retains_original_failure_and_job_diagnostics(tmp_path, lint_result):
    """A matching Task 1 report pair alone cannot prove where the retry ran."""
    needs = context()
    backend(tmp_path)
    source = select_integration(needs)
    report(tmp_path, source, content="<testsuite>" + CASE.format("<failure/>") + "</testsuite>")
    report(tmp_path, source, "exit-code.txt", "1")
    retry = f"integration-recheck-results-{source}-0"
    report(tmp_path, retry, "recheck-results.xml")
    report(tmp_path, retry, "exit-code.txt", "0")
    row = {
        "source_artifact": source, "nodeid": "tests/integration_tests/test_alpha.py::test_lifecycle",
        "runtime_backend": "process", "runner_class": "standard",
        "original_report_sha256": hashlib.sha256((tmp_path / source / "results.xml").read_bytes()).hexdigest(),
    }
    needs["collect-integration-rechecks"]["outputs"] = {
        "has_rechecks": "true", "matrix": json.dumps({"include": [row]})}
    needs["integration-flake-recheck"]["result"] = "success"
    needs["lint"]["result"] = lint_result

    result = file_gate(tmp_path, needs, *manifests(tmp_path, needs))

    assert result.returncode == 1, result.stdout + result.stderr
    assert f"FAILED {row['nodeid']} [{source}] (initial failure retained)" in result.stdout
    assert "FLAKY RECOVERED" not in result.stdout
    if lint_result == "failure":
        assert "lint: expected success, got failure" in result.stdout


def test_manual_retry_after_failed_isolated_recheck_displays_three_executions(tmp_path):
    from copy import deepcopy
    from scripts import ci_execution_ledger as ledger

    needs = context()
    backend(tmp_path)
    source = select_integration(needs)
    failed = "<testsuite>" + CASE.format("<failure/>") + "</testsuite>"
    report(tmp_path, source, content=failed)
    report(tmp_path, source, "exit-code.txt", "1")
    retry = f"integration-recheck-results-{source}-0"
    report(tmp_path, retry, "recheck-results.xml")
    report(tmp_path, retry, "exit-code.txt", "0")
    row = {"source_artifact": source, "nodeid": "tests/integration_tests/test_alpha.py::test_lifecycle",
           "runtime_backend": "process", "runner_class": "standard",
           "original_report_sha256": hashlib.sha256(failed.encode()).hexdigest()}
    needs["collect-integration-rechecks"]["outputs"] = {
        "has_rechecks": "true", "matrix": json.dumps({"include": [row]})}
    needs["integration-flake-recheck"]["result"] = "success"
    path = write_index(tmp_path, needs["classify-changes"]["outputs"], *manifests(tmp_path, needs))
    index = json.loads(path.read_text())
    automatic = next(doc for doc in index["producers"] if doc["canonical"] == retry)
    manual = deepcopy(automatic)
    automatic["files"] = {"recheck-results.xml": hashlib.sha256(failed.encode()).hexdigest(),
                          "exit-code.txt": hashlib.sha256(b"1").hexdigest()}
    automatic["executions"][0].update(outcome="failed", raw_exit=1,
                                       report_sha256=automatic["files"]["recheck-results.xml"])
    manual.update(role="manual", producer_attempt=2, job_id=1030)
    latest = manual["executions"][0]
    latest.update(role="manual", producer_attempt=2, job_id=1030)
    latest["execution_id"] = ledger.execution_id(latest)
    for offset, kind in enumerate(("result", "metadata")):
        manual[kind + "_artifact"].update(name=ledger.physical_name(manual, kind), id=40 + offset)
    index["producers"].append(manual)
    index["attempt"] = 2
    index["jobs"].append(job_record(manual))
    index["selected"] = ledger.producer_references([doc for doc in index["producers"] if doc is not automatic])
    path.write_text(json.dumps(index))

    result = gate(tmp_path, needs)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "passed-after-retry (3 executions, 2 workflow attempts)" in result.stdout
    assert "a1 initial failed, a1 recheck failed, a2 manual passed" in result.stdout
    assert "0 recovered by one recheck, 1 recovered after manual reruns" in result.stdout
