#!/usr/bin/env python3
"""Collect failed integration JUnit cases for post-matrix CI rechecks."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parent))
from ci_execution_ledger import histories  # noqa: E402
from ci_recovery_evidence import eligible_rechecks, failed_rows, outcome, parse_cases, read_bytes, read_manifest, selected_sources  # noqa: E402


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("artifacts_dir", type=Path)
    parser.add_argument("--github-output", type=Path)
    parser.add_argument("--routing-manifest", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    return parser.parse_args()


def collect_failed_rechecks(artifacts_dir: Path, routing: dict | None = None) -> list[dict[str, str]]:
    """Select only call failures from the original matrix reports."""
    sources = selected_sources(routing) if routing is not None else None
    folders = sorted(artifacts_dir.glob("integration-results-*"))
    reports = [folder / "results.xml" for folder in folders]
    if sources is not None and {path.parent.name for path in reports} != set(sources):
        raise ValueError("missing or unexpected integration artifacts")
    rows = []
    for path in reports:
        source = path.parent.name
        allowed = {"results.xml", "exit-code.txt"}
        if any(child.name not in allowed for child in path.parent.iterdir()):
            raise ValueError("unexpected file in original integration evidence")
        data = read_bytes(path)
        cases = parse_cases(data)
        if sources is not None:
            expected = b"1" if any(outcome(case) in ("failed", "error") for case in cases) else b"0"
            if read_bytes(path.parent / "exit-code.txt", 32).strip() != expected:
                raise ValueError("original integration exit status disagrees with report")
        rows.extend(failed_rows(source, data, cases, sources[source] if sources is not None else None))
    return rows


def partition_integration_failures(
    initial_failures: list[tuple[str, str, str]],
    recheck_passes: set[tuple[str, str]],
) -> tuple[list[tuple[str, str, str]], list[tuple[str, str, str]]]:
    """Split initial failures into recovered and still-blocking cases."""

    recovered: list[tuple[str, str, str]] = []
    unrecovered: list[tuple[str, str, str]] = []
    for failure in initial_failures:
        source_artifact, nodeid, _reason = failure
        if (source_artifact, nodeid) in recheck_passes:
            recovered.append(failure)
        else:
            unrecovered.append(failure)
    return recovered, unrecovered


def main() -> int:
    args = parse_args()
    routing = read_manifest(args.routing_manifest)
    originals = collect_failed_rechecks(args.artifacts_dir, routing)
    history = histories(args.artifacts_dir, routing, args.routing_manifest)
    matrix = {"include": eligible_rechecks(originals, history)}
    payload = json.dumps(matrix, separators=(",", ":"))
    args.manifest.write_text(json.dumps({"schema_version": 1, "outputs": {
        "matrix": payload, "has_rechecks": str(bool(matrix["include"])).lower(),
    }}) + "\n", encoding="utf-8")
    print(f"Collected {len(matrix['include'])} integration rechecks")
    if args.github_output:
        # The raw manifest stays in Task 1's exact format. Only the Actions
        # dispatch matrix carries the immutable original ID to the fresh job.
        for row in matrix["include"]:
            original = history[row["source_artifact"], row["nodeid"]]["executions"][-1]
            row.update(original_execution_id=original["execution_id"],
                       original_producer_attempt=original["producer_attempt"])
        payload = json.dumps(matrix, separators=(",", ":"))
        with args.github_output.open("a", encoding="utf-8") as output:
            output.write("matrix=" + payload + "\n")
            output.write("has_rechecks=" + str(bool(matrix["include"])).lower() + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
