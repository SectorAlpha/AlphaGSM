"""Summary and pure reporter plans must agree about every isolated smoke recovery."""
from copy import deepcopy
import json
import os
import subprocess
import sys

import pytest

from scripts import ci_execution_ledger as ledger
from tests.helpers import REPO_ROOT
from tests.smoke_recheck_fixtures import SCRIPT, SOURCE, audit_index, indexed_recovery
from tests.unit_tests.test_ci_summary import context
from tests.unit_tests.test_ci_game_failure_issues import gi


def smoke_gate(root, routing, rows, paths, *, results=None, include_manifest=True):
    needs = context()
    jobs = {name: item["result"] for name, item in needs.items()}
    jobs.update({"smoke-test-standard": "success", "integration-test-standard": "success",
                 "collect-smoke-rechecks": "success", "smoke-flake-recheck": "success"})
    jobs.update(results or {})
    command = [sys.executable, str(REPO_ROOT / "scripts/summarize_tests.py"), str(root),
               "--routing-manifest", str(paths[0]), "--recheck-manifest", str(paths[1])]
    if include_manifest:
        command += ["--smoke-recheck-manifest", str(paths[2])]
    return subprocess.run(command, env=dict(os.environ, CI_JOB_RESULTS_JSON=json.dumps(jobs)),
                          text=True, capture_output=True, check=False)


def collect(root, paths, *, include_manifest=True):
    if include_manifest:
        return gi.collect_results(root, paths[0], paths[1], smoke_recheck_manifest=paths[2])
    return gi.collect_results(root, paths[0], paths[1])


def pure_plan(collection):
    # The only reporter action here is the pure plan. Never apply or dispatch.
    return gi.plan_actions(collection.results, {"mumbleserver": 17}, "SYNTHETIC-RUN", REPO_ROOT,
                           complete=not collection.problems, max_new=0)


def assert_no_closure(collection, *, original_present=True):
    assert not any(row.kind == "close" for row in pure_plan(collection))
    if original_present:
        assert collection.results["mumbleserver"].failures, "retain the raw initial failure in triage"


def test_one_verified_smoke_pass_recovers_in_gate_and_reporter_without_erasing_initial(tmp_path):
    routing, rows, paths, _ = indexed_recovery(tmp_path)
    result = smoke_gate(tmp_path, routing, rows, paths)
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"FLAKY RECOVERED {SCRIPT} [{SOURCE}] (initial failure retained)" in result.stdout
    assert "passed-after-retry (2 executions, 1 workflow attempts)" in result.stdout
    assert "1 recovered by one recheck" in result.stdout
    collection = collect(tmp_path, paths)
    assert not collection.problems
    game = collection.results["mumbleserver"]
    assert not game.failures and game.passed == 2
    assert any("a1 initial failed, a1 recheck passed" in line for line in game.history)
    assert any(row.kind == "close" for row in pure_plan(collection))
    assert (tmp_path / SOURCE / "smoke-results.txt").read_text() == f"FAILED: {SCRIPT}\n"


@pytest.mark.parametrize("damage", ["persistent", "missing-manifest", "legacy-omission", "malformed-manifest",
                                    "missing-index", "wrong-script", "extra-case", "missing-result", "skipped",
                                    "changed-runtime", "changed-source", "unobserved", "missing-original-failure"])
