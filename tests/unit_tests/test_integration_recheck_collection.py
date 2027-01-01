"""Tests for collecting post-matrix integration rechecks from JUnit artifacts."""

import hashlib
from pathlib import Path
import xml.etree.ElementTree as ET

import pytest

from tests.helpers import load_module_from_repo


SCRIPT_PATH = Path("scripts/collect_integration_rechecks.py")
WORKFLOW_PATH = Path(".github/workflows/unittest.yaml")


def load_collector_module():
    assert SCRIPT_PATH.exists(), f"missing recheck collector: {SCRIPT_PATH}"
    return load_module_from_repo("integration_recheck_collection", str(SCRIPT_PATH))


def write_report(path, cases):
    path.parent.mkdir(parents=True, exist_ok=True)
    suite = ET.Element("testsuite")
    for classname, name, outcome in cases:
        testcase = ET.SubElement(suite, "testcase", classname=classname, name=name)
        if outcome == "failure":
            ET.SubElement(testcase, "failure", message="boom")
        elif outcome == "error":
            ET.SubElement(testcase, "error", message="crash")
    ET.ElementTree(suite).write(path, encoding="utf-8", xml_declaration=True)


def test_collect_failed_rechecks_keeps_each_runtime_lane(tmp_path):
    collector = load_collector_module()
    artifacts = tmp_path / "artifacts"
    write_report(
        artifacts / "integration-results-batch-1-of-36-process" / "results.xml",
        [
            ("tests.integration_tests.test_alpha", "test_lifecycle", "failure"),
            ("tests.integration_tests.test_alpha", "test_other", "passed"),
        ],
    )
    write_report(
        artifacts / "integration-results-batch-1-of-36-docker" / "results.xml",
        [("tests.integration_tests.test_alpha", "test_lifecycle", "failure")],
    )
    write_report(
        artifacts / "integration-results-batch-2-of-10" / "results.xml",
        [("tests.integration_tests.test_beta.TestServer", "test_query[param]", "failure")],
    )

    assert collector.collect_failed_rechecks(artifacts) == [
        {
            "nodeid": "tests/integration_tests/test_alpha.py::test_lifecycle",
            "runtime_backend": "docker",
            "source_artifact": "integration-results-batch-1-of-36-docker",
        },
        {
            "nodeid": "tests/integration_tests/test_alpha.py::test_lifecycle",
            "runtime_backend": "process",
            "source_artifact": "integration-results-batch-1-of-36-process",
        },
        {
            "nodeid": "tests/integration_tests/test_beta.py::TestServer::test_query[param]",
            "runtime_backend": "auto",
            "source_artifact": "integration-results-batch-2-of-10",
        },
    ]


def test_fixture_error_is_excluded_while_call_failure_is_rechecked(tmp_path):
    source = "integration-results-standard-batch-1-of-1-process"
    write_report(tmp_path / source / "results.xml", [
        ("tests.integration_tests.test_alpha", "test_setup_error", "error"),
        ("tests.integration_tests.test_alpha", "test_live_call", "failure"),
    ])

    rows = load_collector_module().collect_failed_rechecks(tmp_path)

    assert [row["nodeid"] for row in rows] == ["tests/integration_tests/test_alpha.py::test_live_call"]


def test_collect_failed_rechecks_rejects_malformed_junit_reports(tmp_path):
    collector = load_collector_module()
    artifacts = tmp_path / "artifacts"
    malformed = artifacts / "integration-results-batch-1-of-10" / "results.xml"
    malformed.parent.mkdir(parents=True)
    malformed.write_text("not xml", encoding="utf-8")

    with pytest.raises(ValueError, match="Malformed"):
        collector.collect_failed_rechecks(artifacts)


def test_partition_integration_failures_allows_only_matching_recovered_rechecks():
    collector = load_collector_module()
    docker_artifact = "integration-results-batch-1-of-36-docker"
    process_artifact = "integration-results-batch-1-of-36-process"
    lifecycle = "tests.integration_tests.test_alpha::test_lifecycle"
    query = "tests.integration_tests.test_alpha::test_query"

    recovered, unrecovered = collector.partition_integration_failures(
        [
            (docker_artifact, lifecycle, "startup timeout"),
            (process_artifact, lifecycle, "startup timeout"),
            (docker_artifact, query, "query timeout"),
        ],
        {(docker_artifact, lifecycle)},
    )

    assert recovered == [(docker_artifact, lifecycle, "startup timeout")]
    assert unrecovered == [
        (process_artifact, lifecycle, "startup timeout"),
        (docker_artifact, query, "query timeout"),
    ]


