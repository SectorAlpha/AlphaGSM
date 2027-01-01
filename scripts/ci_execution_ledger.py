"""File-backed execution evidence shared by Actions producers and read-only consumers."""
from __future__ import annotations

import argparse
from collections import defaultdict
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ci_recovery_evidence import (outcome, parse_cases, pytest_nodeid_from_testcase, read_bytes,
                                  selected_sources, smoke_record, strict_json)

SHA = re.compile("[a-f0-9]{40}")
HASH = re.compile("[a-f0-9]{64}")
IMAGE = re.compile("sha256:[a-f0-9]{64}")
GAME = re.compile(r"(integration|smoke)-results-(standard|heavy)-([A-Za-z0-9_-]{1,200})")
RETRY = re.compile(r"integration-recheck-results-(integration-results-(?:standard|heavy)-[A-Za-z0-9_-]{1,200})-([0-9]+)")
FIXED = {
    "windows-native-unit-results-windows": ("windows-native-unit", ["windows-native-unit-results.xml"]),
    "backend-integration-results-linux": ("backend-integration-test", ["backend-process-results.xml", "backend-docker-results.xml"]),
    "ci-routing-manifest": ("classify-changes", ["ci-routing.json"]),
    "ci-rechecks-manifest": ("collect-integration-rechecks", ["ci-rechecks.json"]),
}
IDENTITY = ("run_head_sha", "tested_checkout_sha", "workflow_sha", "logical_source", "case",
            "runner_class", "selected_backend", "effective_backend", "runtime")
KEY = ("run_id", "producer_attempt", "logical_job_key", "matrix_key", "role", "logical_source", "case")
OBS = Path("ci-observations")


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
    require(set(path.name for path in folder.iterdir()) == set(expected), "unexpected producer inventory")
    for name, checksum in expected.items():
        path = folder / name
        require(path.is_file() and not path.is_symlink() and digest(read_bytes(path)) == checksum,
                "changed report bytes")


def runtime_observed(row):
    runtime = row["runtime"]
    backend = row["effective_backend"]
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
    rows = sorted(records, key=lambda row: (row["producer_attempt"], row["logical_job_key"] == "integration-flake-recheck"))
    require(rows, "missing case history")
    first = rows[0]
    original = None
    slots = set()
    verified = True
    for row in rows:
        number = row["producer_attempt"]
        retry = row["logical_job_key"] == "integration-flake-recheck"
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
            require(row["role"] == ("recheck" if retry and number == original["producer_attempt"] else "manual")
                    and row["original_execution_id"] == original["execution_id"]
                    and row["original_report_sha256"] == original["report_sha256"]
                    and all(row[key] == original[key] for key in IDENTITY), "execution lineage or runtime changed")
            if retry:
                require(original["outcome"] == "failed" and original["raw_exit"] == 1
                        and original["phase"] == "call" and row["phase"] == "call"
                        and row["raw_exit"] == (0 if row["outcome"] == "passed" else 1),
                        "invalid isolated recheck")
        if not retry:
            original = row
        verified = verified and runtime_observed(row)
    failed = any(row["outcome"] in ("failed", "error") for row in rows)
    classification = ("skipped" if rows[-1]["outcome"] == "skipped" else "first-pass" if not failed else
                      "passed-after-retry" if rows[-1]["outcome"] == "passed" else "persistent-failure")
    if classification == "passed-after-retry":
        require(verified and all(row["outcome"] != "error" for row in rows), "unobserved recovery identity")
    return {"classification": classification, "execution_count": len(rows), "verified": verified,
            "attempt_count": len({row["producer_attempt"] for row in rows}), "executions": rows}


def observe_phase(folder, case, phase, result):
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / (digest(case.encode()) + ".phase")).open("a", encoding="utf-8") as target:
        target.write(json.dumps([phase, result]) + "\n")


