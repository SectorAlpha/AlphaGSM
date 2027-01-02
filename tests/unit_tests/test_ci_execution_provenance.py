"""Exercise the real evidence readers, collector and gate against fake Actions data."""
from copy import deepcopy
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from scripts import ci_execution_ledger as ledger
from scripts import collect_integration_rechecks as collector
from scripts import ci_game_failure_issues as reporter
from scripts import run_ci_workshop_tests as workshop
from tests.ci_execution_fixtures import fixed_producers, game_index, job_record, write_index
from tests.integration_tests import workshop_ci_plugin as plugin
from tests.unit_tests import test_ci_summary as summary
from tests.unit_tests.test_ci_workshop_runner import _finish_report_hook


BUILDS = ("build-integration-image", "build-java-runtime", "build-quake-linux-runtime",
          "build-wine-proton-runtime", "build-simple-tcp-runtime", "build-steamcmd-linux-runtime")
ROUTING = "ci-routing-manifest"
COLLECTOR = "ci-rechecks-manifest"
SOURCE = "integration-results-standard-alpha-process"
CASE = "tests/integration_tests/test_alpha.py::test_lifecycle"
FAIL = ("<testsuite>" + summary.CASE.format("<failure/>") + "</testsuite>").encode()
PASS = ("<testsuite>" + summary.CASE.format("") + "</testsuite>").encode()


def artifact_links(doc, number):
    for offset, kind in enumerate(("result", "metadata")):
        doc[kind + "_artifact"] = {"name": ledger.physical_name(doc, kind), "id": number + offset,
                                   "digest": "sha256:" + "4" * 64}


def graph(root, *, failed=False, rerun=False, collecting=False):
    needs = summary.context()
    summary.select_integration(needs)
    routing = needs["classify-changes"]["outputs"]
    route, rechecks = summary.manifests(root, needs)
    summary.report(root, SOURCE, content=(FAIL if failed or rerun else PASS).decode())
    summary.report(root, SOURCE, "exit-code.txt", "1" if failed or rerun else "0")
    path = root / "ci-index.json"
    index = game_index(root, routing)
    first, = index["producers"]
    first["upstream"] = dict.fromkeys(("classify-changes", *BUILDS), 1)
    first["executions"][0]["required_skip"] = False
    index["jobs"] = [{"name": name, "run_id": 102, "producer_attempt": 1, "job_id": number,
                      "conclusion": "success"} for number, name in enumerate(BUILDS, 30)]

    def manifest(name, file, number):
        doc = {key: first[key] for key in ("run_id", "schema_version", "run_head_sha",
                                           "tested_checkout_sha", "workflow_sha")}
        doc.update(canonical=name, logical_job_key=ledger.contract(name)[0], matrix_key="single", role="initial",
                   job_id=number, producer_attempt=1, upstream={}, executions=[],
                   manifest_text=file.read_bytes().decode("utf-8"), files={file.name: ledger.digest(file.read_bytes())})
        artifact_links(doc, number * 2)
        index["producers"].append(doc)
        return doc

    route_doc = manifest(ROUTING, route, 70)
    current = first
    if rerun:
        index["attempt"] = 2
        current = deepcopy(first)
        current.update(producer_attempt=2, job_id=1003,
                       files={"results.xml": ledger.digest(PASS), "exit-code.txt": ledger.digest(b"0")})
        row, = current["executions"]
        row.update(producer_attempt=2, job_id=1003, report_sha256=ledger.digest(PASS),
                   original_report_sha256=ledger.digest(PASS), raw_exit=0, outcome="passed")
        row["execution_id"] = ledger.execution_id(row)
        artifact_links(current, 10)
        index["producers"].append(current)
        (root / SOURCE / "results.xml").write_bytes(PASS)
        (root / SOURCE / "exit-code.txt").write_bytes(b"0")
    selected = [current, route_doc]
    if not collecting:
        recheck_doc = manifest(COLLECTOR, rechecks, 71)
        recheck_doc["producer_attempt"] = index["attempt"]
        recheck_doc["inputs"] = ledger.producer_references([current, route_doc])
        artifact_links(recheck_doc, 142)
        selected.append(recheck_doc)
        fixed = fixed_producers(root)
        index["producers"].extend(fixed)
        selected.extend(fixed)
    index["selected"] = ledger.producer_references(selected)
    for doc in index["producers"]:
        index["jobs"].append({"name": ledger.job_name(doc), "run_id": 102, "job_id": doc["job_id"],
                              "conclusion": "success", "producer_attempt": doc["producer_attempt"]})
    path.write_text(json.dumps(index))
    return needs, index


def by_name(index, name):
    return next(doc for doc in index["producers"] if doc["canonical"] == name)


@pytest.mark.parametrize("damage", [
    "no-jobs", "wrong-job", "missing-upstream", "wrong-image-attempt", "no-routing", "no-collector",
    "wrong-routing-digest", "wrong-collector-digest", "missing-input", "extra-input", "different-input",
])
def test_gate_revalidates_jobs_and_exact_collector_inputs(tmp_path, damage):
    needs, index = graph(tmp_path)
    summary.backend(tmp_path)
    assert summary.gate(tmp_path, needs).returncode == 0
    source = by_name(index, SOURCE)
    collector_doc = by_name(index, COLLECTOR)
    if damage == "no-jobs":
        del index["jobs"]
    elif damage == "wrong-job":
        next(job for job in index["jobs"] if job["job_id"] == source["job_id"])["job_id"] = 319
    elif damage == "missing-upstream":
        del source["upstream"]
    elif damage == "wrong-image-attempt":
        source["upstream"]["build-integration-image"] = 2
    elif damage in ("no-routing", "no-collector"):
        name = ROUTING if damage == "no-routing" else COLLECTOR
        index["producers"].remove(by_name(index, name))
        del index["selected"][name]
    elif damage == "wrong-routing-digest":
        by_name(index, ROUTING)["files"]["ci-routing.json"] = "8" * 64
    elif damage == "wrong-collector-digest":
        collector_doc["files"]["ci-rechecks.json"] = "9" * 64
    elif damage == "missing-input":
        del collector_doc["inputs"][SOURCE]
    elif damage == "extra-input":
        collector_doc["inputs"]["integration-results-standard-extra"] = index["selected"][SOURCE]
    else:
        collector_doc["inputs"][SOURCE]["result_id"] = 810
    (tmp_path / "ci-index.json").write_text(json.dumps(index))
    result = summary.gate(tmp_path, needs)
    assert result.returncode == 1, result.stdout + result.stderr


