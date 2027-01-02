"""File-backed execution evidence shared by Actions producers and read-only consumers."""
from __future__ import annotations

import argparse
from collections import defaultdict
from copy import deepcopy
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parent))
from run_ci_workshop_tests import WORKSHOP_SMOKE_FILES
from ci_recovery_evidence import (eligible_rechecks, eligible_smoke_rechecks, has_smoke_recheck_evidence, live_smoke_failure,
                                  junit_digest, outcome, parse_manifest, read_junit,
                                  pytest_nodeid_from_testcase, read_bytes, read_manifest, routing_rows,
                                  selected_sources, selected_smoke_sources, smoke_record, smoke_results,
                                  strict_json, validate_recheck_matrix, validate_rechecks, validate_smoke_rechecks)

SHA = re.compile("[a-f0-9]{40}")
HASH = re.compile("[a-f0-9]{64}")
IMAGE = re.compile("sha256:[a-f0-9]{64}")
GAME = re.compile(r"(integration|smoke)-results-(standard|heavy)-([A-Za-z0-9_-]{1,200})")
RETRY = re.compile(r"(?:integration|smoke)-recheck-results-((?:integration|smoke)-results-(?:standard|heavy)-[A-Za-z0-9_-]{1,200})-([0-9]+)")
FIXED = {
    "windows-native-unit-results-windows": ("windows-native-unit", ["windows-native-unit-results.xml"]),
    "backend-integration-results-linux": ("backend-integration-test", ["backend-process-results.xml", "backend-docker-results.xml"]),
    "ci-routing-manifest": ("classify-changes", ["ci-routing.json"]),
    "ci-rechecks-manifest": ("collect-integration-rechecks", ["ci-rechecks.json"]),
    "ci-smoke-rechecks-manifest": ("collect-smoke-rechecks", ["ci-smoke-rechecks.json"]),
}
IDENTITY = ("run_head_sha", "tested_checkout_sha", "workflow_sha", "logical_source", "case",
            "runner_class", "selected_backend", "effective_backend", "runtime")
KEY = ("run_id", "producer_attempt", "logical_job_key", "matrix_key", "role", "logical_source", "case")
OBS = Path("ci-observations")
ROUTING = "ci-routing-manifest"
COLLECTOR = "ci-rechecks-manifest"
SMOKE_COLLECTOR = "ci-smoke-rechecks-manifest"
RECHECK_JOBS = ("integration-flake-recheck", "smoke-flake-recheck")
RECHECK_PLACEHOLDERS = {
    COLLECTOR: "integration-recheck (${{ matrix.runtime_backend }}: ${{ matrix.nodeid }})",
    SMOKE_COLLECTOR: "smoke-recheck (${{ matrix.runner_class }}: ${{ matrix.script }})",
}
SMOKE_BUILDS = {"build-quake-linux-runtime", "build-simple-tcp-runtime",
                "build-steamcmd-linux-runtime", "build-wine-proton-runtime"}
BUILDS = SMOKE_BUILDS | {"build-integration-image", "build-java-runtime"}
RUN_OBSERVATION = ("id", "head_sha", "run_attempt", "created_at", "run_started_at")
JOB_OBSERVATION = ("id", "run_id", "run_attempt", "head_sha", "name", "status", "conclusion",
                   "created_at", "started_at", "completed_at", "runner_id", "steps")
STEP_OBSERVATION = ("name", "number", "status", "conclusion", "started_at", "completed_at")
EXECUTION_OBSERVATION = ("run_id", "head_sha", "name", "status", "conclusion",
                         "started_at", "completed_at", "runner_id", "steps")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def execution_id(row):
    return digest(json.dumps([row[key] for key in KEY], separators=(",", ":")).encode())


def retry_key(source, case):
    return digest(json.dumps([source, case], separators=(",", ":")).encode())


def physical_name(row, kind):
    """One name for the entire shard, independent of report bytes and upload retries."""
    identity = [row[key] for key in KEY[:5]]
    suffix = f"r{identity[0]}-a{identity[1]}-{digest(json.dumps(identity).encode())[:32]}"
    if kind == "metadata":
        return "ci-meta-" + suffix
    name = row.get("canonical", row.get("logical_source"))
    return f"{name}-{suffix}"


def resolve_producer(ref, producers, *, run_id, attempt):
    """Resolve a concrete upstream attempt. Never skip over a newer producer failure."""
    matches = [job for job in producers if job["run_id"] == run_id == ref["run_id"]
               and job["logical_job_key"] == ref["logical_job_key"] and job["matrix_key"] == ref["matrix_key"]
               and ref["producer_attempt"] <= job["producer_attempt"] <= attempt]
    require(len(matches) == 1 and matches[0]["producer_attempt"] == ref["producer_attempt"],
            "missing, duplicate or superseded producer")
    return matches[0]


def bind_artifact(name, artifacts, *, run_id):
    matches = [item for item in artifacts if item["name"] == name]
    require(len(matches) == 1, "missing or duplicate physical artifact")
    item = matches[0]
    require(item["workflow_run"]["id"] == run_id and item["expired"] is False
            and type(item["id"]) is int and item["id"] > 0 and IMAGE.fullmatch(item.get("digest") or ""),
            "invalid artifact identity or expired evidence")
    return {key: item[key] for key in ("id", "name", "digest")}


def verify_files(folder, expected):
    require(folder.is_dir() and not folder.is_symlink(), "invalid producer directory")
    require(set(path.name for path in folder.iterdir()) == set(expected), "unexpected producer inventory")
    for name, checksum in expected.items():
        path = folder / name
        require(path.is_file() and not path.is_symlink(), "changed report bytes")
        actual = junit_digest(path) if path.suffix == ".xml" else digest(read_bytes(path))
        require(actual == checksum, "changed report bytes")


def valid_smoke_exit(child, wrapper):
    if type(child) is not int or not -127 <= child <= 255:
        return False
    if child == 77:
        return wrapper == 1
    return wrapper == (child if child >= 0 else 128 - child)


def observed_smoke_exit(case, wrapper):
    """Missing, duplicate or contradictory wrapper observations cannot prove recovery."""
    try:
        child = strict_json(read_bytes(OBS / (digest(case.encode()) + ".workshop-exit"), 32))
    except (OSError, ValueError):
        return None
    return child if valid_smoke_exit(child, wrapper) else None


def observed_smoke_failure(case, wrapper):
    """Only an opt-in terminal helper event with this exact call result qualifies."""
    path = OBS / (digest(case.encode()) + ".smoke-failure")
    try:
        require(not path.is_symlink(), "linked smoke failure")
        call = strict_json(read_bytes(path, 4096))
        row = {"case": case, "phase": "script", "raw_exit": wrapper, "outcome": "failed",
               "required_skip": False, "smoke_failure": call}
        return call if live_smoke_failure(row) else None
    except (OSError, ValueError, TypeError, KeyError):
        return None


def runtime_observed(row):
    runtime = row["runtime"]
    backend = row["effective_backend"]
    if row.get("required_skip") is not False:
        return False
    if row["case"] in WORKSHOP_SMOKE_FILES:
        child = row.get("smoke_child_exit")
        if not valid_smoke_exit(child, row["raw_exit"]) or child == 77:
            return False
    if not all(runtime.get(key) for key in ("os", "architecture", "python_version")):
        return False
    if row["selected_backend"] not in ("auto", backend, "script"):
        return False
    if row["logical_source"].startswith("integration-"):
        if (row["selected_backend"] == "script" or not IMAGE.fullmatch(runtime.get("job_image_id") or "")
                or row["phase"] != "call"):
            return False
    elif (row["phase"] != "script" or runtime.get("job_image_id") != "inapplicable"
          or row["selected_backend"] != "script"):
        return False
    if backend == "process":
        return (runtime.get("game_image_id") == "inapplicable"
                and runtime.get("process_adapter") in ("screen", "tmux", "subprocess"))
    return bool(backend == "docker" and runtime.get("family")
                and IMAGE.fullmatch(runtime.get("game_image_id") or ""))


