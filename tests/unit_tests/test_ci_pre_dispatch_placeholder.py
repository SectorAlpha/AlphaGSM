"""A failed collector can leave a scheduler record without ever dispatching a case."""
from copy import deepcopy
import json

import pytest

from scripts import ci_execution_ledger as ledger
from tests import smoke_recheck_fixtures as smoke
from tests.ci_execution_fixtures import game_index, job_record
from tests.unit_tests import test_ci_execution_provenance as integration


LABELS = {
    "smoke": "smoke-recheck (${{ matrix.runner_class }}: ${{ matrix.script }})",
    "integration": "integration-recheck (${{ matrix.runtime_backend }}: ${{ matrix.nodeid }})",
}
COLLECT = {"smoke": "Collect failed smoke scripts", "integration": "Collect failed integration cases"}


def integration_graph(root, dispatch):
    needs, index = integration.graph(root, failed=dispatch)
    collector = integration.by_name(index, ledger.COLLECTOR)
    integration.set_collector_selection(root, needs, collector, dispatch)
    routing = needs["classify-changes"]["outputs"]
    if dispatch:
        integration.summary.report(root, integration.RETRY, "recheck-results.xml", integration.PASS.decode())
        integration.summary.report(root, integration.RETRY, "exit-code.txt", "0")
        retry = integration.by_name(game_index(root, routing), integration.RETRY)
        index["producers"].append(retry)
        index["jobs"].append(job_record(retry))
    return routing, (root / "ci-routing.json", root / "ci-rechecks.json"), index


def empty_manifest(index, path, *, flag="false"):
    doc = integration.by_name(index, path.stem + "-manifest")
    smoke.write_manifest(path, dict(smoke.outputs(), has_rechecks=flag))
    doc["manifest_text"] = path.read_text()
    doc["files"] = {path.name: ledger.digest(path.read_bytes())}


def remove_retry(root, index):
    retry, = [doc for doc in index["producers"] if ledger.RETRY.fullmatch(doc["canonical"])]
    index["producers"].remove(retry)
    index["jobs"] = [job for job in index["jobs"] if job["job_id"] != retry["job_id"]]
    folder = root / retry["canonical"]
    for name in retry["files"]:
        (folder / name).unlink()
    folder.rmdir()


def recovery(root, kind, *, placeholder=True, dispatch=True):
    if kind == "smoke":
        routing, _, paths, index = smoke.indexed_recovery(root)
        if not dispatch:
            remove_retry(root, index)
            empty_manifest(index, paths[-1])
            original = integration.by_name(index, smoke.SOURCE)
            report = smoke.report(root, text=f"PASSED: {smoke.SCRIPT}\n") / "smoke-results.txt"
            checksum = ledger.digest(report.read_bytes())
            original["files"][report.name] = checksum
            row, = original["executions"]
            row.update(raw_exit=0, outcome="passed", smoke_failure=None,
                       report_sha256=checksum, original_report_sha256=checksum)
    else:
        routing, paths, index = integration_graph(root, dispatch)
    # The second collector sees the original shard and inherited builds.
    # The workflow dispatches automatically, but a cross-attempt retry has role manual.
    index["attempt"] = 2
    collector = f"collect-{kind}-rechecks"
    for doc in index["producers"]:
        if doc["logical_job_key"] not in (collector, f"{kind}-flake-recheck"):
            continue
        doc["producer_attempt"] = 2
        job = next(item for item in index["jobs"] if item["job_id"] == doc["job_id"])
        job["producer_attempt"] = 2
        if doc["logical_job_key"] != collector:
            doc["upstream"][collector] = 2
            doc["role"] = "manual"
            row, = doc["executions"]
            row.update(producer_attempt=2, role="manual")
            row["execution_id"] = ledger.execution_id(row)
        for link in ("result", "metadata"):
            doc[link + "_artifact"]["name"] = ledger.physical_name(doc, link)
    index["selected"] = ledger.producer_references(index["producers"])
    index["jobs"].append({"name": collector, "job_id": 8000, "producer_attempt": 1})
    if placeholder:
        index["jobs"].append({"name": LABELS[kind], "job_id": 8001, "producer_attempt": 1})
    smoke.audit_index(index)
    failed = next(job for job in index["jobs"] if job["job_id"] == 8000)
    observed = failed["observed"]
    failed["conclusion"] = observed["conclusion"] = "failure"
    template, = observed["steps"]
    observed["steps"] = [
        dict(template, number=n, name=name, conclusion=result) for n, (name, result) in enumerate([
            ("Download separate execution documents", "failure"),
            ("Verify producer history and restore canonical report directories", "failure"),
            (COLLECT[kind], "skipped"),
            ("Upload recheck manifest", "skipped"),
            ("Upload immutable producer metadata", "skipped"),
            ("Post Checkout AlphaGSM code", "success"),
        ], 6)
    ]
    if placeholder:
        skip = next(job for job in index["jobs"] if job["job_id"] == 8001)
        skip["conclusion"] = "skipped"
        skip["observed"].update(conclusion="skipped", runner_id=None, steps=[])
    return index, (root, routing, *paths)


