"""Runner step clocks need not begin inside the REST job scheduling interval.

The allowlisted macOS observation is frozen from run 53284322682, job
165014147451. It retains every observed step without timestamp rewriting.
Later attempts and damaged rows below are explicitly synthetic controls.
"""
from copy import deepcopy
from datetime import datetime, timedelta
import json

import pytest

from scripts import ci_execution_ledger as ledger
from tests.helpers import REPO_ROOT
from tests.unit_tests.test_ci_execution_provenance import graph
from tests.unit_tests.test_ci_inherited_job_audit import histories
from tests.unit_tests.test_ci_inherited_job_identity import inventory


@pytest.fixture
def clock_evidence():
    path = REPO_ROOT / "tests/fixtures/ci-execution/macos-step-clock.json"
    return json.loads(path.read_text(encoding="utf-8"))


def offset(timestamp, seconds):
    instant = datetime.fromisoformat(timestamp.replace("Z", "+00:00")) + timedelta(seconds=seconds)
    return instant.isoformat().replace("+00:00", "Z")


def first_job(evidence):
    return evidence["attempts"]["1"]["jobs"][0]


def later_attempt(evidence, *, fresh=False):
    """An exact alias changes only REST scheduler identity and creation time."""
    first = first_job(evidence)
    run = deepcopy(evidence["run"])
    run.update(run_attempt=2, run_started_at=offset(run["run_started_at"], 3600))
    later = dict(deepcopy(first), id=first["id"] + 1, run_attempt=2,
                 created_at=offset(first["created_at"], 3600))
    if fresh:
        for field in ("started_at", "completed_at"):
            later[field] = offset(first[field], 3600)
        for step in later["steps"]:
            for field in ("started_at", "completed_at"):
                step[field] = offset(step[field], 3600)
    evidence["run"] = run
    evidence["attempts"]["2"] = {"run": deepcopy(run), "jobs": [later]}
    return later


@pytest.mark.parametrize("conclusion", ["success", "failure"])
def test_completed_steps_before_rest_job_creation_keep_the_raw_execution(clock_evidence, conclusion):
    # Success is the exact frozen row; failure is a same-clock synthetic control.
    row = first_job(clock_evidence)
    row["conclusion"] = conclusion
    before = deepcopy(clock_evidence)
    assert row["id"] == 165014147451 and row["runner_id"] == 1000078215
    assert row["steps"][0]["started_at"] < row["created_at"] < row["started_at"]
    inv = inventory(ledger, clock_evidence)
    assert inv["jobs"] == [{"job_id": row["id"], "producer_attempt": 1, "name": row["name"],
                            "conclusion": conclusion, "run_id": row["run_id"], "observed": row}]
    assert inv["job_aliases"] == []
    assert ledger.job_snapshot(inv)["jobs"] == inv["jobs"]
    assert clock_evidence == before


@pytest.mark.parametrize("conclusion", ["success", "failure"])
def test_exact_later_alias_adds_no_execution_and_keeps_original_identity(clock_evidence, conclusion):
    first = first_job(clock_evidence)
    first["conclusion"] = conclusion
    clone = later_attempt(clock_evidence)
    before = deepcopy(clock_evidence)
    inv = inventory(ledger, clock_evidence)
    assert len(inv["jobs"]) == 1
    assert inv["jobs"][0]["observed"] == first
    assert inv["job_aliases"] == [{"observed": clone, "job_id": first["id"], "producer_attempt": 1}]
    assert ledger.checked_job(inv, first["name"], 1, 2)["job_id"] == first["id"]
    assert ledger.latest_attempt(inv, first["name"], 2) == 1
    assert ledger.job_snapshot(inv)["job_aliases"] == inv["job_aliases"]
    assert clock_evidence == before


@pytest.mark.parametrize("conclusion", ["success", "failure"])
def test_fresh_same_outcome_rerun_adds_one_execution(clock_evidence, conclusion):
    first = first_job(clock_evidence)
    first["conclusion"] = conclusion
    fresh = later_attempt(clock_evidence, fresh=True)
    before = deepcopy(clock_evidence)
    inv = inventory(ledger, clock_evidence)
    assert [(row["job_id"], row["producer_attempt"]) for row in inv["jobs"]] == [
        (first["id"], 1), (fresh["id"], 2)]
    assert [row["observed"] for row in inv["jobs"]] == [first, fresh]
    assert not inv["job_aliases"]
    assert ledger.latest_attempt(inv, first["name"], 2) == 2
    with pytest.raises(ValueError):
        ledger.checked_job(inv, first["name"], 1, 2)
    assert clock_evidence == before


def test_clock_rule_is_independent_of_job_name(clock_evidence):
    first_job(clock_evidence)["name"] = "unrelated-completed-producer"
    inv = inventory(ledger, clock_evidence)
    assert inv["jobs"][0]["observed"] == first_job(clock_evidence)


@pytest.mark.parametrize("damage", ["step-before-attempt", "step-after-completion", "reversed-step"])
def test_step_clock_bounds_still_reject_impossible_intervals(clock_evidence, damage):
    row = first_job(clock_evidence)
    if damage == "step-before-attempt":
        row["steps"][0]["started_at"] = offset(clock_evidence["run"]["run_started_at"], -1)
    elif damage == "step-after-completion":
        row["steps"][-1]["completed_at"] = offset(row["completed_at"], 1)
    else:
        row["steps"][0]["started_at"] = offset(row["steps"][0]["completed_at"], 1)
    with pytest.raises(ValueError, match="step interval outside REST execution"):
        inventory(ledger, clock_evidence)


