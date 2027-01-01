"""One strict validator, exact reports, and immutable smoke execution history."""
from copy import deepcopy
import json

import pytest

from scripts import ci_execution_ledger as ledger
from tests.helpers import load_module_from_repo
from tests.smoke_recheck_fixtures import (RequiredModule, RETRY, SCRIPT, SOURCE, execution, indexed_recovery,
                                         outputs, report, row_for)


@pytest.fixture
def evidence():
    return RequiredModule("strict_smoke_evidence", "scripts/ci_recovery_evidence.py")


def recheck_pair(root):
    report(root)
    row = row_for(root)
    folder = report(root, f"smoke-recheck-results-{SOURCE}-0", f"PASSED: {SCRIPT}\n", retry=True)
    return row, folder


def test_single_exact_smoke_report_and_raw_exit_recover_only_the_requested_script(tmp_path, evidence):
    row, folder = recheck_pair(tmp_path)
    recovered, files = evidence.validate_smoke_rechecks(tmp_path, outputs([row]), [row])
    assert recovered == {(SOURCE, SCRIPT)}
    assert files == {folder / "smoke-results.txt", folder / "exit-code.txt"}
    assert (tmp_path / SOURCE / "smoke-results.txt").read_text() == f"FAILED: {SCRIPT}\n"


@pytest.mark.parametrize("damage", ["missing", "empty", "malformed", "wrong-script", "extra-pass", "extra-failure",
                                    "duplicate", "skipped", "missing-exit", "nonzero-pass", "wrong-source",
                                    "extra-folder", "extra-file", "wrong-digest", "changed-original",
                                    "missing-matrix-row", "extra-matrix-row", "duplicate-matrix-row", "flag", "symlink"])
def test_smoke_recheck_evidence_fails_closed_before_any_recovery(tmp_path, evidence, damage):
    row, folder = recheck_pair(tmp_path)
    selected = outputs([row])
    path = folder / "smoke-results.txt"
    if damage == "missing":
        path.unlink()
    elif damage == "empty":
        path.write_text("")
    elif damage == "malformed":
        path.write_text("green\n")
    elif damage == "wrong-script":
        path.write_text("PASSED: tests/smoke_tests/run_tf2.sh\n")
    elif damage in ("extra-pass", "extra-failure"):
        path.write_text(path.read_text() + f"{'PASSED' if damage == 'extra-pass' else 'FAILED'}: tests/smoke_tests/run_tf2.sh\n")
    elif damage == "duplicate":
        path.write_text(path.read_text() * 2)
    elif damage == "skipped":
        path.write_text(f"SKIPPED: {SCRIPT}\n")
    elif damage == "missing-exit":
        (folder / "exit-code.txt").unlink()
    elif damage == "nonzero-pass":
        (folder / "exit-code.txt").write_text("1")
    elif damage == "wrong-source":
        folder.rename(folder.with_name(folder.name.replace("standard", "heavy")))
    elif damage == "extra-folder":
        report(tmp_path, folder.name.removesuffix("0") + "1", f"PASSED: {SCRIPT}\n", retry=True)
    elif damage == "extra-file":
        (folder / "extra.txt").write_text("extra")
    elif damage == "wrong-digest":
        selected = outputs([dict(row, original_report_sha256="9" * 64)])
    elif damage == "changed-original":
        (tmp_path / SOURCE / "smoke-results.txt").write_text(f"PASSED: {SCRIPT}\n")
    elif damage == "missing-matrix-row":
        selected = outputs()
    elif damage in ("extra-matrix-row", "duplicate-matrix-row"):
        extra = dict(row)
        if damage == "extra-matrix-row":
            extra["script"] = SCRIPT.replace("mumbleserver", "tf2")
        selected = outputs([row, extra])
    elif damage == "flag":
        selected["has_rechecks"] = "false"
    else:
        path.rename(tmp_path / "linked")
        path.symlink_to(tmp_path / "linked")
    with pytest.raises((ValueError, OSError)):
        evidence.validate_smoke_rechecks(tmp_path, selected, [row])


def test_failed_recheck_is_persistent_and_never_schedules_an_inner_retry(tmp_path, evidence):
    row, folder = recheck_pair(tmp_path)
    (folder / "smoke-results.txt").write_text(f"FAILED: {SCRIPT}\n")
    (folder / "exit-code.txt").write_text("23")
    recovered, _ = evidence.validate_smoke_rechecks(tmp_path, outputs([row]), [row])
    assert recovered == set()