def test_gate_and_reporter_never_credit_incomplete_or_mismatched_smoke_pass(tmp_path, damage):
    routing, rows, paths, index = indexed_recovery(tmp_path, retry_status="failed" if damage == "persistent" else "passed")
    retry = next(doc for doc in index["producers"] if doc["canonical"].startswith("smoke-recheck-results-"))
    result_path = tmp_path / retry["canonical"] / "smoke-results.txt"
    include_manifest = damage != "legacy-omission"
    if damage == "missing-manifest":
        paths[2].unlink()
    elif damage == "malformed-manifest":
        paths[2].write_text("{")
    elif damage == "missing-index":
        (tmp_path / "ci-index.json").unlink()
    elif damage == "wrong-script":
        result_path.write_text("PASSED: tests/smoke_tests/run_tf2.sh\n")
    elif damage == "extra-case":
        result_path.write_text(result_path.read_text() + "PASSED: tests/smoke_tests/run_tf2.sh\n")
    elif damage == "missing-result":
        result_path.unlink()
    elif damage == "skipped":
        result_path.write_text(f"SKIPPED: {SCRIPT}\n")
    elif damage == "changed-runtime":
        retry["executions"][0]["runtime"]["process_adapter"] = "tmux"
    elif damage == "changed-source":
        retry["executions"][0]["tested_checkout_sha"] = "f" * 40
    elif damage == "unobserved":
        original = next(doc for doc in index["producers"] if doc["canonical"] == SOURCE)
        original["executions"][0]["smoke_failure"] = None
    elif damage == "missing-original-failure":
        (tmp_path / SOURCE / "smoke-results.txt").write_text(f"PASSED: {SCRIPT}\n")
    if damage in ("changed-runtime", "changed-source", "unobserved"):
        (tmp_path / "ci-index.json").write_text(json.dumps(index))
    gate = smoke_gate(tmp_path, routing, rows, paths, include_manifest=include_manifest)
    assert gate.returncode == 1, gate.stdout + gate.stderr
    assert "FLAKY RECOVERED" not in gate.stdout
    assert_no_closure(collect(tmp_path, paths, include_manifest=include_manifest),
                      original_present=damage != "missing-original-failure")


@pytest.mark.parametrize("job", ["lint", "unit-test", "build", "coverage", "binary-build-smoke",
                                "system-install-test", "windows-native-unit", "backend-smoke-test",
                                "backend-integration-test", "build-steamcmd-linux-runtime", "collect-smoke-rechecks"])
def test_smoke_recovery_cannot_waive_unrelated_required_job_failures(tmp_path, job):
    routing, rows, paths, _ = indexed_recovery(tmp_path)
    result = smoke_gate(tmp_path, routing, rows, paths, results={job: "failure"})
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"{job}: expected success, got failure" in result.stdout


@pytest.mark.parametrize("step", ["Checkout AlphaGSM code", "Install dependencies", "Upload smoke test results",
                                 "Upload immutable producer metadata", "Upload structured failure diagnostics",
                                 "Post Checkout AlphaGSM code", None])
def test_fresh_smoke_pass_cannot_waive_failed_nonlive_producer_step_after_result_upload(tmp_path, step):
    routing, rows, paths, index = indexed_recovery(tmp_path)
    # The first result and its metadata already exist. A failed later upload or
    # post step still blocks; absence of step scope must fail closed too.
    job = "smoke-test-standard (mumble)"
    if step is None:
        next(row for row in index["jobs"] if row["name"] == job)["conclusion"] = "failure"
    else:
        audit_index(index, failed_job=job, failed_step=step)
    (tmp_path / "ci-index.json").write_text(json.dumps(index))
    gate = smoke_gate(tmp_path, routing, rows, paths)
    assert gate.returncode == 1, gate.stdout + gate.stderr
    assert "FLAKY RECOVERED" not in gate.stdout
    assert_no_closure(collect(tmp_path, paths))