def test_collector_cannot_silently_switch_from_inherited_original_to_newer_pass(tmp_path):
    needs, index = graph(tmp_path, rerun=True)
    summary.backend(tmp_path)
    collector_doc = by_name(index, COLLECTOR)
    collector_doc["inputs"].update(ledger.producer_references([by_name(index, SOURCE)]))
    (tmp_path / "ci-index.json").write_text(json.dumps(index))
    result = summary.gate(tmp_path, needs)
    assert result.returncode == 1, result.stdout + result.stderr


@pytest.mark.parametrize("field", ["original_execution_id", "original_report_sha256", "execution_id", "role"])
def test_shard_selection_rejects_bad_claims_instead_of_repairing_them(tmp_path, field):
    _, index = graph(tmp_path, rerun=True)
    latest = next(doc for doc in index["producers"] if doc["job_id"] == 1003)
    latest["executions"][0][field] = "recheck" if field == "role" else "f" * 64
    before = deepcopy(index)
    with pytest.raises(ValueError):
        ledger.selected_documents(index["producers"])
    assert index == before


def test_selecting_a_rerun_leaves_original_producer_documents_unchanged(tmp_path):
    _, index = graph(tmp_path, rerun=True)
    before = deepcopy(index)
    selected = ledger.selected_documents(index["producers"])
    assert ledger.producer_references(selected) == index["selected"]
    assert index == before


def test_whole_shard_recovery_counts_the_original_failure_and_manual_pass(tmp_path):
    needs, _ = graph(tmp_path, rerun=True)
    summary.backend(tmp_path)
    result = summary.gate(tmp_path, needs)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "a1 initial failed, a2 manual passed" in result.stdout
    assert "1 initial failures" in result.stdout
    assert "0 recovered by one recheck, 1 recovered after manual reruns" in result.stdout
    assert f"{CASE} [{SOURCE}] (initial failure retained)" in result.stdout


@pytest.mark.parametrize("name", [COLLECTOR, "backend-integration-results-linux"])
def test_fixed_producers_freeze_consumed_inputs_before_upload(tmp_path, monkeypatch, name):
    _, index = graph(tmp_path, collecting=True)
    (tmp_path / "artifacts").mkdir()
    (tmp_path / "ci-index.json").rename(tmp_path / "artifacts/ci-index.json")
    monkeypatch.chdir(tmp_path)
    job, files = ledger.contract(name)
    for file in files:
        if not Path(file).exists():
            Path(file).write_bytes(PASS)
    for key, value in {"GITHUB_JOB": job, "GITHUB_RUN_ID": "102", "GITHUB_RUN_ATTEMPT": "2",
                       "CI_HEAD_SHA": "a" * 40, "CI_WORKFLOW_SHA": "c" * 40}.items():
        monkeypatch.setenv(key, value)
    if name != COLLECTOR:
        for build in BUILDS:
            monkeypatch.setenv("CI_REF_" + build.upper().replace("-", "_"), "1")
    monkeypatch.setattr(ledger.subprocess, "check_output", lambda *args, **kwargs: "b" * 40)
    _, meta = ledger.prepare(name)
    doc = json.loads(Path(meta + ".json").read_text())
    if name == COLLECTOR:
        assert doc.get("inputs") == index["selected"]
    else:
        assert doc["upstream"] == dict.fromkeys(BUILDS, 1)


def raw_rerun_without_collector(root):
    _, index = graph(root, rerun=True, collecting=True)
    inv = {key: index[key] for key in ("run_id", "attempt", "run_head_sha", "jobs")}
    inv["artifacts"] = []
    raw = root / "raw-artifacts"
    metadata = root / "ci-metadata"
    producers = root / "ci-producers"
    for directory in (raw, metadata, producers):
        directory.mkdir()
    (root / "ci-routing.json").rename(metadata / "ci-routing.json")
    docs = {}
    for doc in index["producers"]:
        result = doc.pop("result_artifact")
        meta = doc.pop("metadata_artifact")
        for link in (result, meta):
            inv["artifacts"].append({**link, "workflow_run": {"id": 102}, "expired": False})
        doc["job_id"] = None
        for row in doc["executions"]:
            row["job_id"] = None
        if doc["canonical"] == SOURCE:
            folder = raw / result["name"]
            folder.mkdir()
            (folder / "results.xml").write_bytes(FAIL if doc["producer_attempt"] == 1 else PASS)
            (folder / "exit-code.txt").write_bytes(b"1" if doc["producer_attempt"] == 1 else b"0")
        docs[meta["name"]] = doc
        (producers / (meta["name"] + ".json")).write_text(json.dumps(doc))
    (root / "ci-inventory.json").write_text(json.dumps(inv))
    return inv, docs, raw, metadata


def test_incomplete_manifest_set_never_projects_the_latest_pass(tmp_path):
    inv, docs, raw, metadata = raw_rerun_without_collector(tmp_path)
    target = tmp_path / "artifacts"
    with pytest.raises(ValueError):
        ledger.materialize(inv, docs, raw, target, metadata)
    assert not (target / SOURCE).exists()


def test_incomplete_materialization_falls_back_to_earliest_failure_for_triage(tmp_path, monkeypatch):
    raw_rerun_without_collector(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["ledger", "materialize"])
    ledger.main()
    assert not Path("artifacts/ci-index.json").exists()
    assert (Path("artifacts") / SOURCE / "results.xml").read_bytes() == FAIL
    assert (Path("artifacts") / SOURCE / "exit-code.txt").read_bytes() == b"1"


