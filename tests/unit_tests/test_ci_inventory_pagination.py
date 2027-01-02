"""REST page sizes and completeness checks for large partial reruns."""

from copy import deepcopy
import json
import re
from urllib.error import HTTPError

import pytest

from scripts import ci_execution_ledger as ledger
from tests.helpers import REPO_ROOT


FIXTURE = REPO_ROOT / "tests/fixtures/ci-execution/inherited-attempt-jobs.json"
RUN = {"id": 102, "run_attempt": 1, "head_sha": "a" * 40,
       "created_at": "2027-01-01T12:00:00Z", "run_started_at": "2027-01-01T12:01:00Z"}


def test_large_partial_rerun_avoids_oversized_job_requests_and_retains_every_observation():
    # Place the actual 15-job fixture at the end of each attempt. Use synthetic
    # copies of an inherited job to reach the observed 225-row response shape.
    evidence = json.loads(FIXTURE.read_text(encoding="utf-8"))
    attempts = evidence["attempts"]
    for number in (1, 2):
        jobs = attempts[str(number)]["jobs"]
        sample = next(job for job in jobs if job["name"] == "classify-changes")
        jobs[:0] = [dict(sample, id=number * 1000 + i, name=f"fixture-copy-{i}") for i in range(210)]
        assert len(jobs) == 225
    artifacts = evidence["artifacts"]
    artifacts.extend({"id": i + 1, "name": f"synthetic-{i}"} for i in range(597 - len(artifacts)))
    calls = []

    def get(path):
        if not path:
            return evidence["run"]
        metadata = re.fullmatch(r"/attempts/([12])", path)
        if metadata:
            return attempts[metadata[1]]["run"]
        match = re.fullmatch(r"/(attempts/([12])/jobs|artifacts)\?per_page=(\d+)&page=(\d+)", path)
        assert match, path
        attempt, size, page = match[2], int(match[3]), int(match[4])
        if attempt == "2" and size == 100 and page in (1, 2):
            raise HTTPError(path, 502, "Bad Gateway", {}, None)
        calls.append((attempt, size, page))
        records = attempts[attempt]["jobs"] if attempt else artifacts
        field = "jobs" if attempt else "artifacts"
        return {"total_count": len(records), field: deepcopy(records[(page - 1) * size:page * size])}

    inv = ledger.fetch_inventory(evidence["run"]["id"], get)
    assert calls == ([(n, 30, p) for n in ("1", "2") for p in range(1, 9)]
                     + [(None, 100, p) for p in range(1, 7)])
    assert [attempt["job_count"] for attempt in inv["job_attempts"]] == [225, 225]
    assert inv["artifacts"] == artifacts
    assert len(inv["job_aliases"]) == 210 + 12
    observations = [row["observed"] for row in inv["jobs"] + inv["job_aliases"]]
    assert len(observations) == 450
    assert {row["id"]: row for row in observations} == {
        job["id"]: job for attempt in attempts.values() for job in attempt["jobs"]}
    assert ledger.latest_attempt(inv, "classify-changes", 2) == 1
    assert ledger.latest_attempt(inv, "integration-test-standard (mumbleserver)", 2) == 2
    ledger.validate_job_observations(inv)


def records(field, start, count):
    # Empty scheduler placeholders have no runner or steps. Keep their unique
    # identity and timestamp checks live even in the 10,000-row boundary test.
    if field == "artifacts":
        return [{"id": i} for i in range(start + 1, start + count + 1)]
    return [{"id": i, "name": f"empty-{i}", "run_id": RUN["id"], "head_sha": RUN["head_sha"],
             "run_attempt": 1, "status": "completed", "conclusion": "skipped", "runner_id": None,
             "steps": [], "created_at": RUN["run_started_at"], "started_at": None, "completed_at": None}
            for i in range(start + 1, start + count + 1)]


def fetch(field, respond):
    def get(path):
        if path in ("", "/attempts/1"):
            return RUN
        match = re.fullmatch(r"/(?:attempts/1/)?(jobs|artifacts)\?per_page=(\d+)&page=(\d+)", path)
        assert match, path
        if match[1] != field:
            return {"total_count": 0, match[1]: []}
        total, rows = respond(int(match[2]), int(match[3]))
        return {"total_count": total, field: rows}

    return ledger.fetch_inventory(RUN["id"], get)


@pytest.mark.parametrize("field,size", [("jobs", 30), ("artifacts", 100)])
@pytest.mark.parametrize("total", [0, 10000])
def test_per_endpoint_record_capacity_and_last_page(field, size, total):
    pages = []

    def respond(requested, page):
        pages.append((requested, page))
        start = (page - 1) * requested
        return total, records(field, start, min(requested, total - start))

    inv = fetch(field, respond)
    last = max(1, (total + size - 1) // size)
    assert pages == [(size, page) for page in range(1, last + 1)]
    assert [row["job_id" if field == "jobs" else "id"] for row in inv[field]] == list(range(1, total + 1))


@pytest.mark.parametrize("field", ["jobs", "artifacts"])
@pytest.mark.parametrize("damage", ["empty", "overshoot", "shrinking", "growing", "too-many",
                                    "oversized-page", "bool-total", "negative-total", "missing-list"])
def test_bad_or_changing_inventory_never_returns_a_partial_view(field, damage):
    def respond(size, page):
        if damage == "empty":
            return 2, records(field, 0, 1 if page == 1 else 0)
        if damage == "overshoot":
            return 1, records(field, 0, 2)
        if damage == "shrinking":
            return (3 if page == 1 else 2), records(field, page - 1, 1)
        if damage == "growing":
            return (2 if page == 1 else 3), records(field, page - 1, 1)
        if damage == "too-many":
            assert page == 1, "out-of-budget totals must fail before another request"
            return 10001, records(field, 0, size)
        if damage == "oversized-page":
            return size + 1, records(field, 0, size + 1)
        if damage == "bool-total":
            return True, records(field, 0, 1)
        if damage == "negative-total":
            return -1, []
        return 0, {}

    with pytest.raises(ValueError):
        fetch(field, respond)


@pytest.mark.parametrize("field,budget", [("jobs", 334), ("artifacts", 100)])
def test_short_nonempty_pages_cannot_extend_request_budget(field, budget):
    calls = []

    def respond(size, page):
        calls.append(page)
        assert page <= budget, "request budget exceeded"
        return 10000, records(field, page - 1, 1)

    with pytest.raises(ValueError, match="REST page budget"):
        fetch(field, respond)
    assert calls == list(range(1, budget + 1))


def test_last_page_cannot_duplicate_a_previous_job():
    def respond(size, page):
        start = size * (page - 1)
        return 101, records("jobs", 0 if start + size >= 101 else start, min(size, 101 - start))

    with pytest.raises(ValueError, match="duplicate REST job identity"):
        fetch("jobs", respond)
