"""Strict inputs for the required gate and weekly game issue reporter."""
import pytest

from tests.helpers import load_module_from_repo


evidence = load_module_from_repo("recovery_evidence", "scripts/ci_recovery_evidence.py")
collector = load_module_from_repo("recovery_collector", "scripts/collect_integration_rechecks.py")


@pytest.mark.parametrize(("case_body", "suite_body"), [
    ("<system-out><error/></system-out>", ""),
    ("", "<error/>"),
    ("<unexpected-outcome/>", ""),
    ("<failure/><skipped/>", ""),
])
def test_misplaced_or_ambiguous_outcomes_cannot_be_pass_evidence(case_body, suite_body):
    data = (f'<testsuite><testcase classname="tests.test_example" name="test_example">{case_body}'
            f'</testcase>{suite_body}</testsuite>').encode()
    with pytest.raises(ValueError):
        evidence.parse_cases(data)


@pytest.mark.parametrize("matrix", [
    '{"include":[],"runtime_backend":["docker"]}',
    '{"include":[],"exclude":[]}',
    '{"include":[{}],"include":[]}',
])
def test_recheck_matrix_must_unambiguously_describe_exactly_its_rows(tmp_path, matrix):
    with pytest.raises(ValueError):
        evidence.validate_rechecks(tmp_path, {"has_rechecks": "false", "matrix": matrix}, [])


@pytest.mark.parametrize("payload", [
    '{"schema_version":true,"outputs":{}}',
    '{"schema_version":1.0,"outputs":{}}',
    '{"schema_version":2,"schema_version":1,"outputs":{}}',
    '{"schema_version":1,"outputs":{"matrix":"first","matrix":"second"}}',
])
def test_manifest_version_and_keys_are_unambiguous(tmp_path, payload):
    manifest = tmp_path / "ci-rechecks.json"
    manifest.write_text(payload)
    with pytest.raises(ValueError):
        collector.read_manifest(manifest)


def test_pytest_metadata_and_literal_log_text_preserve_a_clean_pass():
    data = b"""<testsuites><testsuite tests="1" failures="0" errors="0">
      <properties><property name="platform" value="linux"/></properties>
      <testcase classname="tests.test_example" name="test_live">
        <system-out>&lt;error/&gt;</system-out><system-err>ordinary stderr</system-err>
      </testcase></testsuite></testsuites>"""
    cases = evidence.parse_cases(data)
    assert len(cases) == 1 and evidence.outcome(cases[0]) == "passed"
