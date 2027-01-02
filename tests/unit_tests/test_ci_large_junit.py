"""Stream captured JUnit output while keeping exact, fail-closed CI evidence."""

import hashlib
import json
from pathlib import Path
import tracemalloc

import pytest

from scripts import ci_execution_ledger as ledger
from scripts import ci_game_failure_issues as reporter
from scripts import ci_recovery_evidence as evidence
from scripts import collect_integration_rechecks as collector
from scripts import summarize_tests as gate
from tests.ci_execution_fixtures import write_index
from tests.smoke_recheck_fixtures import audit_index, indexed_recovery
from tests.unit_tests import test_ci_summary as fixtures


SOURCE = "integration-results-standard-alpha-process"
CASE = "tests/integration_tests/test_alpha.py::test_lifecycle"
RETRY = f"integration-recheck-results-{SOURCE}-0"
CHUNK = b"x" * (64 * 1024)
LIMIT = 16 * 1024 * 1024
START = b'<testcase classname="tests.integration_tests.test_alpha" name="test_lifecycle">'
END = b"</testcase></testsuite>"


def large_report(path, *, failed=False, skipped=0, stream="system-out"):
    """Independently compute the raw digest as the file is written."""
    path.parent.mkdir(exist_ok=True)
    digest = hashlib.sha256()
    with path.open("wb") as output:
        def emit(data):
            output.write(data)
            digest.update(data)

        emit(b'<?xml version="1.0" encoding="utf-8"?>\r\n<testsuites>')
        emit(f'<testsuite tests="{1 + skipped}" failures="{int(failed)}" errors="0" skipped="{skipped}">'.encode())
        emit(START)
        if failed:
            emit(b'<failure message="server unavailable">real assertion</failure>')
        emit(f"<{stream}>".encode())
        for _ in range(257):
            emit(CHUNK)
        emit(b"&lt;error/&gt; captured text")
        emit(f"</{stream}></testcase>".encode())
        for index in range(skipped):
            emit(f'<testcase classname="tests.integration_tests.test_alpha" name="test_byo_{index}">'
                 f'<skipped message="BYO">owned files required</skipped></testcase>'.encode())
        emit(b"</testsuite></testsuites>\r\n")
    assert path.stat().st_size > LIMIT
    if path.name in ("results.xml", "recheck-results.xml"):
        (path.parent / "exit-code.txt").write_bytes(b"1" if failed else b"0")
    return digest.hexdigest()


def file_digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(65536), b""):
            digest.update(block)
    return digest.hexdigest()


def routing():
    needs = fixtures.context()
    assert fixtures.select_integration(needs) == SOURCE
    return needs, needs["classify-changes"]["outputs"]


def failed_row(digest):
    return {"source_artifact": SOURCE, "nodeid": CASE, "runtime_backend": "process",
            "runner_class": "standard", "original_report_sha256": digest}


def test_publish_complete_large_one_pass_four_byo_skips(tmp_path, monkeypatch):
    report = tmp_path / "results.xml"
    digest = large_report(report, skipped=4)
    monkeypatch.chdir(tmp_path)
    for key, value in {"GITHUB_RUN_ID": "102", "GITHUB_RUN_ATTEMPT": "1", "CI_BACKEND": "process",
                       "GITHUB_JOB": "integration-test-standard", "CI_HEAD_SHA": "a" * 40,
                       "CI_WORKFLOW_SHA": "c" * 40}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("CI_JOB_CONTAINER_ID", raising=False)
    monkeypatch.setattr(ledger.subprocess, "check_output", lambda *a, **kw: "b" * 40)
    _, meta = ledger.prepare(SOURCE)
    doc = json.loads((tmp_path / (meta + ".json")).read_text())
    assert doc["files"]["results.xml"] == digest == file_digest(report)
    assert [row["outcome"] for row in doc["executions"]] == ["passed"] + ["skipped"] * 4
    assert all(row["report_sha256"] == digest and row["raw_exit"] == 0 for row in doc["executions"])


def test_batch_keeps_skips_in_ledger_gate_collector_and_pure_reporter(tmp_path):
    needs, route = routing()
    report = tmp_path / SOURCE / "results.xml"
    digest = large_report(report, skipped=4)
    expected = {CASE: "passed", **{f"tests/integration_tests/test_alpha.py::test_byo_{i}": "skipped"
                                  for i in range(4)}}
    assert dict(ledger.report_rows(report.parent, report.name)) == expected
    assert gate.read_report(report) == expected
    assert collector.collect_failed_rechecks(tmp_path, route) == []
    paths = fixtures.manifests(tmp_path, needs)
    write_index(tmp_path, route, *paths)
    results = {name: job["result"] for name, job in needs.items()}
    outputs = needs["collect-integration-rechecks"]["outputs"]
    assert gate.summarize(tmp_path, results, route, outputs, *paths) == []
    collection = reporter.collect_results(tmp_path, *paths)
    assert not collection.problems
    game = collection.results["alpha"]
    assert (game.passed, game.skipped, game.failures) == (1, 4, [])
    assert file_digest(report) == digest
    # A failed producer job remains blocking even if the report looks clean.
    results["integration-test-standard"] = "failure"
    assert "integration-test-standard: expected success, got failure" in gate.summarize(
        tmp_path, results, route, outputs, *paths)


