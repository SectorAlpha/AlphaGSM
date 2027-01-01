"""Only failed, routed, observed live smoke cases may enter a fresh-runner matrix."""
import json
import os
import subprocess
import sys

import pytest

from tests.helpers import REPO_ROOT
from tests.smoke_recheck_fixtures import (RequiredModule, SCRIPT, SOURCE, execution, history, indexed_recovery,
                                         outputs, report, routing_for, row_for)


@pytest.fixture
def collector():
    return RequiredModule("smoke_recheck_collection", "scripts/collect_smoke_rechecks.py")


@pytest.fixture
def evidence():
    return RequiredModule("smoke_recheck_evidence", "scripts/ci_recovery_evidence.py")


def test_collector_selects_only_failed_scripts_without_expanding_the_original_batch(tmp_path, collector):
    other = SCRIPT.replace("mumbleserver", "warbandserver")
    skipped = SCRIPT.replace("mumbleserver", "dayzserver")
    routing = routing_for({"standard": [{"label": "mumble", "scripts": " ".join((SCRIPT, other, skipped))}]})
    report(tmp_path, text=f"FAILED: {SCRIPT}\nPASSED: {other}\nSKIPPED: {skipped}\n")
    assert collector.collect_failed_rechecks(tmp_path, routing) == [row_for(tmp_path, backend="script")]


def test_same_script_keeps_distinct_source_lane_and_actual_runtime(tmp_path, collector, evidence):
    routing = routing_for({"standard": [{"label": "mumble", "scripts": SCRIPT}],
                           "heavy": [{"label": "mumble", "scripts": SCRIPT}]})
    heavy = SOURCE.replace("standard", "heavy")
    for source in (SOURCE, heavy):
        report(tmp_path, source)
    rows = collector.collect_failed_rechecks(tmp_path, routing)
    observed = {}
    for source in (SOURCE, heavy):
        first = execution(source, job="smoke-test-" + source.split("-")[2])
        first["report_sha256"] = first["original_report_sha256"] = row_for(tmp_path, source)["original_report_sha256"]
        if source == heavy:
            first["effective_backend"] = "docker"
            first["runtime"].update(family="service-console", game_image_id="sha256:" + "d" * 64,
                                    process_adapter=None)
        observed[source, SCRIPT] = history(first)
    selected = evidence.eligible_smoke_rechecks(rows, observed)
    assert {(row["source_artifact"], row["script"], row["runtime_backend"], row["runner_class"])
            for row in selected} == {(SOURCE, SCRIPT, "process", "standard"), (heavy, SCRIPT, "docker", "heavy")}


@pytest.mark.parametrize("damage", ["missing-report", "empty", "malformed", "duplicate-result", "extra-script",
                                    "wrong-script", "extra-source", "duplicate-route", "duplicate-script",
                                    "outside-routing", "flag-disagreement", "extra-file", "symlink"])
def test_smoke_collector_rejects_incomplete_or_ambiguous_routing_and_reports(tmp_path, collector, damage):
    routing = routing_for()
    folder = report(tmp_path)
    path = folder / "smoke-results.txt"
    if damage == "missing-report":
        path.unlink()
    elif damage == "empty":
        path.write_text("")
    elif damage == "malformed":
        path.write_text("timeout: live command allegedly failed\n")
    elif damage == "duplicate-result":
        path.write_text(path.read_text() * 2)
    elif damage == "extra-script":
        path.write_text(path.read_text() + "PASSED: tests/smoke_tests/run_tf2.sh\n")
    elif damage == "wrong-script":
        path.write_text("FAILED: tests/smoke_tests/run_tf2.sh\n")
    elif damage == "extra-source":
        report(tmp_path, SOURCE + "-extra")
    elif damage in ("duplicate-route", "duplicate-script"):
        rows = [{"label": "mumble", "scripts": SCRIPT}]
        if damage == "duplicate-route":
            rows *= 2
        else:
            rows[0]["scripts"] = SCRIPT + " " + SCRIPT
        routing = routing_for({"standard": rows})
    elif damage == "outside-routing":
        routing = routing_for({})
    elif damage == "flag-disagreement":
        routing["has_smoke_standard_tests"] = "false"
    elif damage == "extra-file":
        (folder / "extra.txt").write_text("not evidence")
    else:
        path.rename(tmp_path / "linked-report")
        path.symlink_to(tmp_path / "linked-report")
    with pytest.raises((ValueError, OSError)):
        collector.collect_failed_rechecks(tmp_path, routing)


@pytest.mark.parametrize("code", [1, 23])
def test_only_terminal_call_local_live_command_failure_is_eligible(tmp_path, evidence, code):
    report(tmp_path)
    row = row_for(tmp_path)
    first = execution()
    first.update(raw_exit=code, report_sha256=row["original_report_sha256"],
                 original_report_sha256=row["original_report_sha256"])
    first["smoke_failure"]["raw_exit"] = code
    assert evidence.eligible_smoke_rechecks([row], {(SOURCE, SCRIPT): history(first)}) == [row]