def case_history(records, *, run_id, attempt):
    """Order physical executions. A summary-only attempt contributes no test runs."""
    rows = sorted(records, key=lambda row: (row["producer_attempt"], row["logical_job_key"] in RECHECK_JOBS))
    require(rows, "missing case history")
    first = rows[0]
    original = None
    slots = set()
    verified = True
    view = []
    for row in rows:
        number = row["producer_attempt"]
        retry = row["logical_job_key"] in RECHECK_JOBS
        require(type(number) is int and 0 < number <= attempt and row["run_id"] == run_id
                and (row["job_id"] is None or type(row["job_id"]) is int and row["job_id"] > 0)
                and row["execution_id"] == execution_id(row)
                and all(SHA.fullmatch(row[key] or "") for key in IDENTITY[:3])
                and HASH.fullmatch(row["report_sha256"] or "") and (number, retry) not in slots,
                "invalid or duplicate execution identity")
        slots.add((number, retry))
        require(row["outcome"] in ("passed", "failed", "skipped", "error") and type(row["raw_exit"]) is int
                and row["runner_class"] in ("standard", "heavy")
                and row["selected_backend"] in ("auto", "process", "docker", "script")
                and row["effective_backend"] in ("process", "docker", None),
                "invalid outcome, exit status or runtime selection")
        if row is first:
            require(not retry and row["role"] == "initial" and row["original_execution_id"] is None
                    and row["original_report_sha256"] == row["report_sha256"], "missing original execution")
        else:
            if not retry and row["role"] == "initial":
                # The immutable shard describes its own run. Only this history
                # view links it to an independently validated earlier shard.
                require(row["original_execution_id"] is None and row["original_report_sha256"] == row["report_sha256"],
                        "unexpected rerun lineage claim")
                row = dict(row, role="manual", original_execution_id=original["execution_id"],
                           original_report_sha256=original["report_sha256"])
            require(row["role"] == ("recheck" if retry and number == original["producer_attempt"] else "manual")
                    and row["original_execution_id"] == original["execution_id"]
                    and row["original_report_sha256"] == original["report_sha256"]
                    and all(row[key] == original[key] for key in IDENTITY), "execution lineage or runtime changed")
            if retry:
                if row["logical_job_key"] == "smoke-flake-recheck":
                    require(live_smoke_failure(original) and row["phase"] == "script"
                            and row["outcome"] in ("passed", "failed")
                            and (row["raw_exit"] == 0 if row["outcome"] == "passed"
                                 else 0 < row["raw_exit"] <= 255 and row["raw_exit"] != 77),
                            "invalid isolated smoke recheck")
                else:
                    require(original["outcome"] == "failed" and original["raw_exit"] == 1
                            and original["phase"] == "call" and row["phase"] == "call"
                            and row["raw_exit"] == (0 if row["outcome"] == "passed" else 1),
                            "invalid isolated recheck")
        if not retry:
            original = row
        view.append(row)
        verified = verified and runtime_observed(row)
    failed = any(row["outcome"] in ("failed", "error") for row in rows)
    if failed:
        require(rows[-1]["outcome"] != "skipped", "a skipped rerun cannot supersede a failure")
        classification = "passed-after-retry" if rows[-1]["outcome"] == "passed" else "persistent-failure"
    else:
        classification = "skipped" if rows[-1]["outcome"] == "skipped" else "first-pass"
    if classification == "passed-after-retry":
        require(verified and all(row["outcome"] != "error" for row in rows), "unobserved recovery identity")
        require(all(not row["logical_source"].startswith("smoke-") or row["outcome"] != "failed"
                    or live_smoke_failure(row) for row in rows), "unproven original smoke failure")
    return {"classification": classification, "execution_count": len(rows), "verified": verified,
            "attempt_count": len({row["producer_attempt"] for row in rows}), "executions": view}


def observe_phase(folder, case, phase, result, required_skip=False):
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / (digest(case.encode()) + ".phase")).open("a", encoding="utf-8") as target:
        target.write(json.dumps([phase, result, required_skip]) + "\n")


def observation(case, status, job_image):
    key = digest(case.encode())
    def lines(extension):
        path = OBS / (key + extension)
        return [strict_json(line) for line in read_bytes(path, 65536).splitlines()] if path.exists() else []

    launches = lines(".launch")
    launch = launches[0] if launches and all(item == launches[0] for item in launches) else {}
    phases = lines(".phase")
    relevant = [(phase, marker) for phase, value, marker in phases
                if value == ("failed" if status == "error" else status)
                and (phase != "call" if status == "error" else phase == "call")]
    phase, required_skip = relevant[0] if len(relevant) == 1 else (None, None)
    if case.endswith(".sh"):
        phase, required_skip = "script", None if case in WORKSHOP_SMOKE_FILES else False
    runtime = {key: launch.get(key) for key in ("family", "game_image_id", "process_adapter",
                                                "os", "architecture", "python_version")}
    runtime["job_image_id"] = job_image
    return launch.get("effective_backend"), phase, runtime, required_skip


def _junit_rows(cases):
    for case in cases:
        yield pytest_nodeid_from_testcase(case), outcome(case)


def report_rows(folder, name, expected_digest=None):
    if name == "smoke-results.txt":
        for line in read_bytes(folder / name).decode().splitlines():
            status, script = smoke_record(line)
            yield script, status.lower()
    else:
        cases, checksum = read_junit(folder / name)
        require(expected_digest is None or checksum == expected_digest, "changed report bytes")
        yield from _junit_rows(cases)


def contract(name):
    if name in FIXED:
        return FIXED[name]
    retry = RETRY.fullmatch(name)
    if retry:
        kind = retry[1].split("-", 1)[0]
        require(name.startswith(kind + "-recheck-results-"), "wrong recheck source kind")
        return kind + "-flake-recheck", ["smoke-results.txt" if kind == "smoke" else "recheck-results.xml", "exit-code.txt"]
    match = GAME.fullmatch(name)
    require(match, "invalid canonical artifact")
    kind, lane, _ = match.groups()
    return f"{kind}-test-{lane}", ["smoke-results.txt"] if kind == "smoke" else ["results.xml", "exit-code.txt"]


def job_image_id():
    container = os.environ.get("CI_JOB_CONTAINER_ID")
    if not container:
        return None
    try:
        image = subprocess.check_output(["docker", "inspect", "--type", "container", "--format", "{{.Image}}",
                                         container], text=True, timeout=5, stderr=subprocess.DEVNULL).strip()
        return image if IMAGE.fullmatch(image) else None
    except (OSError, subprocess.SubprocessError):
        return None


