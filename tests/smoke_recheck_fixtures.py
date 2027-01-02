"""Synthetic smoke evidence; callers never contact Actions or start a server."""
from copy import deepcopy
import hashlib
import json

from scripts import ci_execution_ledger as ledger
from tests.ci_execution_fixtures import fixed_producers, job_record
from tests.unit_tests.test_ci_summary import context


SCRIPT = "tests/smoke_tests/run_mumbleserver.sh"
SOURCE = "smoke-results-standard-mumble"
COLLECTOR = "ci-smoke-rechecks-manifest"
RETRY = "smoke-flake-recheck"
FAILURE = {"kind": "live-command", "script": SCRIPT, "command_id": "1" * 32, "operation": "start",
           "phase": "call", "raw_exit": 1, "terminal": True, "handled": False}


class RequiredModule:
    """Resolve new behavior in the test body, never during collection or setup."""

    def __init__(self, name, path):
        self.name = name
        self.path = path
        self.module = None

    def __getattr__(self, name):
        from tests.helpers import REPO_ROOT, load_module_from_repo

        assert (REPO_ROOT / self.path).is_file(), f"missing bounded smoke recheck module: {self.path}"
        if self.module is None:
            self.module = load_module_from_repo(self.name, self.path)
        assert hasattr(self.module, name), f"missing smoke recheck behavior: {name}"
        return getattr(self.module, name)


def routing_for(rows=None):
    routing = context()["classify-changes"]["outputs"]
    routing["game_test_mode"] = "all"
    rows = rows if rows is not None else {"standard": [{"label": "mumble", "scripts": SCRIPT}]}
    for lane in ("standard", "heavy"):
        selected = rows.get(lane, [])
        routing[f"smoke_{lane}_matrix"] = json.dumps({"include": selected})
        routing[f"has_smoke_{lane}_tests"] = str(bool(selected)).lower()
    return routing


def report(root, source=SOURCE, text=None, *, retry=False, raw_exit=0):
    folder = root / source
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "smoke-results.txt").write_text(text or f"FAILED: {SCRIPT}\n")
    if retry:
        (folder / "exit-code.txt").write_text(str(raw_exit))
    return folder


def row_for(root, source=SOURCE, script=SCRIPT, backend="process"):
    return {"source_artifact": source, "script": script, "runtime_backend": backend,
            "runner_class": source.split("-")[2],
            "original_report_sha256": hashlib.sha256((root / source / "smoke-results.txt").read_bytes()).hexdigest()}


def outputs(rows=()):
    return {"has_rechecks": str(bool(rows)).lower(), "matrix": json.dumps({"include": list(rows)}, separators=(",", ":"))}


def execution(source=SOURCE, script=SCRIPT, *, attempt=1, status="failed", original=None,
              job="smoke-test-standard", role="initial", failure=True):
    retry = job == RETRY
    checksum = hashlib.sha256(f"{source}-{script}-{status}-{attempt}-{job}".encode()).hexdigest()
    row = {"run_id": 102, "producer_attempt": attempt, "job_id": None,
           "logical_job_key": job, "matrix_key": ledger.retry_key(source, script) if retry else source.split("-", 3)[3],
           "run_head_sha": "a" * 40, "tested_checkout_sha": "b" * 40, "workflow_sha": "c" * 40,
           "logical_source": source, "case": script, "role": role, "selected_backend": "script",
           "effective_backend": "process", "runner_class": source.split("-")[2],
           "runtime": {"family": None, "game_image_id": "inapplicable", "job_image_id": "inapplicable",
                       "process_adapter": "screen", "os": "Linux", "architecture": "x86_64",
                       "python_version": "3.10.5"},
           "phase": "script", "required_skip": False, "outcome": status,
           "raw_exit": {"passed": 0, "skipped": 77}.get(status, 1),
           "report_file": "smoke-results.txt", "report_sha256": checksum,
           "original_report_sha256": original["report_sha256"] if original else checksum,
           "original_execution_id": original["execution_id"] if original else None,
           "smoke_failure": deepcopy(FAILURE) if failure and status == "failed" else None}
    row["execution_id"] = ledger.execution_id(row)
    if row["smoke_failure"]:
        row["smoke_failure"]["script"] = script
    return row


def history(row):
    return {"classification": "persistent-failure", "verified": True, "execution_count": 1,
            "attempt_count": 1, "executions": [row]}


def write_manifest(path, value):
    path.write_text(json.dumps({"schema_version": 1, "outputs": value}))
    return path