def test_workflow_runs_post_matrix_rechecks_without_masking_initial_failures():
    text = WORKFLOW_PATH.read_text(encoding="utf-8")

    assert "collect-integration-rechecks:" in text
    assert "integration-flake-recheck:" in text
    assert "scripts/collect_integration_rechecks.py artifacts --github-output" in text
    assert "--no-retry" in text
    assert "needs.collect-integration-rechecks.outputs.has_rechecks == 'true'" in text
    assert "integration-recheck-results-" in text


def test_workflow_retains_initial_exit_status_and_reports():
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert text.count("continue-on-error: true") == 2
    assert text.count('"$test_exit" > exit-code.txt') == 2
    assert "scripts/summarize_tests.py artifacts" in text


def test_required_summary_covers_all_jobs_and_receives_needs_evidence():
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    summary = text.split("  summarize-tests:", 1)[1]
    assert "if: always()" in summary
    assert "CI_JOB_RESULTS_JSON:" in summary
    assert "toJson(needs)" not in summary
    assert "--routing-manifest ci-metadata/ci-routing.json" in summary
    assert "--recheck-manifest ci-metadata/ci-rechecks.json" in summary
    for job in ("lint", "unit-test", "coverage", "binary-build-smoke", "backend-smoke-test",
                "backend-integration-test", "windows-minecraft-integration", "macos-minecraft-integration"):
        assert job in summary.split("    needs: ", 1)[1].split("\n", 1)[0]
    assert summary.index("uses: actions/checkout@v7") < summary.index("scripts/summarize_tests.py")


def test_recheck_preserves_heavy_runner_and_registration_environment():
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    recheck = text.split("  integration-flake-recheck:", 1)[1].split("  summarize-tests:", 1)[0]
    assert "matrix.runner_class == 'heavy'" in recheck
    assert "vars.ALPHAGSM_HEAVY_RUNNER_LABELS_JSON" in recheck
    assert "ALPHAGSM_ASTRONEER_REGISTRATION_PUBLICIP: ${{ vars.ALPHAGSM_ASTRONEER_REGISTRATION_PUBLICIP }}" in recheck
    assert "export ALPHAGSM_ASTRONEER_REGISTRATION_PUBLICIP=" in recheck
    assert "ALPHAGSM_RECHECK_NODEID: ${{ matrix.nodeid }}" in recheck
    assert "--whitelist-environment=ALPHAGSM_RECHECK_NODEID" in recheck


def test_workflow_is_valid_yaml():
    text = WORKFLOW_PATH.read_text(encoding="utf-8")

    assert 'name: "integration-recheck (${{ matrix.runtime_backend }}: ${{ matrix.nodeid }})"' in text


def test_collect_rechecks_preserves_runner_class_from_routing(tmp_path):
    collector = load_collector_module()
    artifact = 'integration-results-heavy-alpha-process'
    write_report(tmp_path / artifact / 'results.xml',
                 [('tests.integration_tests.test_alpha', 'test_lifecycle', 'failure')])
    (tmp_path / artifact / "exit-code.txt").write_text("1")
    routing = {'integration_heavy_matrix': '{"include":[{"label":"alpha-process","runtime_backend":"process",'
                                           '"files":"tests/integration_tests/test_alpha.py"}]}',
               'smoke_standard_matrix': '{"include":[]}', 'smoke_heavy_matrix': '{"include":[]}',
               'has_smoke_standard_tests': 'false', 'has_smoke_heavy_tests': 'false',
               'has_integration_standard_tests': 'false', 'has_integration_heavy_tests': 'true',
               'integration_standard_matrix': '{"include":[]}'}
    rows = collector.collect_failed_rechecks(tmp_path, routing=routing)
    assert rows[0]['runner_class'] == 'heavy'
    assert rows[0]['runtime_backend'] == 'process'