def histories(index, args):
    (args[0] / "ci-index.json").write_text(json.dumps(index))
    return ledger.histories(*args)


@pytest.mark.parametrize("kind", ["smoke", "integration"])
@pytest.mark.parametrize("placeholder", [False, True], ids=["control", "scheduler-record"])
def test_failed_collector_before_dispatch_retains_exact_recovery(tmp_path, kind, placeholder):
    index, args = recovery(tmp_path, kind, placeholder=placeholder)
    records = histories(index, args)
    key = (smoke.SOURCE, smoke.SCRIPT) if kind == "smoke" else (integration.SOURCE, integration.CASE)
    assert ledger.describe(records[key]) == (
        "passed-after-retry (2 executions, 2 workflow attempts) [a1 initial failed, a2 manual passed]")
    assert sum(row["classification"] == "passed-after-retry" for row in records.values()) == 1
    if placeholder:
        control = deepcopy(index)
        control["jobs"] = [job for job in control["jobs"] if job["job_id"] != 8001]
        control["job_attempts"][0]["job_count"] -= 1
        assert histories(control, args) == records


@pytest.mark.parametrize("kind", ["smoke", "integration"])
@pytest.mark.parametrize("damage", [
    "expanded", "runner", "steps", "unfinished", "unaudited", "cancelled", "success",
    "collection-ran", "manifest-ran", "metadata-ran", "missing-step", "duplicate-step",
    "no-earlier-failure", "wrong-collection", "missing-retry", "no-collector", "current-failure",
])
def test_unproven_nonexecution_cannot_authorize_recovery(tmp_path, kind, damage):
    index, args = recovery(tmp_path, kind)
    failed = next(job for job in index["jobs"] if job["job_id"] == 8000)
    skip = next(job for job in index["jobs"] if job["job_id"] == 8001)
    steps = failed["observed"]["steps"]
    if damage == "expanded":
        skip["name"] = skip["observed"]["name"] = next(
            job["name"] for job in index["jobs"] if job["producer_attempt"] == 2
            and job["name"].startswith(kind + "-recheck ("))
    elif damage == "runner":
        skip["observed"]["runner_id"] = 123
    elif damage == "steps":
        skip["observed"]["steps"] = [steps[-1]]
    elif damage == "unfinished":
        skip["observed"]["status"] = "in_progress"
    elif damage == "unaudited":
        del index["job_attempts"], index["job_aliases"]
        for job in index["jobs"]:
            del job["observed"]
    elif damage in ("cancelled", "success"):
        failed["conclusion"] = failed["observed"]["conclusion"] = damage
    elif damage in ("collection-ran", "manifest-ran", "metadata-ran"):
        steps[{"collection-ran": 2, "manifest-ran": 3, "metadata-ran": 4}[damage]]["conclusion"] = "success"
    elif damage == "missing-step":
        del steps[4]
    elif damage == "duplicate-step":
        steps.append(dict(steps[2], number=12))
    elif damage == "no-earlier-failure":
        steps[0]["conclusion"] = steps[1]["conclusion"] = "success"
        steps[-1]["conclusion"] = "failure"
    elif damage == "wrong-collection":
        steps[2]["name"] = COLLECT["integration" if kind == "smoke" else "smoke"]
    elif damage == "no-collector":
        index["jobs"].remove(failed)
        index["job_attempts"][0]["job_count"] -= 1
    elif damage == "current-failure":
        # A prior dispatched retry cannot excuse a new failed collector.
        index["attempt"] = 3
        boundary = "2027-01-01T03:00:00Z"
        index["job_attempts"].append(dict(index["job_attempts"][0], run_attempt=3, job_count=2,
                                          created_at=boundary, run_started_at=boundary))
        for job in (failed, skip):
            index["job_attempts"][0]["job_count"] -= 1
            job["producer_attempt"] = 3
            observed = job["observed"]
            observed["run_attempt"] = 3
            for item in [observed, *observed["steps"]]:
                for field in ("created_at", "started_at", "completed_at"):
                    if field in item:
                        item[field] = item[field].replace("T01:", "T03:")
        index["jobs"].sort(key=lambda job: job["producer_attempt"])
    else:
        index["producers"] = [doc for doc in index["producers"] if not ledger.RETRY.fullmatch(doc["canonical"])]
        index["selected"] = ledger.producer_references(index["producers"])
    with pytest.raises(ValueError):
        histories(index, args)


