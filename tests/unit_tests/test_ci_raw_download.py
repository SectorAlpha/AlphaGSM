"""Exercise the raw Actions layout boundary without network access or ZIP extraction."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
import yaml

from tests.helpers import REPO_ROOT, load_module_from_repo


HELPER = "scripts/ci_raw_download.py"
ACTION = "./.github/actions/download-raw-artifacts"
SDK = "actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333"
RUN = 53209106452
SMOKE = "smoke-results-*"
ALL = "*-results-*"
PAYLOAD = b"\x00untouched\r\n\xff\n"


def adapter():
    # Missing implementation is a behavioral assertion, never a collection error.
    assert (REPO_ROOT / HELPER).is_file(), "missing raw download layout adapter"
    return load_module_from_repo("raw_download", HELPER)


def physical(number, attempt=1, kind="smoke"):
    return f"{kind}-results-standard-batch-{number}-r{RUN}-a{attempt}-{number:032x}"


def item(number, name=None):
    return {"id": number, "name": name or physical(number), "expired": False,
            "workflow_run": {"id": RUN}, "digest": f"sha256:{number:064x}"}


def inventory(root, entries):
    path = root / "ci-inventory.json"
    path.write_text(json.dumps({"run_id": RUN, "attempt": 2, "artifacts": entries}))
    return path


def prepare(root, entries, pattern=SMOKE):
    destination = root / "raw artifacts"
    stage, plan, count = adapter().prepare(inventory(root, entries), RUN, pattern, destination)
    assert stage.is_dir() and not list(stage.iterdir()) and plan.is_file()
    assert stage.parent != destination and destination not in stage.parents
    assert destination not in plan.parents and stage not in plan.parents
    assert stage.stat().st_dev == root.stat().st_dev
    return stage, plan, count, destination


def populate(stage, names):
    for name in names:
        folder = stage / name
        folder.mkdir()
        (folder / "smoke-results.txt").write_bytes(PAYLOAD + name.encode())


def test_zero_matches_promote_empty_directory_only(tmp_path):
    stage, plan, count, destination = prepare(tmp_path, [item(1, physical(1, kind="integration"))])
    assert count == 0 and not destination.exists()
    adapter().promote(plan)
    assert destination.is_dir() and not list(destination.iterdir())
    assert not stage.exists()


@pytest.mark.parametrize("nested", [False, True], ids=["flat-sdk-singleton", "already-named"])
def test_one_match_uses_exact_physical_name_and_keeps_all_bytes(tmp_path, nested):
    name = physical(5, kind="integration")
    stage, plan, count, destination = prepare(tmp_path, [item(1), item(5, name)], "integration-results-*")
    assert count == 1 and not destination.exists()
    folder = stage / name if nested else stage
    folder.mkdir(exist_ok=True)
    # Larger than the JSON/report-metadata budget. Layout normalization must
    # never inspect, rewrite, truncate or discard captured output.
    report = folder / "results.xml"
    with report.open("wb") as output:
        output.write(PAYLOAD)
        output.seek(17 * 1024 * 1024)
        output.write(b"end")
    (folder / "exit-code.txt").write_bytes(b"1\r\n")
    stat = report.stat()
    digest = hashlib.sha256(report.read_bytes()).digest()
    adapter().promote(plan)
    assert list(destination.iterdir()) == [destination / name]
    final = destination / name / "results.xml"
    assert final.stat().st_ino == stat.st_ino
    assert hashlib.sha256(final.read_bytes()).digest() == digest
    assert (final.parent / "exit-code.txt").read_bytes() == b"1\r\n"


def test_all_results_includes_previous_attempts_rechecks_and_fixed_artifacts(tmp_path):
    names = [physical(1, 1), physical(1, 2), physical(2, kind="integration"),
             f"smoke-recheck-results-smoke-results-standard-batch-1-0-r{RUN}-a2-{'a' * 32}",
             f"backend-integration-results-linux-r{RUN}-a1-{'b' * 32}"]
    entries = [item(i, name) for i, name in enumerate(names, 1)] + [item(99, "ci-meta-other")]
    stage, plan, count, destination = prepare(tmp_path, entries, ALL)
    assert count == len(names)
    populate(stage, names)
    adapter().promote(plan)
    assert {folder.name for folder in destination.iterdir()} == set(names)
    for name in names:
        assert (destination / name / "smoke-results.txt").read_bytes() == PAYLOAD + name.encode()


@pytest.mark.parametrize("size, matching", [(101, [101]), (534, [*range(1, 51), *range(529, 535)])])
def test_frozen_inventory_includes_matches_on_last_page(tmp_path, size, matching):
    entries = [item(i, physical(i) if i in matching else f"ci-meta-{i}") for i in range(1, size + 1)]
    stage, plan, count, destination = prepare(tmp_path, entries)
    assert count == len(matching)
    if size == 101:
        (stage / "smoke-results.txt").write_bytes(PAYLOAD)
    else:
        populate(stage, [physical(i) for i in matching])
    adapter().promote(plan)
    assert {folder.name for folder in destination.iterdir()} == {physical(i) for i in matching}


def test_omitted_final_page_cannot_publish_fifty_of_fifty_six_smoke_results(tmp_path):
    entries = [item(i, physical(i) if i <= 50 or i > 528 else f"ci-meta-{i}") for i in range(1, 535)]
    stage, plan, count, destination = prepare(tmp_path, entries)
    assert count == 56
    populate(stage, [physical(i) for i in range(1, 51)])
    with pytest.raises(ValueError):
        adapter().promote(plan)
    assert not destination.exists()


@pytest.mark.parametrize("damage", ["empty", "empty-folder", "wrong-name", "mixed", "extra", "flat-multiple",
                                    "partial-multiple", "symlink-folder", "symlink-file", "symlink-nested",
                                    "symlink-stage", "late-destination", "late-symlink"])
def test_never_merge_partial_ambiguous_or_linked_downloads(tmp_path, damage):
    entries = [item(1), item(2)] if damage.endswith("multiple") else [item(1)]
    stage, plan, _, destination = prepare(tmp_path, entries)
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "sentinel"
    sentinel.write_bytes(PAYLOAD)
    if damage == "empty-folder":
        (stage / physical(1)).mkdir()
    elif damage == "wrong-name":
        populate(stage, [physical(7)])
    elif damage == "flat-multiple":
        (stage / "smoke-results.txt").write_bytes(PAYLOAD)
    elif damage == "symlink-folder":
        (stage / physical(1)).symlink_to(outside, target_is_directory=True)
    elif damage == "symlink-file":
        (stage / "smoke-results.txt").symlink_to(sentinel)
    elif damage == "symlink-stage":
        stage.rmdir()
        stage.symlink_to(outside, target_is_directory=True)
    elif damage != "empty":
        populate(stage, [physical(1)])
        if damage == "mixed":
            (stage / "smoke-results.txt").write_bytes(PAYLOAD)
        elif damage == "extra":
            populate(stage, [physical(7)])
        elif damage == "symlink-nested":
            nested = stage / physical(1) / "subdirectory"
            nested.mkdir()
            (nested / "secret").symlink_to(sentinel)
        elif damage == "late-destination":
            destination.mkdir()
            (destination / "existing").write_bytes(PAYLOAD)
        elif damage == "late-symlink":
            destination.symlink_to(outside, target_is_directory=True)
    with pytest.raises((ValueError, OSError)):
        adapter().promote(plan)
    assert sentinel.read_bytes() == PAYLOAD and list(outside.iterdir()) == [sentinel]
    if damage == "late-destination":
        assert (destination / "existing").read_bytes() == PAYLOAD
    elif damage == "late-symlink":
        assert destination.is_symlink()
    else:
        assert not destination.exists()


@pytest.mark.parametrize("entries", [
    [item(1), item(2, physical(1))], [item(1), item(1, physical(2))],
    [item(1, "smoke-results-../../escape")], [item(1, "smoke-results-..\\escape")],
    [item(1, "smoke-results-injected\nkey=value")], [item(1, "/absolute-results-escape")],
    [dict(item(1), id=True)], [dict(item(1), id=0)], [dict(item(1), expired=True)],
    [dict(item(1), workflow_run={"id": RUN + 1})], [dict(item(1), digest="missing")],
    [dict(item(1), name=None)], [{}],
])
def test_unsafe_or_ambiguous_inventory_rejected_before_download(tmp_path, entries):
    helper = adapter()
    destination = tmp_path / "raw-artifacts"
    with pytest.raises(ValueError):
        helper.prepare(inventory(tmp_path, entries), RUN, ALL, destination)
    assert not destination.exists()


@pytest.mark.parametrize("damage", ["different-run", "duplicate-json-key", "too-large", "destination-file",
                                    "destination-populated", "destination-symlink"])
def test_prepare_refuses_stale_or_untrusted_inputs(tmp_path, damage):
    helper = adapter()
    path = inventory(tmp_path, [item(1)])
    destination = tmp_path / "raw-artifacts"
    if damage == "different-run":
        path.write_text(json.dumps({"run_id": RUN + 1, "artifacts": [item(1)]}))
    elif damage == "duplicate-json-key":
        path.write_text('{"run_id":%d,"artifacts":[],"artifacts":[]}' % RUN)
    elif damage == "too-large":
        with path.open("ab") as output:
            output.truncate(64 * 1024 * 1024 + 1)
    elif damage == "destination-file":
        destination.write_bytes(PAYLOAD)
    elif damage == "destination-populated":
        destination.mkdir()
        (destination / "existing").write_bytes(PAYLOAD)
    else:
        destination.symlink_to(tmp_path / "absent", target_is_directory=True)
    with pytest.raises((OSError, ValueError)):
        helper.prepare(path, RUN, SMOKE, destination)


def test_composite_cli_uses_fresh_native_paths_and_selects_one_exact_name(tmp_path):
    script = REPO_ROOT / HELPER
    assert script.is_file(), "missing layout adapter entry point"
    name = physical(2)
    output = tmp_path / "outputs"
    destination = tmp_path / "raw artifacts"
    env = dict(os.environ, GITHUB_OUTPUT=str(output), RAW_RUN_ID=str(RUN), RAW_PATTERN=name,
               RAW_INVENTORY=str(inventory(tmp_path, [item(1), item(2)])), RAW_DESTINATION=str(destination),
               RAW_MERGE="false")
    command = [sys.executable, "-I", str(script)]
    subprocess.run(command + ["prepare"], cwd=tmp_path, env=env, check=True)
    first = dict(line.split("=", 1) for line in output.read_text().splitlines())
    output.write_text("")
    subprocess.run(command + ["prepare"], cwd=tmp_path, env=env, check=True)
    second = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert first["count"] == second["count"] == "1"
    assert first["stage"] != second["stage"] and first["plan"] != second["plan"]
    assert Path(first["stage"]).is_absolute() and Path(first["plan"]).is_absolute()
    (Path(first["stage"]) / "smoke-results.txt").write_bytes(PAYLOAD)
    assert not destination.exists(), "a stopped or failed SDK step must not publish its partial staging tree"
    subprocess.run(command + ["promote"], cwd=tmp_path, env=dict(env, RAW_PLAN=first["plan"]), check=True)
    assert (destination / name / "smoke-results.txt").read_bytes() == PAYLOAD


@pytest.mark.parametrize("workflow, job, pattern", [
    ("unittest.yaml", "collect-integration-rechecks", "integration-results-*"),
    ("unittest.yaml", "collect-smoke-rechecks", SMOKE),
    ("unittest.yaml", "summarize-tests", ALL),
    ("game-failure-issues.yml", "report", ALL),
])
def test_only_raw_download_uses_adapter_between_inventory_and_materialization(workflow, job, pattern):
    steps = yaml.load((REPO_ROOT / ".github/workflows" / workflow).read_text(), Loader=yaml.BaseLoader)["jobs"][job]["steps"]
    raw, = [step for step in steps if "-results-" in step.get("with", {}).get("pattern", "")]
    assert raw["uses"] == ACTION
    run_id = "${{ env.SOURCE_RUN_ID }}" if job == "report" else "${{ github.run_id }}"
    assert raw["with"] == {"github-token": "${{ github.token }}", "run-id": run_id, "pattern": pattern,
                           "path": "raw-artifacts", "merge-multiple": "false"}
    assert "continue-on-error" not in raw and "if" not in raw
    inventory_step, = [s for s in steps if s.get("id") == "inventory"]
    materialize, = [s for s in steps if "ci_execution_ledger.py materialize" in s.get("run", "")]
    assert steps.index(inventory_step) < steps.index(raw) < steps.index(materialize)
    assert materialize["if"] == "always()"
    metadata, = [s for s in steps if s.get("with", {}).get("pattern") == "ci-meta-*"]
    assert metadata["uses"] == "actions/download-artifact@v8"
    assert metadata["with"]["run-id"] == run_id and metadata["with"]["path"] == "ci-producers"


def test_composite_downloads_to_staging_and_never_promotes_a_failed_sdk_step():
    path = REPO_ROOT / ACTION / "action.yml"
    assert path.is_file(), "missing raw artifact composite"
    action = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
    assert action["runs"]["using"] == "composite"
    assert action["inputs"]["inventory"]["default"] == "ci-inventory.json"
    prepare_step, sdk, promote = action["runs"]["steps"]
    assert all("continue-on-error" not in s for s in (prepare_step, sdk, promote))
    assert prepare_step["id"] == "prepare" and "if" not in prepare_step
    assert prepare_step["env"] == {"RAW_INVENTORY": "${{ inputs.inventory }}", "RAW_PATTERN": "${{ inputs.pattern }}",
                                   "RAW_RUN_ID": "${{ inputs.run-id }}", "RAW_DESTINATION": "${{ inputs.path }}",
                                   "RAW_MERGE": "${{ inputs.merge-multiple }}"}
    assert sdk["uses"] == SDK and sdk["id"] == "download"
    assert sdk["if"] == "steps.prepare.outputs.count != '0'"
    assert sdk["with"] == {"github-token": "${{ inputs.github-token }}", "run-id": "${{ inputs.run-id }}",
                           "pattern": "${{ inputs.pattern }}", "path": "${{ steps.prepare.outputs.stage }}",
                           "merge-multiple": "false", "digest-mismatch": "error"}
    assert promote["if"] == "success() && (steps.prepare.outputs.count == '0' || steps.download.outcome == 'success')"
    assert promote["env"] == {"RAW_PLAN": "${{ steps.prepare.outputs.plan }}"}
    for step, operation in [(prepare_step, "prepare"), (promote, "promote")]:
        assert step["shell"] == "bash"
        assert HELPER in step["run"] and step["run"].strip().endswith(" " + operation)
        assert "${{" not in step["run"]
