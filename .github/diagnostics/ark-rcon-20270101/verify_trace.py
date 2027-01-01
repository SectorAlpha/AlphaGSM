"""Fail closed if the diagnostic harness did not observe actual info/query calls."""
import json
import hashlib
from pathlib import Path
import sys

root = Path(sys.argv[1])
commands = [json.loads(line) for line in (root / "commands.jsonl").read_text().splitlines()]
traces = {file.stem: [json.loads(line) for line in file.read_text().splitlines()]
          for file in root.glob("[0-9]*.jsonl")}
assert traces, "No actual RCON subprocess trace"
expected_hash = hashlib.sha256(Path(sys.argv[2]).read_bytes()).hexdigest()
assert all(rows[0].get("event") == "trace_start" and rows[0].get("source_sha256") == expected_hash for rows in traces.values()), "Traced source differs from checkout"
assert all(not any(row["event"] == "trace_limit_reached" for row in rows) for rows in traces.values())
for verb in ("info", "query"):
    starts = [row for row in commands if row.get("verb") == verb and row["event"] == "command_start"]
    ends = [row for row in commands if row.get("verb") == verb and row["event"] in {"command_finish", "command_exception"}]
    assert starts and ends, "Missing actual command interval: " + verb
    assert any(any(start["monotonic"] <= row.get("monotonic", -1) <= end["monotonic"]
                       and row.get("function") == "_source_rcon_command_once"
                       for row in rows)
                   for start in starts for end in ends if end["command_id"] == start["command_id"]
                   for rows in traces.values() if rows[0].get("command_id") == start["command_id"]), "Missing RCON trace inside " + verb
resources = [json.loads(line) for line in (root / "resources.jsonl").read_text().splitlines()]
assert any(row.get("stage") == "before-stop" and any(
    value.get("container_name") == row["expected_container_name"] and value.get("container_id")
    and value["state"].get("Running") is True and value["state"].get("Status") == "running"
    for value in row.get("containers", [])) for row in resources), "Missing exact live game container before stop"
if any(row.get("verb") == "query" and (row["event"] == "command_exception" or row.get("returncode", 0) != 0) for row in commands):
    assert any(row.get("stage") == "query-failure-before-original-doctor" and row.get("containers") for row in resources), "Missing query-failure snapshot"
assert any(row["event"] == "instrumentation_ready" and row["central_helper_patched"] and row["stop_alias_patched"] for row in commands)
print(json.dumps({"trace_guard": "PASS", "rcon_processes": len(traces), "records": sum(map(len, traces.values())),
                  "snapshot_stages": [row["stage"] for row in resources]}, sort_keys=True))