def prepare(name):
    """Freeze report bytes before the first upload. REST enriches both artifacts later."""
    env = os.environ
    attempt = int(env["GITHUB_RUN_ATTEMPT"])
    job, files = contract(name)
    require(job == env["GITHUB_JOB"], "wrong producer job")
    retry = RETRY.fullmatch(name)
    source = retry[1] if retry else name
    game = GAME.fullmatch(source)
    matrix = retry_key(source, env["CI_CASE"]) if retry else game[3] if game else "single"
    original_attempt = int(env["CI_ORIGINAL_ATTEMPT"]) if retry else attempt
    role = ("recheck" if original_attempt == attempt else "manual") if retry else "initial"
    base = {"run_id": int(env["GITHUB_RUN_ID"]), "producer_attempt": attempt, "job_id": None,
            "logical_job_key": job, "matrix_key": matrix, "role": role, "run_head_sha": env["CI_HEAD_SHA"],
            "tested_checkout_sha": subprocess.check_output(["git", "-c", f"safe.directory={Path.cwd()}", "rev-parse", "HEAD"],
                                                           text=True).strip(), "workflow_sha": env["CI_WORKFLOW_SHA"]}
    doc = {"schema_version": 1, **base, "canonical": name, "files": {}, "executions": [], "upstream": {}}
    for filename in files:
        if filename.endswith(".xml"):
            if game:
                cases, doc["files"][filename] = read_junit(Path(filename))
            else:
                doc["files"][filename] = junit_digest(Path(filename))
            continue
        data = read_bytes(Path(filename))
        doc["files"][filename] = digest(data)
        if name in (ROUTING, COLLECTOR, SMOKE_COLLECTOR):
            # Later attempts download only the current manifest. Preserve exact
            # earlier bytes here without newline translation or reserialization.
            doc["manifest_text"] = data.decode("utf-8")
    if name in (COLLECTOR, SMOKE_COLLECTOR):
        index = strict_json(read_bytes(Path("artifacts/ci-index.json"), 64 * 1024 * 1024))
        require(index["run_id"] == base["run_id"] and index["attempt"] <= attempt, "wrong collector input run")
        doc["inputs"] = collector_inputs(selected_documents(index["producers"]),
                                          "smoke" if name == SMOKE_COLLECTOR else "integration")
    if game or name == "backend-integration-results-linux":
        doc["upstream"] = {key.removeprefix("CI_REF_").lower().replace("_", "-"): int(value)
                           for key, value in env.items() if key.startswith("CI_REF_") and value}
    if game:
        report = files[0]
        smoke = game[1] == "smoke"
        image = "inapplicable" if smoke else job_image_id()
        exits = strict_json(read_bytes(OBS / "smoke-exits.json")) if smoke else {}
        rows = report_rows(Path("."), report) if smoke else _junit_rows(cases)
        for case, status in rows:
            effective, phase, runtime, required_skip = observation(case, status, image)
            row = {**base, "logical_source": source, "case": case, "selected_backend": env["CI_BACKEND"],
                   "effective_backend": effective, "runner_class": game[2], "runtime": runtime, "phase": phase,
                   "required_skip": required_skip,
                   "outcome": status, "raw_exit": exits[case] if smoke else int(read_bytes(Path("exit-code.txt"), 32)),
                   "report_file": report, "report_sha256": doc["files"][report],
                   "original_report_sha256": env["CI_ORIGINAL_DIGEST"] if retry else doc["files"][report],
                   "original_execution_id": env["CI_ORIGINAL_ID"] if retry else None}
            if smoke and case in WORKSHOP_SMOKE_FILES:
                child = observed_smoke_exit(case, row["raw_exit"])
                row["smoke_child_exit"] = child
                row["required_skip"] = child == 77 if child is not None else None
            if smoke:
                row["smoke_failure"] = observed_smoke_failure(case, row["raw_exit"])
            row["execution_id"] = execution_id(row)
            doc["executions"].append(row)
    meta = physical_name(doc, "metadata")
    Path(meta + ".json").write_text(json.dumps(doc, separators=(",", ":")), encoding="utf-8")
    return physical_name(doc, "result"), meta


def read_documents(root):
    """v8 can flatten one pattern match. A unique basename works in either layout."""
    docs = {}
    for path in root.rglob("*"):
        if path.is_dir():
            continue
        require(path.suffix == ".json" and not path.is_symlink() and path.stem.startswith("ci-meta-") and path.stem not in docs
                and (path.parent == root or path.parent == root / path.stem), "ambiguous metadata layout")
        doc = strict_json(read_bytes(path))
        require(type(doc["schema_version"]) is int and doc["schema_version"] == 1
                and physical_name(doc, "metadata") == path.stem, "wrong metadata identity")
        docs[path.stem] = doc
    return docs


def rest_timestamp(value):
    require(isinstance(value, str) and re.fullmatch(r"[0-9]{4}(-[0-9]{2}){2}T[0-9]{2}(:[0-9]{2}){2}Z", value),
            "missing or invalid REST execution timestamp")
    return datetime.fromisoformat(value.removesuffix("Z") + "+00:00")


def normalize_jobs(run_id, head, attempt, attempts, observations):
    """New REST IDs can alias earlier executions; only an exact unique proof may inherit."""
    require(type(run_id) is int and run_id > 0 and isinstance(head, str) and SHA.fullmatch(head)
            and type(attempt) is int and attempt > 0, "invalid REST source run")
    require(isinstance(attempts, list) and len(attempts) == attempt, "missing attempt execution boundaries")
    boundaries = {}
    for number, metadata in enumerate(attempts, 1):
        require(isinstance(metadata, dict) and set(metadata) == {*RUN_OBSERVATION, "job_count"}
                and type(metadata["id"]) is int and metadata["id"] == run_id
                and metadata["head_sha"] == head and type(metadata["run_attempt"]) is int
                and metadata["run_attempt"] == number and type(metadata["job_count"]) is int
                and metadata["job_count"] >= 0, "wrong attempt execution boundary")
        rest_timestamp(metadata["created_at"])
        boundary = rest_timestamp(metadata["run_started_at"])
        require(not boundaries or boundary > boundaries[number - 1], "unordered attempt execution boundaries")
        boundaries[number] = boundary
    require(isinstance(observations, list)
            and all(isinstance(row, dict) and set(row) == set(JOB_OBSERVATION) for row in observations),
            "missing raw REST job observation")
    require(all(type(row["run_attempt"]) is int and 0 < row["run_attempt"] <= attempt for row in observations),
            "wrong observed job attempt")
    for metadata in attempts:
        require(sum(row["run_attempt"] == metadata["run_attempt"] for row in observations) == metadata["job_count"],
                "missing or duplicate REST job observations")
    jobs, aliases = [], []
    seen_ids, slots = set(), set()
    for row in sorted(observations, key=lambda item: item["run_attempt"]):
        number = row["run_attempt"]
        require(type(row["id"]) is int and row["id"] > 0 and row["id"] not in seen_ids
                and type(row["run_id"]) is int and row["run_id"] == run_id and row["head_sha"] == head
                and isinstance(row["name"], str) and row["name"]
                and (number, row["name"]) not in slots, "wrong or duplicate REST job identity")
        seen_ids.add(row["id"])
        slots.add((number, row["name"]))
        boundary = boundaries[number]
        created = rest_timestamp(row["created_at"])
        require(created >= boundary, "job predates its observed attempt")
        require(isinstance(row["status"], str) and row["status"]
                and (row["conclusion"] is None or isinstance(row["conclusion"], str))
                and isinstance(row["steps"], list), "invalid REST execution state")
        for step in row["steps"]:
            require(isinstance(step, dict) and set(step) == set(STEP_OBSERVATION)
                    and isinstance(step["name"], str) and step["name"]
                    and type(step["number"]) is int and step["number"] > 0
                    and isinstance(step["status"], str) and step["status"]
                    and (step["conclusion"] is None or isinstance(step["conclusion"], str)),
                    "invalid REST execution step")
            for field in ("started_at", "completed_at"):
                if step[field] is not None:
                    rest_timestamp(step[field])
        started = rest_timestamp(row["started_at"]) if row["started_at"] is not None else None
        completed = rest_timestamp(row["completed_at"]) if row["completed_at"] is not None else None
        # Empty skipped matrix placeholders have no runner execution. GitHub may
        # reset their start while retaining an older completion time. Keep each
        # scheduler record for validation against its route or collector audit.
        empty_skip = (row["status"] == "completed" and row["conclusion"] == "skipped"
                      and row["runner_id"] is None and not row["steps"])
        if not empty_skip:
            if row["conclusion"] in ("success", "failure"):
                require(row["status"] == "completed" and started is not None
                        and completed is not None and completed >= started
                        and type(row["runner_id"]) is int and row["runner_id"] > 0 and row["steps"]
                        and all(step["status"] == "completed" and step["conclusion"] is not None
                                and step["started_at"] is not None and step["completed_at"] is not None
                                for step in row["steps"]), "incomplete REST execution proof")
                require(all(rest_timestamp(step["started_at"]) <= rest_timestamp(step["completed_at"])
                            <= completed for step in row["steps"]), "step interval outside REST execution")
            matches = [job for job in jobs if job["producer_attempt"] < number
                       and all(job["observed"][key] == row[key] for key in EXECUTION_OBSERVATION)]
            if started is not None and started < boundary:
                # API clocks have second precision: completion can tie the next
                # attempt's start when this exact execution began earlier.
                require(row["status"] == "completed" and completed is not None and completed <= boundary
                        and type(row["runner_id"]) is int and row["runner_id"] > 0 and row["steps"],
                        "unproved inherited execution")
                require(len(matches) == 1, "missing or ambiguous inherited execution")
                prior, = matches
                aliases.append({"observed": deepcopy(row), "job_id": prior["job_id"],
                                "producer_attempt": prior["producer_attempt"]})
                continue
            require(started != boundary or not matches, "ambiguous execution at attempt boundary")
            # Runner step clocks can precede REST job scheduling timestamps.
            # Exact aliases already inherit a previously validated producer;
            # fresh execution steps must begin within their own attempt.
            if row["conclusion"] in ("success", "failure"):
                require(all(boundary <= rest_timestamp(step["started_at"]) for step in row["steps"]),
                        "step interval outside REST execution")
            require(started is None or started >= created, "execution predates its creation")
            require(completed is None or started is not None and completed >= started,
                    "invalid REST execution interval")
            require(completed is None or number == attempt or completed <= boundaries[number + 1],
                    "execution exceeds its observed attempt window")
        jobs.append({"job_id": row["id"], "producer_attempt": number, "name": row["name"],
                     "conclusion": row["conclusion"], "run_id": run_id, "observed": deepcopy(row)})
    return jobs, aliases