@pytest.mark.parametrize("damage", ["runner", "step-name", "step-time"])
def test_alias_requires_exact_runner_and_step_observation(clock_evidence, damage):
    clone = later_attempt(clock_evidence)
    if damage == "runner":
        clone["runner_id"] += 1
    elif damage == "step-name":
        clone["steps"][0]["name"] += " changed"
    else:
        clone["steps"][0]["started_at"] = offset(clone["steps"][0]["started_at"], 1)
    with pytest.raises(ValueError):
        inventory(ledger, clock_evidence)


def test_shifted_rest_job_with_old_step_clock_is_not_a_fresh_execution(clock_evidence):
    clone = later_attempt(clock_evidence)
    first = first_job(clock_evidence)
    clone.update(started_at=offset(first["started_at"], 3600),
                 completed_at=offset(first["completed_at"], 3600))
    with pytest.raises(ValueError, match="step interval outside REST execution"):
        inventory(ledger, clock_evidence)


def test_identical_execution_at_attempt_boundary_remains_ambiguous(clock_evidence):
    clone = later_attempt(clock_evidence)
    boundary = clock_evidence["run"]["run_started_at"]
    for row in (first_job(clock_evidence), clone):
        for field in ("created_at", "started_at", "completed_at"):
            row[field] = boundary
        for step in row["steps"]:
            step.update(started_at=boundary, completed_at=boundary)
    with pytest.raises(ValueError, match="ambiguous execution at attempt boundary"):
        inventory(ledger, clock_evidence)


def test_historical_completion_cannot_cross_the_next_attempt_boundary(clock_evidence):
    later_attempt(clock_evidence)
    clock_evidence["attempts"]["2"]["jobs"].clear()
    first_job(clock_evidence)["completed_at"] = offset(clock_evidence["run"]["run_started_at"], 1)
    with pytest.raises(ValueError):
        inventory(ledger, clock_evidence)


@pytest.mark.parametrize("damage", ["creation-before-attempt", "start-before-creation", "completion-before-start"])
def test_rest_job_scheduling_order_remains_required(clock_evidence, damage):
    row = first_job(clock_evidence)
    if damage == "creation-before-attempt":
        row["created_at"] = offset(clock_evidence["run"]["run_started_at"], -1)
    elif damage == "start-before-creation":
        row["started_at"] = offset(row["created_at"], -1)
    else:
        row["completed_at"] = offset(row["started_at"], -1)
    with pytest.raises(ValueError):
        inventory(ledger, clock_evidence)


@pytest.mark.parametrize("damage", ["status", "runner", "start", "end", "steps", "step-status", "step-end"])
def test_completed_outcome_requires_complete_execution_proof(clock_evidence, damage):
    row = first_job(clock_evidence)
    if damage == "status":
        row["status"] = "in_progress"
    elif damage == "runner":
        row["runner_id"] = None
    elif damage in ("start", "end"):
        row["started_at" if damage == "start" else "completed_at"] = None
    elif damage == "steps":
        row["steps"] = []
    elif damage == "step-status":
        row["steps"][0]["status"] = "in_progress"
    else:
        row["steps"][0]["completed_at"] = None
    with pytest.raises(ValueError, match="incomplete REST execution proof"):
        inventory(ledger, clock_evidence)


def test_clock_normalization_preserves_sources_artifacts_and_recovery_roles(tmp_path):
    needs, index = graph(tmp_path, rerun=True)
    for job in index["jobs"]:
        number = job["producer_attempt"]
        base = f"2027-01-01T{'12' if number == 1 else '13'}:00:00Z"
        job["observed"] = {
            "id": job["job_id"], "run_id": index["run_id"], "run_attempt": number,
            "head_sha": index["run_head_sha"], "name": job["name"], "status": "completed",
            "conclusion": job["conclusion"], "runner_id": 10000 + job["job_id"],
            "created_at": offset(base, 18), "started_at": offset(base, 21),
            "completed_at": offset(base, 40),
            "steps": [{"name": "Synthetic runner step before REST scheduling", "number": 1,
                       "status": "completed", "conclusion": "success", "started_at": offset(base, 8),
                       "completed_at": offset(base, 25)}],
        }
    index["jobs"].sort(key=lambda job: job["producer_attempt"])
    route = next(job for job in index["jobs"] if job["name"] == "classify-changes")
    clone = dict(deepcopy(route["observed"]), id=20000, run_attempt=2, created_at="2027-01-01T13:00:18Z")
    index["job_aliases"] = [{"observed": clone, "job_id": route["job_id"], "producer_attempt": 1}]
    index["job_attempts"] = [
        {"id": index["run_id"], "head_sha": index["run_head_sha"], "run_attempt": number,
         "created_at": "2027-01-01T12:00:00Z", "run_started_at": f"2027-01-01T{hour}:00:00Z",
         "job_count": sum(job["producer_attempt"] == number for job in index["jobs"]) + (number == 2)}
        for number, hour in ((1, "12"), (2, "13"))
    ]
    before = deepcopy(index)
    (tmp_path / "ci-index.json").write_text(json.dumps(index))
    records = histories(tmp_path, needs)
    record, = records.values()
    assert record["classification"] == "passed-after-retry"
    assert record["execution_count"] == 2 and record["attempt_count"] == 2
    assert [row["role"] for row in record["executions"]] == ["initial", "manual"]
    assert [row["outcome"] for row in record["executions"]] == ["failed", "passed"]
    assert record["executions"][1]["original_execution_id"] == record["executions"][0]["execution_id"]
    assert record["executions"][1]["original_report_sha256"] == record["executions"][0]["report_sha256"]
    assert index == before
    assert json.loads((tmp_path / "ci-index.json").read_text()) == before
    assert ledger.producer_references(ledger.selected_documents(index["producers"])) == index["selected"]