def test_collector_binds_original_failure_to_entire_raw_output(tmp_path):
    _, route = routing()
    report = tmp_path / SOURCE / "results.xml"
    digest = large_report(report, failed=True)
    assert collector.collect_failed_rechecks(tmp_path, route) == [failed_row(digest)]
    assert file_digest(report) == digest


def test_reporter_keeps_failure_message_without_retaining_captured_output(tmp_path):
    report = tmp_path / SOURCE / "results.xml"
    digest = large_report(report, failed=True)
    problems = []
    cases = reporter._cases(report, problems)
    assert not problems and len(cases) == 1
    case = cases[0]
    assert case.find("failure").text == "real assertion"
    assert case.find("failure").get("message") == "server unavailable"
    assert sum(len(text) for text in case.itertext()) < 1024
    collection = reporter.collect_results(tmp_path)
    assert collection.problems, "missing provenance cannot authorize recovery"
    assert collection.results["alpha"].failures[0].message == "server unavailable"
    assert file_digest(report) == digest


def test_isolated_large_recheck_requires_exact_case_and_exit(tmp_path):
    original = tmp_path / SOURCE
    original.mkdir()
    (original / "exit-code.txt").write_bytes(b"1")
    report = tmp_path / RETRY / "recheck-results.xml"
    digest = large_report(report, stream="system-err")
    rows = [failed_row("a" * 64)]
    outputs = {"matrix": json.dumps({"include": rows}), "has_rechecks": "true"}
    recovered, files = evidence.validate_rechecks(tmp_path, outputs, rows)
    assert recovered == {(SOURCE, CASE)} and files == {report, report.parent / "exit-code.txt"}
    assert file_digest(report) == digest
    (report.parent / "exit-code.txt").unlink()
    with pytest.raises((OSError, ValueError)):
        evidence.validate_rechecks(tmp_path, outputs, rows)


@pytest.mark.parametrize("changed", ["original", "recheck"])
def test_only_unchanged_original_and_recheck_bytes_can_recover(tmp_path, changed):
    needs, route = routing()
    original = tmp_path / SOURCE / "results.xml"
    retry = tmp_path / RETRY / "recheck-results.xml"
    original_sha = large_report(original, failed=True)
    retry_sha = large_report(retry, stream="system-err")
    outputs = {"matrix": json.dumps({"include": [failed_row(original_sha)]}), "has_rechecks": "true"}
    needs["collect-integration-rechecks"]["outputs"] = outputs
    needs["integration-flake-recheck"]["result"] = "success"
    paths = fixtures.manifests(tmp_path, needs)
    write_index(tmp_path, route, *paths)
    results = {name: job["result"] for name, job in needs.items()}
    assert gate.summarize(tmp_path, results, route, outputs, *paths) == []
    collection = reporter.collect_results(tmp_path, *paths)
    assert not collection.problems and collection.results["alpha"].passed == 1
    assert any("a1 initial failed, a1 recheck passed" in line for line in collection.results["alpha"].history)
    assert file_digest(original) == original_sha and file_digest(retry) == retry_sha
    report = original if changed == "original" else retry
    with report.open("r+b") as target:
        target.seek(LIMIT)
        assert target.read(1) == b"x"
        target.seek(LIMIT)
        target.write(b"y")
    assert gate.read_report(report) == {CASE: "failed" if changed == "original" else "passed"}
    with pytest.raises(ValueError, match="changed report bytes"):
        ledger.verify_files(report.parent, {report.name: original_sha if changed == "original" else retry_sha,
                                            "exit-code.txt": file_digest(report.parent / "exit-code.txt")})
    assert gate.summarize(tmp_path, results, route, outputs, *paths)
    invalid = reporter.collect_results(tmp_path, *paths)
    assert invalid.problems and invalid.results["alpha"].failures


def guard_reads(monkeypatch, path, *, fragment=None):
    original = Path.open
    sizes = []

    class Guard:
        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.handle.close()

        def read(self, size=-1):
            if not fragment:
                assert 0 < size <= 256 * 1024, "JUnit must use bounded read chunks"
            data = self.handle.read(min(size, fragment) if fragment else size)
            sizes.append(len(data))
            return data

    def guarded(file, *args, **kwargs):
        handle = original(file, *args, **kwargs)
        return Guard(handle) if file == path else handle

    monkeypatch.setattr(Path, "open", guarded)
    return sizes


