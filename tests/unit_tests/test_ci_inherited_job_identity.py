"""Controlled partial-rerun REST evidence distinguishes aliases from executions.

The JSON fixture contains allowlisted API data, never logs or runtime inputs.
Synthetic controls below are explicitly derived from that frozen observation.
"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import re

import pytest

from tests.helpers import REPO_ROOT, load_module_from_repo


RERUN = "integration-test-standard (mumbleserver)"
SUMMARY = "summarize-tests"
INHERITED = (
    "classify-changes", "build-integration-image", "build-java-runtime",
    "build-quake-linux-runtime", "build-simple-tcp-runtime",
    "build-steamcmd-linux-runtime", "build-wine-proton-runtime",
    "windows-native-unit / windows-native-unit", "backend-integration-test",
    "integration-test-standard (minecraft_vanilla-process)",
    "integration-test-standard (minecraft_vanilla-docker)",
    "smoke-test-standard (mumbleserver)",
)


@pytest.fixture(scope="module")
def ledger():
    return load_module_from_repo("inherited_job_ledger", "scripts/ci_execution_ledger.py")


@pytest.fixture
def rest_evidence():
    path = REPO_ROOT / "tests/fixtures/ci-execution/inherited-attempt-jobs.json"
    return json.loads(path.read_text(encoding="utf-8"))


def observed(evidence, attempt, name):
    return next(job for job in evidence["attempts"][str(attempt)]["jobs"] if job["name"] == name)


def inventory(ledger, evidence):
    """Replace only the network transport; exercise real inventory normalization."""
    def get(path):
        if not path:
            return deepcopy(evidence["run"])
        match = re.fullmatch(r"/attempts/([0-9]+)", path)
        if match:
            return deepcopy(evidence["attempts"][match[1]]["run"])
        match = re.fullmatch(r"/attempts/([0-9]+)/jobs\?per_page=100&page=([0-9]+)", path)
        if match:
            rows = evidence["attempts"][match[1]]["jobs"]
            start = (int(match[2]) - 1) * 100
            return {"total_count": len(rows), "jobs": deepcopy(rows[start:start + 100])}
        assert path == "/artifacts?per_page=100&page=1", path
        return {"total_count": len(evidence["artifacts"]), "artifacts": deepcopy(evidence["artifacts"])}

    return ledger.fetch_inventory(evidence["run"]["id"], get)


def test_inherited_rest_routing_selects_the_artifact_that_was_actually_uploaded(ledger, rest_evidence):
    inv = inventory(ledger, rest_evidence)
    expected = next(item["name"] for item in rest_evidence["artifacts"]
                    if item["name"].startswith("ci-routing-manifest-"))
    # Observed failure: the fresh REST clone ID incorrectly requested a2.
    assert ledger.manifest_name(inv, "routing") == expected
    assert "-a1-" in expected


@pytest.mark.parametrize("name", INHERITED)
def test_inherited_rest_rows_keep_the_original_concrete_producer(ledger, rest_evidence, name):
    inv = inventory(ledger, rest_evidence)
    first = observed(rest_evidence, 1, name)
    clone = observed(rest_evidence, 2, name)
    assert first["id"] != clone["id"] and clone["run_attempt"] == 2
    assert first["created_at"] != clone["created_at"]
    assert all(first[key] == clone[key] for key in ("started_at", "completed_at", "runner_id", "steps"))
    jobs = [job for job in inv["jobs"] if job["name"] == name]
    assert [(job["job_id"], job["producer_attempt"]) for job in jobs] == [(first["id"], 1)]
    assert ledger.checked_job(inv, name, 1, 2)["job_id"] == first["id"]
    assert jobs[0]["observed"] == first


def test_inherited_rest_alias_audit_retains_raw_identity_and_exact_original_reference(ledger, rest_evidence):
    inv = inventory(ledger, rest_evidence)
    aliases = inv.get("job_aliases", [])
    assert len(aliases) == len(INHERITED)
    for name in INHERITED:
        first, clone = (observed(rest_evidence, attempt, name) for attempt in (1, 2))
        alias, = [row for row in aliases if row["observed"]["id"] == clone["id"]]
        assert alias == {"observed": clone, "job_id": first["id"], "producer_attempt": 1}
    # Normalization must leave both frozen observations and artifact IDs intact.
    assert inv["artifacts"] == rest_evidence["artifacts"]


def test_inherited_rest_actual_mumble_rerun_adds_one_game_execution(ledger, rest_evidence):
    inv = inventory(ledger, rest_evidence)
    first, rerun = (observed(rest_evidence, attempt, RERUN) for attempt in (1, 2))
    assert first["conclusion"] == rerun["conclusion"] == "success"
    assert first["runner_id"] != rerun["runner_id"]
    assert first["steps"] != rerun["steps"]
    jobs = [job for job in inv["jobs"] if job["name"] == RERUN]
    assert [(job["job_id"], job["producer_attempt"]) for job in jobs] == [(first["id"], 1), (rerun["id"], 2)]
    games = [job for job in inv["jobs"] if job["name"].startswith(("integration-test-", "smoke-test-"))]
    assert len(games) == 5  # Four original game executions and only Mumble reran.
    with pytest.raises(ValueError):
        ledger.checked_job(inv, RERUN, 1, 2)  # A real newer producer still supersedes a1.


def as_alias(first, later):
    return dict(deepcopy(first), id=later["id"], run_attempt=2, created_at=later["created_at"])


def test_inherited_rest_summary_only_control_adds_no_game_execution(ledger, rest_evidence):
    rest_evidence["attempts"]["2"]["jobs"] = [
        row if row["name"] == SUMMARY else as_alias(observed(rest_evidence, 1, row["name"]), row)
        for row in rest_evidence["attempts"]["2"]["jobs"]
    ]
    inv = inventory(ledger, rest_evidence)
    games = [job for job in inv["jobs"] if job["name"].startswith(("integration-test-", "smoke-test-"))]
    assert len(games) == 4
    assert {job["producer_attempt"] for job in games} == {1}
    assert len(inv["jobs"]) == len(rest_evidence["attempts"]["1"]["jobs"]) + 1


def shifted(value):
    instant = datetime.fromisoformat(value.replace("Z", "+00:00")) + timedelta(hours=2)
    return instant.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def test_inherited_rest_full_rerun_control_counts_new_executions_with_identical_outcomes(ledger, rest_evidence):
    for row in rest_evidence["attempts"]["2"]["jobs"]:
        first = observed(rest_evidence, 1, row["name"])
        row.update(conclusion=first["conclusion"], runner_id=first["runner_id"],
                   started_at=shifted(first["started_at"]), completed_at=shifted(first["completed_at"]))
        row["steps"] = deepcopy(first["steps"])
        for step in row["steps"]:
            for key in ("started_at", "completed_at"):
                if step[key]:
                    step[key] = shifted(step[key])
    inv = inventory(ledger, rest_evidence)
    assert len(inv["jobs"]) == 2 * len(rest_evidence["attempts"]["1"]["jobs"])
    assert not inv.get("job_aliases")
    assert ledger.latest_attempt(inv, "classify-changes", 2) == 2
    # A genuinely rerun routing job requires a2 evidence even if a2 is absent.
    assert "-a2-" in ledger.manifest_name(inv, "routing")


@pytest.mark.parametrize("damage", (
    "missing-earlier", "duplicate-earlier", "different-name", "wrong-run", "wrong-head",
    "wrong-runner", "missing-runner", "wrong-start", "wrong-end", "missing-start", "missing-end",
    "wrong-step-name", "wrong-step-number", "wrong-step-status", "wrong-step-conclusion",
    "wrong-step-start", "wrong-step-end", "missing-steps", "wrong-conclusion",
))
def test_inherited_rest_unproved_pre_attempt_execution_is_blocking(ledger, rest_evidence, damage):
    name = "classify-changes"
    first = observed(rest_evidence, 1, name)
    clone = observed(rest_evidence, 2, name)
    if damage == "missing-earlier":
        rest_evidence["attempts"]["1"]["jobs"].remove(first)
    elif damage == "duplicate-earlier":
        rest_evidence["attempts"]["1"]["jobs"].append(dict(deepcopy(first), id=first["id"] + 1))
    elif damage == "different-name":
        clone["name"] += "-counterfeit"
    elif damage in ("wrong-run", "wrong-head", "wrong-runner", "wrong-start", "wrong-end", "wrong-conclusion"):
        key, value = {
            "wrong-run": ("run_id", first["run_id"] + 1), "wrong-head": ("head_sha", "0" * 40),
            "wrong-runner": ("runner_id", first["runner_id"] + 1),
            "wrong-start": ("started_at", first["created_at"]),
            "wrong-end": ("completed_at", first["started_at"]),
            "wrong-conclusion": ("conclusion", "failure"),
        }[damage]
        clone[key] = value
    elif damage.startswith("missing-"):
        key = {"missing-runner": "runner_id", "missing-start": "started_at",
               "missing-end": "completed_at", "missing-steps": "steps"}[damage]
        clone[key] = [] if key == "steps" else None
    else:
        key, value = {
            "wrong-step-name": ("name", "Counterfeit step"), "wrong-step-number": ("number", 999),
            "wrong-step-status": ("status", "in_progress"), "wrong-step-conclusion": ("conclusion", "failure"),
            "wrong-step-start": ("started_at", first["created_at"]),
            "wrong-step-end": ("completed_at", first["created_at"]),
        }[damage]
        clone["steps"][0][key] = value
    with pytest.raises(ValueError):
        inventory(ledger, rest_evidence)


def test_inherited_rest_missing_attempt_boundary_cannot_establish_alias_provenance(ledger, rest_evidence):
    rest_evidence["attempts"]["2"]["run"]["run_started_at"] = None
    rest_evidence["run"]["run_started_at"] = None
    with pytest.raises(ValueError):
        inventory(ledger, rest_evidence)