def observation(case, status, job_image):
    key = digest(case.encode())
    def lines(extension):
        path = OBS / (key + extension)
        return [strict_json(line) for line in read_bytes(path, 65536).splitlines()] if path.exists() else []

    launches = lines(".launch")
    launch = launches[0] if launches and all(item == launches[0] for item in launches) else {}
    phases = lines(".phase")
    relevant = [phase for phase, value in phases if value == ("failed" if status == "error" else status)
                and (phase != "call" if status == "error" else phase == "call")]
    phase = "script" if case.endswith(".sh") else relevant[0] if len(relevant) == 1 else None
    runtime = {key: launch.get(key) for key in ("family", "game_image_id", "process_adapter",
                                                "os", "architecture", "python_version")}
    runtime["job_image_id"] = job_image
    return launch.get("effective_backend"), phase, runtime


def report_rows(folder, name):
    if name == "smoke-results.txt":
        for line in read_bytes(folder / name).decode().splitlines():
            status, script = smoke_record(line)
            yield script, status.lower()
    else:
        for case in parse_cases(read_bytes(folder / name)):
            yield pytest_nodeid_from_testcase(case), outcome(case)


def contract(name):
    if name in FIXED:
        return FIXED[name]
    if RETRY.fullmatch(name):
        return "integration-flake-recheck", ["recheck-results.xml", "exit-code.txt"]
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
    doc = {"schema_version": 1, **base, "canonical": name, "files": {f: digest(read_bytes(Path(f))) for f in files},
           "executions": [], "upstream": {}}
    if game:
        doc["upstream"] = {key.removeprefix("CI_REF_").lower().replace("_", "-"): int(value)
                           for key, value in env.items() if key.startswith("CI_REF_") and value}
        report = files[0]
        smoke = game[1] == "smoke"
        image = "inapplicable" if smoke else job_image_id()
        exits = strict_json(read_bytes(OBS / "smoke-exits.json")) if smoke else {}
        for case, status in report_rows(Path("."), report):
            effective, phase, runtime = observation(case, status, image)
            row = {**base, "logical_source": source, "case": case, "selected_backend": env["CI_BACKEND"],
                   "effective_backend": effective, "runner_class": game[2], "runtime": runtime, "phase": phase,
                   "outcome": status, "raw_exit": exits[case] if smoke else int(read_bytes(Path("exit-code.txt"), 32)),
                   "report_file": report, "report_sha256": doc["files"][report],
                   "original_report_sha256": env["CI_ORIGINAL_DIGEST"] if retry else doc["files"][report],
                   "original_execution_id": env["CI_ORIGINAL_ID"] if retry else None}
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


def fetch_inventory(run_id, get):
    """Read all artifact pages and each producer attempt, including failed jobs."""
    run = get("")
    require(run["id"] == run_id and SHA.fullmatch(run["head_sha"]), "wrong source run")

    def pages(endpoint, field):
        result = []
        for page in range(1, 101):
            data = get(f"/{endpoint}?per_page=100&page={page}")
            result.extend(data[field])
            if len(result) >= data["total_count"]:
                require(len(result) == data["total_count"], "changing REST inventory")
                return result
            require(data[field], "incomplete REST inventory")
        raise ValueError("REST page budget exceeded")

    jobs = []
    for number in range(1, run["run_attempt"] + 1):
        for job in pages(f"attempts/{number}/jobs", "jobs"):
            require(job["run_id"] == run_id and job["run_attempt"] == number, "wrong job attempt")
            jobs.append({"job_id": job["id"], "producer_attempt": number, "name": job["name"],
                         "conclusion": job["conclusion"], "run_id": run_id})
    return {"run_id": run_id, "attempt": run["run_attempt"], "run_head_sha": run["head_sha"],
            "jobs": jobs, "artifacts": pages("artifacts", "artifacts")}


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
    name = "ci-" + key + "-manifest"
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
    cases = list(report_rows(folder, files[0]))
    rows = doc["executions"]
    require(len(cases) == len(rows) and (not retry or len(rows) == 1), "incomplete execution records")
    code = None
    if game[1] == "integration":
        code = read_bytes(folder / "exit-code.txt", 32).strip()
        require(code == (b"1" if any(status in ("failed", "error") for _, status in cases) else b"0"),
                "exit disagrees with report")
    for row, (case, status) in zip(rows, cases):
        require(all(row[key] == doc[key] for key in (*KEY[:4], *IDENTITY[:3]))
                and (row["role"] == doc["role"] or row["role"] == "manual" and not retry)
                and row["case"] == case and row["outcome"] == status and row["logical_source"] == source
                and row["runner_class"] == game[2] and row["report_file"] == files[0]
                and row["matrix_key"] == (retry_key(source, case) if retry else game[3])
                and row["report_sha256"] == doc["files"][files[0]], "record does not match report")
        if code is None:
            require(status == {0: "passed", 77: "skipped"}.get(row["raw_exit"], "failed"), "wrong smoke exit")
        else:
            require(row["raw_exit"] == int(code), "wrong shard exit")