@pytest.mark.parametrize("damage", ["no-phase", "setup", "teardown", "unknown-runtime", "required-skip"])
def test_collector_never_dispatches_ineligible_failures(tmp_path, monkeypatch, damage):
    _, index = graph(tmp_path, failed=True, collecting=True)
    row = by_name(index, SOURCE)["executions"][0]
    if damage == "unknown-runtime":
        row["runtime"]["job_image_id"] = None
    elif damage == "required-skip":
        row["required_skip"] = True
    else:
        row["phase"] = None if damage == "no-phase" else damage
    (tmp_path / "ci-index.json").write_text(json.dumps(index))
    output = tmp_path / "dispatch.txt"
    manifest = tmp_path / "out.json"
    monkeypatch.setattr(sys, "argv", ["collector", str(tmp_path), "--routing-manifest",
                                     str(tmp_path / "ci-routing.json"), "--manifest", str(manifest),
                                     "--github-output", str(output)])
    assert collector.main() == 0
    assert json.loads(manifest.read_text())["outputs"]["has_rechecks"] == "false"
    assert dict(line.split("=", 1) for line in output.read_text().splitlines())["has_rechecks"] == "false"
    assert (tmp_path / SOURCE / "results.xml").read_bytes() == FAIL


def test_converted_workshop_skip_survives_phase_capture_after_observed_launch(tmp_path, monkeypatch):
    relative = "tests/integration_tests/test_tf2.py"
    nodeid = relative + "::test_required[process]"
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("ALPHAGSM_CI_WORKSHOP", "1")
    monkeypatch.setenv("ALPHAGSM_CI_OBSERVATIONS", str(tmp_path))
    report = pytest.TestReport(nodeid=nodeid, location=(relative, 1, "test_required"), keywords={},
                               outcome="skipped", longrepr="missing prerequisite", when="call")
    _finish_report_hook(SimpleNamespace(path=plugin.REPO_ROOT / relative), report)
    plugin.pytest_runtest_logreport(report)
    assert report.failed
    phase = (tmp_path / (ledger.digest(nodeid.encode()) + ".phase")).read_text()
    assert "missing prerequisite" not in phase
    assert json.loads(phase) == ["call", "failed", True]


def test_later_pass_cannot_recover_a_converted_required_skip(tmp_path):
    _, index = graph(tmp_path, rerun=True)
    first = by_name(index, SOURCE)["executions"][0]
    first["required_skip"] = True
    (tmp_path / "ci-index.json").write_text(json.dumps(index))
    summary.backend(tmp_path)
    needs = summary.context()
    summary.select_integration(needs)
    result = summary.gate(tmp_path, needs)
    assert result.returncode == 1, result.stdout + result.stderr


def test_triage_prefers_earliest_readable_failure_over_pass_and_corrupt_report(tmp_path):
    raw, target = tmp_path / "raw", tmp_path / "target"
    target.mkdir()
    for attempt, data in ((1, b"corrupt"), (2, PASS), (3, FAIL), (10, FAIL + b"\n")):
        folder = raw / f"{SOURCE}-r102-a{attempt}-{'a' * 32}"
        folder.mkdir(parents=True)
        (folder / "results.xml").write_bytes(data)
    ledger.retain_triage_reports(raw, target)
    assert (target / SOURCE / "results.xml").read_bytes() == FAIL
    assert not (target / "ci-index.json").exists()


FIXED_REPORTS = ("backend-integration-results-linux", "windows-native-unit-results-windows")


@pytest.mark.parametrize("name", [ROUTING, COLLECTOR, *FIXED_REPORTS])
@pytest.mark.parametrize("field", ["tested_checkout_sha", "workflow_sha"])
def test_rerun_rejects_mismatched_producer_source(tmp_path, name, field):
    needs, index = graph(tmp_path, rerun=True)
    baseline = summary.gate(tmp_path, needs)
    assert baseline.returncode == 0, baseline.stdout + baseline.stderr
    assert "1 recovered after manual reruns" in baseline.stdout
    doc = by_name(index, name)
    # The PR head, checkout and workflow SHAs are intentionally distinct.
    assert len({doc["run_head_sha"], doc["tested_checkout_sha"], doc["workflow_sha"]}) == 3
    doc[field] = "f" * 40
    (tmp_path / "ci-index.json").write_text(json.dumps(index))
    result = summary.gate(tmp_path, needs)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "FLAKY RECOVERED" not in result.stdout


@pytest.mark.parametrize("name", FIXED_REPORTS)
@pytest.mark.parametrize("remove_job", [False, True], ids=["job-remains", "no-job"])
def test_fixed_report_without_indexed_producer_cannot_authorize_a_pass(tmp_path, name, remove_job):
    needs, index = graph(tmp_path, rerun=True)
    baseline = summary.gate(tmp_path, needs)
    assert baseline.returncode == 0, baseline.stdout + baseline.stderr
    doc = by_name(index, name)
    assert all((tmp_path / name / file).is_file() for file in doc["files"])
    index["producers"].remove(doc)
    del index["selected"][name]
    if remove_job:
        index["jobs"] = [job for job in index["jobs"] if job["job_id"] != doc["job_id"]]
    (tmp_path / "ci-index.json").write_text(json.dumps(index))
    result = summary.gate(tmp_path, needs)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "FLAKY RECOVERED" not in result.stdout


@pytest.mark.parametrize(("name", "filename"), [
    (FIXED_REPORTS[0], "backend-process-results.xml"),
    (FIXED_REPORTS[0], "backend-docker-results.xml"),
    (FIXED_REPORTS[1], "windows-native-unit-results.xml"),
])
def test_fixed_report_bytes_are_rechecked_after_staging(tmp_path, name, filename):
    needs, index = graph(tmp_path, rerun=True)
    baseline = summary.gate(tmp_path, needs)
    assert baseline.returncode == 0, baseline.stdout + baseline.stderr
    path = tmp_path / name / filename
    assert ledger.digest(path.read_bytes()) == by_name(index, name)["files"][filename]
    # Preserve valid XML, case identities and outcomes. Only the byte binding changes.
    path.write_bytes(path.read_bytes() + b"\n")
    result = summary.gate(tmp_path, needs)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "FLAKY RECOVERED" not in result.stdout