def validate_job_observations(inv):
    """Reconstruct the producer view on read; audit entries never grant separate executions."""
    audited = ("job_attempts" in inv or "job_aliases" in inv
               or any("observed" in job for job in inv["jobs"]))
    if not audited:
        # Earlier indexes have no alias claims. Preserve their existing graph
        # checks; incomplete REST input can never enter this path via acquisition.
        return
    require("job_attempts" in inv and isinstance(inv.get("job_aliases"), list)
            and all("observed" in row for row in inv["jobs"])
            and all(isinstance(row, dict) and set(row) == {"observed", "job_id", "producer_attempt"}
                    and type(row["job_id"]) is int and row["job_id"] > 0
                    and type(row["producer_attempt"]) is int and row["producer_attempt"] > 0
                    for row in inv["job_aliases"]), "missing REST execution audit")
    observations = [row["observed"] for row in inv["jobs"]] + [row["observed"] for row in inv["job_aliases"]]
    jobs, aliases = normalize_jobs(inv["run_id"], inv["run_head_sha"], inv["attempt"],
                                   inv["job_attempts"], observations)
    require(inv["jobs"] == jobs and inv["job_aliases"] == aliases, "changed REST execution audit or producer identity")


def job_snapshot(inv):
    """Keep exactly the same execution proof in the index and native-outcome snapshot."""
    validate_job_observations(inv)
    fields = ("run_id", "attempt", "run_head_sha", "jobs", "job_attempts", "job_aliases")
    return {key: deepcopy(inv[key]) for key in fields if key in inv}


def fetch_inventory(run_id, get):
    """Read all artifact pages and each producer attempt, including failed jobs."""
    run = get("")
    require(run["id"] == run_id and SHA.fullmatch(run["head_sha"]), "wrong source run")

    def pages(endpoint, field):
        # Job responses include every step. Smaller pages avoid gateway errors
        # on large reruns without shrinking the 10,000-record endpoint budget.
        size = 30 if field == "jobs" else 100
        limit = 10_000
        max_pages = (limit + size - 1) // size
        expected = None
        result = []
        for page in range(1, max_pages + 1):
            data = get(f"/{endpoint}?per_page={size}&page={page}")
            require(isinstance(data, dict) and isinstance(data.get(field), list)
                    and len(data[field]) <= size, "invalid REST page")
            total = data.get("total_count")
            require(type(total) is int and 0 <= total <= limit, "invalid REST inventory count")
            if expected is None:
                expected = total
            require(total == expected and len(result) + len(data[field]) <= expected, "changing REST inventory")
            result.extend(data[field])
            if len(result) == expected:
                return result
            require(data[field], "incomplete REST inventory")
        raise ValueError("REST page budget exceeded")

    attempts, observations = [], []
    for number in range(1, run["run_attempt"] + 1):
        metadata = get(f"/attempts/{number}")
        jobs = pages(f"attempts/{number}/jobs", "jobs")
        attempts.append({**{key: metadata[key] for key in RUN_OBSERVATION}, "job_count": len(jobs)})
        for job in jobs:
            require(job["run_id"] == run_id and job["run_attempt"] == number, "wrong job attempt")
            observations.append({**{key: job[key] for key in JOB_OBSERVATION if key != "steps"},
                                 "steps": [{key: step[key] for key in STEP_OBSERVATION} for step in job["steps"]]})
    jobs, aliases = normalize_jobs(run_id, run["head_sha"], run["run_attempt"], attempts, observations)
    return {"run_id": run_id, "attempt": run["run_attempt"], "run_head_sha": run["head_sha"],
            "jobs": jobs, "job_attempts": attempts, "job_aliases": aliases, "artifacts": pages("artifacts", "artifacts")}


def inventory(run_id):
    url = f'{os.environ["GITHUB_API_URL"]}/repos/{os.environ["GITHUB_REPOSITORY"]}/actions/runs/{run_id}'

    def get(path):
        request = urllib.request.Request(url + path, headers={"Authorization": "Bearer " + os.environ["GH_TOKEN"]})
        with urllib.request.urlopen(request, timeout=30) as response:
            return strict_json(response.read())

    return fetch_inventory(run_id, get)


def job_name(doc):
    job = doc["logical_job_key"]
    if job == "integration-flake-recheck":
        row, = doc["executions"]
        return f'integration-recheck ({row["selected_backend"]}: {row["case"]})'
    if job == "smoke-flake-recheck":
        row, = doc["executions"]
        return f'smoke-recheck ({row["runner_class"]}: {row["case"]})'
    if GAME.fullmatch(doc["canonical"]):
        return f'{job} ({doc["matrix_key"]})'
    return job


def jobs_named(inv, name, through):
    return [job for job in inv["jobs"] if job["producer_attempt"] <= through
            and (job["name"] == name or job["name"].endswith(" / " + name))]


def checked_job(inv, name, number, through=None):
    through = through or number
    ref = {"run_id": inv["run_id"], "logical_job_key": name, "matrix_key": "single", "producer_attempt": number}
    matches = [dict(job, logical_job_key=name, matrix_key="single") for job in jobs_named(inv, name, through)]
    return resolve_producer(ref, matches, run_id=inv["run_id"], attempt=through)


def latest_attempt(inv, name, through):
    jobs = jobs_named(inv, name, through)
    require(jobs, "missing upstream job")
    return max(job["producer_attempt"] for job in jobs)


def manifest_name(inv, key):
    name = "ci-" + key.replace("_", "-") + "-manifest"
    job = FIXED[name][0]
    attempt = latest_attempt(inv, job, inv["attempt"])
    return physical_name({"run_id": inv["run_id"], "producer_attempt": attempt, "logical_job_key": job,
                          "matrix_key": "single", "role": "initial", "canonical": name}, "result")