@pytest.mark.parametrize("kind", ["smoke", "integration"])
@pytest.mark.parametrize("placeholder", [False, True], ids=["control", "scheduler-record"])
def test_verified_empty_selection_adds_no_retry_or_recovery(tmp_path, kind, placeholder):
    index, args = recovery(tmp_path, kind, placeholder=placeholder, dispatch=False)
    records = histories(index, args)
    key = (smoke.SOURCE, smoke.SCRIPT) if kind == "smoke" else (integration.SOURCE, integration.CASE)
    assert key in records
    assert all(record["classification"] == "first-pass" and record["execution_count"] == 1
               and record["executions"][0]["role"] == "initial" for record in records.values())
    if placeholder:
        control = deepcopy(index)
        control["jobs"] = [job for job in control["jobs"] if job["job_id"] != 8001]
        control["job_attempts"][0]["job_count"] -= 1
        assert histories(control, args) == records


@pytest.mark.parametrize("kind", ["smoke", "integration"])
@pytest.mark.parametrize(("damage", "reason"), [
    ("forged-empty", "Recheck matrix does not match original failures"),
    ("inconsistent-flag", "Recheck matrix and selection flag disagree"),
    ("missing-later-collector", "missing, duplicate or superseded producer"),
    ("failed-later-collector", "required producer failed"),
    ("missing-later-manifest", "missing required fixed producer"),
])
def test_pre_dispatch_skip_still_requires_verified_later_selection(tmp_path, kind, damage, reason):
    index, args = recovery(tmp_path, kind, dispatch=damage == "forged-empty")
    later = next(job for job in index["jobs"] if job["producer_attempt"] == 2
                 and job["name"] == f"collect-{kind}-rechecks")
    if damage == "forged-empty":
        # Remove every trace of a retry, retaining the original eligible failure.
        remove_retry(tmp_path, index)
        index["job_attempts"][1]["job_count"] -= 1
        empty_manifest(index, args[-1])
    elif damage == "inconsistent-flag":
        empty_manifest(index, args[-1], flag="true")
    elif damage == "missing-later-collector":
        index["jobs"].remove(later)
        index["job_attempts"][1]["job_count"] -= 1
    elif damage == "failed-later-collector":
        later["conclusion"] = later["observed"]["conclusion"] = "failure"
        later["observed"]["steps"][0]["conclusion"] = "failure"
    else:
        index["producers"] = [doc for doc in index["producers"] if doc["job_id"] != later["job_id"]]
    index["selected"] = ledger.producer_references(index["producers"])
    with pytest.raises(ValueError, match=reason):
        histories(index, args)
