"""Immutable, attempt-aware CI evidence. No network, Docker or live Actions calls."""
import hashlib
from pathlib import Path

import pytest

from tests.helpers import REPO_ROOT, load_module_from_repo


SOURCE = "integration-results-standard-batch-1-of-1-docker"
CASE = "tests/integration_tests/test_alpha.py::test_lifecycle"
JOB = "integration-test-standard"
RECHECK = "integration-flake-recheck"
IMAGE = "sha256:" + "d" * 64
JOB_IMAGE = "sha256:" + "e" * 64


@pytest.fixture(scope="module")
def ledger():
    # Resolve only when the ledger contract is exercised, so the public gate and
    # reporter RED regressions remain independently runnable on the baseline.
    assert (REPO_ROOT / "scripts/ci_execution_ledger.py").is_file()
    return load_module_from_repo("execution_ledger", "scripts/ci_execution_ledger.py")


def execution(ledger, role="initial", *, attempt=1, outcome="failed", original=None):
    retry = role != "initial"
    digest = hashlib.sha256(f"{role}-{attempt}-{outcome}".encode()).hexdigest()
    row = {
        "run_id": 102, "producer_attempt": attempt, "job_id": None,
        "logical_job_key": RECHECK if retry else JOB,
        "matrix_key": ledger.retry_key(SOURCE, CASE) if retry else "batch-1-of-1-docker",
        "run_head_sha": "a" * 40, "tested_checkout_sha": "b" * 40, "workflow_sha": "c" * 40,
        "logical_source": SOURCE, "case": CASE, "role": role, "selected_backend": "docker",
        "effective_backend": "docker", "runner_class": "standard",
        "runtime": {"family": "steamcmd-linux", "game_image_id": IMAGE, "job_image_id": JOB_IMAGE,
                    "process_adapter": None, "os": "Linux", "architecture": "X64", "python_version": "3.12.9"},
        "report_file": "recheck-results.xml" if retry else "results.xml",
        "report_sha256": digest, "original_report_sha256": original["report_sha256"] if original else digest,
        "original_execution_id": original["execution_id"] if original else None,
        "required_skip": False, "phase": "call", "outcome": outcome, "raw_exit": int(outcome != "passed"),
    }
    row["execution_id"] = ledger.execution_id(row)
    return row


def test_physical_names_preserve_prior_attempts_and_separate_metadata(ledger):
    first = execution(ledger)
    second = dict(first, producer_attempt=2)
    names = [ledger.physical_name(row, kind) for row in (first, second) for kind in ("result", "metadata")]
    assert len(set(names)) == 4
    assert all(Path(name).name == name for name in names)
    assert all(name.startswith("integration-results-") for name in names[::2])
    assert all(name.startswith("ci-meta-") and "-results-" not in name for name in names[1::2])
    assert ledger.physical_name(first, "result") == names[0]
    for key, value in (("run_id", 103), ("logical_job_key", RECHECK), ("matrix_key", "another-docker"),
                       ("role", "manual")):
        assert ledger.physical_name(dict(first, **{key: value}), "result") != names[0]


@pytest.mark.parametrize(("outcomes", "classification", "attempts"), [
    (["passed"], "first-pass", 1),
    (["failed", "passed"], "passed-after-retry", 1),
    (["failed", "failed"], "persistent-failure", 1),
    (["failed", "failed", "passed"], "passed-after-retry", 2),
])
def test_history_counts_only_executions_even_on_summary_only_rerun(ledger, outcomes, classification, attempts):
    first = execution(ledger, outcome=outcomes[0])
    rows = [first]
    if len(outcomes) > 1:
        rows.append(execution(ledger, "recheck", outcome=outcomes[1], original=first))
    if len(outcomes) > 2:
        rows.append(execution(ledger, "manual", attempt=2, outcome=outcomes[2], original=first))
    history = ledger.case_history(list(reversed(rows)), run_id=102, attempt=3)
    assert history["classification"] == classification
    assert history["execution_count"] == len(outcomes)
    assert history["attempt_count"] == attempts
    assert history["executions"] == rows
    assert history["verified"]


