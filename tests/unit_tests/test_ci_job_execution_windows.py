"""Concrete executions belong to their observed attempt, with inclusive clock ties."""
import json

import pytest

from scripts import ci_execution_ledger as ledger
from tests.helpers import REPO_ROOT
from tests.unit_tests.test_ci_inherited_job_audit import audited_graph, histories
from tests.unit_tests.test_ci_inherited_job_identity import inventory, observed


@pytest.fixture
def rest_evidence():
    path = REPO_ROOT / "tests/fixtures/ci-execution/inherited-attempt-jobs.json"
    return json.loads(path.read_text(encoding="utf-8"))


def game_job(index):
    producer = next(doc for doc in index["producers"] if ledger.GAME.fullmatch(doc["canonical"]))
    return next(row for row in index["jobs"] if row["job_id"] == producer["job_id"])


def move_execution(row, started, completed):
    row.update(started_at=started, completed_at=completed)
    for step in row["steps"]:
        step.update(started_at=started, completed_at=completed)


def read_histories(root, needs, index):
    (root / "ci-index.json").write_text(json.dumps(index))
    return histories(root, needs)


@pytest.mark.parametrize("damage", [
    "whole-execution-after-next-attempt", "completion-after-next-attempt", "start-before-creation",
])
def test_historical_game_producer_must_fit_its_concrete_attempt_window(tmp_path, damage):
    needs, index = audited_graph(tmp_path)
    assert {row["execution_count"] for row in read_histories(tmp_path, needs, index).values()} == {1}
    row = game_job(index)["observed"]
    assert index["job_attempts"][1]["run_started_at"] == "2027-01-01T13:00:00Z"
    if damage == "whole-execution-after-next-attempt":
        move_execution(row, "2027-01-01T13:01:01Z", "2027-01-01T13:01:03Z")
    elif damage == "completion-after-next-attempt":
        move_execution(row, "2027-01-01T12:59:59Z", "2027-01-01T13:00:01Z")
    else:
        row["created_at"] = "2027-01-01T12:00:02Z"
        assert row["started_at"] == "2027-01-01T12:00:01Z"
    with pytest.raises(ValueError):
        read_histories(tmp_path, needs, index)


def test_backdated_attempt_boundary_cannot_turn_an_old_routing_alias_into_a_fresh_producer(rest_evidence):
    first = observed(rest_evidence, 1, "classify-changes")
    clone = observed(rest_evidence, 2, "classify-changes")
    assert first["started_at"] == clone["started_at"] == "2027-01-01T12:52:22Z"
    assert clone["created_at"] == "2027-01-01T13:47:23Z"
    rest_evidence["attempts"]["2"]["run"]["run_started_at"] = first["started_at"]
    rest_evidence["run"]["run_started_at"] = first["started_at"]
    with pytest.raises(ValueError):
        inventory(ledger, rest_evidence)


@pytest.mark.parametrize("boundary", ["own-start-and-creation", "next-attempt-start"])
def test_concrete_execution_accepts_valid_second_resolution_boundary_ties(tmp_path, boundary):
    needs, index = audited_graph(tmp_path)
    row = game_job(index)["observed"]
    if boundary == "own-start-and-creation":
        timestamp = index["job_attempts"][0]["run_started_at"]
        row["created_at"] = timestamp
        move_execution(row, timestamp, timestamp)
    else:
        timestamp = index["job_attempts"][1]["run_started_at"]
        move_execution(row, "2027-01-01T12:59:59Z", timestamp)
    records = read_histories(tmp_path, needs, index)
    assert {item["execution_count"] for item in records.values()} == {1}
    assert {item["producer_attempt"] for record in records.values() for item in record["executions"]} == {1}


def test_real_new_execution_may_start_at_creation_and_its_attempt_boundary(rest_evidence):
    row = observed(rest_evidence, 2, "integration-test-standard (mumbleserver)")
    timestamp = rest_evidence["attempts"]["2"]["run"]["run_started_at"]
    # GitHub reports second-resolution timestamps. Equal creation/start/boundary
    # values still describe a new execution when its concrete identity is new.
    row.update(created_at=timestamp, started_at=timestamp)
    inv = inventory(ledger, rest_evidence)
    assert ledger.latest_attempt(inv, row["name"], 2) == 2
    jobs = [job for job in inv["jobs"] if job["name"] == row["name"]]
    assert [(job["job_id"], job["producer_attempt"]) for job in jobs] == [
        (observed(rest_evidence, 1, row["name"])["id"], 1), (row["id"], 2),
    ]


def test_exact_inherited_execution_may_finish_at_the_later_attempt_boundary(tmp_path):
    needs, index = audited_graph(tmp_path)
    timestamp = index["job_attempts"][1]["run_started_at"]
    route = next(job for job in index["jobs"] if job["name"] == "classify-changes")
    route["observed"]["completed_at"] = timestamp
    alias, = index["job_aliases"]
    alias["observed"]["completed_at"] = timestamp
    assert route["observed"]["started_at"] < timestamp < alias["observed"]["created_at"]
    records = read_histories(tmp_path, needs, index)
    assert {item["execution_count"] for item in records.values()} == {1}
    assert alias["job_id"] == route["job_id"] and alias["producer_attempt"] == 1


def test_all_tied_execution_identity_at_attempt_boundary_is_ambiguous(rest_evidence):
    timestamp = rest_evidence["attempts"]["2"]["run"]["run_started_at"]
    first = observed(rest_evidence, 1, "classify-changes")
    clone = observed(rest_evidence, 2, "classify-changes")
    for row in (first, clone):
        move_execution(row, timestamp, timestamp)
    clone["created_at"] = timestamp
    assert first["runner_id"] == clone["runner_id"] and first["steps"] == clone["steps"]
    # Neither a distinct new execution nor an earlier execution beginning
    # strictly before this attempt is proved when every execution time ties.
    with pytest.raises(ValueError):
        inventory(ledger, rest_evidence)