def indexed_recovery(root, *, retry_status="passed", script=SCRIPT):
    """Write the same immutable producer graph consumed by summary and reporter."""
    # A new contract must fail as an assertion on baseline, not an import error.
    canonical = f"smoke-recheck-results-{SOURCE}-0"
    assert ledger.RETRY.fullmatch(canonical), "ledger must recognize isolated smoke result producers"
    routing = routing_for({"standard": [{"label": "mumble", "scripts": script}]})
    routing["has_integration_standard_tests"] = "true"
    routing["integration_standard_matrix"] = json.dumps({"include": [{"label": "mumble-process",
        "files": "tests/integration_tests/test_mumbleserver.py", "runtime_backend": "process"}]})
    integration_source = "integration-results-standard-mumble-process"
    integration_folder = root / integration_source
    integration_folder.mkdir()
    integration_data = ('<testsuite><testcase classname="tests.integration_tests.test_mumbleserver" '
                        'name="test_lifecycle"/></testsuite>').encode()
    (integration_folder / "results.xml").write_bytes(integration_data)
    (integration_folder / "exit-code.txt").write_text("0")
    report(root, text=f"FAILED: {script}\n")
    selected = [row_for(root, script=script)]
    retry_code = {"passed": 0, "skipped": 77}.get(retry_status, 1)
    report(root, canonical, f"{retry_status.upper()}: {script}\n", retry=True, raw_exit=retry_code)
    paths = (write_manifest(root / "ci-routing.json", routing),
             write_manifest(root / "ci-rechecks.json", outputs()),
             write_manifest(root / "ci-smoke-rechecks.json", outputs(selected)))
    first = execution(script=script)
    first["report_sha256"] = first["original_report_sha256"] = selected[0]["original_report_sha256"]
    second = execution(script=script, status=retry_status, original=first, job=RETRY, role="recheck")
    second["report_sha256"] = ledger.digest((root / canonical / "smoke-results.txt").read_bytes())
    if script in ledger.WORKSHOP_SMOKE_FILES:
        first["smoke_child_exit"] = 1
        second["smoke_child_exit"] = retry_code
    index = {"schema_version": 1, "run_id": 102, "attempt": 1, "run_head_sha": "a" * 40,
             "producers": [], "jobs": []}

    def producer(name, executions, path=None):
        job, files = ledger.contract(name)
        number = 2000 + 2 * len(index["producers"])
        base = executions[0] if executions else first
        doc = {key: base[key] for key in (*ledger.KEY[:5], *ledger.IDENTITY[:3])}
        doc.update(schema_version=1, canonical=name, logical_job_key=job, job_id=number,
                   matrix_key=base["matrix_key"] if executions else "single",
                   role=base["role"] if executions else "initial", executions=executions,
                   upstream=dict.fromkeys(ledger.dependencies(name), 1), files={})
        for file in files:
            data = path.read_bytes() if path else (root / name / file).read_bytes()
            doc["files"][file] = ledger.digest(data)
        if path:
            doc["manifest_text"] = path.read_text()
        for row in executions:
            row["job_id"] = number
        for offset, kind in enumerate(("result", "metadata")):
            doc[kind + "_artifact"] = {"name": ledger.physical_name(doc, kind), "id": number + offset,
                                       "digest": "sha256:" + "8" * 64}
        index["producers"].append(doc)
        return doc

    producer(ledger.ROUTING, [], paths[0])
    producer(SOURCE, [first])
    integration_row = execution(integration_source, "tests/integration_tests/test_mumbleserver.py::test_lifecycle",
                                status="passed", job="integration-test-standard")
    integration_row.update(selected_backend="process", phase="call", report_file="results.xml",
                           report_sha256=ledger.digest(integration_data),
                           original_report_sha256=ledger.digest(integration_data))
    integration_row["runtime"]["job_image_id"] = "sha256:" + "3" * 64
    integration_row["execution_id"] = ledger.execution_id(integration_row)
    producer(integration_source, [integration_row])
    integration = producer(ledger.COLLECTOR, [], paths[1])
    integration["inputs"] = ledger.collector_inputs(index["producers"][:3])
    smoke = producer(COLLECTOR, [], paths[2])
    smoke["inputs"] = ledger.producer_references(index["producers"][:2])
    producer(canonical, [second])
    index["producers"].extend(fixed_producers(root))
    index["jobs"] = [{"name": name, "run_id": 102, "producer_attempt": 1,
                      "job_id": number, "conclusion": "success"}
                     for number, name in enumerate(sorted(ledger.BUILDS), 30)]
    index["jobs"].extend(job_record(doc) for doc in index["producers"])
    index["selected"] = ledger.producer_references(index["producers"])
    (root / "ci-index.json").write_text(json.dumps(index))
    return routing, selected, paths, index


def audit_index(index, *, failed_job=None, failed_step=None):
    """Retain actual REST-shaped step audits, including a failed post-upload step."""
    attempts = sorted({row["producer_attempt"] for row in index["jobs"]})
    index["job_attempts"] = [{"id": 102, "head_sha": "a" * 40, "run_attempt": number,
                              "job_count": sum(job["producer_attempt"] == number for job in index["jobs"]),
                              "created_at": f"2027-01-01T0{number}:00:00Z",
                              "run_started_at": f"2027-01-01T0{number}:00:00Z"} for number in attempts]
    observations = []
    for job in index["jobs"]:
        number = job["producer_attempt"]
        timestamp = f"2027-01-01T0{number}:01:00Z"
        finish = f"2027-01-01T0{number}:02:00Z"
        names = (["Checkout AlphaGSM code", "Install dependencies", "AlphaGSM Smoke Tests",
                  "Upload smoke test results", "Upload immutable producer metadata",
                  "Upload structured failure diagnostics", "Post Checkout AlphaGSM code"]
                 if job["name"].startswith("smoke-test-") else ["Fixture command"])
        is_failed = job["name"] == failed_job
        observation = {"id": job["job_id"], "run_id": 102, "run_attempt": number, "head_sha": "a" * 40,
                       "name": job["name"], "status": "completed", "conclusion": "failure" if is_failed else "success",
                       "created_at": timestamp, "started_at": timestamp, "completed_at": finish,
                       "runner_id": job["job_id"] + 5000,
                       "steps": [{"name": name, "number": offset, "status": "completed",
                                  "conclusion": "failure" if is_failed and name == failed_step else "success",
                                  "started_at": timestamp, "completed_at": finish}
                                 for offset, name in enumerate(names, 1)]}
        observations.append(observation)
    jobs, aliases = ledger.normalize_jobs(102, "a" * 40, index["attempt"], index["job_attempts"], observations)
    index["jobs"], index["job_aliases"] = jobs, aliases
    return index
