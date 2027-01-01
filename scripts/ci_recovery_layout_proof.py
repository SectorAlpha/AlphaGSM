"""GitHub-only layout proof; fixtures never represent executed game cases."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request

SOURCE = Path(os.environ["PROOF_SOURCE_ROOT"]).resolve()
EXPECTED = os.environ["PROOF_SOURCE_SHA"]
assert subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=SOURCE, text=True).strip() == EXPECTED
sys.path.insert(0, str(SOURCE / "scripts"))
from ci_execution_ledger import physical_name, read_documents  # noqa: E402


def checksum(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def fixtures():
    run = int(os.environ["GITHUB_RUN_ID"])
    attempt = int(os.environ["GITHUB_RUN_ATTEMPT"])
    docs = []
    for label in ("one", "two"):
        doc = {"schema_version": 1, "run_id": run, "producer_attempt": attempt,
               "logical_job_key": "produce-layout-fixtures", "matrix_key": "layout-" + label,
               "role": "initial", "proof_kind": "artifact-layout-only", "proof_marker": label,
               "executions": []}
        docs.append((physical_name(doc, "metadata"), doc))
    return docs


def marker(label):
    return f'layout-only:{label}:{os.environ["GITHUB_RUN_ID"]}:{os.environ["GITHUB_RUN_ATTEMPT"]}:{EXPECTED}\n'.encode()


def produce():
    root = Path("proof-fixtures")
    root.mkdir()
    outputs = {}
    for label, (name, doc) in zip(("one", "two"), fixtures()):
        raw = f'ci-recovery-proof-raw-{label}-r{doc["run_id"]}-a{doc["producer_attempt"]}'
        (root / f"marker-{label}.txt").write_bytes(marker(label))
        (root / (name + ".json")).write_text(json.dumps(doc), encoding="utf-8")
        outputs.update({"raw_" + label: raw, "meta_" + label: name})
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as target:
        for key, value in outputs.items():
            target.write(f"{key}={value}\n")


def files(root):
    return sorted(str(path.relative_to(root)) for path in root.rglob("*") if path.is_file())


def rejected(root):
    try:
        read_documents(root)
    except ValueError:
        return
    raise AssertionError("invalid downloaded metadata was accepted")


def check():
    before = {name: checksum(SOURCE / "scripts" / name)
              for name in ("ci_execution_ledger.py", "ci_recovery_evidence.py")}
    root = Path("proof-downloads")
    docs = dict(fixtures())
    names = list(docs)
    suffix = f'r{os.environ["GITHUB_RUN_ID"]}-a{os.environ["GITHUB_RUN_ATTEMPT"]}'
    raw = [f"ci-recovery-proof-raw-{label}-{suffix}" for label in ("one", "two")]
    expected_paths = {
        "raw-single": [f"{raw[0]}/marker-one.txt"],
        "raw-multiple": [f"{raw[0]}/marker-one.txt", f"{raw[1]}/marker-two.txt"],
        "meta-single": [names[0] + ".json"],
        "meta-multiple": sorted(f"{name}/{name}.json" for name in names),
    }
    for kind, expected in expected_paths.items():
        assert files(root / kind) == expected, (kind, files(root / kind), expected)
    for label, name in zip(("one", "two"), raw):
        assert (root / "raw-multiple" / name / f"marker-{label}.txt").read_bytes() == marker(label)
    assert (root / "raw-single" / raw[0] / "marker-one.txt").read_bytes() == marker("one")
    assert read_documents(root / "meta-single") == {names[0]: docs[names[0]]}
    assert read_documents(root / "meta-multiple") == docs
    single_bytes = (root / "meta-single" / (names[0] + ".json")).read_bytes()
    assert single_bytes == (root / "meta-multiple" / names[0] / (names[0] + ".json")).read_bytes()
    assert all(doc["executions"] == [] and doc["proof_kind"] == "artifact-layout-only" for doc in docs.values())
    for damage in ("duplicate", "identity", "stem", "nested"):
        with tempfile.TemporaryDirectory() as temporary:
            copy = Path(temporary) / "metadata"
            shutil.copytree(root / "meta-single", copy)
            path = copy / (names[0] + ".json")
            if damage == "duplicate":
                (copy / names[0]).mkdir()
                (copy / names[0] / path.name).write_bytes(path.read_bytes())
            elif damage == "identity":
                doc = json.loads(path.read_bytes())
                doc["producer_attempt"] += 1
                path.write_text(json.dumps(doc), encoding="utf-8")
            elif damage == "stem":
                path.rename(copy / "ci-meta-invalid.json")
            else:
                nested = copy / "nested" / names[0]
                nested.mkdir(parents=True)
                path.rename(nested / path.name)
            rejected(copy)
    api = f'{os.environ["GITHUB_API_URL"]}/repos/{os.environ["GITHUB_REPOSITORY"]}/actions/runs/{os.environ["GITHUB_RUN_ID"]}/artifacts?per_page=100'
    request = urllib.request.Request(api, headers={"Authorization": "Bearer " + os.environ["GH_TOKEN"]})
    with urllib.request.urlopen(request, timeout=30) as response:
        inventory = json.load(response)
    artifacts = inventory["artifacts"]
    assert inventory["total_count"] == len(artifacts) == 4
    assert {item["name"] for item in artifacts} == set(raw + names)
    assert len({item["id"] for item in artifacts}) == 4
    for item in artifacts:
        assert not item["expired"] and item["size_in_bytes"] > 0
        assert item["workflow_run"]["id"] == int(os.environ["GITHUB_RUN_ID"])
        assert re.fullmatch(r"sha256:[a-f0-9]{64}", item["digest"])
        assert "-results-" not in item["name"]
    assert before == {name: checksum(SOURCE / "scripts" / name) for name in before}
    report = {"proof_kind": "artifact-layout-only", "source_sha": EXPECTED, "source_hashes": before,
              "workflow_sha": os.environ["GITHUB_SHA"], "run_id": int(os.environ["GITHUB_RUN_ID"]),
              "producer_attempt": int(os.environ["GITHUB_RUN_ATTEMPT"]), "paths": expected_paths,
              "negative_controls": ["duplicate", "identity", "stem", "nested"],
              "artifacts": [{key: item[key] for key in ("id", "name", "digest", "size_in_bytes", "expired")}
                            for item in artifacts], "game_execution_count": 0}
    Path("layout-proof.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    {"produce": produce, "check": check}[sys.argv[1]]()