@pytest.mark.parametrize(("outcomes", "expected", "attempts"), [
    (["passed"], "first-pass", 1),
    (["failed", "passed"], "passed-after-retry", 1),
    (["failed", "failed"], "persistent-failure", 1),
    (["failed", "failed", "passed"], "passed-after-retry", 2),
])
def test_smoke_histories_count_physical_executions_and_preserve_the_first_failure(outcomes, expected, attempts):
    first = execution(status=outcomes[0])
    rows = [first]
    if len(outcomes) > 1:
        rows.append(execution(status=outcomes[1], original=first, job=RETRY, role="recheck"))
    if len(outcomes) > 2:
        rows.append(execution(status=outcomes[2], original=first, job=RETRY, role="manual", attempt=2))
    frozen = deepcopy(rows)
    result = ledger.case_history(list(reversed(rows)), run_id=102, attempt=3)
    assert result["classification"] == expected and result["verified"]
    assert result["execution_count"] == len(outcomes) and result["attempt_count"] == attempts
    assert result["executions"] == frozen
    assert rows == frozen, "consumer must not rewrite original exits, digests, roles, or lineage"
    if len(rows) > 1:
        assert result["executions"][0]["raw_exit"] == 1
        assert result["executions"][0]["smoke_failure"] == first["smoke_failure"]


@pytest.mark.parametrize(("field", "value"), [
    ("run_head_sha", "f" * 40), ("tested_checkout_sha", "f" * 40), ("workflow_sha", "f" * 40),
    ("runner_class", "heavy"), ("effective_backend", "docker"), ("selected_backend", "auto"),
    ("runtime.process_adapter", "tmux"), ("runtime.architecture", "ARM64"),
    ("runtime.python_version", "3.11.9"), ("runtime.game_image_id", None),
    ("original_execution_id", "9" * 64), ("original_report_sha256", "9" * 64),
    ("raw_exit", 77), ("required_skip", True), ("phase", "setup"),
])
def test_smoke_pass_with_changed_or_missing_lineage_cannot_recover(field, value):
    first = execution()
    retry = execution(status="passed", original=first, job=RETRY, role="recheck")
    if field.startswith("runtime."):
        retry["runtime"][field.split(".")[1]] = value
    else:
        retry[field] = value
    retry["execution_id"] = ledger.execution_id(retry)
    with pytest.raises(ValueError):
        ledger.case_history([first, retry], run_id=102, attempt=1)


def test_one_automatic_smoke_recheck_per_case_attempt_and_manual_runs_are_visible():
    first = execution()
    automatic = execution(status="failed", original=first, job=RETRY, role="recheck")
    extra = execution(status="passed", original=first, job=RETRY, role="recheck")
    with pytest.raises(ValueError):
        ledger.case_history([first, automatic, extra], run_id=102, attempt=1)
    manual = execution(status="passed", original=first, job=RETRY, role="manual", attempt=2)
    result = ledger.case_history([first, automatic, manual], run_id=102, attempt=3)
    assert (result["execution_count"], result["attempt_count"]) == (3, 2)
    assert [row["role"] for row in result["executions"]] == ["initial", "recheck", "manual"]


def test_two_smoke_lanes_with_same_script_are_independent_histories():
    first = execution()
    other = execution(SOURCE.replace("standard", "heavy"), job="smoke-test-heavy")
    histories = ledger.execution_histories([{"executions": [first]}, {"executions": [other]}], 102, 1)
    assert set(histories) == {(SOURCE, SCRIPT), (other["logical_source"], SCRIPT)}
    assert all(item["execution_count"] == 1 for item in histories.values())


def test_same_smoke_script_in_distinct_observed_runtime_lanes_keeps_both_histories():
    first = execution(SOURCE + "-process")
    other = execution(SOURCE + "-docker")
    other["effective_backend"] = "docker"
    other["runtime"].update(family="service-console", game_image_id="sha256:" + "d" * 64, process_adapter=None)
    histories = ledger.execution_histories([{"executions": [first]}, {"executions": [other]}], 102, 1)
    assert set(histories) == {(first["logical_source"], SCRIPT), (other["logical_source"], SCRIPT)}


@pytest.mark.parametrize("damage", ["unknown", "handled", "setup", "shell-assertion", "successful-cli", "required-skip"])
def test_manual_smoke_pass_cannot_credit_an_unproven_or_nonlive_original_failure(damage):
    first = execution()
    if damage == "unknown":
        first["smoke_failure"] = None
    elif damage == "handled":
        first["smoke_failure"]["handled"] = True
    elif damage == "setup":
        first["smoke_failure"]["operation"] = "setup"
    elif damage == "shell-assertion":
        first["smoke_failure"]["kind"] = "shell-assertion"
    elif damage == "successful-cli":
        first["smoke_failure"]["raw_exit"] = 0
    else:
        first["required_skip"] = True
    manual = execution(status="passed", attempt=2, role="manual", original=first)
    with pytest.raises(ValueError):
        ledger.case_history([first, manual], run_id=102, attempt=3)


