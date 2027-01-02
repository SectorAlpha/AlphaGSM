"""The workflow may recover only a captured live smoke result on one fresh runner."""
import re

import pytest
import yaml

from tests.helpers import REPO_ROOT


@pytest.fixture
def jobs():
    return yaml.load((REPO_ROOT / ".github/workflows/unittest.yaml").read_text(), Loader=yaml.BaseLoader)["jobs"]


def step(job, name):
    result = [row for row in job["steps"] if row.get("name") == name]
    assert len(result) == 1, f"expected exactly one {name} step"
    return result[0]


def smoke_recheck(jobs):
    assert "smoke-flake-recheck" in jobs, "missing fresh-runner smoke recheck job"
    return jobs["smoke-flake-recheck"]


def test_smoke_collector_is_readonly_waits_for_both_original_lanes_and_uses_the_shared_ledger(jobs):
    assert "collect-smoke-rechecks" in jobs, "missing bounded smoke recheck collector job"
    job = jobs["collect-smoke-rechecks"]
    assert {"classify-changes", "smoke-test-standard", "smoke-test-heavy"} <= set(job["needs"])
    assert job["permissions"] == {"contents": "read", "actions": "read"}
    assert "!cancelled()" in job["if"]
    commands = "\n".join(row.get("run", "") for row in job["steps"])
    assert "scripts/ci_execution_ledger.py inventory" in commands
    assert "scripts/ci_execution_ledger.py materialize" in commands
    assert "scripts/collect_smoke_rechecks.py artifacts" in commands
    assert "--routing-manifest ci-metadata/ci-routing.json" in commands
    assert "--manifest ci-smoke-rechecks.json" in commands
    assert "--github-output" in commands
    assert job["outputs"]["producer_attempt"] == "${{ github.run_attempt }}"
    upload = next(row for row in job["steps"] if row.get("with", {}).get("name") == "ci-smoke-rechecks-manifest")
    assert upload["uses"] == "./.github/actions/upload-test-artifact"
    assert upload["with"]["immutable"] == "true"


def test_smoke_recheck_has_one_matrix_row_per_case_and_preserves_source_runtime_and_attempt_lineage(jobs):
    job = smoke_recheck(jobs)
    assert "matrix.runner_class == 'heavy'" in job["runs-on"]
    assert "vars.ALPHAGSM_HEAVY_RUNNER_LABELS_JSON" in job["runs-on"]
    assert job["strategy"]["fail-fast"] == "false"
    assert job["strategy"]["matrix"] == "${{ fromJson(needs.collect-smoke-rechecks.outputs.matrix) }}"
    assert "needs.collect-smoke-rechecks.outputs.has_rechecks == 'true'" in job["if"]
    assert "container" not in job, "smoke rechecks keep the original host runner architecture"
    assert "continue-on-error" not in job
    expected = {"CI_CASE": "${{ matrix.script }}", "CI_ORIGINAL_ID": "${{ matrix.original_execution_id }}",
                "CI_ORIGINAL_ATTEMPT": "${{ matrix.original_producer_attempt }}",
                "CI_ORIGINAL_DIGEST": "${{ matrix.original_report_sha256 }}",
                "ALPHAGSM_RECHECK_SCRIPT": "${{ matrix.script }}", "CI_BACKEND": "script"}
    for name, value in expected.items():
        assert job["env"][name] == value
    for suffix in ("QUAKE_LINUX", "SIMPLE_TCP", "STEAMCMD_LINUX", "WINE_PROTON"):
        build = "build-" + suffix.lower().replace("_", "-") + "-runtime"
        assert build in job["needs"]
        assert job["env"]["CI_REF_BUILD_" + suffix + "_RUNTIME"] == "${{ needs." + build + ".outputs.producer_attempt }}"
        assert job["env"]["ALPHAGSM_BACKEND_DOCKER_IMAGE_" + suffix] == "${{ needs." + build + ".outputs.image }}"


@pytest.mark.parametrize("name", ["Set up Python 3.10", "Install dependencies", "Install system dependencies",
                                 "Install legacy OpenSSL for Onset smoke coverage", "Install .NET 10 runtime for SS14 smoke coverage",
                                 "Verify .NET 10 runtime for SS14", "Install Proton-GE for Sons Of The Forest smoke coverage",
                                 "Set up Java"])
def test_smoke_recheck_repeats_the_original_prerequisites_and_token_handling(jobs, name):
    retry = smoke_recheck(jobs)
    original = step(jobs["smoke-test-standard"], name)
    repeated = step(retry, name)
    for field in ("uses", "with", "run", "env"):
        assert repeated.get(field) == original.get(field), f"{name}: changed {field}"
    if "if" in original:
        assert repeated["if"] == original["if"].replace("matrix.scripts", "matrix.script")
    assert retry["env"]["ALPHAGSM_GITHUB_TOKEN"] == "${{ secrets.GITHUB_TOKEN }}"