@pytest.mark.parametrize("indexed", [True, False], ids=["verified", "missing-index"])
def test_collector_reads_large_routing_from_file_and_writes_versioned_manifest(tmp_path, indexed):
    import errno
    import json
    import os
    import subprocess
    import sys

    from tests.ci_execution_fixtures import write_index

    artifacts = tmp_path / 'artifacts'
    write_report(artifacts / 'integration-results-heavy-alpha-process' / 'results.xml',
                 [('tests.integration_tests.test_alpha', 'test_lifecycle', 'failure')])
    source = artifacts / 'integration-results-heavy-alpha-process'
    (source / 'exit-code.txt').write_text('1')
    routing = {'integration_heavy_matrix': json.dumps({'include': [
        {'label': 'alpha-process', 'runtime_backend': 'process',
         'files': 'tests/integration_tests/test_alpha.py ' * 5000}]}),
        'smoke_standard_matrix': '{"include":[]}', 'smoke_heavy_matrix': '{"include":[]}',
        'has_smoke_standard_tests': 'false', 'has_smoke_heavy_tests': 'false',
        'has_integration_standard_tests': 'false', 'has_integration_heavy_tests': 'true',
        'integration_standard_matrix': '{"include":[]}'}
    payload = json.dumps(routing)
    assert len(payload) > 156_000
    if sys.platform == 'linux':
        with pytest.raises(OSError) as failure:
            subprocess.run([sys.executable, '-c', 'pass'],
                           env=dict(os.environ, CI_ROUTING_JSON=payload), check=False)
        assert failure.value.errno == errno.E2BIG
    routing_file = tmp_path / 'routing.json'
    routing_file.write_text(json.dumps({'schema_version': 1, 'outputs': routing}))
    manifest = tmp_path / 'rechecks.json'
    output = tmp_path / 'github-output'
    env = dict(os.environ)
    env.pop('CI_ROUTING_JSON', None)
    if indexed:
        index = json.loads(write_index(artifacts, routing, routing_file).read_text())
    result = subprocess.run([sys.executable, str(SCRIPT_PATH), str(artifacts), '--routing-manifest',
                             str(routing_file), '--manifest', str(manifest), '--github-output', str(output)],
                            text=True, capture_output=True, env=env, check=False)
    if not indexed:
        assert result.returncode != 0
        assert not manifest.exists() and not output.exists()
        return
    assert result.returncode == 0, result.stdout + result.stderr
    saved = json.loads(manifest.read_text())
    assert saved['schema_version'] == 1
    dispatched = dict(line.split('=', 1) for line in output.read_text().splitlines())
    assert set(dispatched) == set(saved['outputs']) == {'has_rechecks', 'matrix'}
    assert dispatched['has_rechecks'] == saved['outputs']['has_rechecks'] == 'true'
    original, = index['producers'][0]['executions']
    saved_row, = json.loads(saved['outputs']['matrix'])['include']
    assert json.loads(dispatched['matrix']) == {'include': [{
        **saved_row, 'original_execution_id': original['execution_id'],
        'original_producer_attempt': original['producer_attempt']}]}
    assert json.loads(saved['outputs']['matrix']) == {'include': [{
        'nodeid': 'tests/integration_tests/test_alpha.py::test_lifecycle',
        'runtime_backend': 'process', 'runner_class': 'heavy',
        'source_artifact': 'integration-results-heavy-alpha-process',
        'original_report_sha256': hashlib.sha256((source / 'results.xml').read_bytes()).hexdigest()}]}


@pytest.mark.parametrize('content', [None, '{', '{"schema_version":2,"outputs":{}}',
                                      '{"schema_version":1,"outputs":[]}',
                                      '{"schema_version":1,"outputs":{}}'])
def test_collector_missing_or_malformed_routing_cannot_publish_empty_success(tmp_path, content):
    import subprocess
    import sys
    routing = tmp_path / 'routing.json'
    if content is not None:
        routing.write_text(content)
    manifest = tmp_path / 'rechecks.json'
    output = tmp_path / 'github-output'
    result = subprocess.run([sys.executable, str(SCRIPT_PATH), str(tmp_path), '--routing-manifest', str(routing),
                             '--manifest', str(manifest), '--github-output', str(output)],
                            text=True, capture_output=True, check=False)
    assert result.returncode != 0
    assert not manifest.exists()
    assert not output.exists()