@pytest.mark.parametrize("name", FIXED_REPORTS)
@pytest.mark.parametrize("missing", ["selected", "document"])
def test_fixed_producer_requires_both_document_and_selected_reference(tmp_path, name, missing):
    needs, index = graph(tmp_path, rerun=True)
    if missing == "selected":
        del index["selected"][name]
    else:
        index["producers"].remove(by_name(index, name))
    (tmp_path / "ci-index.json").write_text(json.dumps(index))
    result = summary.gate(tmp_path, needs)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "FLAKY RECOVERED" not in result.stdout


def test_triage_prefers_earliest_backend_docker_failure_and_keeps_both_reports(tmp_path):
    raw, target = tmp_path / "raw", tmp_path / "target"
    target.mkdir()
    name = "backend-integration-results-linux"
    for attempt, docker in ((1, PASS), (2, FAIL), (3, FAIL + b"\n")):
        folder = raw / f"{name}-r102-a{attempt}-{'a' * 32}"
        folder.mkdir(parents=True)
        (folder / "backend-process-results.xml").write_bytes(PASS + b"\n" * attempt)
        (folder / "backend-docker-results.xml").write_bytes(docker)

    ledger.retain_triage_reports(raw, target)

    assert (target / name / "backend-docker-results.xml").read_bytes() == FAIL
    assert (target / name / "backend-process-results.xml").read_bytes() == PASS + b"\n\n"
    assert not (target / "ci-index.json").exists()


@pytest.mark.parametrize("collecting", [True, False], ids=["collector", "final"])
@pytest.mark.parametrize("targeted", [True, False], ids=["targeted", "docs-only"])
def test_unselected_skipped_matrix_placeholders_need_no_producer(tmp_path, collecting, targeted):
    if targeted:
        needs, index = graph(tmp_path, collecting=collecting)
    else:
        needs = summary.context()
        route, checks = summary.manifests(tmp_path, needs)
        path = write_index(tmp_path, needs["classify-changes"]["outputs"], route, None if collecting else checks)
        index = json.loads(path.read_text())
    routing = needs["classify-changes"]["outputs"]
    args = (tmp_path, routing, tmp_path / "ci-routing.json", None if collecting else tmp_path / "ci-rechecks.json")
    original = ledger.histories(*args)
    assert set(original) == ({(SOURCE, CASE)} if targeted else set())

    # Job-level conditions can skip a matrix before Actions expands its display name.
    labels = ["integration-test-heavy (${{ matrix.label }})"]
    if not targeted:
        labels.append("integration-test-standard (${{ matrix.label }})")
    if not collecting:
        labels.extend(["smoke-test-standard (${{ matrix.label }})", "smoke-test-heavy (${{ matrix.label }})",
                       "integration-recheck (${{ matrix.runtime_backend }}: ${{ matrix.nodeid }})"])
    for number, label in enumerate(labels, 12000):
        index["jobs"].append({"run_id": 102, "producer_attempt": 1, "job_id": number,
                              "name": "validate / " + label, "conclusion": "skipped"})
    (tmp_path / "ci-index.json").write_text(json.dumps(index))
    assert ledger.histories(*args) == original


@pytest.mark.parametrize("conclusion", [None, "failure", "cancelled", "success"])
def test_unselected_matrix_placeholder_must_be_skipped(tmp_path, conclusion):
    _, index = graph(tmp_path, collecting=True)
    index["jobs"].append({"run_id": 102, "producer_attempt": 1, "job_id": 12000,
                          "name": "integration-test-heavy (${{ matrix.label }})", "conclusion": conclusion})
    with pytest.raises(ValueError):
        ledger.validate_graph(index, {ROUTING: tmp_path / "ci-routing.json"})


@pytest.mark.parametrize("name", ["integration-test-standard (${{ matrix.label }})",
                                  "integration-test-standard (alpha-process)", "integration-test-heavy (beta-docker)"])
def test_selected_or_expanded_matrix_job_cannot_skip_producer(tmp_path, name):
    _, index = graph(tmp_path, collecting=True)
    if name.startswith("integration-test-standard"):
        doc = by_name(index, SOURCE)
        index["producers"].remove(doc)
        del index["selected"][SOURCE]
        job = next(row for row in index["jobs"] if row["job_id"] == doc["job_id"])
        job.update(name=name, conclusion="skipped")
    else:
        index["jobs"].append({"run_id": 102, "producer_attempt": 1, "job_id": 12000,
                              "name": name, "conclusion": "skipped"})
    with pytest.raises(ValueError):
        ledger.validate_graph(index, {ROUTING: tmp_path / "ci-routing.json"})


RECHECK_PLACEHOLDER = "integration-recheck (${{ matrix.runtime_backend }}: ${{ matrix.nodeid }})"
RETRY = f"integration-recheck-results-{SOURCE}-0"


def set_collector_selection(root, needs, doc, selected):
    rows = [{"source_artifact": SOURCE, "nodeid": CASE, "runtime_backend": "process",
             "runner_class": "standard", "original_report_sha256": ledger.digest(FAIL)}] if selected else []
    needs["collect-integration-rechecks"]["outputs"] = {
        "has_rechecks": str(selected).lower(), "matrix": json.dumps({"include": rows})}
    needs["integration-flake-recheck"]["result"] = "success" if selected else "skipped"
    _, checks = summary.manifests(root, needs)
    doc["manifest_text"] = checks.read_bytes().decode("utf-8")
    doc["files"] = {checks.name: ledger.digest(checks.read_bytes())}