@pytest.mark.parametrize(("field", "value"), [
    ("run_id", 103), ("run_head_sha", "b" * 40), ("tested_checkout_sha", "a" * 40),
    ("workflow_sha", "a" * 40), ("case", CASE + "_other"), ("logical_source", SOURCE + "-other"),
    ("original_report_sha256", "9" * 64), ("original_execution_id", "8" * 64),
    ("effective_backend", "process"), ("selected_backend", "auto"), ("runner_class", "heavy"),
    ("runtime.game_image_id", "sha256:" + "1" * 64), ("runtime.job_image_id", "sha256:" + "2" * 64),
    ("runtime.game_image_id", None), ("runtime.job_image_id", None), ("runtime.family", "simple-tcp"),
    ("runtime.architecture", "ARM64"), ("runtime.python_version", "3.10.2"),
    ("phase", "setup"), ("raw_exit", 1), ("producer_attempt", 4), ("job_id", JOB),
])
def test_changed_or_missing_identity_never_earns_a_recovery(ledger, field, value):
    first = execution(ledger)
    retry = execution(ledger, "recheck", outcome="passed", original=first)
    if field.startswith("runtime."):
        retry["runtime"][field.split(".")[1]] = value
    else:
        retry[field] = value
    retry["execution_id"] = ledger.execution_id(retry)
    with pytest.raises(ValueError):
        ledger.case_history([first, retry], run_id=102, attempt=2)


@pytest.mark.parametrize("damage", ["identical", "different-digest", "different-matrix", "missing-original"])
def test_duplicate_recheck_or_missing_original_is_not_history(ledger, damage):
    first = execution(ledger)
    retry = execution(ledger, "recheck", outcome="passed", original=first)
    extra = dict(retry)
    if damage == "different-digest":
        extra["report_sha256"] = "6" * 64
    if damage == "different-matrix":
        extra["matrix_key"] = "7" * 64
        extra["execution_id"] = ledger.execution_id(extra)
    rows = [retry] if damage == "missing-original" else [first, retry, extra]
    with pytest.raises(ValueError):
        ledger.case_history(rows, run_id=102, attempt=1)


def test_process_observation_requires_real_adapter_and_explicitly_inapplicable_game_image(ledger):
    first = execution(ledger, outcome="passed")
    first.update(selected_backend="auto", effective_backend="process", logical_source=SOURCE.removesuffix("-docker"),
                 matrix_key="batch-1-of-1")
    first["runtime"].update(family=None, game_image_id="inapplicable", process_adapter="screen")
    first["execution_id"] = ledger.execution_id(first)
    assert ledger.case_history([first], run_id=102, attempt=1)["verified"]
    first["runtime"]["process_adapter"] = None
    history = ledger.case_history([first], run_id=102, attempt=1)
    assert history["classification"] == "first-pass" and not history["verified"]


def test_partial_rerun_resolves_explicit_producer_attempt_and_rejects_stale_fallback(ledger):
    for key in ("classify-changes", "build-integration-image", "build-java-runtime",
                "collect-integration-rechecks", JOB):
        ref = {"run_id": 102, "producer_attempt": 1, "logical_job_key": key, "matrix_key": "selected"}
        producers = [{**ref, "job_id": 37, "conclusion": "success"}]
        assert ledger.resolve_producer(ref, producers, run_id=102, attempt=2) == producers[0]
        with pytest.raises(ValueError):
            ledger.resolve_producer(dict(ref, producer_attempt=2), producers, run_id=102, attempt=2)
        with pytest.raises(ValueError):
            ledger.resolve_producer(ref, [], run_id=102, attempt=2)
        with pytest.raises(ValueError):
            ledger.resolve_producer(ref, producers + [dict(producers[0], job_id=38)], run_id=102, attempt=2)
        newer = dict(producers[0], job_id=39, producer_attempt=2, conclusion="failure")
        with pytest.raises(ValueError):
            ledger.resolve_producer(ref, producers + [newer], run_id=102, attempt=2)


def test_artifact_binding_rejects_overwritten_names_and_missing_rest_digests(ledger):
    row = execution(ledger)
    name = ledger.physical_name(row, "result")
    artifact = {"name": name, "id": 83, "digest": "sha256:" + "4" * 64, "expired": False,
                "workflow_run": {"id": 102}}
    assert ledger.bind_artifact(name, [artifact], run_id=102)["id"] == 83
    for bad in ([], [artifact, dict(artifact, id=84)], [dict(artifact, digest=None)],
                [dict(artifact, expired=True)], [dict(artifact, workflow_run={"id": 103})]):
        with pytest.raises(ValueError):
            ledger.bind_artifact(name, bad, run_id=102)


def test_materialized_reports_require_exact_bytes_and_allowlisted_inventory(ledger, tmp_path):
    report = tmp_path / "results.xml"
    report.write_bytes(b"<testsuite/>")
    (tmp_path / "exit-code.txt").write_bytes(b"1\n")
    expected = {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in tmp_path.iterdir()}
    ledger.verify_files(tmp_path, expected)
    report.write_bytes(b"<testsuite />")
    with pytest.raises(ValueError):
        ledger.verify_files(tmp_path, expected)
    report.write_bytes(b"<testsuite/>")
    (tmp_path / "other.xml").write_bytes(report.read_bytes())
    with pytest.raises(ValueError):
        ledger.verify_files(tmp_path, expected)