def checked_rows(doc, folder):
    """Cross-check case identity, outcome and raw exit with the actual uploaded bytes."""
    name = doc["canonical"]
    job, files = contract(name)
    require(set(files) == set(doc["files"]) and doc["logical_job_key"] == job, "wrong report contract")
    verify_files(folder, doc["files"])
    if name in FIXED:
        require(not doc["executions"], "unexpected game records")
        return
    retry = RETRY.fullmatch(name)
    source = retry[1] if retry else name
    game = GAME.fullmatch(source)
    cases = list(report_rows(folder, files[0], doc["files"][files[0]]))
    rows = doc["executions"]
    require(len(cases) == len(rows) and (not retry or len(rows) == 1), "incomplete execution records")
    code = None
    if game[1] == "integration":
        code = read_bytes(folder / "exit-code.txt", 32).strip()
        require(code == (b"1" if any(status in ("failed", "error") for _, status in cases) else b"0"),
                "exit disagrees with report")
    elif retry:
        code = read_bytes(folder / "exit-code.txt", 32).strip()
        require(re.fullmatch(rb"[0-9]{1,3}", code), "invalid smoke retry exit")
    for row, (case, status) in zip(rows, cases):
        require(all(row[key] == doc[key] for key in (*KEY[:4], *IDENTITY[:3]))
                and row["role"] == doc["role"]
                and row["case"] == case and row["outcome"] == status and row["logical_source"] == source
                and row["runner_class"] == game[2] and row["report_file"] == files[0]
                and row["matrix_key"] == (retry_key(source, case) if retry else game[3])
                and row["report_sha256"] == doc["files"][files[0]], "record does not match report")
        if code is None:
            require(status == {0: "passed", 77: "skipped"}.get(row["raw_exit"], "failed"), "wrong smoke exit")
        else:
            require(row["raw_exit"] == int(code), "wrong shard exit")
            if game[1] == "smoke":
                require(status == {0: "passed", 77: "skipped"}.get(row["raw_exit"], "failed"), "wrong smoke retry exit")


def selected_documents(docs):
    """Select immutable producer records. Never rewrite a producer's claims."""
    selected = {}
    for doc in sorted(docs, key=lambda item: item["producer_attempt"]):
        name = doc["canonical"]
        retry = RETRY.fullmatch(name)
        if retry:
            require(len(doc["executions"]) == 1, "invalid isolated execution inventory")
        for row in doc["executions"]:
            require(row["execution_id"] == execution_id(row) and row["role"] == doc["role"],
                    "changed execution ID or role")
            if not retry:
                require(row["role"] == "initial" and row["original_execution_id"] is None
                        and row["original_report_sha256"] == row["report_sha256"], "invalid raw shard claims")
        key = (doc["logical_job_key"], doc["matrix_key"])
        if key in selected:
            prior = selected[key]
            require(prior["producer_attempt"] < doc["producer_attempt"], "duplicate producer")
            if GAME.fullmatch(name):
                require({row["case"] for row in prior["executions"]} == {row["case"] for row in doc["executions"]},
                        "changed rerun inventory")
        selected[key] = doc
    originals = {row["execution_id"] for doc in selected.values() if GAME.fullmatch(doc["canonical"])
                 for row in doc["executions"]}
    return [doc for doc in selected.values() if not RETRY.fullmatch(doc["canonical"])
            or doc["executions"][0]["original_execution_id"] in originals]


def producer_references(selected):
    """Make inheritance explicit even when the consumer alone was rerun."""
    refs = {}
    for doc in selected:
        name = doc["canonical"]
        require(name not in refs, "ambiguous canonical producer")
        refs[name] = {"producer_attempt": doc["producer_attempt"], "job_id": doc["job_id"],
                      "result_id": doc["result_artifact"]["id"], "metadata_id": doc["metadata_artifact"]["id"]}
    return refs


def dependencies(name):
    if name == "backend-integration-results-linux":
        return BUILDS
    if RETRY.fullmatch(name):
        if name.startswith("smoke-"):
            return SMOKE_BUILDS | {"collect-smoke-rechecks"}
        return BUILDS | {"collect-integration-rechecks"}
    if GAME.fullmatch(name):
        return (SMOKE_BUILDS if name.startswith("smoke-") else BUILDS) | {"classify-changes"}
    return set()


def collector_inputs(docs, kind="integration"):
    return producer_references([doc for doc in docs if doc["canonical"] == ROUTING
                                or doc["canonical"].startswith(kind + "-results-")])


def manifest_outputs(doc):
    """Read the exact payload of one manifest producer, including old attempts."""
    text = doc.get("manifest_text")
    filename, = FIXED[doc["canonical"]][1]
    require(isinstance(text, str), "missing historical manifest")
    data = text.encode("utf-8")
    require(digest(data) == doc["files"][filename], "changed historical manifest")
    return parse_manifest(data)


def routed_shards(outputs, collecting, collector_kind="integration"):
    """Map each routed shard to its exact lane, backend and file or script inventory."""
    sources = {} if collecting and collector_kind == "smoke" else selected_sources(outputs)
    if not collecting or collector_kind == "smoke":
        sources.update(selected_smoke_sources(outputs))
    return sources


def check_shard(doc, sources):
    name = doc["canonical"]
    require(name in sources, "unrouted historical shard")
    runner, backend, files = sources[name]
    rows = doc["executions"]
    inventory = {row["case"] if backend == "script" else row["case"].split("::")[0] for row in rows}
    require(rows and inventory == files
            and all(row["runner_class"] == runner and row["selected_backend"] == backend for row in rows),
            "wrong historical shard selection")


def execution_histories(docs, run_id, attempt):
    grouped = defaultdict(list)
    for doc in docs:
        for row in doc["executions"]:
            grouped[row["logical_source"], row["case"]].append(row)
    result = {}
    lanes = set()
    for key, rows in grouped.items():
        lane = ((rows[0]["runner_class"], rows[0]["effective_backend"], key[1])
                if key[0].startswith("smoke-") else (rows[0]["selected_backend"], key[1]))
        require(lane not in lanes, "case selected more than once in the same backend")
        lanes.add(lane)
        result[key] = case_history(rows, run_id=run_id, attempt=attempt)
    return result


def collector_dispatch(index, doc, routes):
    """Replay only the original shards visible when this collector froze its inputs."""
    through = doc["producer_attempt"]
    smoke = doc["canonical"] == SMOKE_COLLECTOR
    kind = "smoke" if smoke else "integration"
    visible = [item for item in index["producers"] if item["producer_attempt"] <= through
               and (item["canonical"] == ROUTING or item["canonical"].startswith(kind + "-results-"))]
    consumed = selected_documents(visible)
    require(doc["inputs"] == collector_inputs(consumed, kind) and ROUTING in doc["inputs"], "wrong collector input producers")
    route = doc["inputs"][ROUTING]
    job = checked_job(index, FIXED[ROUTING][0], route["producer_attempt"], through)
    require(job["job_id"] == route["job_id"] and job["conclusion"] == "success", "wrong collector route")
    sources = routes[route["job_id"]]
    originals = {item["canonical"]: item for item in consumed if item["canonical"] != ROUTING}
    require(set(originals) == {name for name in sources if name.startswith(kind + "-results-")},
            "incomplete historical collector inputs")
    histories_at_dispatch = execution_histories(visible, index["run_id"], through)
    failures = []
    for source, original in sorted(originals.items()):
        check_shard(original, sources)
        for row in original["executions"]:
            if row["outcome"] == "failed":
                failures.append({"source_artifact": source, "script" if smoke else "nodeid": row["case"], "runtime_backend": row["selected_backend"],
                                 "runner_class": row["runner_class"], "original_report_sha256": row["report_sha256"]})
    expected = (eligible_smoke_rechecks if smoke else eligible_rechecks)(failures, histories_at_dispatch)
    rows = validate_recheck_matrix(manifest_outputs(doc), expected)
    dispatch = {}
    for ordinal, row in enumerate(rows):
        source = row["source_artifact"]
        dispatch[f"{kind}-recheck-results-{source}-{ordinal}"] = histories_at_dispatch[
            source, row["script" if smoke else "nodeid"]]["executions"][-1]
    return dispatch