def historical_graph(root, *, first_selected=False, latest_selected=True, rerun=2):
    """A prior collector and a new manual shard with independently frozen selections."""
    needs, index = graph(root, failed=first_selected)
    prior = by_name(index, COLLECTOR)
    set_collector_selection(root, needs, prior, first_selected)
    index["jobs"].append({"job_id": 1100, "run_id": 102, "producer_attempt": 1,
                          "name": RECHECK_PLACEHOLDER, "conclusion": "skipped"})
    if rerun == 3:
        # Attempt 2 inherits attempt 1's collector and never runs a game.
        index["jobs"].append(dict(index["jobs"][-1], job_id=1101, producer_attempt=2))
    summary.report(root, SOURCE, content=(FAIL if latest_selected else PASS).decode())
    summary.report(root, SOURCE, "exit-code.txt", "1" if latest_selected else "0")
    if latest_selected:
        summary.report(root, RETRY, "recheck-results.xml", PASS.decode())
        summary.report(root, RETRY, "exit-code.txt", "0")
    routing = needs["classify-changes"]["outputs"]
    current = game_index(root, routing)["producers"]
    checks = deepcopy(prior)
    set_collector_selection(root, needs, checks, latest_selected)
    current.append(checks)
    for number, doc in enumerate(current, 1200):
        doc.update(producer_attempt=rerun, job_id=number)
        artifact_links(doc, number * 2)
        for row in doc["executions"]:
            row.update(producer_attempt=rerun, job_id=number)
            if doc["canonical"] == RETRY:
                doc["upstream"]["collect-integration-rechecks"] = rerun
                row["original_execution_id"] = current[0]["executions"][0]["execution_id"]
            row["execution_id"] = ledger.execution_id(row)
        index["jobs"].append(job_record(doc))
    checks["inputs"] = ledger.producer_references([by_name(index, ROUTING), current[0]])
    index["producers"].extend(current)
    index["attempt"] = rerun
    index["selected"] = ledger.producer_references(ledger.selected_documents(index["producers"]))
    (root / "ci-index.json").write_text(json.dumps(index))
    return needs, index


def materialize_history(root, index):
    raw, target = root / "raw", root / "restored"
    raw.mkdir()
    inv = {key: index[key] for key in ("run_id", "attempt", "run_head_sha", "jobs")}
    inv["artifacts"] = []
    docs = {}
    for doc in deepcopy(index["producers"]):
        result = doc.pop("result_artifact")
        meta = doc.pop("metadata_artifact")
        for link in (result, meta):
            inv["artifacts"].append({**link, "workflow_run": {"id": 102}, "expired": False})
        doc["job_id"] = None
        for row in doc["executions"]:
            row["job_id"] = None
        name = doc["canonical"]
        if name not in (ROUTING, COLLECTOR):
            directory = raw / result["name"]
            directory.mkdir()
            for filename in doc["files"]:
                if name in (SOURCE, RETRY) and doc["producer_attempt"] == 1:
                    failed = doc["executions"][0]["outcome"] == "failed"
                    data = (FAIL if failed else PASS) if filename.endswith(".xml") else (b"1" if failed else b"0")
                else:
                    data = (root / name / filename).read_bytes()
                (directory / filename).write_bytes(data)
        docs[meta["name"]] = doc
    ledger.materialize(inv, docs, raw, target, root)
    return target


@pytest.mark.parametrize(("attempt", "placeholder"), [(2, False), (2, True), (3, True)],
                         ids=["control-no-placeholder", "manual-shard", "summary-only"])
def test_historical_empty_recheck_then_manual_failure_and_automatic_pass(tmp_path, attempt, placeholder):
    needs, index = historical_graph(tmp_path)
    if not placeholder:
        index["jobs"] = [job for job in index["jobs"] if job["job_id"] != 1100]
    index["attempt"] = attempt
    target = materialize_history(tmp_path, index)
    gate = summary.gate(target, needs)
    assert gate.returncode == 0, gate.stdout + gate.stderr
    trail = "passed-after-retry (3 executions, 2 workflow attempts) [a1 initial passed, a2 manual failed, a2 recheck passed]"
    assert trail in gate.stdout
    assert "1 initial failures" in gate.stdout and "initial failure retained" in gate.stdout
    collection = reporter.collect_results(target, target / "ci-routing.json", target / "ci-rechecks.json")
    assert not collection.problems
    result = collection.results["alpha"]
    assert result.passed == 1 and not result.failures
    assert len(result.history) == 1 and trail in result.history[0]


def test_historical_placeholder_uses_collector_inherited_by_that_attempt(tmp_path):
    needs, index = historical_graph(tmp_path, rerun=3)
    assert not any(doc["producer_attempt"] == 2 for doc in index["producers"])
    result = summary.gate(tmp_path, needs)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "3 executions, 2 workflow attempts" in result.stdout


@pytest.mark.parametrize("damage", ["missing-doc", "missing-text", "changed-bytes", "nonempty", "expanded", "not-skipped"])
def test_historical_placeholder_cannot_borrow_later_empty_selection(tmp_path, damage):
    needs, index = historical_graph(tmp_path, first_selected=damage == "nonempty", latest_selected=False)
    prior = by_name(index, COLLECTOR)
    skipped = next(job for job in index["jobs"] if job["job_id"] == 1100)
    if damage == "missing-doc":
        index["producers"].remove(prior)
    elif damage == "missing-text":
        del prior["manifest_text"]
    elif damage == "changed-bytes":
        prior["manifest_text"] += "\n"
    elif damage == "expanded":
        skipped["name"] = f"integration-recheck (process: {CASE})"
    elif damage == "not-skipped":
        skipped["conclusion"] = "cancelled"
    (tmp_path / "ci-index.json").write_text(json.dumps(index))
    gate = summary.gate(tmp_path, needs)
    assert gate.returncode == 1, gate.stdout + gate.stderr
    assert "FLAKY RECOVERED" not in gate.stdout
    collection = reporter.collect_results(tmp_path, tmp_path / "ci-routing.json", tmp_path / "ci-rechecks.json")
    assert collection.problems and not collection.results["alpha"].history


