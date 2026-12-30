"""Bounded, redacted evidence for a Frozen Flame smoke readiness failure."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


MAX_BYTES = 8192
MAX_LOGS = 4
MAX_PROCESSES = 32
COMMAND_TIMEOUT = 10


def collect_engine_logs(install):
    """Read only bounded tails from the game's Saved/Logs folders inside its install."""
    install = Path(install).resolve()
    rows = []
    for pattern in ("Saved/Logs/*.log", "*/Saved/Logs/*.log"):
        for path in install.glob(pattern):
            if len(rows) >= MAX_LOGS:
                return rows
            try:
                if not path.is_file() or not path.resolve().is_relative_to(install):
                    continue
                with path.open("rb") as handle:
                    handle.seek(0, os.SEEK_END)
                    offset = max(0, handle.tell() - MAX_BYTES)
                    handle.seek(offset)
                    tail = handle.read(MAX_BYTES).decode("utf-8", errors="replace")
                    if offset:
                        tail = tail.partition("\n")[2]  # omit a cut-off credential key/value line
                rows.append({"path": str(path.relative_to(install)),
                             "tail": "\n".join(tail.splitlines()[-40:])})
            except OSError as exc:
                rows.append({"path": str(path.relative_to(install)), "error": type(exc).__name__})
    return rows


def collect_process_state(install, proc_root="/proc"):
    """Read matching executable identity and wait state; never argv or environment."""
    install = Path(install).resolve()
    rows = []
    for process in sorted(Path(proc_root).glob("[0-9]*"))[:512]:
        if len(rows) >= MAX_PROCESSES:
            break
        try:
            if not (process / "cwd").resolve().is_relative_to(install):
                continue
            with (process / "stat").open(encoding="utf-8", errors="replace") as handle:
                fields = handle.read(4096).rsplit(")", 1)[-1].split()
            executable = (process / "exe").resolve()
            with (process / "comm").open(encoding="utf-8", errors="replace") as handle:
                comm = handle.read(64).strip()
            with (process / "wchan").open(encoding="utf-8", errors="replace") as handle:
                wait_channel = handle.read(128).strip()
            rows.append({"pid": int(process.name), "state": fields[0],
                         "parent_pid": int(fields[1]), "comm": comm,
                         "executable": str(executable.relative_to(install))
                         if executable.is_relative_to(install) else executable.name,
                         "wait_channel": wait_channel,
                         "exit_code": int(fields[49]) if fields[0] == "Z" and len(fields) > 49 else None})
        except (OSError, ValueError, IndexError):
            continue
    return rows


def collect_command(command):
    """Keep command status and bounded output without an unbounded capture buffer."""
    with tempfile.TemporaryFile() as output:
        try:
            result = subprocess.run(command, stdout=output, stderr=subprocess.STDOUT,
                                    check=False, timeout=COMMAND_TIMEOUT)
            returncode = result.returncode
        except subprocess.TimeoutExpired:
            returncode = 124
        except OSError as exc:
            return {"returncode": None, "error": type(exc).__name__}
        output.seek(0)
        return {"returncode": returncode,
                "output": output.read(MAX_BYTES).decode("utf-8", errors="replace")}


def main():
    repo, server, config, install = sys.argv[1:]
    sys.path.insert(0, repo)
    sys.path.insert(0, str(Path(repo) / "src"))
    os.environ["ALPHAGSM_CONFIG_LOCATION"] = config
    # Use the same credential-aware redaction as the existing CI failure reports.
    from tests.integration_tests.conftest import _redact_logged_text  # pylint: disable=import-outside-toplevel

    report = {"engine_logs": collect_engine_logs(install),
              "processes": collect_process_state(install), "commands": {}}
    if not report["processes"]:
        report["process_note"] = "No matching live process; exited process status is unavailable."
    for args in (("status",), ("query",), ("info", "--json"), ("doctor", "--json")):
        report["commands"][" ".join(args)] = collect_command(
            [sys.executable, str(Path(repo) / "alphagsm"), server, *args])
    print("[diagnostic] Frozen Flame readiness failure (bounded and redacted)")
    # Redact text before JSON encoding so escaped quotes cannot conceal key/value pairs.
    def clean(value):
        if isinstance(value, dict):
            return {key: clean(item) for key, item in value.items()}
        if isinstance(value, list):
            return [clean(item) for item in value]
        if isinstance(value, str):
            return _redact_logged_text(value)
        return value
    print(json.dumps(clean(report), ensure_ascii=True))


if __name__ == "__main__":
    main()
