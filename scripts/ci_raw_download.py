"""Stage official Actions downloads and restore the ledger's raw directory layout."""

from fnmatch import fnmatchcase
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile


INVENTORY_LIMIT = 64 * 1024 * 1024
PLAN_LIMIT = 4 * 1024 * 1024
PATTERNS = {"smoke-results-*", "integration-results-*", "*-results-*"}
COMPONENT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,254}")


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON key")
    return result


def _invalid_number(_value):
    raise ValueError("invalid JSON number")


def _metadata(path, limit, *, check_digest=False):
    if path.is_symlink() or not path.is_file():
        raise ValueError("missing or linked download metadata")
    with path.open("rb") as source:
        data = source.read(limit + 1)
    if len(data) > limit:
        raise ValueError("oversized download metadata")
    if check_digest and path.name != hashlib.sha256(data).hexdigest() + ".json":
        raise ValueError("changed download plan")
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_invalid_number)
    except RecursionError as exc:
        raise ValueError("excessive metadata nesting") from exc


def _expected(inventory, run_id, pattern):
    if pattern not in PATTERNS and not (COMPONENT.fullmatch(pattern) and "-results-" in pattern):
        raise ValueError("unsupported raw artifact selection")
    data = _metadata(inventory, INVENTORY_LIMIT)
    if (not isinstance(data, dict) or type(run_id) is not int or run_id <= 0
            or type(data.get("run_id")) is not int or data["run_id"] != run_id
            or not isinstance(data.get("artifacts"), list)):
        raise ValueError("wrong or missing raw artifact inventory")
    names, ids = set(), set()
    for item in data["artifacts"]:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            raise ValueError("invalid inventory entry")
        name = item["name"]
        if not fnmatchcase(name, pattern):
            continue
        number, source, digest = item.get("id"), item.get("workflow_run"), item.get("digest")
        if (not COMPONENT.fullmatch(name) or name in names or type(number) is not int or number <= 0
                or number in ids or item.get("expired") is not False or not isinstance(source, dict)
                or type(source.get("id")) is not int or source["id"] != run_id
                or not isinstance(digest, str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", digest)):
            raise ValueError("invalid, expired or ambiguous raw artifact")
        names.add(name)
        ids.add(number)
    return sorted(names)


def _destination_state(path):
    if any(part.is_symlink() for part in (path, *path.parents)):
        raise ValueError("linked raw destination")
    if not path.exists():
        return None
    if not path.is_dir() or any(path.iterdir()):
        raise ValueError("raw destination is not empty")
    stat = path.stat()
    return [stat.st_dev, stat.st_ino]


def prepare(inventory, run_id, pattern, destination):
    """Freeze all matching physical names, including superseded attempts."""
    names = _expected(inventory, run_id, pattern)
    destination = destination.absolute()
    if ".." in destination.parts or any(char in str(destination) for char in "\r\n"):
        raise ValueError("unsafe destination")
    state = _destination_state(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    workspace = Path(tempfile.mkdtemp(prefix=".ci-raw-", dir=destination.parent))
    stage = workspace / "payload"
    stage.mkdir()
    # Keep the plan outside the SDK extraction tree and bind it to its step output.
    data = json.dumps({"names": names, "destination": destination.name, "state": state}).encode()
    if len(data) > PLAN_LIMIT:
        raise ValueError("oversized download plan")
    plan = workspace / (hashlib.sha256(data).hexdigest() + ".json")
    plan.write_bytes(data)
    return stage, plan, len(names)


def promote(plan):
    """Normalize v8's flat singleton without opening or copying any report."""
    workspace = plan.parent
    if any(part.is_symlink() for part in (workspace, *workspace.parents)):
        raise ValueError("linked download workspace")
    data = _metadata(plan, PLAN_LIMIT, check_digest=True)
    names = data["names"]
    destination = workspace.parent / data["destination"]
    stage = workspace / "payload"
    if stage.is_symlink() or not stage.is_dir():
        raise ValueError("missing or linked download directory")
    entries = list(stage.iterdir())
    if len(names) == 1 and entries and all(not path.is_symlink() and path.is_file() for path in entries):
        normalized = workspace / "normalized"
        normalized.mkdir()
        stage.rename(normalized / names[0])
        stage = normalized
    if {path.name for path in stage.iterdir()} != set(names):
        raise ValueError("incomplete or unexpected raw artifact inventory")
    for name in names:
        folder = stage / name
        if folder.is_symlink() or not folder.is_dir():
            raise ValueError("expected distinct raw artifact directories")
        # Ledger reports contain only immediate regular files. Reject directories
        # of any depth here; exact filenames and hashes remain the ledger's job.
        files = list(folder.iterdir())
        if not files or any(path.is_symlink() or not path.is_file() for path in files):
            raise ValueError("invalid raw artifact payload")
    if _destination_state(destination) != data["state"]:
        raise ValueError("changed raw destination")
    stage.rename(destination)


def main():
    env = os.environ
    if sys.argv[1:] == ["prepare"] and env["RAW_MERGE"] == "false":
        stage, plan, count = prepare(Path(env["RAW_INVENTORY"]), int(env["RAW_RUN_ID"]),
                                     env["RAW_PATTERN"], Path(env["RAW_DESTINATION"]))
        with Path(env["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
            print(f"stage={stage}\nplan={plan}\ncount={count}", file=output)
    elif sys.argv[1:] == ["promote"]:
        promote(Path(env["RAW_PLAN"]))
    else:
        raise ValueError("expected isolated raw artifact download")


if __name__ == "__main__":
    main()