@pytest.mark.parametrize("damage", ["phase-only", "raw-exit-only", "missing-runtime", "missing-image",
                                    "unknown-phase", "setup", "create", "prerequisite", "shell-assertion",
                                    "handled-error", "recovered-error", "nonterminal", "different-exit",
                                    "different-case", "different-command", "missing-command-id", "bool-exit",
                                    "skipped", "required-skip", "unknown-history", "wrong-report"])
def test_unproven_or_nonlive_failure_never_dispatches_even_when_log_says_timeout(tmp_path, evidence, damage):
    report(tmp_path)
    row = row_for(tmp_path)
    first = execution()
    first.update(report_sha256=row["original_report_sha256"], original_report_sha256=row["original_report_sha256"])
    item = history(first)
    call = first["smoke_failure"]
    if damage in ("phase-only", "raw-exit-only"):
        first["smoke_failure"] = None
        if damage == "raw-exit-only":
            first["phase"] = None
    elif damage == "missing-runtime":
        first["runtime"]["process_adapter"] = None
    elif damage == "missing-image":
        first["effective_backend"] = "docker"
        first["runtime"].update(family="service-console", process_adapter=None, game_image_id=None)
    elif damage == "unknown-phase":
        call["phase"] = "script"
    elif damage in ("setup", "create"):
        call["operation"] = damage
    elif damage in ("prerequisite", "shell-assertion"):
        call["kind"] = damage
    elif damage in ("handled-error", "recovered-error"):
        call["handled"] = True
        if damage == "recovered-error":
            call["raw_exit"] = 0
    elif damage == "nonterminal":
        call["terminal"] = False
    elif damage == "different-exit":
        call["raw_exit"] = 23
    elif damage == "different-case":
        call["script"] = SCRIPT.replace("mumbleserver", "tf2")
    elif damage == "different-command":
        call["command_id"] = "../../timeout"
    elif damage == "missing-command-id":
        del call["command_id"]
    elif damage == "bool-exit":
        call["raw_exit"] = True
    elif damage == "skipped":
        first.update(outcome="skipped", raw_exit=77)
    elif damage == "required-skip":
        first["required_skip"] = True
    elif damage == "unknown-history":
        item["verified"] = False
    else:
        first["report_sha256"] = "9" * 64
    first["message"] = "timeout"
    assert evidence.eligible_smoke_rechecks([row], {(SOURCE, SCRIPT): item}) == []


@pytest.mark.parametrize("indexed", [False, True], ids=["missing-index", "verified"])
def test_smoke_collector_cli_requires_index_and_freezes_original_lineage(tmp_path, collector, indexed):
    # Only file-backed fake evidence. This subprocess is run by GitHub unit CI.
    assert callable(collector.collect_failed_rechecks), "missing bounded smoke collector"
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    _, selected, paths, index = indexed_recovery(artifacts)
    retry = next(doc for doc in index["producers"] if doc["canonical"].startswith("smoke-recheck-results-"))
    removed = {doc["job_id"] for doc in index["producers"]
               if doc["canonical"] in (retry["canonical"], "ci-smoke-rechecks-manifest")}
    index["producers"] = [doc for doc in index["producers"]
                          if doc["canonical"] not in (retry["canonical"], "ci-smoke-rechecks-manifest")]
    index["selected"] = {name: value for name, value in index["selected"].items()
                         if name not in (retry["canonical"], "ci-smoke-rechecks-manifest")}
    index["jobs"] = [job for job in index["jobs"] if job["job_id"] not in removed]
    import shutil
    shutil.rmtree(artifacts / retry["canonical"])
    if indexed:
        (artifacts / "ci-index.json").write_text(json.dumps(index))
    else:
        (artifacts / "ci-index.json").unlink()
    manifest, output = tmp_path / "manifest.json", tmp_path / "github-output"
    result = subprocess.run([sys.executable, str(REPO_ROOT / "scripts/collect_smoke_rechecks.py"), str(artifacts),
                             "--routing-manifest", str(paths[0]), "--manifest", str(manifest),
                             "--github-output", str(output)], env=dict(os.environ),
                            text=True, capture_output=True, check=False)
    if not indexed:
        assert result.returncode != 0
        assert not manifest.exists() and not output.exists()
        return
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(manifest.read_text()) == {"schema_version": 1, "outputs": outputs(selected)}
    dispatch = dict(line.split("=", 1) for line in output.read_text().splitlines())
    original = next(doc for doc in index["producers"] if doc["canonical"] == SOURCE)["executions"][0]
    assert json.loads(dispatch["matrix"])["include"] == [{**selected[0],
        "original_execution_id": original["execution_id"], "original_producer_attempt": 1}]