@pytest.mark.parametrize("name", [ROUTING, COLLECTOR])
def test_historical_manifest_producer_preserves_exact_utf8_bytes(tmp_path, monkeypatch, name):
    graph(tmp_path, collecting=True)
    (tmp_path / "artifacts").mkdir()
    (tmp_path / "ci-index.json").rename(tmp_path / "artifacts/ci-index.json")
    monkeypatch.chdir(tmp_path)
    job, files = ledger.contract(name)
    path = Path(files[0])
    data = path.read_bytes() + b"\r\n"
    path.write_bytes(data)
    for key, value in {"GITHUB_JOB": job, "GITHUB_RUN_ID": "102", "GITHUB_RUN_ATTEMPT": "1",
                       "CI_HEAD_SHA": "a" * 40, "CI_WORKFLOW_SHA": "c" * 40}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(ledger.subprocess, "check_output", lambda *args, **kwargs: "b" * 40)
    _, meta = ledger.prepare(name)
    doc = json.loads(Path(meta + ".json").read_text())
    assert doc["files"][path.name] == ledger.digest(data)
    assert doc.get("manifest_text") == data.decode("utf-8")


def rerun_routing(index):
    """Give attempt 2 its own route so it cannot attest to attempt 1's selections."""
    routing = deepcopy(by_name(index, ROUTING))
    routing.update(producer_attempt=2, job_id=1300)
    artifact_links(routing, 2600)
    index["producers"].append(routing)
    index["jobs"].append(job_record(routing))
    for doc in index["producers"]:
        if doc["producer_attempt"] == 2 and doc["canonical"] == SOURCE:
            doc["upstream"]["classify-changes"] = 2
        if doc["producer_attempt"] == 2 and doc["canonical"] == COLLECTOR:
            doc["inputs"].update(ledger.producer_references([routing]))
    index["selected"].update(ledger.producer_references([routing]))


def historical_failed_retry(root):
    """Initial call failure, actual failed retry, then a successful manual shard."""
    needs, index = historical_graph(root, first_selected=True, latest_selected=False)
    rerun_routing(index)
    first = root / "attempt1"
    for name, report in ((SOURCE, "results.xml"), (RETRY, "recheck-results.xml")):
        summary.report(first, name, report, FAIL.decode())
        summary.report(first, name, "exit-code.txt", "1")
    retry = by_name(game_index(first, needs["classify-changes"]["outputs"]), RETRY)
    index["jobs"] = [job for job in index["jobs"] if job["job_id"] != 1100]
    index["jobs"].append(dict(job_record(retry), conclusion="failure"))
    index["producers"].append(retry)
    assert RETRY not in index["selected"]
    assert retry["executions"][0]["original_execution_id"] == by_name(index, SOURCE)["executions"][0]["execution_id"]
    return needs, index


def rewrite_matrix(doc, key, mutate):
    """Change the actual producer's payload and hash together to isolate cross-edge checks."""
    payload = json.loads(doc["manifest_text"])
    outputs = payload["outputs"]
    rows = json.loads(outputs[key])["include"]
    mutate(rows)
    outputs[key] = json.dumps({"include": rows})
    outputs["has_rechecks" if key == "matrix" else "has_" + key.removesuffix("_matrix") + "_tests"] = str(bool(rows)).lower()
    doc["manifest_text"] = json.dumps(payload)
    filename, = doc["files"]
    doc["files"][filename] = ledger.digest(doc["manifest_text"].encode())


def assert_historical_recovery_blocked(root, needs, index):
    (root / "ci-index.json").write_text(json.dumps(index))
    gate = summary.gate(root, needs)
    collection = reporter.collect_results(root, root / "ci-routing.json", root / "ci-rechecks.json")
    assert gate.returncode == 1 and collection.problems, (gate.stdout, gate.stderr, collection)
    assert "FLAKY RECOVERED" not in gate.stdout and not collection.results["alpha"].history


def test_completed_historical_retry_retains_both_failures_before_manual_recovery(tmp_path):
    needs, index = historical_failed_retry(tmp_path)
    target = materialize_history(tmp_path, index)
    gate = summary.gate(target, needs)
    assert gate.returncode == 0, gate.stdout + gate.stderr
    trail = "passed-after-retry (3 executions, 2 workflow attempts) [a1 initial failed, a1 recheck failed, a2 manual passed]"
    assert trail in gate.stdout and "initial failure retained" in gate.stdout
    collection = reporter.collect_results(target, target / "ci-routing.json", target / "ci-rechecks.json")
    assert not collection.problems
    result = collection.results["alpha"]
    assert result.passed == 1 and not result.failures and trail in result.history[0]


@pytest.mark.parametrize("damage", [
    "missing-collector", "empty-matrix", "duplicate-row", "wrong-ordinal", "source_artifact", "nodeid",
    "runtime_backend", "runner_class", "original_report_sha256", "missing-retry-and-job", "missing-retry",
    "missing-retry-job", "wrong-original-input", "wrong-original-execution",
])
def test_completed_historical_retry_requires_exact_dispatch_and_execution(tmp_path, damage):
    needs, index = historical_failed_retry(tmp_path)
    prior = by_name(index, COLLECTOR)
    retry = by_name(index, RETRY)
    if damage == "missing-collector":
        index["producers"].remove(prior)
    elif damage == "empty-matrix":
        rewrite_matrix(prior, "matrix", lambda rows: rows.clear())
    elif damage == "duplicate-row":
        rewrite_matrix(prior, "matrix", lambda rows: rows.append(rows[0]))
    elif damage == "wrong-ordinal":
        retry["canonical"] = RETRY.removesuffix("-0") + "-1"
        retry["result_artifact"]["name"] = ledger.physical_name(retry, "result")
    elif damage.startswith("missing-retry"):
        if damage != "missing-retry-job":
            index["producers"].remove(retry)
        if damage != "missing-retry":
            index["jobs"] = [job for job in index["jobs"] if job["job_id"] != retry["job_id"]]
    elif damage == "wrong-original-input":
        prior["inputs"][SOURCE] = index["selected"][SOURCE]
    elif damage == "wrong-original-execution":
        retry["executions"][0]["original_execution_id"] = "9" * 64
    else:
        value = {"source_artifact": SOURCE.replace("alpha", "beta"), "nodeid": CASE + "_other",
                 "runtime_backend": "docker", "runner_class": "heavy", "original_report_sha256": "9" * 64}[damage]
        rewrite_matrix(prior, "matrix", lambda rows: rows[0].update({damage: value}))
    assert_historical_recovery_blocked(tmp_path, needs, index)


