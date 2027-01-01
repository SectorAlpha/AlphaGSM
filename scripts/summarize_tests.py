#!/usr/bin/env python3
"""Fail-closed required CI gate: job outcomes, complete artifacts, one recheck."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import xml.etree.ElementTree as ET

from collect_integration_rechecks import collect_failed_rechecks
from collect_smoke_rechecks import collect_failed_rechecks as collect_smoke
from ci_execution_ledger import describe
from ci_recovery_evidence import (matrix_rows, outcome, parse_cases, pytest_nodeid_from_testcase,
                                  read_bytes, read_manifest, routing_rows, smoke_record, strict_json,
                                  validate_rechecks, verified_history, verified_smoke_history)
from run_ci_workshop_tests import WORKSHOP_SMOKE_FILES, WORKSHOP_TEST_FILES


REQUIRED_JOBS = (
    'build lint unit-test windows-native-unit coverage system-install-test binary-build-smoke classify-changes '
    'discover-smoke-tests discover-integration-tests build-integration-image '
    'build-java-runtime build-quake-linux-runtime build-simple-tcp-runtime build-steamcmd-linux-runtime '
    'build-wine-proton-runtime backend-smoke-test backend-integration-test '
    'windows-minecraft-integration macos-minecraft-integration collect-integration-rechecks'
).split()
WINDOWS_NATIVE_CASES = {
    'tests/unit_tests/core/test_binary_update.py::test_wait_for_real_windows_process_exit',
    'tests/unit_tests/screen/test_supervisor_cleanup.py::'
    'test_native_windows_endpoint_reader_can_finish_during_cleanup',
    'tests/unit_tests/screen/test_managed_subprocess.py::test_windows_job_cleans_descendant_after_parent_exits',
    'tests/unit_tests/screen/test_managed_subprocess.py::test_windows_console_break_reaches_server',
}


def read_report(path: Path) -> dict[str, str]:
    """Reject missing, malformed, empty, duplicate, or truncated JUnit reports."""
    return {pytest_nodeid_from_testcase(case): outcome(case) for case in parse_cases(read_bytes(path))}


def summarize(artifacts: Path, job_results: dict, routing: dict, outputs: dict,
              routing_path: Path, recheck_path: Path, smoke_outputs=None, smoke_recheck_path=None) -> list[str]:
    """Return blocking errors; retain initial failures in the printed audit trail."""
    errors = []
    expected_files = set()
    initial_failures = set()
    smoke_failures = set()
    expected_smoke = set()
    smoke_evidence_valid = True

    def require_job(job, expected='success'):
        result = job_results.get(job, 'missing')
        if result != expected:
            errors.append(f'{job}: expected {expected}, got {result}')

    def read(artifact, filename):
        path = artifacts / artifact / filename
        expected_files.add(path)
        try:
            results = read_report(path)
            counts = {status: list(results.values()).count(status) for status in ('passed', 'skipped', 'failed', 'error')}
            print(f'{artifact}/{filename}: {counts}')
            return results
        except (OSError, ValueError, ET.ParseError) as exc:
            errors.append(f'{path}: {exc}')
            return {}

    for job in REQUIRED_JOBS:
        require_job(job)
    if routing.get('game_test_mode') not in ('skip', 'targeted', 'all'):
        errors.append('Missing or invalid routing mode')

    for kind in ('smoke', 'integration'):
        for runner_class in ('standard', 'heavy'):
            lane = f'{kind}_{runner_class}'
            try:
                rows = routing_rows(routing, lane)
            except ValueError as exc:
                errors.append(str(exc))
                # Still display the original results when the selection flag disagrees.
                rows = matrix_rows(routing[f'{lane}_matrix'])
            selected = bool(rows)
            if routing.get('game_test_mode') == 'skip' and selected:
                errors.append(f'{lane}: docs routing has selected tests')
            require_job(f'{kind}-test-{runner_class}', 'success' if selected else 'skipped')
            for row in rows:
                artifact = f'{kind}-results-{runner_class}-{row["label"]}'
                if kind == 'smoke':
                    path = artifacts / artifact / 'smoke-results.txt'
                    expected_files.add(path)
                    if path.parent in expected_smoke:
                        errors.append('Duplicate smoke matrix selection')
                        smoke_evidence_valid = False
                    expected_smoke.add(path.parent)
                    try:
                        records = {}
                        for line in read_bytes(path).decode('utf-8').splitlines():
                            status, script = smoke_record(line)
                            if script in records:
                                raise ValueError('Invalid or duplicate smoke result')
                            records[script] = status
                        if set(records) != set(row['scripts'].split()):
                            raise ValueError('Missing or unexpected smoke results')
                        smoke_failures.update((artifact, name) for name, status in records.items() if status == 'FAILED')
                        errors.extend(f'{artifact}: required Workshop smoke skipped: {name}'
                                      for name, status in records.items()
                                      if status == 'SKIPPED' and name in WORKSHOP_SMOKE_FILES)
                    except (OSError, ValueError) as exc:
                        smoke_evidence_valid = False
                        errors.append(f'{path}: {exc}')
                    continue
                results = read(artifact, 'results.xml')
                represented = {nodeid.split('::')[0] for nodeid in results}
                if represented != set(row['files'].split()):
                    errors.append(f'{artifact}: missing or unexpected integration test files')
                errors.extend(f'{artifact}: required Workshop integration skipped: {nodeid}'
                              for nodeid, status in results.items()
                              if status == 'skipped' and nodeid.split('::')[0] in WORKSHOP_TEST_FILES)
                failed = {nodeid for nodeid, status in results.items() if status == 'failed'}
                fixture_errors = {nodeid for nodeid, status in results.items() if status == 'error'}
                errors.extend(f'{artifact}: integration error {nodeid}' for nodeid in sorted(fixture_errors))
                initial_failures.update((artifact, nodeid) for nodeid in failed)
                exit_path = artifacts / artifact / 'exit-code.txt'
                expected_files.add(exit_path)
                try:
                    code = int(read_bytes(exit_path, 32).strip())
                    if code != (1 if failed or fixture_errors else 0):
                        raise ValueError(f'pytest exit {code} does not match report; only test failures can recover')
                except (OSError, ValueError) as exc:
                    errors.append(f'{exit_path}: {exc}')

    for filename in ('backend-process-results.xml', 'backend-docker-results.xml'):
        results = read('backend-integration-results-linux', filename)
        errors.extend(f'{filename}: FAILED {nodeid}' for nodeid, status in results.items() if status in ('failed', 'error'))

    windows = read('windows-native-unit-results-windows', 'windows-native-unit-results.xml')
    if set(windows) != WINDOWS_NATIVE_CASES or any(status != 'passed' for status in windows.values()):
        errors.append('windows-native-unit: expected exactly the four native Windows cases passed without skips')

    try:
        rechecks = matrix_rows(outputs['matrix'])
        required_fields = ('source_artifact', 'nodeid', 'runtime_backend', 'runner_class', 'original_report_sha256')
        if any(not isinstance(row, dict)
               or any(not isinstance(row.get(key), str) or not row[key] for key in required_fields)
               for row in rechecks):
            raise ValueError('invalid recheck row metadata')
    except (KeyError, TypeError, ValueError) as exc:
        errors.append(f'collect-integration-rechecks: missing or invalid recheck matrix output ({exc})')
        rechecks = []
    require_job('integration-flake-recheck', 'success' if rechecks else 'skipped')
    recovered = set()
    history = {}
    try:
        original_rows = collect_failed_rechecks(artifacts, routing=routing)
        if initial_failures or (artifacts / "ci-index.json").exists() or os.environ.get("CI_EXPECTED_RUN_ID"):
            history, recovered, recheck_files = verified_history(
                artifacts, routing, outputs, original_rows, routing_path, recheck_path, smoke_recheck_path)
            for (source, case), item in sorted(history.items()):
                print(f'{case} [{source}] {describe(item)}')
                if source.startswith("integration-") and item["classification"] == "passed-after-retry":
                    initial_failures.add((source, case))
                    recovered.add((source, case))
        else:
            recovered, recheck_files = validate_rechecks(artifacts, outputs, original_rows)
        expected_files.update(recheck_files)
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        recovered.clear()
        errors.append(f'Invalid integration recheck evidence: {exc}')
    if smoke_recheck_path is not None or 'collect-smoke-rechecks' in job_results:
        require_job('collect-smoke-rechecks')
        smoke_rows = []
        try:
            smoke_rows = matrix_rows(smoke_outputs['matrix'])
            if smoke_outputs.get('has_rechecks') != str(bool(smoke_rows)).lower():
                raise ValueError('invalid smoke selection flag')
        except (KeyError, TypeError, ValueError) as exc:
            errors.append(f'collect-smoke-rechecks: missing or invalid recheck matrix output ({exc})')
        require_job('smoke-flake-recheck', 'success' if smoke_rows else 'skipped')
        try:
            if smoke_recheck_path is None:
                raise ValueError('missing smoke recheck manifest')
            smoke_history, smoke_recovered, smoke_files = verified_smoke_history(
                artifacts, routing, smoke_outputs, collect_smoke(artifacts, routing),
                routing_path, recheck_path, smoke_recheck_path)
            expected_files.update(smoke_files)
            recovered.update(smoke_recovered)
            for (source, case), item in smoke_history.items():
                if source.startswith('smoke-'):
                    if (source, case) not in history:
                        print(f'{case} [{source}] {describe(item)}')
                    history[source, case] = item
                    if item['classification'] == 'passed-after-retry':
                        smoke_failures.add((source, case))
                        recovered.add((source, case))
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            errors.append(f'Invalid smoke recheck evidence: {exc}')
            recovered = {key for key in recovered if not key[0].startswith('smoke-')}
    elif any(artifacts.glob('smoke-recheck-results-*')):
        errors.append('Missing smoke recheck manifest')
    if expected_smoke != set(artifacts.glob('smoke-results-*')) or any(
            child.name != 'smoke-results.txt' for folder in expected_smoke if folder.is_dir()
            for child in folder.iterdir()):
        errors.append('Missing or unexpected smoke artifact inventory')
        smoke_evidence_valid = False
    if not smoke_evidence_valid:
        recovered.clear()
    initial_failures.update(smoke_failures)
    for source, nodeid in sorted(initial_failures):
        label = 'FLAKY RECOVERED' if (source, nodeid) in recovered else 'FAILED'
        print(f'{label} {nodeid} [{source}] (initial failure retained)')
        if (source, nodeid) not in recovered:
            kind = 'smoke' if source.startswith('smoke-') else 'integration'
            errors.append(f'{source}: persistent {kind} failure {nodeid}')

    actual_files = {path for path in artifacts.glob('*-results-*/*') if path.is_file()}
    for path in sorted(actual_files - expected_files):
        errors.append(f'Unexpected result artifact file: {path}')
    automatic = sum(history[key]["execution_count"] == 2 and history[key]["executions"][-1]["role"] == "recheck"
                    for key in recovered)
    print(f'Checked {len(expected_files)} expected artifact files; {len(initial_failures)} initial failures; '
          f'{automatic} recovered by one recheck, {len(recovered) - automatic} recovered after manual reruns')
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('artifacts_dir', type=Path)
    parser.add_argument('--routing-manifest', type=Path, required=True)
    parser.add_argument('--recheck-manifest', type=Path, required=True)
    parser.add_argument('--smoke-recheck-manifest', type=Path)
    args = parser.parse_args()
    errors = []
    try:
        job_results = strict_json(os.environ['CI_JOB_RESULTS_JSON'])
        if not isinstance(job_results, dict) or any(not isinstance(value, str) for value in job_results.values()):
            raise ValueError('Expected compact job name to result map')
        try:
            routing = read_manifest(args.routing_manifest)
        except (ValueError, OSError) as exc:
            errors.append(f'Invalid or missing CI evidence: routing manifest: {exc}')
            for job in REQUIRED_JOBS:
                if job_results.get(job) != 'success':
                    errors.append(f"{job}: expected success, got {job_results.get(job, 'missing')}")
            for path in sorted(args.artifacts_dir.glob("integration-results-*/results.xml")):
                try:
                    for case, status in read_report(path).items():
                        if status in ("failed", "error"):
                            print(f"FAILED {case} [{path.parent.name}] (initial failure retained)")
                except (OSError, ValueError):
                    errors.append(f"{path.parent.name}: invalid original report")
            routing = None
        try:
            rechecks = read_manifest(args.recheck_manifest)
        except (ValueError, OSError) as exc:
            errors.append(f'Invalid or missing CI evidence: recheck manifest: {exc}')
            rechecks = {}
        smoke_rechecks = None
        if args.smoke_recheck_manifest is not None:
            try:
                smoke_rechecks = read_manifest(args.smoke_recheck_manifest)
            except (ValueError, OSError) as exc:
                errors.append(f'Invalid or missing CI evidence: smoke recheck manifest: {exc}')
                smoke_rechecks = {}
        if routing is not None:
            errors.extend(summarize(args.artifacts_dir, job_results, routing, rechecks,
                                    args.routing_manifest, args.recheck_manifest,
                                    smoke_rechecks, args.smoke_recheck_manifest))
    except (KeyError, TypeError, ValueError, OSError, ET.ParseError) as exc:
        errors.append(f'Invalid or missing CI evidence: {exc}')
    for error in errors:
        print(f'FAIL: {error}')
    return int(bool(errors))


if __name__ == '__main__':
    raise SystemExit(main())