def test_failed_isolated_smoke_then_manual_pass_reports_three_executions_and_two_attempts(tmp_path):
    routing, rows, paths, index = indexed_recovery(tmp_path)
    automatic = next(doc for doc in index["producers"] if doc["canonical"].startswith("smoke-recheck-results-"))
    manual = deepcopy(automatic)
    failed = f"FAILED: {SCRIPT}\n".encode()
    automatic["files"].update({"smoke-results.txt": ledger.digest(failed), "exit-code.txt": ledger.digest(b"1")})
    automatic["executions"][0].update(outcome="failed", raw_exit=1, report_sha256=ledger.digest(failed),
                                      smoke_failure=deepcopy(index["producers"][1]["executions"][0]["smoke_failure"]))
    manual.update(role="manual", producer_attempt=2, job_id=4100)
    latest = manual["executions"][0]
    latest.update(role="manual", producer_attempt=2, job_id=4100)
    latest["execution_id"] = ledger.execution_id(latest)
    for offset, kind in enumerate(("result", "metadata")):
        manual[kind + "_artifact"].update(name=ledger.physical_name(manual, kind), id=4100 + offset)
    index["producers"].append(manual)
    index["attempt"] = 3  # Attempt 3 only reruns consumers: no fourth execution.
    index["jobs"].append({"name": ledger.job_name(manual), "run_id": 102, "producer_attempt": 2,
                          "job_id": 4100, "conclusion": "success"})
    index["selected"] = ledger.producer_references([doc for doc in index["producers"] if doc is not automatic])
    (tmp_path / "ci-index.json").write_text(json.dumps(index))
    gate = smoke_gate(tmp_path, routing, rows, paths)
    assert gate.returncode == 0, gate.stdout + gate.stderr
    assert "passed-after-retry (3 executions, 2 workflow attempts)" in gate.stdout
    assert "a1 initial failed, a1 recheck failed, a2 manual passed" in gate.stdout
    assert "0 recovered by one recheck, 1 recovered after manual reruns" in gate.stdout
    collection = collect(tmp_path, paths)
    assert not collection.problems and not collection.results["mumbleserver"].failures
    assert any("3 executions, 2 workflow attempts" in line for line in collection.results["mumbleserver"].history)


def test_smoke_partial_rerun_uses_original_routing_and_runtime_producer_attempts():
    builds = ("classify-changes", "build-quake-linux-runtime", "build-simple-tcp-runtime",
              "build-steamcmd-linux-runtime", "build-wine-proton-runtime", "collect-smoke-rechecks")
    for job in builds:
        ref = {"run_id": 102, "producer_attempt": 1, "logical_job_key": job, "matrix_key": "single"}
        first = dict(ref, job_id=17, conclusion="success")
        assert ledger.resolve_producer(ref, [first], run_id=102, attempt=3) == first
        with pytest.raises(ValueError):
            ledger.resolve_producer(ref, [first, dict(first, producer_attempt=2, job_id=18, conclusion="failure")],
                                    run_id=102, attempt=3)


def test_initial_required_workshop_pass_cannot_hide_a_child_skip_without_any_recheck(tmp_path):
    import shutil

    from tests.smoke_recheck_fixtures import outputs

    script = "tests/smoke_tests/run_gmodserver.sh"
    routing, _, paths, index = indexed_recovery(tmp_path, script=script)
    original = next(doc for doc in index["producers"] if doc["canonical"] == SOURCE)
    retry = next(doc for doc in index["producers"] if doc["canonical"].startswith("smoke-recheck-results-"))
    data = f"PASSED: {script}\n".encode()
    (tmp_path / SOURCE / "smoke-results.txt").write_bytes(data)
    original["files"]["smoke-results.txt"] = ledger.digest(data)
    original["executions"][0].update(outcome="passed", raw_exit=0, smoke_child_exit=77, smoke_failure=None,
                                     report_sha256=ledger.digest(data), original_report_sha256=ledger.digest(data))
    paths[2].write_text(json.dumps({"schema_version": 1, "outputs": outputs()}))
    manifest = next(doc for doc in index["producers"] if doc["canonical"] == "ci-smoke-rechecks-manifest")
    manifest["files"]["ci-smoke-rechecks.json"] = ledger.digest(paths[2].read_bytes())
    manifest["manifest_text"] = paths[2].read_text()
    index["producers"].remove(retry)
    index["jobs"] = [job for job in index["jobs"] if job["job_id"] != retry["job_id"]]
    index["selected"] = ledger.producer_references(index["producers"])
    shutil.rmtree(tmp_path / retry["canonical"])
    (tmp_path / "ci-index.json").write_text(json.dumps(index))
    gate = smoke_gate(tmp_path, routing, [], paths, results={"smoke-flake-recheck": "skipped"})
    assert gate.returncode == 1, gate.stdout + gate.stderr
    assert "FLAKY RECOVERED" not in gate.stdout
    collection = collect(tmp_path, paths)
    assert not any(row.kind == "close" for row in pure_plan(collection))