def test_transport_attempts_are_immutable_details_not_additional_case_executions():
    first = execution()
    first["transport_attempts"] = 3
    retry = execution(status="passed", job=RETRY, role="recheck", original=first)
    retry["transport_attempts"] = 1
    result = ledger.case_history([first, retry], run_id=102, attempt=3)
    assert result["execution_count"] == 2 and result["attempt_count"] == 1
    assert [row["transport_attempts"] for row in result["executions"]] == [3, 1]


@pytest.mark.parametrize("damage", ["none", "missing-script", "missing-exit", "duplicate-exit",
                                    "extra-exit", "wrong-exit", "empty-report"])
def test_smoke_capture_must_be_complete_before_live_result_can_be_deferred(tmp_path, monkeypatch, damage):
    """The capture command validates reports and per-script raw exits, never runs smoke."""
    import os
    import subprocess
    import sys

    from tests.helpers import REPO_ROOT

    monkeypatch.chdir(tmp_path)
    observations = tmp_path / "ci-observations"
    observations.mkdir()
    (tmp_path / "smoke-results.txt").write_text(f"FAILED: {SCRIPT}\n")
    exits = {SCRIPT: 23}
    if damage == "missing-script":
        (tmp_path / "smoke-results.txt").write_text("PASSED: tests/smoke_tests/run_tf2.sh\n")
    elif damage == "missing-exit":
        exits = {}
    elif damage == "extra-exit":
        exits["tests/smoke_tests/run_tf2.sh"] = 0
    elif damage == "wrong-exit":
        exits[SCRIPT] = 0
    elif damage == "empty-report":
        (tmp_path / "smoke-results.txt").write_text("")
    payload = json.dumps(exits)
    if damage == "duplicate-exit":
        payload = '{"' + SCRIPT + '":23,"' + SCRIPT + '":23}'
    (observations / "smoke-exits.json").write_text(payload)
    result = subprocess.run([sys.executable, str(REPO_ROOT / "scripts/ci_execution_ledger.py"),
                             "smoke-complete", "--scripts", SCRIPT], env=dict(os.environ),
                            text=True, capture_output=True, check=False)
    if damage == "none":
        assert result.returncode == 0, result.stdout + result.stderr
        assert (tmp_path / "smoke-results.txt").read_text() == f"FAILED: {SCRIPT}\n"
    else:
        assert result.returncode != 0
        assert "invalid choice" not in result.stderr, "must reject bad evidence rather than a missing command"


def test_smoke_collector_gate_and_reporter_import_the_same_strict_shared_gate():
    import importlib

    shared = importlib.import_module("ci_recovery_evidence")
    assert callable(getattr(shared, "verified_smoke_history", None)), "smoke gate must be shared by every consumer"
    for name in ("scripts.summarize_tests", "scripts.ci_game_failure_issues"):
        consumer = importlib.import_module(name)
        assert consumer.verified_smoke_history is shared.verified_smoke_history
    path = "scripts/collect_smoke_rechecks.py"
    from tests.helpers import REPO_ROOT
    assert (REPO_ROOT / path).is_file(), "missing smoke collector"
    collector = load_module_from_repo("smoke_shared_collector", path)
    assert collector.eligible_smoke_rechecks is shared.eligible_smoke_rechecks


@pytest.mark.parametrize("damage", ["none", "wrong-child", "hidden-child77", "missing-child", "required-skip"])
@pytest.mark.parametrize("target", ["initial", "recheck"])
def test_required_workshop_initial_and_recheck_keep_the_actual_child_exit(tmp_path, evidence, damage, target):
    script = "tests/smoke_tests/run_gmodserver.sh"
    routing, selected, paths, index = indexed_recovery(tmp_path, script=script)
    producer = next(doc for doc in index["producers"] if
                    (doc["canonical"] == SOURCE if target == "initial" else doc["canonical"].startswith("smoke-recheck-results-")))
    row = producer["executions"][0]
    if damage == "wrong-child":
        row["smoke_child_exit"] = 23
    elif damage == "hidden-child77":
        row["smoke_child_exit"] = 77
        row["raw_exit"] = 1
    elif damage == "missing-child":
        del row["smoke_child_exit"]
    elif damage == "required-skip":
        row["required_skip"] = True
    (tmp_path / "ci-index.json").write_text(json.dumps(index))
    assert callable(getattr(evidence, "verified_smoke_history", None)), "missing shared indexed smoke gate"
    if damage == "none":
        history, recovered, _ = evidence.verified_smoke_history(tmp_path, routing, outputs(selected), selected,
                                                              paths[0], paths[1], paths[2])
        assert recovered == {(SOURCE, script)} and history[SOURCE, script]["verified"]
    else:
        with pytest.raises((ValueError, OSError)):
            evidence.verified_smoke_history(tmp_path, routing, outputs(selected), selected, *paths)