def validate_manifest_history(index, collecting, upstream_ids, collector_kind="integration"):
    """Require both a selection for every execution and evidence for every selection."""
    docs = index["producers"]
    routes = {}
    empty_jobs = {}
    for doc in docs:
        if doc["canonical"] == ROUTING:
            outputs = manifest_outputs(doc)
            routes[doc["job_id"]] = routed_shards(outputs, collecting, collector_kind)
            empty_jobs[doc["job_id"]] = {f"{kind}-test-{runner}" + " (${{ matrix.label }})"
                                         for kind in ("integration", "smoke") for runner in ("standard", "heavy")
                                         if not routing_rows(outputs, f"{kind}_{runner}")}
    dispatched = {}
    routed = defaultdict(set)
    completed = set()
    successful = {job["job_id"] for job in index["jobs"] if job["conclusion"] == "success"}
    for doc in docs:
        name = doc["canonical"]
        if GAME.fullmatch(name):
            route_id = upstream_ids[doc["job_id"]]
            require(route_id in routes, "missing historical routing producer")
            check_shard(doc, routes[route_id])
            routed[route_id].add(name)
        elif name in (COLLECTOR, SMOKE_COLLECTOR):
            jobs = collector_dispatch(index, doc, routes)
            if not jobs:
                empty_jobs[doc["job_id"]] = {RECHECK_PLACEHOLDERS[name]}
            if doc["job_id"] in successful:
                dispatched.update({(doc["job_id"], key): row for key, row in jobs.items()})
    for route_id, sources in routes.items():
        if route_id in successful:
            require(routed[route_id] == set(sources), "missing historical shard")
    for doc in docs:
        if RETRY.fullmatch(doc["canonical"]):
            key = (upstream_ids[doc["job_id"]], doc["canonical"])
            require(key in dispatched, "missing or changed historical dispatch")
            original = dispatched[key]
            row, = doc["executions"]
            require(row["original_execution_id"] == original["execution_id"]
                    and row["original_report_sha256"] == original["report_sha256"]
                    and all(row[field] == original[field] for field in IDENTITY), "wrong dispatched original")
            completed.add(key)
    require(completed == set(dispatched), "missing historical retry execution")
    return empty_jobs


def unused_matrix_placeholder(label, index, skipped, empty_jobs, bound_jobs):
    """Distinguish an empty selection from a collector that never reached dispatch."""
    name = (SMOKE_COLLECTOR if label.startswith("smoke-recheck (") else
            COLLECTOR if label.startswith("integration-recheck (") else ROUTING)
    job = FIXED[name][0]
    through = skipped["producer_attempt"]
    producer = checked_job(index, job, latest_attempt(index, job, through), through)
    if producer["conclusion"] == "success":
        return label in empty_jobs.get(producer["job_id"], set())

    # validate_graph has already verified the selected collector's success,
    # inputs, manifest and every dispatched execution (including zero).
    later = index["selected"].get(name)
    observed = skipped.get("observed")
    if (skipped["name"] != RECHECK_PLACEHOLDERS.get(name) or not later or later["producer_attempt"] <= through
            or producer["producer_attempt"] != through or producer["conclusion"] != "failure"
            or producer["job_id"] in bound_jobs or not observed or observed["status"] != "completed"
            or observed["runner_id"] is not None or observed["steps"]):
        return False

    # The normalized REST audit proves terminal job and step states. Require
    # exactly one skipped step for each dispatch stage, in workflow order.
    steps = producer["observed"]["steps"]
    collect = "Collect failed smoke scripts" if name == SMOKE_COLLECTOR else "Collect failed integration cases"
    stages = [collect, "Upload recheck manifest", "Upload immutable producer metadata"]
    dispatch = [step for step in steps if step["name"] in stages]
    numbers = [step["number"] for step in steps]
    return (numbers == sorted(set(numbers)) and [step["name"] for step in dispatch] == stages
            and all(step["conclusion"] == "skipped" for step in dispatch)
            and any(step["conclusion"] == "failure" and step["number"] < dispatch[0]["number"]
                    for step in steps))


def validate_graph(index, manifests, collector_kind="integration"):
    """Validate REST jobs, image producers and the collector's exact consumed set on every read."""
    collecting = COLLECTOR not in manifests and SMOKE_COLLECTOR not in manifests
    require(type(index["schema_version"]) is int and index["schema_version"] == 1
            and type(index["run_id"]) is int and index["run_id"] > 0
            and type(index["attempt"]) is int and index["attempt"] > 0
            and SHA.fullmatch(index["run_head_sha"] or ""), "invalid execution index")
    expected = os.environ.get("SOURCE_RUN_ID") or os.environ.get("CI_EXPECTED_RUN_ID")
    require(not expected or str(index["run_id"]) == expected, "wrong indexed run")
    validate_job_observations(index)
    jobs = index["jobs"]
    require(len({job["job_id"] for job in jobs}) == len(jobs)
            and all(job["run_id"] == index["run_id"] and type(job["job_id"]) is int and job["job_id"] > 0
                    and type(job["producer_attempt"]) is int and 0 < job["producer_attempt"] <= index["attempt"]
                    for job in jobs), "wrong or duplicate job identity")
    docs = index["producers"]
    selected = selected_documents(docs)
    require(index["selected"] == producer_references(selected), "missing or changed producer reference")
    bound_jobs = set()
    upstream_ids = {}
    ids = set()
    for doc in docs:
        name = doc["canonical"]
        expected_job, files = contract(name)
        number = doc["producer_attempt"]
        require(type(doc["schema_version"]) is int and doc["schema_version"] == 1
                and doc["run_id"] == index["run_id"] and doc["run_head_sha"] == index["run_head_sha"]
                and type(number) is int and 0 < number <= index["attempt"]
                and all(SHA.fullmatch(doc[field] or "") for field in IDENTITY[:3])
                and doc["logical_job_key"] == expected_job and set(doc["files"]) == set(files)
                and all(HASH.fullmatch(checksum) for checksum in doc["files"].values()), "wrong index source")
        job = checked_job(index, job_name(doc), number)
        require(job["job_id"] == doc["job_id"] and doc["job_id"] not in bound_jobs
                and job["conclusion"] in ("success", "failure"), "incomplete or duplicate producer job")
        bound_jobs.add(doc["job_id"])
        require(set(doc["upstream"]) == dependencies(name), "missing image, collector or routing reference")
        for upstream, ref in doc["upstream"].items():
            require(type(ref) is int and 0 < ref <= number, "invalid upstream attempt")
            producer = checked_job(index, upstream, ref, number)
            require(producer["conclusion"] == "success", "invalid upstream reference")
            if upstream in (FIXED[ROUTING][0], FIXED[COLLECTOR][0], FIXED[SMOKE_COLLECTOR][0]):
                upstream_ids[doc["job_id"]] = producer["job_id"]
        if name in FIXED:
            require(doc["role"] == "initial" and doc["matrix_key"] == "single" and not doc["executions"],
                    "invalid fixed producer")
        for kind in ("result", "metadata"):
            artifact = doc[kind + "_artifact"]
            require(artifact["name"] == physical_name(doc, kind) and IMAGE.fullmatch(artifact["digest"])
                    and type(artifact["id"]) is int and artifact["id"] > 0 and artifact["id"] not in ids,
                    "invalid indexed artifact")
            ids.add(artifact["id"])
        for row in doc["executions"]:
            source = RETRY.fullmatch(name)
            logical = source[1] if source else name
            game = GAME.fullmatch(logical)
            require(game and row["job_id"] == doc["job_id"]
                    and all(row[key] == doc[key] for key in (*KEY[:5], *IDENTITY[:3]))
                    and row["logical_source"] == logical and row["runner_class"] == game[2]
                    and row["matrix_key"] == (retry_key(logical, row["case"]) if source else game[3])
                    and row["report_file"] == files[0] and row["report_sha256"] == doc["files"][files[0]],
                    "wrong historical report binding")
    # PR head, tested merge and workflow can differ from one another. Compare
    # each field across all producer attempts, including inherited manifests.
    require(len({(doc["tested_checkout_sha"], doc["workflow_sha"]) for doc in docs}) == 1,
            "producer checkout or workflow changed")
    required = {ROUTING} if collecting else set(FIXED) - {SMOKE_COLLECTOR}
    if SMOKE_COLLECTOR in manifests:
        required.add(SMOKE_COLLECTOR)
    if not collecting and SMOKE_COLLECTOR not in manifests:
        require(not any(doc["canonical"] == SMOKE_COLLECTOR or doc["canonical"].startswith("smoke-recheck-")
                        for doc in docs), "missing smoke recheck manifest")
    require(required <= set(index["selected"]), "missing required fixed producer")
    for doc in selected:
        name = doc["canonical"]
        job = checked_job(index, job_name(doc), doc["producer_attempt"], index["attempt"])
        if name in FIXED:
            require(job["conclusion"] == "success", "required producer failed")
        if name in manifests:
            require(digest(read_bytes(manifests[name])) == doc["files"][FIXED[name][1][0]], "manifest digest changed")
        if name in (COLLECTOR, SMOKE_COLLECTOR):
            kind = "smoke" if name == SMOKE_COLLECTOR else "integration"
            require(doc["inputs"] == collector_inputs(selected, kind), "collector did not select current input producers")
    empty_jobs = validate_manifest_history(index, collecting, upstream_ids, collector_kind)
    for job in jobs:
        label = job["name"].split(" / ")[-1]
        if job["conclusion"] == "success" and (label == FIXED[ROUTING][0] or not collecting and
                                               label in (FIXED[COLLECTOR][0], FIXED[SMOKE_COLLECTOR][0])):
            require(job["job_id"] in bound_jobs, "missing historical manifest producer")
        prefixes = ((collector_kind + "-test-standard (", collector_kind + "-test-heavy (") if collecting else
                    ("integration-test-standard (", "integration-test-heavy (", "smoke-test-standard (",
                     "smoke-test-heavy (", "integration-recheck (", "smoke-recheck ("))
        if label.startswith(prefixes):
            require(job["job_id"] in bound_jobs
                    or job["conclusion"] == "skipped"
                    and unused_matrix_placeholder(label, index, job, empty_jobs, bound_jobs),
                    "missing historical producer")
    for doc in docs:
        if doc["canonical"].startswith(("smoke-results-", "smoke-recheck-results-")):
            # Initial live failures are deferred only after complete capture,
            # so their native job must succeed. Failed retry jobs additionally
            # need the retained API step audit to prove their failure scope.
            job = checked_job(index, job_name(doc), doc["producer_attempt"])
            if job["conclusion"] != "success":
                require(doc["canonical"].startswith("smoke-recheck-results-")
                        and len(doc["executions"]) == 1 and live_smoke_failure(doc["executions"][0]),
                        "non-live smoke producer failure")
                steps = job.get("observed", {}).get("steps", [])
                failed = [step for step in steps if step.get("conclusion") == "failure"]
                require(len(failed) == 1 and failed[0]["name"] == "Recheck failed smoke script on a fresh runner"
                        and all(step.get("status") == "completed" and step.get("conclusion") in
                                ("success", "skipped", "failure") for step in steps),
                        "missing or non-live smoke job failure scope")
    return selected