def selected_documents(docs):
    """Keep one actual producer per logical job/matrix, retaining previous records separately."""
    selected = {}
    for doc in sorted(docs, key=lambda item: item["producer_attempt"]):
        if RETRY.fullmatch(doc["canonical"]):
            require(len(doc["executions"]) == 1, "invalid isolated execution inventory")
        key = (doc["logical_job_key"], doc["matrix_key"])
        if key in selected:
            prior = selected[key]
            require(prior["producer_attempt"] < doc["producer_attempt"], "duplicate producer")
            if GAME.fullmatch(doc["canonical"]):
                previous = {row["case"]: row for row in prior["executions"]}
                require(set(previous) == {row["case"] for row in doc["executions"]}, "changed rerun inventory")
                for row in doc["executions"]:
                    original = previous[row["case"]]
                    row.update(role="manual", original_execution_id=original["execution_id"],
                               original_report_sha256=original["report_sha256"])
                    row["execution_id"] = execution_id(row)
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


def materialize(inv, docs, raw, destination, metadata, collector=False):
    """Bind both uploads, then reconstruct canonical report directories without sidecars."""
    run_id, attempt = inv["run_id"], inv["attempt"]
    artifacts = inv["artifacts"]
    def relevant(name):
        return name.startswith("integration-results-") if collector else "-results-" in name

    actual = {item["name"] for item in artifacts if relevant(item["name"])}
    require(actual == {path.name for path in raw.iterdir()}, "raw artifact inventory mismatch")
    # The collector runs concurrently with native jobs. Its own result and
    # routing producers are required below, independently of native uploads.
    if not collector:
        require(set(docs) == {a["name"] for a in artifacts if a["name"].startswith("ci-meta-")},
                "missing or unexpected producer metadata")
    producers = []
    by_job = set()
    for key, doc in docs.items():
        name = doc["canonical"]
        if not relevant(name) and name not in (["ci-routing-manifest"] if collector else ["ci-routing-manifest", "ci-rechecks-manifest"]):
            continue
        number = doc["producer_attempt"]
        expected_job, expected_files = contract(name)
        require(doc["logical_job_key"] == expected_job and set(doc["files"]) == set(expected_files)
                and doc["job_id"] is None and type(number) is int, "invalid producer document")
        require(doc["run_id"] == run_id and 0 < number <= attempt and doc["run_head_sha"] == inv["run_head_sha"]
                and all(SHA.fullmatch(doc[field]) for field in IDENTITY[:3]), "wrong producer source")
        job = checked_job(inv, job_name(doc), number)
        require(job["job_id"] not in by_job and job["conclusion"] in ("success", "failure"),
                "incomplete or duplicate producer job")
        by_job.add(job["job_id"])
        doc["job_id"] = job["job_id"]
        for row in doc["executions"]:
            require(row["job_id"] in (None, job["job_id"]), "wrong producer job ID")
            row["job_id"] = job["job_id"]
        for upstream, ref in doc["upstream"].items():
            require(type(ref) is int and 0 < ref <= number
                    and checked_job(inv, upstream, ref, number)["conclusion"] == "success", "invalid upstream reference")
        if GAME.fullmatch(name) or RETRY.fullmatch(name):
            refs = {"build-quake-linux-runtime", "build-simple-tcp-runtime", "build-steamcmd-linux-runtime",
                    "build-wine-proton-runtime"}
            if not name.startswith("smoke-"):
                refs.update(("build-java-runtime", "build-integration-image"))
            refs.add("collect-integration-rechecks" if RETRY.fullmatch(name) else "classify-changes")
            require(set(doc["upstream"]) == refs, "missing image or routing reference")
        physical = physical_name(doc, "result")
        doc["result_artifact"] = bind_artifact(physical, artifacts, run_id=run_id)
        doc["metadata_artifact"] = bind_artifact(key, artifacts, run_id=run_id)
        if relevant(name):
            actual.remove(physical)
            checked_rows(doc, raw / physical)
        producers.append(doc)
    require(not actual, "unindexed report artifact")
    for job in inv["jobs"]:
        label = job["name"].split(" / ")[-1]
        if (label.startswith(("integration-test-standard (", "integration-test-heavy ("))
                or not collector and label.startswith(("smoke-test-standard (", "smoke-test-heavy (", "integration-recheck ("))):
            require(job["job_id"] in by_job, "missing historical producer")
    selected = selected_documents(producers)
    for doc in selected:
        name = doc["canonical"]
        require(doc["producer_attempt"] == latest_attempt(inv, job_name(doc), attempt), "stale producer")
        if name in FIXED:
            require(checked_job(inv, job_name(doc), doc["producer_attempt"])["conclusion"] == "success",
                    "required producer failed")
        if relevant(name):
            shutil.copytree(raw / doc["result_artifact"]["name"], destination / name)
        else:
            require(doc["role"] == "initial" and doc["matrix_key"] == "single" and not doc["executions"],
                    "invalid manifest producer")
            for filename, checksum in doc["files"].items():
                require(filename in contract(name)[1] and digest(read_bytes(metadata / filename)) == checksum,
                        "manifest digest changed")
    required = {"ci-routing-manifest"} if collector else {"ci-routing-manifest", "ci-rechecks-manifest"}
    require(required <= {doc["canonical"] for doc in selected}, "missing manifest producer")
    # Job outcomes survive even when release binary retention expires. The
    # snapshot makes no claim about historical binary payload availability.
    return {"schema_version": 1, "run_id": run_id, "attempt": attempt, "run_head_sha": inv["run_head_sha"],
            "producers": producers, "selected": producer_references(selected), "jobs": inv["jobs"]}