@pytest.mark.parametrize("damage", ["missing-routing", "empty-lane", "label", "files", "runtime_backend", "extra-shard"])
def test_completed_historical_retry_requires_original_routing_selection(tmp_path, damage):
    needs, index = historical_failed_retry(tmp_path)
    route = by_name(index, ROUTING)
    if damage == "missing-routing":
        index["producers"].remove(route)
        # The upstream REST job still succeeded. Neither the later routing
        # producer nor a collector omitting its route can replace its evidence.
        del by_name(index, COLLECTOR)["inputs"][ROUTING]
    elif damage == "empty-lane":
        rewrite_matrix(route, "integration_standard_matrix", lambda rows: rows.clear())
    elif damage == "extra-shard":
        rewrite_matrix(route, "integration_standard_matrix", lambda rows: rows.append(
            dict(rows[0], label="beta-process", files="tests/integration_tests/test_beta.py")))
    else:
        value = {"label": "beta-process", "files": "tests/integration_tests/test_beta.py",
                 "runtime_backend": "docker"}[damage]
        rewrite_matrix(route, "integration_standard_matrix", lambda rows: rows[0].update({damage: value}))
    assert_historical_recovery_blocked(tmp_path, needs, index)


def test_completed_historical_shard_without_classify_document_blocks_collector(tmp_path):
    needs, index = graph(tmp_path, rerun=True, collecting=True)
    rerun_routing(index)
    index["producers"].remove(by_name(index, ROUTING))
    (tmp_path / "ci-index.json").write_text(json.dumps(index))
    with pytest.raises(ValueError):
        ledger.histories(tmp_path, needs["classify-changes"]["outputs"], tmp_path / "ci-routing.json")


def test_completed_historical_collector_cannot_omit_eligible_failure_and_its_retry(tmp_path):
    needs, index = historical_failed_retry(tmp_path)
    retry = by_name(index, RETRY)
    index["producers"].remove(retry)
    index["jobs"] = [job for job in index["jobs"] if job["job_id"] != retry["job_id"]]
    rewrite_matrix(by_name(index, COLLECTOR), "matrix", lambda rows: rows.clear())
    assert_historical_recovery_blocked(tmp_path, needs, index)


@pytest.mark.parametrize("damage", ["none", "missing-shard", "empty-lane", "label", "scripts"])
def test_completed_historical_smoke_shard_matches_its_own_route(tmp_path, damage):
    needs, index = historical_failed_retry(tmp_path)
    name = "smoke-results-standard-batch"
    selection = {"label": "batch", "scripts": "tests/smoke_tests/run_alpha.sh"}
    summary.report(tmp_path, name, "smoke-results.txt", "PASSED: tests/smoke_tests/run_alpha.sh\n")
    routing = needs["classify-changes"]["outputs"]
    routing.update(has_smoke_standard_tests="true", smoke_standard_matrix=json.dumps({"include": [selection]}))
    needs["smoke-test-standard"]["result"] = "success"
    for route in [doc for doc in index["producers"] if doc["canonical"] == ROUTING]:
        number = route["producer_attempt"]
        rewrite_matrix(route, "smoke_standard_matrix", lambda rows: rows.append(selection))
        if number == 1 and damage == "missing-shard":
            continue
        smoke = by_name(game_index(tmp_path, routing), name)
        smoke.update(job_id=1400 + number, producer_attempt=number)
        smoke["upstream"]["classify-changes"] = number
        row, = smoke["executions"]
        row.update(job_id=smoke["job_id"], producer_attempt=number)
        row["execution_id"] = ledger.execution_id(row)
        artifact_links(smoke, 2800 + number * 2)
        index["producers"].append(smoke)
        index["jobs"].append(job_record(smoke))
        if number == 2:
            index["selected"].update(ledger.producer_references([smoke]))
    prior = by_name(index, ROUTING)
    if damage == "none":
        (tmp_path / "ci-index.json").write_text(json.dumps(index))
        gate = summary.gate(tmp_path, needs)
        assert gate.returncode == 0, gate.stdout + gate.stderr
        return
    if damage == "empty-lane":
        rewrite_matrix(prior, "smoke_standard_matrix", lambda rows: rows.clear())
    elif damage in ("label", "scripts"):
        value = "other" if damage == "label" else "tests/smoke_tests/run_beta.sh"
        rewrite_matrix(prior, "smoke_standard_matrix", lambda rows: rows[0].update({damage: value}))
    assert_historical_recovery_blocked(tmp_path, needs, index)


SMOKE_SCRIPT = "tests/smoke_tests/run_tf2.sh"
SMOKE_SOURCE = "smoke-results-standard-batch"