def materialize(inv, docs, raw, destination, metadata, collector=False, collector_kind="integration"):
    """Verify uploads in isolation. Promote the entire validated tree atomically."""
    snapshot = job_snapshot(inv)
    def relevant(name):
        return name.startswith(collector_kind + "-results-") if collector else "-results-" in name

    manifests = {ROUTING: metadata / "ci-routing.json"}
    if not collector:
        manifests[COLLECTOR] = metadata / "ci-rechecks.json"
        smoke_manifest = metadata / "ci-smoke-rechecks.json"
        if smoke_manifest.exists() or any(doc["canonical"] == SMOKE_COLLECTOR for doc in docs.values()):
            manifests[SMOKE_COLLECTOR] = smoke_manifest
    artifacts = inv["artifacts"]
    actual = {item["name"] for item in artifacts if relevant(item["name"])}
    require(actual == {path.name for path in raw.iterdir()}, "raw artifact inventory mismatch")
    if not collector:
        require(set(docs) == {a["name"] for a in artifacts if a["name"].startswith("ci-meta-")},
                "missing or unexpected producer metadata")
    producers = []
    for key, supplied in docs.items():
        name = supplied["canonical"]
        if not relevant(name) and name not in manifests:
            continue
        doc = deepcopy(supplied)
        require(doc["job_id"] is None, "unexpected pre-upload job ID")
        job = checked_job(inv, job_name(doc), doc["producer_attempt"])
        doc["job_id"] = job["job_id"]
        for row in doc["executions"]:
            require(row["job_id"] in (None, job["job_id"]), "wrong producer job ID")
            row["job_id"] = job["job_id"]
        physical = physical_name(doc, "result")
        doc["result_artifact"] = bind_artifact(physical, artifacts, run_id=inv["run_id"])
        doc["metadata_artifact"] = bind_artifact(key, artifacts, run_id=inv["run_id"])
        if relevant(name):
            actual.remove(physical)
            checked_rows(doc, raw / physical)
        producers.append(doc)
    require(not actual, "unindexed report artifact")
    index = snapshot
    index.update(schema_version=1, producers=producers, selected=producer_references(selected_documents(producers)))
    selected = validate_graph(index, manifests, collector_kind)
    with tempfile.TemporaryDirectory(dir=destination.parent) as temporary:
        stage = Path(temporary) / "artifacts"
        stage.mkdir()
        for doc in selected:
            if relevant(doc["canonical"]):
                shutil.copytree(raw / doc["result_artifact"]["name"], stage / doc["canonical"])
        (stage / "ci-index.json").write_text(json.dumps(index, separators=(",", ":")))
        validate_staged_reports(stage, manifests, collector_kind)
        stage.replace(destination)
    return index


def validate_staged_reports(stage, manifests, collector_kind="integration"):
    """Check routed inventories and recovery eligibility before any pass becomes visible."""
    from collect_integration_rechecks import collect_failed_rechecks
    from collect_smoke_rechecks import collect_failed_rechecks as collect_smoke
    routing = read_manifest(manifests[ROUTING])
    if COLLECTOR not in manifests and SMOKE_COLLECTOR not in manifests and collector_kind == "smoke":
        collect_smoke(stage, routing)
        return
    original = collect_failed_rechecks(stage, routing)
    records = histories(stage, routing, manifests[ROUTING], manifests.get(COLLECTOR), manifests.get(SMOKE_COLLECTOR))
    if COLLECTOR not in manifests:
        return
    validate_rechecks(stage, read_manifest(manifests[COLLECTOR]), eligible_rechecks(original, records))
    if SMOKE_COLLECTOR in manifests:
        validate_smoke_rechecks(stage, read_manifest(manifests[SMOKE_COLLECTOR]),
                               eligible_smoke_rechecks(collect_smoke(stage, routing), records))
    smoke = set()
    for runner in ("standard", "heavy"):
        for row in routing_rows(routing, "smoke_" + runner):
            name = f'smoke-results-{runner}-{row["label"]}'
            require(GAME.fullmatch(name) and name not in smoke, "invalid smoke selection")
            smoke.add(name)
            scripts = [case for case, _ in report_rows(stage / name, "smoke-results.txt")]
            require(sorted(scripts) == sorted(row["scripts"].split()), "incorrect smoke inventory")
    require(smoke == {path.name for path in stage.glob("smoke-results-*")}, "unexpected smoke results")