def histories(artifacts, routing, index_path=None):
    """Revalidate the index against canonical reports immediately before positive credit."""
    index = strict_json(read_bytes(index_path or artifacts / "ci-index.json", 64 * 1024 * 1024))
    require(type(index["schema_version"]) is int and index["schema_version"] == 1
            and type(index["run_id"]) is int and index["run_id"] > 0
            and type(index["attempt"]) is int and index["attempt"] > 0
            and SHA.fullmatch(index["run_head_sha"] or ""), "invalid execution index")
    expected = os.environ.get("SOURCE_RUN_ID") or os.environ.get("CI_EXPECTED_RUN_ID")
    require(not expected or str(index["run_id"]) == expected, "wrong indexed run")
    producers = index["producers"]
    selected = selected_documents(producers)
    require(index["selected"] == producer_references(selected), "missing or changed producer reference")
    sources = selected_sources(routing)
    grouped = defaultdict(list)
    by_name = {}
    ids = set()
    for doc in producers:
        require(type(doc["schema_version"]) is int and doc["schema_version"] == 1
                and doc["run_id"] == index["run_id"] and doc["run_head_sha"] == index["run_head_sha"]
                and type(doc["producer_attempt"]) is int and 0 < doc["producer_attempt"] <= index["attempt"],
                "wrong index source")
        for kind in ("result", "metadata"):
            artifact = doc[kind + "_artifact"]
            require(artifact["name"] == physical_name(doc, kind) and IMAGE.fullmatch(artifact["digest"])
                    and type(artifact["id"]) is int and artifact["id"] > 0 and artifact["id"] not in ids,
                    "invalid indexed artifact")
            ids.add(artifact["id"])
        for row in doc["executions"]:
            require(row["job_id"] == doc["job_id"] and row["producer_attempt"] == doc["producer_attempt"]
                    and row["report_sha256"] == doc["files"][row["report_file"]], "wrong historical report binding")
            grouped[row["logical_source"], row["case"]].append(row)
    for doc in selected:
        name = doc["canonical"]
        if GAME.fullmatch(name) or RETRY.fullmatch(name):
            require(name not in by_name, "duplicate canonical report")
            by_name[name] = doc
            checked_rows(doc, artifacts / name)
            for row in doc["executions"]:
                if row["logical_source"] in sources:
                    require(row["selected_backend"] == sources[row["logical_source"]][1], "wrong selected backend")
    require(set(by_name) == {folder.name for folder in artifacts.iterdir()
                             if GAME.fullmatch(folder.name) or RETRY.fullmatch(folder.name)}, "unindexed game reports")
    result = {}
    lanes = set()
    for key, rows in grouped.items():
        lane = (rows[0]["selected_backend"], key[1])
        require(lane not in lanes, "case selected more than once in the same backend")
        lanes.add(lane)
        result[key] = case_history(rows, run_id=index["run_id"], attempt=index["attempt"])
    return result


