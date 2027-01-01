"""Alias provenance survives public writer and reader boundaries."""
from copy import deepcopy
import json
import shutil
import sys

import pytest

from scripts import ci_execution_ledger as ledger
from tests.unit_tests.test_ci_execution_provenance import graph


def audited_graph(root):
    """Attach a synthetic exact routing alias to the existing valid full graph."""
    needs, index = graph(root)
    index["attempt"] = 2
    for job in index["jobs"]:
        job["observed"] = {
            "id": job["job_id"], "run_id": index["run_id"], "head_sha": index["run_head_sha"],
            "run_attempt": 1, "name": job["name"], "status": "completed", "conclusion": job["conclusion"],
            "created_at": "2027-01-01T12:00:00Z", "started_at": "2027-01-01T12:00:01Z",
            "completed_at": "2027-01-01T12:00:03Z", "runner_id": 10000 + job["job_id"],
            "steps": [{"name": "Fixture execution", "number": 1, "status": "completed", "conclusion": "success",
                       "started_at": "2027-01-01T12:00:01Z", "completed_at": "2027-01-01T12:00:02Z"}],
        }
    route = next(job for job in index["jobs"] if job["name"] == "classify-changes")
    clone = dict(deepcopy(route["observed"]), id=20000, run_attempt=2, created_at="2027-01-01T13:00:01Z")
    index["job_aliases"] = [{"observed": clone, "job_id": route["job_id"], "producer_attempt": 1}]
    index["job_attempts"] = [
        {"id": 102, "head_sha": "a" * 40, "run_attempt": attempt,
         "created_at": f"2027-01-01T{hour}:00:00Z", "run_started_at": f"2027-01-01T{hour}:00:00Z",
         "job_count": len(index["jobs"]) if attempt == 1 else 1}
        for attempt, hour in ((1, "12"), (2, "13"))
    ]
    return needs, index


def histories(root, needs):
    return ledger.histories(root, needs["classify-changes"]["outputs"],
                            root / "ci-routing.json", root / "ci-rechecks.json")


def test_inherited_audit_materialization_keeps_the_verified_observation_set(tmp_path):
    needs, index = audited_graph(tmp_path)
    inv = {key: deepcopy(index[key]) for key in
           ("run_id", "attempt", "run_head_sha", "jobs", "job_aliases", "job_attempts")}
    inv["artifacts"] = []
    raw, target = tmp_path / "raw", tmp_path / "restored"
    raw.mkdir()
    docs = {}
    for doc in deepcopy(index["producers"]):
        result, meta = (doc.pop(kind + "_artifact") for kind in ("result", "metadata"))
        for artifact in (result, meta):
            inv["artifacts"].append({**artifact, "workflow_run": {"id": 102}, "expired": False})
        doc["job_id"] = None
        for row in doc["executions"]:
            row["job_id"] = None
        if doc["canonical"] not in (ledger.ROUTING, ledger.COLLECTOR):
            folder = raw / result["name"]
            folder.mkdir()
            for filename in doc["files"]:
                shutil.copyfile(tmp_path / doc["canonical"] / filename, folder / filename)
        docs[meta["name"]] = doc
    materialized = ledger.materialize(inv, docs, raw, target, tmp_path)
    stored = json.loads((target / "ci-index.json").read_text())
    for key in ("job_attempts", "job_aliases", "jobs"):
        assert materialized.get(key) == stored.get(key) == inv[key]
    records = ledger.histories(target, needs["classify-changes"]["outputs"],
                               tmp_path / "ci-routing.json", tmp_path / "ci-rechecks.json")
    assert {record["execution_count"] for record in records.values()} == {1}


def test_inherited_audit_native_outcome_snapshot_keeps_the_same_proof(tmp_path, monkeypatch):
    _, index = audited_graph(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SOURCE_RUN_ID", raising=False)
    monkeypatch.setenv("GITHUB_RUN_ID", "102")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output.txt"))
    monkeypatch.setattr(sys, "argv", ["ledger", "inventory"])
    monkeypatch.setattr(ledger, "inventory", lambda run_id: deepcopy(index))
    ledger.main()
    snapshot = json.loads((tmp_path / "ci-job-outcomes.json").read_text())
    for key in ("job_attempts", "job_aliases", "jobs"):
        assert snapshot.get(key) == index[key]


@pytest.mark.parametrize("damage", (
    "missing-aliases", "missing-attempts", "missing-one-observation", "missing-alias-observation",
    "dropped-alias", "duplicate-alias", "wrong-target-id", "wrong-target-attempt", "changed-raw-id",
    "changed-raw-runner", "changed-raw-step", "changed-canonical-id", "changed-attempt-boundary",
    "changed-observation-count", "partial-legacy-downgrade",
))
def test_inherited_audit_readers_block_missing_or_changed_proof(tmp_path, damage):
    needs, index = audited_graph(tmp_path)
    (tmp_path / "ci-index.json").write_text(json.dumps(index))
    assert {row["execution_count"] for row in histories(tmp_path, needs).values()} == {1}
    alias = index["job_aliases"][0]
    if damage == "missing-aliases":
        del index["job_aliases"]
    elif damage == "missing-attempts":
        del index["job_attempts"]
    elif damage == "missing-one-observation":
        del index["jobs"][0]["observed"]
    elif damage == "missing-alias-observation":
        del alias["observed"]
    elif damage == "dropped-alias":
        index["job_aliases"].clear()
    elif damage == "duplicate-alias":
        index["job_aliases"].append(deepcopy(alias))
    elif damage == "wrong-target-id":
        alias["job_id"] += 1
    elif damage == "wrong-target-attempt":
        alias["producer_attempt"] = 2
    elif damage == "changed-raw-id":
        alias["observed"]["id"] = index["jobs"][0]["job_id"]
    elif damage == "changed-raw-runner":
        alias["observed"]["runner_id"] += 1
    elif damage == "changed-raw-step":
        alias["observed"]["steps"][0]["name"] = "Counterfeit execution"
    elif damage == "changed-canonical-id":
        index["jobs"][0]["job_id"] += 20000
    elif damage == "changed-attempt-boundary":
        index["job_attempts"][1]["run_started_at"] = "2027-01-01T11:00:00Z"
    elif damage == "changed-observation-count":
        index["job_attempts"][1]["job_count"] = 0
    else:
        del index["job_attempts"], index["job_aliases"]
    (tmp_path / "ci-index.json").write_text(json.dumps(index))
    with pytest.raises(ValueError):
        histories(tmp_path, needs)


def test_inherited_audit_legacy_graph_does_not_infer_additional_execution_history(tmp_path):
    needs, index = audited_graph(tmp_path)
    del index["job_attempts"], index["job_aliases"]
    for job in index["jobs"]:
        del job["observed"]
    (tmp_path / "ci-index.json").write_text(json.dumps(index))
    records = histories(tmp_path, needs)
    assert {row["execution_count"] for row in records.values()} == {1}
    assert {row["producer_attempt"] for record in records.values() for row in record["executions"]} == {1}