def test_smoke_recheck_runs_one_quoted_script_through_workshop_wrapper_and_records_raw_status(jobs):
    job = smoke_recheck(jobs)
    live = step(job, "Recheck failed smoke script on a fresh runner")
    command = live["run"]
    assert command.count("scripts/run_ci_workshop_tests.py") == 1
    assert 'scripts/run_ci_workshop_tests.py bash "./$ALPHAGSM_RECHECK_SCRIPT"' in command
    assert "${{ matrix.script }}" not in command, "untrusted matrix text must enter through quoted env"
    assert not re.search(r"\b(for|while|until)\b", command)
    assert "--retry" not in command and "make smoke-test" not in command
    assert "smoke-exit" in command and '"$recheck_exit"' in command
    assert '"$recheck_exit" > exit-code.txt' in command
    assert command.index("smoke-exit") < command.index('exit "$recheck_exit"')
    upload = step(job, "Upload isolated smoke recheck result")
    assert upload["if"] == "always()" and upload["with"]["immutable"] == "true"
    assert upload["with"]["path"].split() == ["smoke-results.txt", "exit-code.txt"]
    assert upload["with"]["name"] == "smoke-recheck-results-${{ matrix.source_artifact }}-${{ strategy.job-index }}"
    assert upload["with"]["if-no-files-found"] == "error"


@pytest.mark.parametrize("lane", ["standard", "heavy"])
def test_original_smoke_recovery_is_scoped_after_complete_raw_capture_without_whole_job_masking(jobs, lane):
    job = jobs["smoke-test-" + lane]
    assert "continue-on-error" not in job
    live = step(job, "AlphaGSM Smoke Tests")
    assert "continue-on-error" not in live, "capture must finish before only the live result is deferred to the required gate"
    command = live["run"]
    assert "smoke-complete" in command, "defer live failure only after validating every selected script and exit"
    assert command.index("smoke-complete") > command.rindex("smoke-exit")
    assert command.index("smoke-complete") > command.rindex('echo "FAILED: $script"')
    assert "|| true" not in command
    for row in job["steps"]:
        assert "continue-on-error" not in row
    assert step(job, "Upload smoke test results")["with"]["if-no-files-found"] == "error"


def test_summary_requires_smoke_collector_recheck_and_file_backed_manifest(jobs):
    summary = jobs["summarize-tests"]
    assert {"collect-smoke-rechecks", "smoke-flake-recheck"} <= set(summary["needs"])
    assert summary["if"] == "always()"
    validate = step(summary, "Validate required jobs and summarize test results")
    assert "--smoke-recheck-manifest ci-metadata/ci-smoke-rechecks.json" in validate["run"]
    for name in ("collect-smoke-rechecks", "smoke-flake-recheck"):
        assert '"' + name + '": "${{ needs.' + name + '.result }}"' in validate["env"]["CI_JOB_RESULTS_JSON"]
    assert "toJson(needs)" not in validate["env"]["CI_JOB_RESULTS_JSON"]
    assert len(validate["env"]["CI_JOB_RESULTS_JSON"].encode()) < 4096


def test_existing_native_platform_and_required_coverage_remain_independent(jobs):
    expected = {"build", "lint", "unit-test", "windows-native-unit", "coverage", "system-install-test",
                "binary-build-smoke", "backend-smoke-test", "backend-integration-test",
                "windows-minecraft-integration", "macos-minecraft-integration"}
    assert expected <= set(jobs["summarize-tests"]["needs"])
    for name in expected:
        assert "continue-on-error" not in jobs[name]
        assert "smoke-flake-recheck" not in jobs[name].get("needs", [])
    assert jobs["windows-native-unit"]["uses"] == "./.github/workflows/windows-native-unit.yaml"


def test_existing_three_raw_download_exceptions_and_one_new_smoke_consumer_remain_pinned(jobs):
    pinned = "./.github/actions/download-raw-artifacts"
    assert "collect-smoke-rechecks" in jobs, "new smoke collector needs one reviewed raw-layout exception"
    expected = {"collect-integration-rechecks": "integration-results-*",
                "collect-smoke-rechecks": "smoke-results-*", "summarize-tests": "*-results-*"}
    for name, pattern in expected.items():
        download = [row for row in jobs[name]["steps"] if row.get("uses") == pinned]
        assert len(download) == 1
        assert download[0]["with"]["pattern"] == pattern
        assert download[0]["with"]["path"] == "raw-artifacts"
        assert download[0]["with"]["merge-multiple"] == "false"
    unit = (REPO_ROOT / ".github/workflows/unittest.yaml").read_text()
    reporter = (REPO_ROOT / ".github/workflows/game-failure-issues.yml").read_text()
    assert unit.count(pinned) == 3 and reporter.count(pinned) == 1
    action = yaml.load((REPO_ROOT / pinned / "action.yml").read_text(), Loader=yaml.BaseLoader)
    sdk, = [step for step in action["runs"]["steps"] if "uses" in step]
    assert sdk["uses"] == "actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333"
    assert sdk["with"]["merge-multiple"] == "false"


def test_reporter_workflow_reads_smoke_manifest_from_same_source_run():
    workflow = yaml.load((REPO_ROOT / ".github/workflows/game-failure-issues.yml").read_text(), Loader=yaml.BaseLoader)
    jobs = workflow["jobs"]
    job = next(job for job in jobs.values() if any("scripts/ci_game_failure_issues.py" in row.get("run", "")
                                                for row in job.get("steps", [])))
    command = next(row["run"] for row in job["steps"] if "scripts/ci_game_failure_issues.py" in row.get("run", ""))
    assert "--smoke-recheck-manifest ci-metadata/ci-smoke-rechecks.json" in command
    download = [row for row in job["steps"] if row.get("with", {}).get("name") == "${{ steps.inventory.outputs.smoke_rechecks }}"]
    assert len(download) == 1
    assert download[0]["with"]["run-id"] == "${{ env.SOURCE_RUN_ID }}"
    assert download[0]["with"]["path"] == "ci-metadata"
