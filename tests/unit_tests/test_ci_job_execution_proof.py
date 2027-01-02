"""Completed producer status and contained step times are required execution proof."""
from copy import deepcopy
from datetime import datetime, timedelta
import json

import pytest

from scripts import ci_execution_ledger as ledger
from tests.helpers import REPO_ROOT
from tests.unit_tests.test_ci_inherited_job_audit import audited_graph, histories
from tests.unit_tests.test_ci_inherited_job_identity import inventory, observed, shifted


@pytest.fixture
def rest_evidence():
    path = REPO_ROOT / "tests/fixtures/ci-execution/inherited-attempt-jobs.json"
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("conclusion", ["success", "failure"])
def test_bound_producer_conclusion_cannot_use_incomplete_observed_execution(tmp_path, conclusion):
    needs, index = audited_graph(tmp_path)
    (tmp_path / "ci-index.json").write_text(json.dumps(index))
    assert {row["execution_count"] for row in histories(tmp_path, needs).values()} == {1}
    producer = next(doc for doc in index["producers"] if ledger.GAME.fullmatch(doc["canonical"]))
    job = next(row for row in index["jobs"] if row["job_id"] == producer["job_id"])
    job["conclusion"] = conclusion
    job["observed"].update(status="in_progress", conclusion=conclusion, runner_id=None,
                           started_at=None, completed_at=None, steps=[])
    (tmp_path / "ci-index.json").write_text(json.dumps(index))
    with pytest.raises(ValueError):
        histories(tmp_path, needs)


@pytest.mark.parametrize("status", ["queued", "in_progress"])
def test_unrelated_pending_observation_with_no_conclusion_remains_allowed(tmp_path, status):
    needs, index = audited_graph(tmp_path)
    row = deepcopy(index["jobs"][0]["observed"])
    row.update(id=20001, run_attempt=2, name="unrelated-pending-job", status=status, conclusion=None,
               runner_id=None, created_at="2027-01-01T13:00:01Z", started_at=None, completed_at=None, steps=[])
    index["jobs"].append({"job_id": row["id"], "producer_attempt": 2, "name": row["name"],
                          "conclusion": None, "run_id": index["run_id"], "observed": row})
    index["job_attempts"][1]["job_count"] += 1
    (tmp_path / "ci-index.json").write_text(json.dumps(index))
    assert {item["execution_count"] for item in histories(tmp_path, needs).values()} == {1}


def offset(timestamp, seconds):
    instant = datetime.fromisoformat(timestamp.replace("Z", "+00:00")) + timedelta(seconds=seconds)
    return instant.isoformat().replace("+00:00", "Z")


@pytest.mark.parametrize("damage", [
    "shifted-inherited-job", "step-before-attempt", "step-after-job", "reversed-step",
])
def test_inventory_rejects_step_times_outside_the_observed_execution_interval(rest_evidence, damage):
    # This control first proves the same frozen fixture has a valid original view.
    valid = inventory(ledger, rest_evidence)
    assert ledger.latest_attempt(valid, "classify-changes", 2) == 1
    if damage == "shifted-inherited-job":
        row = observed(rest_evidence, 2, "classify-changes")
        row.update(started_at=shifted(row["started_at"]), completed_at=shifted(row["completed_at"]))
        # Its untouched steps still prove the earlier execution, so it cannot
        # become a new execution merely by moving the enclosing job timestamps.
    else:
        row = observed(rest_evidence, 2, "integration-test-standard (mumbleserver)")
        if damage == "step-before-attempt":
            boundary = rest_evidence["attempts"]["2"]["run"]["run_started_at"]
            row["steps"][0]["started_at"] = offset(boundary, -1)
        elif damage == "step-after-job":
            row["steps"][-1]["completed_at"] = offset(row["completed_at"], 1)
        else:
            row["steps"][0]["started_at"] = offset(row["started_at"], 2)
            row["steps"][0]["completed_at"] = offset(row["started_at"], 1)
    with pytest.raises(ValueError):
        inventory(ledger, rest_evidence)


def test_real_skipped_steps_keep_their_valid_inherited_execution(rest_evidence):
    route = observed(rest_evidence, 1, "classify-changes")
    skipped = [step for step in route["steps"] if step["conclusion"] == "skipped"]
    assert skipped and all(step["started_at"] == step["completed_at"] for step in skipped)
    inv = inventory(ledger, rest_evidence)
    assert ledger.checked_job(inv, "classify-changes", 1, 2)["job_id"] == route["id"]


def test_empty_skipped_scheduler_rows_need_no_runner_or_step_intervals(rest_evidence):
    # These allowlisted values come from the same frozen run's unused heavy lane.
    first = {
        "id": 164561896225, "run_id": rest_evidence["run"]["id"], "run_attempt": 1,
        "head_sha": rest_evidence["run"]["head_sha"], "name": "smoke-test-heavy (${{ matrix.label }})",
        "status": "completed", "conclusion": "skipped", "created_at": "2027-01-01T13:01:21Z",
        "started_at": "2027-01-01T13:01:21Z", "completed_at": "2027-01-01T13:01:21Z",
        "runner_id": None, "steps": [],
    }
    clone = dict(deepcopy(first), id=164578011771, run_attempt=2,
                 created_at="2027-01-01T13:47:15Z", started_at="2027-01-01T13:47:15Z")
    assert clone["completed_at"] < clone["started_at"]
    rest_evidence["attempts"]["1"]["jobs"].append(first)
    rest_evidence["attempts"]["2"]["jobs"].append(clone)
    inv = inventory(ledger, rest_evidence)
    rows = [row for row in inv["jobs"] if row["name"] == first["name"]]
    assert [(row["job_id"], row["producer_attempt"]) for row in rows] == [(first["id"], 1), (clone["id"], 2)]
    assert all(row["conclusion"] == "skipped" for row in rows)