def workshop_smoke_producer(root, monkeypatch, attempt, child_exit, *, capture=True):
    """Exercise the workflow's real wrapper, wrapper-exit handoff and report producer."""
    folder = root / f"producer-{attempt}"
    folder.mkdir()
    observations = folder / "ci-observations"
    observations.mkdir()
    launch = {"effective_backend": "process", "family": None, "game_image_id": "inapplicable",
              "process_adapter": "screen", "os": "Linux", "architecture": "x86_64", "python_version": "3.10.5"}
    with monkeypatch.context() as patch:
        patch.chdir(folder)
        patch.setattr(workshop, "REPO_ROOT", folder)
        for key, value in {"GITHUB_ACTIONS": "true", "GITHUB_RUN_ID": "102", "GITHUB_RUN_ATTEMPT": str(attempt),
                           "GITHUB_JOB": "smoke-test-standard", "CI_BACKEND": "script",
                           "CI_HEAD_SHA": "a" * 40, "CI_WORKFLOW_SHA": "c" * 40,
                           "ALPHAGSM_CI_SCRIPT": SMOKE_SCRIPT, "ALPHAGSM_CI_OBSERVATIONS": str(observations)}.items():
            patch.setenv(key, value)
        if not capture:
            patch.delenv("ALPHAGSM_CI_OBSERVATIONS")
        for name in (*ledger.SMOKE_BUILDS, "classify-changes"):
            patch.setenv("CI_REF_" + name.upper().replace("-", "_"), "1")

        def child(command, **_kwargs):
            assert command == ["bash", "./" + SMOKE_SCRIPT]
            (observations / (ledger.digest(SMOKE_SCRIPT.encode()) + ".launch")).write_text(json.dumps(launch) + "\n")
            if child_exit == 1 and capture:
                # This positive fixture models a terminal live start failure.
                # Generic script exit1 and required child77 remain unproven.
                call = {"kind": "live-command", "script": SMOKE_SCRIPT, "command_id": "1" * 32,
                        "operation": "start", "phase": "call", "raw_exit": 1,
                        "terminal": True, "handled": False}
                (observations / (ledger.digest(SMOKE_SCRIPT.encode()) + ".smoke-failure")).write_text(
                    json.dumps(call) + "\n")
            return SimpleNamespace(returncode=child_exit)

        patch.setattr(workshop.subprocess, "run", child)
        patch.setattr(ledger.subprocess, "check_output", lambda *args, **kwargs: "b" * 40)
        code = workshop.main(["bash", "./" + SMOKE_SCRIPT])
        assert code == (1 if child_exit == 77 else child_exit)
        patch.setattr(sys, "argv", ["ledger", "smoke-exit", "--name", SMOKE_SCRIPT, "--exit", str(code)])
        ledger.main()
        status = "PASSED" if code == 0 else "FAILED"
        Path("smoke-results.txt").write_text(f"{status}: {SMOKE_SCRIPT}\n")
        _, meta = ledger.prepare(SMOKE_SOURCE)
        return json.loads(Path(meta + ".json").read_text())


def test_required_smoke_preserves_child_skip_after_observed_launch(tmp_path, monkeypatch):
    doc = workshop_smoke_producer(tmp_path, monkeypatch, 1, 77)
    row, = doc["executions"]
    assert row["effective_backend"] == "process" and row["runtime"]["process_adapter"] == "screen"
    assert (row["raw_exit"], row["outcome"], row["phase"]) == (1, "failed", "script")
    assert row["required_skip"] is True and row.get("smoke_child_exit") == 77
    assert not ledger.runtime_observed(row)


@pytest.mark.parametrize("child_exit", [77, 1], ids=["required-skip", "ordinary-failure"])
def test_required_smoke_manual_pass_cannot_erase_converted_skip(tmp_path, monkeypatch, child_exit):
    first = workshop_smoke_producer(tmp_path, monkeypatch, 1, child_exit)
    second = workshop_smoke_producer(tmp_path, monkeypatch, 2, 0)
    needs = summary.context()
    summary.select_integration(needs)
    routing = needs["classify-changes"]["outputs"]
    routing.update(game_test_mode="all", has_smoke_standard_tests="true",
                   smoke_standard_matrix=json.dumps({"include": [{"label": "batch", "scripts": SMOKE_SCRIPT}]}))
    routing["integration_standard_matrix"] = routing["integration_standard_matrix"].replace("alpha", "tf2")
    needs["smoke-test-standard"]["result"] = "success"
    integration = SOURCE.replace("alpha", "tf2")
    summary.report(tmp_path, integration, content=PASS.decode().replace("alpha", "tf2"))
    summary.report(tmp_path, integration, "exit-code.txt", "0")
    manifests = summary.manifests(tmp_path, needs)
    path = write_index(tmp_path, routing, *manifests)
    index = json.loads(path.read_text())
    index["attempt"] = 2
    summary.report(tmp_path, SMOKE_SOURCE, "smoke-results.txt", f"PASSED: {SMOKE_SCRIPT}\n")
    for doc in (first, second):
        job_id = 1500 + doc["producer_attempt"]
        doc["job_id"] = doc["executions"][0]["job_id"] = job_id
        artifact_links(doc, job_id * 2)
        index["jobs"].append(dict(job_record(doc), conclusion="failure" if doc is first and child_exit == 77 else "success"))
        index["producers"].append(doc)
    index["selected"].update(ledger.producer_references([second]))
    path.write_text(json.dumps(index))

    gate = summary.gate(tmp_path, needs)
    collection = reporter.collect_results(tmp_path, *manifests)
    complete, _ = reporter.run_is_complete(tmp_path, manifests[0], collection)
    actions = reporter.plan_actions(collection.results, {"tf2": 8}, "RUN", summary.REPO_ROOT, 0, complete=complete)
    closed = any(action.key == "tf2" and action.kind == "close" for action in actions)
    if child_exit == 77:
        assert (gate.returncode, closed) == (1, False), (gate.stdout, actions)
        assert "FLAKY RECOVERED" not in gate.stdout
        with pytest.raises(ValueError):
            ledger.case_history([first["executions"][0], second["executions"][0]], run_id=102, attempt=2)
    else:
        assert (gate.returncode, closed) == (0, True), (gate.stdout, collection.problems)
        assert "a1 initial failed, a2 manual passed" in gate.stdout


def test_required_smoke_missing_wrapper_observation_is_not_verified(tmp_path, monkeypatch):
    # Even a surviving launch record cannot establish what the wrapper converted.
    first = workshop_smoke_producer(tmp_path, monkeypatch, 1, 77, capture=False)
    row, = first["executions"]
    assert row["raw_exit"] == 1 and row["effective_backend"] == "process"
    assert row.get("smoke_child_exit") is None and row["required_skip"] is None
    assert not ledger.runtime_observed(row)