def test_passed_case_in_failed_shard_keeps_its_real_producer_exit(ledger):
    first = execution(ledger, outcome="passed")
    first["raw_exit"] = 1
    # Shard/report consistency is checked against all cases before histories
    # are grouped. A sibling's failure must not turn this case into a retry.
    history = ledger.case_history([first], run_id=102, attempt=1)
    assert history["executions"][0]["raw_exit"] == 1
    assert history["classification"] == "first-pass" and history["execution_count"] == 1


def test_rerunning_a_whole_shard_adds_one_execution_for_each_case(ledger):
    for index in range(5):
        first = execution(ledger, outcome="failed" if index == 4 else "passed")
        first.update(case=CASE + str(index), raw_exit=1, report_sha256="4" * 64, original_report_sha256="4" * 64)
        first["execution_id"] = ledger.execution_id(first)
        manual = dict(first, role="manual", producer_attempt=2, original_execution_id=first["execution_id"],
                      report_sha256="5" * 64, outcome="passed", raw_exit=0)
        manual["execution_id"] = ledger.execution_id(manual)
        history = ledger.case_history([first, manual], run_id=102, attempt=2)
        assert history["execution_count"] == history["attempt_count"] == 2
        assert history["classification"] == ("passed-after-retry" if index == 4 else "first-pass")


@pytest.mark.parametrize("layout", ["flat", "multiple"])
def test_metadata_single_flat_and_multiple_directories_do_not_collide(ledger, tmp_path, layout):
    import json

    for number in range(1, 2 if layout == "flat" else 3):
        doc = {**execution(ledger, attempt=number), "schema_version": 1}
        name = ledger.physical_name(doc, "metadata")
        folder = tmp_path if layout == "flat" else tmp_path / name
        folder.mkdir(exist_ok=True)
        (folder / (name + ".json")).write_text(json.dumps(doc))
    docs = ledger.read_documents(tmp_path)
    assert sorted(doc["producer_attempt"] for doc in docs.values()) == ([1] if layout == "flat" else [1, 2])
    if layout == "multiple":
        (tmp_path / (name + ".json")).write_text(json.dumps(doc))
        with pytest.raises(ValueError):
            ledger.read_documents(tmp_path)


def test_inventory_pages_and_attempt_jobs_use_the_source_run(ledger):
    def fake_get(path):
        if not path:
            return {"id": 102, "head_sha": "1" * 40, "run_attempt": 2}
        if path.startswith("/attempts/"):
            attempt = int(path.split("/")[2])
            timestamp = f"2027-01-01T{attempt:02}:00:00Z"
            if path == f"/attempts/{attempt}":
                return {"id": 102, "head_sha": "1" * 40, "run_attempt": attempt,
                        "created_at": timestamp, "run_started_at": timestamp}
            return {"total_count": 1, "jobs": [{"id": 72 + attempt, "run_attempt": attempt, "run_id": 102,
                                                "head_sha": "1" * 40, "name": "summarize-tests",
                                                "status": "completed", "conclusion": "success",
                                                "created_at": timestamp, "started_at": timestamp,
                                                "completed_at": timestamp, "runner_id": 100 + attempt,
                                                "steps": [{"name": "Run summary", "number": 1,
                                                           "status": "completed", "conclusion": "success",
                                                           "started_at": timestamp, "completed_at": timestamp}]}]}
        assert path.startswith("/artifacts?")
        return {"total_count": 2, "artifacts": [{"id": int(path.split("=")[-1])}]}

    inv = ledger.fetch_inventory(102, fake_get)
    assert [job["job_id"] for job in inv["jobs"]] == [73, 74]
    assert [artifact["id"] for artifact in inv["artifacts"]] == [1, 2]