def describe(history):
    trail = ", ".join(f'a{row["producer_attempt"]} {row["role"]} {row["outcome"]}'
                      for row in history["executions"])
    return (f'{history["classification"]} ({history["execution_count"]} executions, '
            f'{history["attempt_count"]} workflow attempts) [{trail}]')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["prepare", "inventory", "materialize", "smoke-exit"])
    parser.add_argument("--collector", action="store_true")
    parser.add_argument("--name")
    parser.add_argument("--exit", type=int)
    args = parser.parse_args()
    outputs = {}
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
        elif name.startswith("integration-diagnostics-") or name in ("ci-index", "ci-job-outcomes"):
            outputs["name"] = f'{name}-r{os.environ["GITHUB_RUN_ID"]}-a{os.environ["GITHUB_RUN_ATTEMPT"]}'
        else:
            outputs["name"], outputs["metadata"] = prepare(name)
    elif args.command == "inventory":
        inv = inventory(int(os.environ.get("SOURCE_RUN_ID") or os.environ["GITHUB_RUN_ID"]))
        Path("ci-inventory.json").write_text(json.dumps(inv))
        if not args.collector and not os.environ.get("SOURCE_RUN_ID"):
            snapshot = {key: inv[key] for key in ("run_id", "attempt", "run_head_sha", "jobs")}
            Path("ci-job-outcomes.json").write_text(json.dumps({"schema_version": 1, **snapshot}))
        for key in (["routing"] if args.collector else ["routing", "rechecks"]):
            outputs[key] = manifest_name(inv, key)
    else:
        target = Path("artifacts")
        target.mkdir(exist_ok=True)
        raw = Path("raw-artifacts")
        raw.mkdir(exist_ok=True)
        try:
            inv = strict_json(read_bytes(Path("ci-inventory.json"), 64 * 1024 * 1024))
            index = materialize(inv, read_documents(Path("ci-producers")), raw, target, Path("ci-metadata"), args.collector)
            (target / "ci-index.json").write_text(json.dumps(index, separators=(",", ":")))
        except (KeyError, ValueError, TypeError, OSError, AttributeError) as exc:
            # Preserve originals for triage even if the ledger is incomplete. No index means no recovery.
            for path in sorted(raw.iterdir()):
                name = re.sub(r"-r[0-9]+-a[0-9]+-[0-9a-f]{32}$", "", path.name)
                if (GAME.fullmatch(name) or name in FIXED) and not (target / name).exists():
                    for filename in contract(name)[1]:
                        original = path / filename
                        if original.is_file() and not original.is_symlink():
                            (target / name).mkdir(exist_ok=True)
                            shutil.copyfile(original, target / name / filename)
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