def histories(artifacts, routing, routing_path, recheck_path=None, smoke_recheck_path=None,
              *, collector_kind="integration"):
    """Revalidate the index against canonical reports immediately before positive credit."""
    index = strict_json(read_bytes(artifacts / "ci-index.json", 64 * 1024 * 1024))
    manifests = {ROUTING: routing_path}
    if recheck_path is not None:
        manifests[COLLECTOR] = recheck_path
    if smoke_recheck_path is not None:
        manifests[SMOKE_COLLECTOR] = smoke_recheck_path
    collecting = recheck_path is None and smoke_recheck_path is None
    require(collecting or smoke_recheck_path is not None or not has_smoke_recheck_evidence(artifacts),
            "missing smoke recheck manifest")
    if collecting and collector_kind == "smoke":
        # A collector's namespace contains only routing and raw originals.
        # Other reports in a fake/library directory are not dispatch inputs.
        producers = [doc for doc in index["producers"] if doc["canonical"] == ROUTING
                     or doc["canonical"].startswith("smoke-results-")]
        require(not any(artifacts.glob("smoke-recheck-results-*")), "unexpected retry in raw smoke inputs")
        refs = {name: ref for name, ref in index["selected"].items()
                if name == ROUTING or name.startswith("smoke-results-")}
        index = dict(index, producers=producers, selected=refs)
    selected = validate_graph(index, manifests, collector_kind)
    sources = selected_sources(routing)
    by_name = {}
    for doc in selected:
        name = doc["canonical"]
        if name in FIXED and name not in manifests:
            checked_rows(doc, artifacts / name)
        elif GAME.fullmatch(name) or RETRY.fullmatch(name):
            require(name not in by_name, "duplicate canonical report")
            by_name[name] = doc
            checked_rows(doc, artifacts / name)
            for row in doc["executions"]:
                require(not (row["logical_source"].startswith("smoke-") and row["outcome"] == "passed"
                             and row["case"] in WORKSHOP_SMOKE_FILES and row.get("smoke_child_exit") == 77),
                        "required Workshop child skip hidden by smoke pass")
                if row["logical_source"] in sources:
                    require(row["selected_backend"] == sources[row["logical_source"]][1], "wrong selected backend")
    require(set(by_name) == {folder.name for folder in artifacts.iterdir()
                             if (GAME.fullmatch(folder.name) or RETRY.fullmatch(folder.name))
                             and (not collecting or collector_kind != "smoke" or folder.name.startswith("smoke-results-"))},
            "unindexed game reports")
    return execution_histories(index["producers"], index["run_id"], index["attempt"])


def describe(history):
    trail = ", ".join(f'a{row["producer_attempt"]} {row["role"]} {row["outcome"]}'
                      for row in history["executions"])
    note = "" if history["verified"] else " (unverified runtime identity)"
    return (f'{history["classification"]} ({history["execution_count"]} executions, '
            f'{history["attempt_count"]} workflow attempts) [{trail}]{note}')


def retain_triage_reports(raw, destination):
    """Prefer the earliest readable failure per source. Never issue an index or copy a retry."""
    candidates = {}
    for path in raw.iterdir():
        match = re.fullmatch(r"(.+)-r[0-9]+-a([0-9]+)-[0-9a-f]{32}", path.name)
        name, number = (match[1], int(match[2])) if match else (path.name, 0)
        if not (GAME.fullmatch(name) or name in FIXED and "-results-" in name):
            continue
        files = contract(name)[1]
        if not path.is_dir() or path.is_symlink():
            continue
        failures = []
        for filename in files:
            if filename == "exit-code.txt" or (path / filename).is_symlink():
                continue
            try:
                failures.append(any(status in ("failed", "error") for _, status in report_rows(path, filename)))
            except (OSError, ValueError, TypeError):
                continue
        if not failures:
            continue
        rank = (not any(failures), number, path.name)
        if name not in candidates or rank < candidates[name][0]:
            candidates[name] = rank, path
    for name, (_, folder) in candidates.items():
        for filename in contract(name)[1]:
            original = folder / filename
            if original.is_file() and not original.is_symlink():
                (destination / name).mkdir(exist_ok=True)
                shutil.copyfile(original, destination / name / filename)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["prepare", "inventory", "materialize", "smoke-exit", "smoke-complete", "smoke-failure"])
    parser.add_argument("--collector", action="store_true")
    parser.add_argument("--smoke", action="store_true")
    parser.add_argument("--name")
    parser.add_argument("--exit", type=int)
    parser.add_argument("--scripts")
    parser.add_argument("--command-id")
    parser.add_argument("--operation")
    args = parser.parse_args()
    outputs = {}
    if args.command == "smoke-failure":
        call = {"kind": "live-command", "script": args.name, "command_id": args.command_id,
                "operation": args.operation, "phase": "call", "raw_exit": args.exit,
                "terminal": True, "handled": False}
        row = {"case": args.name, "phase": "script", "raw_exit": args.exit, "outcome": "failed",
               "required_skip": False, "smoke_failure": call}
        if os.environ.get("GITHUB_ACTIONS") == "true" and os.environ.get("ALPHAGSM_CI_SCRIPT") == args.name and live_smoke_failure(row):
            directory = os.environ.get("ALPHAGSM_CI_OBSERVATIONS")
            if directory:
                target = Path(directory) / (digest(args.name.encode()) + ".smoke-failure")
                target.parent.mkdir(parents=True, exist_ok=True)
                # Duplicate terminal claims are unreadable positive evidence.
                with target.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(call) + "\n")
        return
    if args.command == "smoke-complete":
        scripts = args.scripts.split()
        records = smoke_results(read_bytes(Path("smoke-results.txt")))
        exits = strict_json(read_bytes(OBS / "smoke-exits.json"))
        require(scripts and len(scripts) == len(set(scripts)) and set(records) == set(scripts) == set(exits),
                "incomplete smoke capture")
        for case, status in records.items():
            code = exits[case]
            require(type(code) is int and 0 <= code <= 255
                    and status == {0: "passed", 77: "skipped"}.get(code, "failed"), "invalid smoke capture exit")
        return
    if args.command == "smoke-exit":
        OBS.mkdir(exist_ok=True)
        path = OBS / "smoke-exits.json"
        exits = strict_json(read_bytes(path)) if path.exists() else {}
        require(args.name not in exits, "duplicate smoke script")
        exits[args.name] = args.exit
        path.write_text(json.dumps(exits))
        return
    if args.command == "prepare":
        name = args.name
        if name.startswith("ci-meta-"):
            outputs["name"] = name
        elif name.startswith(("integration-diagnostics-", "smoke-diagnostics-")) or name in ("ci-index", "ci-job-outcomes"):
            outputs["name"] = f'{name}-r{os.environ["GITHUB_RUN_ID"]}-a{os.environ["GITHUB_RUN_ATTEMPT"]}'
        else:
            outputs["name"], outputs["metadata"] = prepare(name)
    elif args.command == "inventory":
        inv = inventory(int(os.environ.get("SOURCE_RUN_ID") or os.environ["GITHUB_RUN_ID"]))
        Path("ci-inventory.json").write_text(json.dumps(inv))
        if not args.collector and not os.environ.get("SOURCE_RUN_ID"):
            snapshot = job_snapshot(inv)
            Path("ci-job-outcomes.json").write_text(json.dumps({"schema_version": 1, **snapshot}))
        keys = ["routing"] if args.collector else ["routing", "rechecks"]
        if not args.collector and jobs_named(inv, "collect-smoke-rechecks", inv["attempt"]):
            keys.append("smoke_rechecks")
        for key in keys:
            outputs[key] = manifest_name(inv, key)
    else:
        target = Path("artifacts")
        target.mkdir(exist_ok=True)
        raw = Path("raw-artifacts")
        raw.mkdir(exist_ok=True)
        try:
            inv = strict_json(read_bytes(Path("ci-inventory.json"), 64 * 1024 * 1024))
            materialize(inv, read_documents(Path("ci-producers")), raw, target, Path("ci-metadata"), args.collector,
                        "smoke" if args.smoke else "integration")
        except (KeyError, ValueError, TypeError, OSError, AttributeError) as exc:
            # Preserve originals for triage even if the ledger is incomplete. No index means no recovery.
            retain_triage_reports(raw, target)
            print(f"Incomplete execution evidence ({type(exc).__name__}). Retaining originals for triage.",
                  file=sys.stderr)
            if args.collector:
                raise
        return
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as handle:
        for key, value in outputs.items():
            handle.write(f"{key}={value}\n")


if __name__ == "__main__":
    main()