def test_single_giant_text_node_never_becomes_a_report_sized_allocation(tmp_path, monkeypatch):
    report = tmp_path / "results.xml"
    large_report(report)
    sizes = guard_reads(monkeypatch, report)
    tracing = tracemalloc.is_tracing()
    if not tracing:
        tracemalloc.start()
    try:
        baseline = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()
        assert gate.read_report(report) == {CASE: "passed"}
        peak = tracemalloc.get_traced_memory()[1] - baseline
    finally:
        if not tracing:
            tracemalloc.stop()
    assert sizes[-1] == 0 and sum(sizes) == report.stat().st_size
    assert peak < 8 * 1024 * 1024, "chunked reads alone must not build a giant XML text node"


@pytest.mark.parametrize("prefix", [
    b"", b"<!DOCTYPE testsuite>", b'<!DOCTYPE testsuite [<!ENTITY x "bad">]>',
], ids=["short-valid-reads", "split-doctype", "split-entity"])
def test_fragmented_markup_is_validated_across_reads(tmp_path, monkeypatch, prefix):
    path = tmp_path / "results.xml"
    path.write_bytes(prefix + b"<testsuite>" + START + "<system-out>π &lt;error/&gt;</system-out>".encode() + END)
    guard_reads(monkeypatch, path, fragment=3)
    if prefix:
        with pytest.raises(ValueError):
            gate.read_report(path)
    else:
        assert gate.read_report(path) == {CASE: "passed"}


@pytest.mark.parametrize("damage", ["tail", "invalid-utf8", "encoding", "nested-error", "duplicate",
                                    "counts", "ambiguous", "depth", "attribute", "comment", "detail"])
def test_file_and_bytes_readers_reject_invalid_or_excessive_semantics(tmp_path, damage):
    start, body, end = b"<testsuite>", b"", END
    if damage == "tail":
        end += b"<trailing"
    elif damage == "invalid-utf8":
        body = b"<system-out>\xff</system-out>"
    elif damage == "encoding":
        start = b'<?xml version="1.0" encoding="iso-8859-1"?>' + start
    elif damage == "nested-error":
        body = b"<system-out><error/></system-out>"
    elif damage == "duplicate":
        end = b"</testcase>" + START + END
    elif damage == "counts":
        start = b'<testsuite tests="1" failures="1">'
    elif damage == "ambiguous":
        body = b"<failure/><skipped/>"
    elif damage == "depth":
        start = start * 256
        end += b"</testsuite>" * 255
    elif damage == "attribute":
        start = b'<testsuite name="' + CHUNK * 32 + b'">'
    elif damage == "comment":
        body = b"<!--" + CHUNK * 32 + b"-->"
    elif damage == "detail":
        body = b"<failure>" + CHUNK * 257 + b"</failure>"
    data = start + START + body + end
    path = tmp_path / "results.xml"
    path.write_bytes(data)
    with pytest.raises(ValueError):
        evidence.parse_cases(data)
    with pytest.raises(ValueError):
        gate.read_report(path)


def test_large_valid_prefix_cannot_hide_trailing_corruption(tmp_path):
    path = tmp_path / SOURCE / "results.xml"
    large_report(path)
    with path.open("ab") as output:
        output.write(b"<error/>")
    with pytest.raises(ValueError):
        gate.read_report(path)
    problems = []
    assert not reporter._cases(path, problems) and problems


@pytest.mark.parametrize("name", ["ci-routing.json", "smoke-results.txt", "exit-code.txt"])
def test_non_xml_limits_remain_unchanged(tmp_path, name):
    path = tmp_path / name
    limit = 32 if name == "exit-code.txt" else LIMIT
    with path.open("wb") as output:
        output.truncate(limit + 1)
    with pytest.raises(ValueError, match="byte budget"):
        if name == "exit-code.txt":
            evidence.read_bytes(path, 32)
        else:
            evidence.read_bytes(path)


def test_large_fixed_report_does_not_waive_a_failed_nonlive_upload_step(tmp_path):
    route, _, paths, index = indexed_recovery(tmp_path)
    backend = next(doc for doc in index["producers"] if doc["canonical"] == "backend-integration-results-linux")
    report = tmp_path / backend["canonical"] / "backend-docker-results.xml"
    backend["files"][report.name] = large_report(report)
    ledger.verify_files(report.parent, backend["files"])
    index_path = tmp_path / "ci-index.json"
    index_path.write_text(json.dumps(index))
    assert not reporter.collect_results(tmp_path, *paths).problems
    audit_index(index, failed_job="smoke-test-standard (mumble)", failed_step="Upload immutable producer metadata")
    index_path.write_text(json.dumps(index))
    with pytest.raises(ValueError, match="non-live smoke producer failure"):
        ledger.histories(tmp_path, route, *paths)
    collection = reporter.collect_results(tmp_path, *paths)
    assert collection.problems and collection.results["mumbleserver"].failures