def test_launch_observer_uses_only_formatted_image_id_and_never_leaks_inputs(monkeypatch, tmp_path):
    import json
    from types import SimpleNamespace

    observer = load_module_from_repo("ci_observer", "src/server/ci_observation.py")
    monkeypatch.setenv("PYTEST_CURRENT_TEST", CASE + " (call)")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("ALPHAGSM_CI_OBSERVATIONS", str(tmp_path))
    monkeypatch.setenv("PRIVATE_SETTING", "secret-value")
    calls = []

    def inspect(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(stdout=IMAGE + "\n")

    monkeypatch.setattr(observer.subprocess, "run", inspect)
    observer.observe_launch(container="private-server-name", family="java")
    assert calls[0][0] == ["docker", "inspect", "--type", "container", "--format", "{{.Image}}", "private-server-name"]
    path, = tmp_path.iterdir()
    assert json.loads(path.read_text()) == {"family": "java", "effective_backend": "docker",
                                           "game_image_id": IMAGE, "process_adapter": None,
                                           "os": observer.platform.system(), "architecture": observer.platform.machine(),
                                           "python_version": observer.platform.python_version()}
    assert "private-server-name" not in path.read_text() and "secret-value" not in path.read_text()
    monkeypatch.delenv("ALPHAGSM_CI_OBSERVATIONS")
    observer.observe_launch(container="ignored", family="java")
    assert len(calls) == 1


def test_observer_failure_does_not_change_operation_or_invent_an_identity(monkeypatch, tmp_path, capsys):
    observer = load_module_from_repo("ci_observer", "src/server/ci_observation.py")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("ALPHAGSM_CI_OBSERVATIONS", str(tmp_path))

    def unavailable(*args, **kwargs):
        raise OSError("private-error")

    monkeypatch.setattr(observer.subprocess, "run", unavailable)
    observer.observe_launch(container="private-name", family="java")
    assert list(tmp_path.iterdir()) == []
    assert capsys.readouterr() == ("", "")


def test_recheck_identity_is_distinct_for_same_case_in_two_selected_lanes(ledger):
    assert ledger.retry_key(SOURCE, CASE) != ledger.retry_key(SOURCE.replace("-docker", "-process"), CASE)


@pytest.mark.parametrize("damage", ["none", "missing-image-reference", "stale-producer", "wrong-report",
                                    "missing-metadata", "extra-report", "unknown-job-id"])
def test_collector_materializes_only_validated_inherited_reports(ledger, tmp_path, damage):
    """The collector reran in attempt 2. Neither routing nor the test ran again."""
    raw, metadata, restored = (tmp_path / key for key in ("raw", "metadata", "restored"))
    raw.mkdir()
    metadata.mkdir()
    inv = {"run_id": 102, "attempt": 2, "run_head_sha": "a" * 40, "jobs": [], "artifacts": []}
    docs = {}
    build_jobs = ["build-integration-image", "build-java-runtime", "build-quake-linux-runtime",
                  "build-wine-proton-runtime", "build-simple-tcp-runtime", "build-steamcmd-linux-runtime"]

    def job(name, number=1):
        inv["jobs"].append({"job_id": len(inv["jobs"]) + 1, "run_id": 102, "name": name,
                            "producer_attempt": number, "conclusion": "success"})

    def producer(name, rows, files, refs):
        key, _ = ledger.contract(name)
        base = {field: first[field] for field in (*ledger.KEY[:5], *ledger.IDENTITY[:3])}
        doc = {**base, "job_id": None, "schema_version": 1, "canonical": name, "logical_job_key": key,
               "matrix_key": first["matrix_key"] if rows else "single", "executions": rows,
               "files": {filename: ledger.digest(data) for filename, data in files.items()}, "upstream": refs}
        if name == ledger.ROUTING:
            doc["manifest_text"] = files["ci-routing.json"].decode("utf-8")
        job(ledger.job_name(doc))
        docs[ledger.physical_name(doc, "metadata")] = doc
        for kind in ("result", "metadata"):
            inv["artifacts"].append({"id": 100 + len(inv["artifacts"]), "name": ledger.physical_name(doc, kind),
                                     "workflow_run": {"id": 102}, "expired": False, "digest": IMAGE})
        folder = raw / ledger.physical_name(doc, "result") if rows else metadata
        folder.mkdir(exist_ok=True)
        for filename, data in files.items():
            (folder / filename).write_bytes(data)
        return folder

    first = execution(ledger)
    data = b'<testsuite><testcase classname="tests.integration_tests.test_alpha" name="test_lifecycle"><failure/></testcase></testsuite>'
    first.update(report_sha256=ledger.digest(data), original_report_sha256=ledger.digest(data))
    import json
    from tests.unit_tests.test_ci_summary import context
    routing = context()["classify-changes"]["outputs"]
    routing.update(game_test_mode="targeted", has_integration_standard_tests="true",
                   integration_standard_matrix=json.dumps({"include": [{"label": first["matrix_key"],
                                                                        "runtime_backend": "docker",
                                                                        "files": CASE.split("::")[0]}]}))
    payload = json.dumps({"schema_version": 1, "outputs": routing}).encode()
    producer("ci-routing-manifest", [], {"ci-routing.json": payload}, {})
    for build in build_jobs:
        job(build)
    refs = dict.fromkeys(["classify-changes", *build_jobs], 1)
    folder = producer(SOURCE, [first], {"results.xml": data, "exit-code.txt": b"1"}, refs)
    job("collect-integration-rechecks", 2)
    if damage == "missing-image-reference":
        del refs["build-java-runtime"]
    elif damage == "stale-producer":
        job("integration-test-standard (batch-1-of-1-docker)", 2)
    elif damage == "wrong-report":
        (folder / "results.xml").write_bytes(data + b" ")
    elif damage == "missing-metadata":
        docs.popitem()
    elif damage == "extra-report":
        (folder / "extra.txt").write_text("unexpected")
    elif damage == "unknown-job-id":
        first["job_id"] = 721
    if damage != "none":
        with pytest.raises(ValueError):
            ledger.materialize(inv, docs, raw, restored, metadata, collector=True)
        return
    index = ledger.materialize(inv, docs, raw, restored, metadata, collector=True)
    assert index["attempt"] == 2
    assert len(index["producers"]) == 2
    doc = next(doc for doc in index["producers"] if doc["canonical"] == SOURCE)
    assert doc["producer_attempt"] == 1 and doc["job_id"] == 8
    assert index["selected"][SOURCE] == {"producer_attempt": 1, "job_id": 8, "result_id": 102, "metadata_id": 103}
    assert doc["result_artifact"]["id"] != doc["metadata_artifact"]["id"]
    assert (restored / SOURCE / "results.xml").read_bytes() == data
    assert {path.name for path in (restored / SOURCE).iterdir()} == {"results.xml", "exit-code.txt"}


def test_preupload_observations_come_from_checkout_and_actual_job_container(ledger, tmp_path, monkeypatch):
    import json

    monkeypatch.chdir(tmp_path)
    for key, value in {"GITHUB_RUN_ID": "102", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_JOB": JOB,
                       "CI_HEAD_SHA": "a" * 40, "CI_WORKFLOW_SHA": "c" * 40,
                       "CI_JOB_CONTAINER_ID": "job-container", "CI_BACKEND": "docker",
                       "ALPHAGSM_DIAGNOSTIC_IMAGE": "a-mutable-tag"}.items():
        monkeypatch.setenv(key, value)
    data = b'<testsuite><testcase classname="tests.integration_tests.test_alpha" name="test_lifecycle"/></testsuite>'
    (tmp_path / "results.xml").write_bytes(data)
    (tmp_path / "exit-code.txt").write_text("0")
    ledger.observe_phase(ledger.OBS, CASE, "setup", "passed")
    ledger.observe_phase(ledger.OBS, CASE, "call", "passed")
    ledger.observe_phase(ledger.OBS, CASE, "teardown", "passed")
    runtime = {"effective_backend": "docker", "family": "steamcmd-linux", "game_image_id": IMAGE,
               "process_adapter": None, "os": "Linux", "architecture": "x86_64", "python_version": "3.12.9"}
    launch = ledger.OBS / (ledger.digest(CASE.encode()) + ".launch")
    launch.write_text(json.dumps(runtime) + "\n")
    calls = []

    def output(command, **kwargs):
        calls.append(command)
        if command[0] == "git":
            assert command[-2:] == ["rev-parse", "HEAD"]
            return "b" * 40 + "\n"
        assert command == ["docker", "inspect", "--type", "container", "--format", "{{.Image}}", "job-container"]
        return JOB_IMAGE + "\n"

    monkeypatch.setattr(ledger.subprocess, "check_output", output)
    raw, meta = ledger.prepare(SOURCE)
    doc = json.loads((tmp_path / (meta + ".json")).read_text())
    row, = doc["executions"]
    assert raw == ledger.physical_name(doc, "result")
    assert doc["job_id"] is None and "result_artifact" not in doc and "metadata_artifact" not in doc
    assert (row["run_head_sha"], row["tested_checkout_sha"], row["workflow_sha"]) == ("a" * 40, "b" * 40, "c" * 40)
    assert row["report_sha256"] == hashlib.sha256(data).hexdigest()
    assert row["phase"] == "call" and row["runtime"]["job_image_id"] == JOB_IMAGE
    assert row["runtime"]["game_image_id"] == IMAGE and row["effective_backend"] == "docker"
    assert len(calls) == 2
    monkeypatch.delenv("CI_JOB_CONTAINER_ID")
    assert ledger.job_image_id() is None and len(calls) == 2
    launch.unlink()
    observed, phase, unknown, marker = ledger.observation(CASE, "passed", None)
    assert marker is False
    assert observed is None and phase == "call" and unknown["game_image_id"] is None
