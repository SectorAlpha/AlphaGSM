#!/usr/bin/env python3
"""Select one fresh smoke execution per routed, observed live-command failure."""
import argparse
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ci_execution_ledger import histories  # noqa: E402
from ci_recovery_evidence import (eligible_smoke_rechecks, read_bytes, read_manifest,
                                  selected_smoke_sources, smoke_results)  # noqa: E402


def collect_failed_rechecks(artifacts_dir, routing):
    """Read raw failures only; eligibility later binds their observed runtime."""
    sources = selected_smoke_sources(routing)
    folders = sorted(artifacts_dir.glob("smoke-results-*"))
    if {folder.name for folder in folders} != set(sources):
        raise ValueError("missing or unexpected smoke artifacts")
    rows = []
    for folder in folders:
        report = folder / "smoke-results.txt"
        if (folder.is_symlink() or report.is_symlink() or not folder.is_dir()
                or set(folder.iterdir()) != {report}):
            raise ValueError("unexpected original smoke inventory")
        data = read_bytes(report)
        cases = smoke_results(data)
        runner, backend, scripts = sources[folder.name]
        if set(cases) != scripts:
            raise ValueError("missing or unexpected smoke scripts")
        rows.extend({"source_artifact": folder.name, "script": script, "runtime_backend": backend,
                     "runner_class": runner, "original_report_sha256": hashlib.sha256(data).hexdigest()}
                    for script, status in cases.items() if status == "failed")
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("artifacts_dir", type=Path)
    parser.add_argument("--routing-manifest", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--github-output", type=Path)
    args = parser.parse_args()
    routing = read_manifest(args.routing_manifest)
    originals = collect_failed_rechecks(args.artifacts_dir, routing)
    records = histories(args.artifacts_dir, routing, args.routing_manifest, collector_kind="smoke")
    rows = eligible_smoke_rechecks(originals, records)
    outputs = {"has_rechecks": str(bool(rows)).lower(),
               "matrix": json.dumps({"include": rows}, separators=(",", ":"))}
    args.manifest.write_text(json.dumps({"schema_version": 1, "outputs": outputs}) + "\n")
    if args.github_output:
        dispatched = []
        for row in rows:
            original = next(value for value in reversed(records[row["source_artifact"], row["script"]]["executions"])
                            if value["logical_job_key"] != "smoke-flake-recheck")
            dispatched.append(dict(row, original_execution_id=original["execution_id"],
                                   original_producer_attempt=original["producer_attempt"]))
        with args.github_output.open("a", encoding="utf-8") as target:
            target.write("has_rechecks=" + outputs["has_rechecks"] + "\n")
            target.write("matrix=" + json.dumps({"include": dispatched}, separators=(",", ":")) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
