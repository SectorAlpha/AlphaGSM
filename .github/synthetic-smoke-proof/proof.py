"""Narrow synthetic smoke proof. No full-graph consumer is patched or bypassed.

Run only on GitHub. Local authoring is restricted to AST/hash/text inspection.
"""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import urllib.request
import urllib.parse
import zipfile

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "scripts"))
import ci_execution_ledger as ledger  # noqa: E402
import ci_recovery_evidence as recovery  # noqa: E402
from collect_smoke_rechecks import collect_failed_rechecks  # noqa: E402

PREFIX = "synthetic-smoke-proof-v1-"
LABELS = ("synthetic-recoverable", "synthetic-persistent")
CASES = {label: "tests/smoke_tests/run_" + label.replace("-", "_") + ".sh" for label in LABELS}
SOURCES = {label: "smoke-results-standard-" + label for label in LABELS}
LIMITATIONS = [
    "Synthetic native subprocess; no real game or container image coverage.",
    "Calls collector parsing/history/eligibility/retry APIs, not full collector CLI or materialize.",
    "Does not call histories/validate_graph/verified_smoke_history/full summarize_tests.",
    "No fake fixed platform reports or image-build jobs; canonical documents are a partial graph.",
    "Actual REST failed-step assertions are independent audit, not production graph rejection proof.",
    "Synthetic scripts are outside WORKSHOP_SMOKE_FILES; required Workshop child-77 behavior is untested.",
    "Negative non-live full-graph blocking remains focused-fixture and exact-head full-CI coverage.",
]


def require(condition, message):
    if not condition:
        raise ValueError(message)


def dump(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, sort_keys=True, indent=2) + "\n")


def read(path):
    return ledger.strict_json(Path(path).read_bytes())


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def output(**values):
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as target:
        for key, value in values.items():
            target.write(key + "=" + str(value) + "\n")


def physical(doc, kind):
    """Namespace mapping only. Never changes any production function or guard."""
    original = ledger.physical_name(doc, kind)
    short = hashlib.sha256(original.encode()).hexdigest()[:32]
    return f'{PREFIX}r{doc["run_id"]}-a{doc["producer_attempt"]}-{kind}-{short}'


def source_check():
    require(os.environ.get("GITHUB_ACTIONS") == "true", "remote-only proof")
    require(Path.cwd().resolve() == ROOT, "run from checkout root")
    source = read(HERE / "source-lock.json")
    for item in source["files"]:
        path = ROOT / item["path"]
        if item["mode"] == "120000":
            require(path.is_symlink() and hashlib.sha256(os.readlink(path).encode()).hexdigest() == item["sha256"],
                    "changed production source link: " + item["path"])
        else:
            require(path.is_file() and not path.is_symlink() and digest(path) == item["sha256"],
                    "changed production source: " + item["path"])
            require(bool(path.stat().st_mode & 0o111) == (item["mode"] == "100755"),
                    "changed production executable mode: " + item["path"])
    bundle = read(HERE / "bundle-lock.json")
    for path, checksum in bundle["files"].items():
        require(digest(ROOT / path) == checksum, "changed proof overlay: " + path)
    value = {"source_commit": source["source_commit"], "source_tree": source["source_tree"],
             "source_lock_sha256": digest(HERE / "source-lock.json"),
             "bundle_lock_sha256": digest(HERE / "bundle-lock.json"),
             "production_file_count": len(source["files"]),
             "tested_checkout_sha": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
             "workflow_sha": os.environ["CI_WORKFLOW_SHA"],
             "run_head_sha": os.environ["CI_HEAD_SHA"], "synthetic": True,
             "limitations": LIMITATIONS}
    dump("proof-evidence/source-check.json", value)
    return value


def freeze(canonical, expected_exit=None):
    """Invoke real prepare, preserving its unchanged metadata bytes."""
    target = Path("proof-evidence/prepare-output.txt").resolve()
    target.parent.mkdir(exist_ok=True)
    env = dict(os.environ, GITHUB_OUTPUT=str(target))
    result = subprocess.run([sys.executable, "scripts/ci_execution_ledger.py", "prepare", "--name", canonical],
                            env=env, check=False)
    require(result.returncode == 0, "real ledger prepare failed")
    values = dict(line.split("=", 1) for line in target.read_text().splitlines())
    metadata_file = values["metadata"] + ".json"
    doc = read(metadata_file)
    require(values["name"] == ledger.physical_name(doc, "result"), "changed prepared result name")
    require(values["metadata"] == ledger.physical_name(doc, "metadata"), "changed prepared metadata name")
    if expected_exit is not None:
        row, = doc["executions"]
        require(ledger.runtime_observed(row), "missing actual subprocess launch observation")
        require(row["raw_exit"] == expected_exit, "prepared exit changed")
        if expected_exit:
            require(recovery.live_smoke_failure(row), "real helper did not observe a terminal live failure")
    mapping = {"canonical": canonical, "ledger_result_name": values["name"],
               "ledger_metadata_name": values["metadata"], "result_name": physical(doc, "result"),
               "metadata_name": physical(doc, "metadata"), "metadata_file": metadata_file,
               "metadata_sha256": digest(metadata_file), "partial_graph": True}
    dump("proof-evidence/namespace-map.json", mapping)
    output(result_name=mapping["result_name"], metadata_name=mapping["metadata_name"], metadata_file=metadata_file)
    return doc


def route():
    source_check()
    routing = {"game_test_mode": "all"}
    for kind in ("smoke", "integration"):
        for lane in ("standard", "heavy"):
            rows = [{"label": label, "scripts": CASES[label]} for label in LABELS] if (kind, lane) == ("smoke", "standard") else []
            routing[f"has_{kind}_{lane}_tests"] = str(bool(rows)).lower()
            routing[f"{kind}_{lane}_matrix"] = json.dumps({"include": rows}, separators=(",", ":"))
    dump("ci-routing.json", {"schema_version": 1, "outputs": routing})
    freeze(ledger.ROUTING)


def script_fixture(case):
    require(case in CASES.values(), "unknown synthetic script")
    path = ROOT / case
    require(not path.exists(), "refusing to replace an existing smoke")
    # Same banner/delegation convention as opted-in production smoke callers.
    text = '''#!/usr/bin/env bash
set -eEuo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PYTHON_BIN=python3
ALPHAGSM_SCRIPT="$REPO_ROOT/.github/synthetic-smoke-proof/fixture_cli.py"
CONFIG_PATH="$REPO_ROOT/proof-evidence/synthetic.conf"
run_alphagsm() {
  echo "=== alphagsm $* ==="
  run_observed_alphagsm "$@"
}
source "$REPO_ROOT/tests/smoke_tests/steamcmd_helpers.sh"
run_alphagsm synthetic start
'''
    path.write_text(text)
    dump("proof-evidence/fixture-overlay.json", {"path": case, "sha256": digest(path), "synthetic": True,
                                                "production_smoke_replaced": False})


def execute(role):
    source_check()
    case = os.environ["CI_CASE"]
    label = next(label for label in LABELS if CASES[label] == case)
    script_fixture(case)
    expected = 0 if role == "recheck" and label == "synthetic-recoverable" else 23
    env = dict(os.environ, ALPHAGSM_CI_SCRIPT=case, ALPHAGSM_CI_OBSERVATIONS=str(ROOT / "ci-observations"),
               ALPHAGSM_DIAGNOSTICS_DIR=str(ROOT / "proof-evidence/diagnostics"),
               SYNTHETIC_COMMAND_EXIT=str(expected))
    command = [sys.executable, "scripts/run_ci_workshop_tests.py", "bash", "./" + case]
    result = subprocess.run(command, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            check=False, timeout=120)
    Path("proof-evidence/raw-command.log").write_text(result.stdout)
    print(result.stdout, end="")
    dump("proof-evidence/raw-exits.json", {"wrapper_exit": result.returncode, "expected": expected,
                                          "command": command, "role": role, "script": case})
    require(result.returncode == expected, "unexpected controlled CLI/wrapper exit")
    status = "PASSED" if result.returncode == 0 else "FAILED"
    Path("smoke-results.txt").write_text(f"{status}: {case}\n")
    subprocess.run([sys.executable, "scripts/ci_execution_ledger.py", "smoke-exit", "--name", case,
                    "--exit", str(result.returncode)], check=True)
    subprocess.run([sys.executable, "scripts/ci_execution_ledger.py", "smoke-complete", "--scripts", case], check=True)
    if role == "recheck":
        Path("exit-code.txt").write_text(str(result.returncode) + "\n")
        canonical = os.environ["CI_RETRY_CANONICAL"]
    else:
        canonical = SOURCES[label]
    runtime = read("proof-evidence/runtime/runtime-proof.json")
    require(runtime["observed_running"] and runtime["observed_stopped"] and runtime["backend_class"] == "ManagedSubprocessBackend",
            "missing actual backend lifecycle proof")
    shutil.copytree("ci-observations", "proof-evidence/ci-observations")
    freeze(canonical, expected)
    return result.returncode if role == "recheck" else 0


class Archive:
    """Read-only REST adapter; retained raw inventory is never namespace-rewritten."""
    def __init__(self):
        self.inv = ledger.inventory(int(os.environ["GITHUB_RUN_ID"]))
        require(self.inv["attempt"] == int(os.environ["GITHUB_RUN_ATTEMPT"]), "run attempt moved during audit")
        dump("proof-evidence/rest-inventory.json", self.inv)
        self.root = Path("proof-evidence/downloads")
        self.root.mkdir(parents=True, exist_ok=True)
        self.cache = {}

    def download(self, artifact):
        name = artifact["name"]
        require(name.startswith(PREFIX), "artifact outside synthetic namespace")
        if name in self.cache:
            return self.cache[name]
        ledger.bind_artifact(name, self.inv["artifacts"], run_id=self.inv["run_id"])
        url = f'{os.environ["GITHUB_API_URL"]}/repos/{os.environ["GITHUB_REPOSITORY"]}/actions/artifacts/{artifact["id"]}/zip'
        request = urllib.request.Request(url, headers={"Authorization": "Bearer " + os.environ["GH_TOKEN"]})
        class StripCrossHostAuthorization(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                require(urllib.parse.urlsplit(newurl).scheme == "https", "insecure artifact redirect")
                redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
                if urllib.parse.urlsplit(req.full_url).netloc != urllib.parse.urlsplit(newurl).netloc:
                    redirected.remove_header("Authorization")
                return redirected
        opener = urllib.request.build_opener(StripCrossHostAuthorization())
        with opener.open(request, timeout=60) as response:
            data = response.read(8 * 1024 * 1024 + 1)
        require(len(data) <= 8 * 1024 * 1024, "oversized synthetic archive")
        require("sha256:" + hashlib.sha256(data).hexdigest() == artifact["digest"], "downloaded artifact digest changed")
        destination = self.root / name
        destination.mkdir()
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            members = archive.infolist()
            require(len(members) <= 128 and sum(row.file_size for row in members) <= 16 * 1024 * 1024,
                    "oversized expanded archive")
            for row in members:
                path = Path(row.filename)
                require(not path.is_absolute() and ".." not in path.parts and not row.is_dir(), "unexpected artifact path")
                target = destination / path
                target.parent.mkdir(parents=True, exist_ok=True)
                require(not target.exists(), "duplicate archive path")
                target.write_bytes(archive.read(row))
        self.cache[name] = destination
        return destination

    def named(self, name):
        matches = [row for row in self.inv["artifacts"] if row["name"] == name]
        require(len(matches) == 1, "missing or duplicate artifact " + name)
        return matches[0]

    def producers(self):
        docs = []
        for artifact in self.inv["artifacts"]:
            if not artifact["name"].startswith(PREFIX) or "-metadata-" not in artifact["name"]:
                continue
            folder = self.download(artifact)
            paths = list(folder.iterdir())
            require(len(paths) == 1 and paths[0].is_file(), "unexpected metadata archive inventory")
            doc = read(paths[0])
            require(paths[0].name == ledger.physical_name(doc, "metadata") + ".json", "changed metadata basename")
            require(artifact["name"] == physical(doc, "metadata"), "changed metadata namespace mapping")
            require(doc["job_id"] is None and doc["run_id"] == self.inv["run_id"]
                    and doc["run_head_sha"] == self.inv["run_head_sha"], "wrong prepared source identity")
            require(doc["tested_checkout_sha"] == subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
                    and doc["workflow_sha"] == os.environ["CI_WORKFLOW_SHA"], "producer checkout/workflow changed")
            require(doc["canonical"] in (ledger.ROUTING, ledger.SMOKE_COLLECTOR)
                    or doc["canonical"] in SOURCES.values() or ledger.RETRY.fullmatch(doc["canonical"]), "unexpected producer")
            job = ledger.checked_job(self.inv, ledger.job_name(doc), doc["producer_attempt"])
            require(job["conclusion"] in ("success", "failure"), "producer job has not completed")
            data_name = physical(doc, "result")
            result = self.named(data_name)
            data = self.download(result)
            ledger.checked_rows(doc, data)
            doc["job_id"] = job["job_id"]
            for row in doc["executions"]:
                require(row["job_id"] is None, "unexpected prepared execution job ID")
                row["job_id"] = job["job_id"]
                require(ledger.runtime_observed(row), "unobserved runtime")
            doc["result_artifact"] = ledger.bind_artifact(data_name, self.inv["artifacts"], run_id=self.inv["run_id"])
            doc["metadata_artifact"] = ledger.bind_artifact(artifact["name"], self.inv["artifacts"], run_id=self.inv["run_id"])
            doc["namespace_mapping"] = {"actual_result": data_name, "actual_metadata": artifact["name"],
                                        "ledger_result": ledger.physical_name(doc, "result"),
                                        "ledger_metadata": ledger.physical_name(doc, "metadata")}
            doc["local_data"] = str(data)
            docs.append(doc)
        require(docs and len({(d["canonical"], d["producer_attempt"]) for d in docs}) == len(docs), "duplicate producer slot")
        require(len({(d["tested_checkout_sha"], d["workflow_sha"]) for d in docs}) == 1, "producer source changed")
        return docs


def histories(docs, archive):
    """Call the real case-history API; intentionally not full histories()."""
    grouped = {}
    for doc in docs:
        for row in doc["executions"]:
            grouped.setdefault((row["logical_source"], row["case"]), []).append(row)
    return {key: ledger.case_history(rows, run_id=archive.inv["run_id"], attempt=archive.inv["attempt"])
            for key, rows in grouped.items()}


def copy_selected(docs, target):
    selected = ledger.selected_documents(docs)
    target.mkdir(parents=True, exist_ok=True)
    for doc in selected:
        if doc["executions"]:
            shutil.copytree(doc["local_data"], target / doc["canonical"])
    return selected


def audit_actual_jobs(docs, archive):
    """Independent REST assertions, not production validate_graph coverage."""
    for doc in docs:
        job = ledger.checked_job(archive.inv, ledger.job_name(doc), doc["producer_attempt"])
        steps = job["observed"]["steps"]
        failed = [step["name"] for step in steps if step["conclusion"] == "failure"]
        if not doc["canonical"].startswith("smoke-recheck-"):
            require(job["conclusion"] == "success" and not failed, "initial or manifest job has a non-live failure")
        elif job["conclusion"] == "failure":
            require(failed == ["Recheck failed smoke script on a fresh runner"], "retry failure outside the live step")
            require(recovery.live_smoke_failure(doc["executions"][0]), "failed retry lacks live-command evidence")
        else:
            require(job["conclusion"] == "success" and not failed, "unexpected retry job state")


def collect():
    source_check()
    archive = Archive()
    docs = archive.producers()
    audit_actual_jobs(docs, archive)
    selected = copy_selected([d for d in docs if d["canonical"] != ledger.SMOKE_COLLECTOR
                              and not d["canonical"].startswith("smoke-recheck-")], Path("artifacts"))
    route_doc, = [d for d in selected if d["canonical"] == ledger.ROUTING]
    routing = ledger.manifest_outputs(route_doc)
    records = histories(selected, archive)
    raw = collect_failed_rechecks(Path("artifacts"), routing)
    rows = recovery.eligible_smoke_rechecks(raw, records)
    require(len(rows) == 2 and {r["script"] for r in rows} == set(CASES.values()), "wrong fresh recheck selection")
    outputs = {"has_rechecks": "true", "matrix": json.dumps({"include": rows}, separators=(",", ":"))}
    dump("ci-smoke-rechecks.json", {"schema_version": 1, "outputs": outputs})
    dump("artifacts/ci-index.json", {"schema_version": 1, "run_id": archive.inv["run_id"],
                                    "attempt": archive.inv["attempt"], "producers": selected,
                                    "partial_graph": True})
    freeze(ledger.SMOKE_COLLECTOR)
    dispatched = []
    for index, row in enumerate(rows):
        original, = records[row["source_artifact"], row["script"]]["executions"]
        dispatched.append(dict(row, original_execution_id=original["execution_id"],
                               original_producer_attempt=original["producer_attempt"],
                               retry_canonical=f'smoke-recheck-results-{row["source_artifact"]}-{index}'))
    output(has_rechecks="true", matrix=json.dumps({"include": dispatched}, separators=(",", ":")))
    dump("proof-evidence/dispatch.json", {"rows": dispatched, "raw_failed_rows": raw,
                                         "production_full_collector_cli_executed": False, "limitations": LIMITATIONS})


def gate(case, state):
    item = read(state)["histories"][case]
    require(item["verified"], "unverified narrow smoke history")
    print(json.dumps({"case": case, "verified": True, "classification": item["classification"],
                      "blocking": item["classification"] != "passed-after-retry"}, sort_keys=True))
    return 0 if item["classification"] == "passed-after-retry" else 1


def summary():
    source_check()
    archive = Archive()
    docs = archive.producers()
    audit_actual_jobs(docs, archive)
    selected = copy_selected(docs, Path("artifacts"))
    routing_doc, = [d for d in selected if d["canonical"] == ledger.ROUTING]
    collector_doc, = [d for d in selected if d["canonical"] == ledger.SMOKE_COLLECTOR]
    require(collector_doc["inputs"] == ledger.collector_inputs([d for d in selected if d["canonical"] != ledger.SMOKE_COLLECTOR], "smoke"),
            "collector original input references changed")
    routing = ledger.manifest_outputs(routing_doc)
    outputs = ledger.manifest_outputs(collector_doc)
    records = histories(docs, archive)
    raw = collect_failed_rechecks(Path("artifacts"), routing)
    expected = recovery.eligible_smoke_rechecks(raw, records)
    recovered, files = recovery.validate_smoke_rechecks(Path("artifacts"), outputs, expected)
    good = (SOURCES[LABELS[0]], CASES[LABELS[0]])
    bad = (SOURCES[LABELS[1]], CASES[LABELS[1]])
    require(set(records) == {good, bad} and recovered == {good}, "wrong real consumer recovery credit")
    require(records[good]["classification"] == "passed-after-retry" and records[bad]["classification"] == "persistent-failure",
            "unexpected narrow gate classifications")
    initial = [d for d in docs if d["canonical"] in SOURCES.values()]
    require(len(initial) == 2 and all(d["producer_attempt"] == 1 for d in initial), "original initial producers were rerun")
    for key in (good, bad):
        item = records[key]
        require(item["verified"] and item["execution_count"] >= 2, "missing fresh verified recheck")
        require(item["executions"][0]["raw_exit"] == 23 and item["executions"][0]["role"] == "initial", "lost original failure")
        require(item["executions"][0]["job_id"] != item["executions"][1]["job_id"], "recheck did not use a fresh job")
        first = ledger.checked_job(archive.inv, ledger.job_name(next(d for d in initial if d["canonical"] == key[0])), 1)
        retry = next(d for d in docs if d["executions"] and d["executions"][0]["logical_source"] == key[0]
                     and d["logical_job_key"] == "smoke-flake-recheck")
        second = ledger.checked_job(archive.inv, ledger.job_name(retry), retry["producer_attempt"])
        require(first["observed"]["runner_id"] != second["observed"]["runner_id"], "fresh jobs reused a runner identity")
    state = {"synthetic": True, "histories": {label: records[SOURCES[label], CASES[label]] for label in LABELS}}
    dump("proof-evidence/gate-state.json", state)
    exits, gate_outputs = {}, {}
    for label in LABELS:
        result = subprocess.run([sys.executable, str(HERE / "proof.py"), "gate", "--case", label,
                                 "--state", "proof-evidence/gate-state.json"], check=False,
                                text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        Path("proof-evidence/gate-" + label + ".log").write_text(result.stdout)
        exits[label] = result.returncode
        gate_outputs[label] = ledger.strict_json(result.stdout.encode())
        require(gate_outputs[label] == {"case": label, "verified": True,
                                       "classification": state["histories"][label]["classification"],
                                       "blocking": label == LABELS[1]}, "unexpected gate failure/output")
    require(exits == {LABELS[0]: 0, LABELS[1]: 1}, "expected pass/fail gates were not observed")
    execution_ids = sorted(row["execution_id"] for item in records.values() for row in item["executions"])
    current_ids = sorted(row["execution_id"] for item in records.values() for row in item["executions"]
                         if row["producer_attempt"] == archive.inv["attempt"])
    originals = {label: records[SOURCES[label], CASES[label]]["executions"][0] for label in LABELS}
    previous = []
    audit_pattern = re.compile(re.escape(PREFIX) + f'r{archive.inv["run_id"]}-a([0-9]+)-audit')
    for artifact in archive.inv["artifacts"]:
        name = artifact["name"]
        match = audit_pattern.fullmatch(name)
        if match:
            attempt = int(match[1])
            if attempt < archive.inv["attempt"]:
                old = read(archive.download(artifact) / "summary.json")
                require(old["attempt"] == attempt and old["run_id"] == archive.inv["run_id"], "wrong prior audit")
                previous.append(old)
    if archive.inv["attempt"] == 1:
        require(len(execution_ids) == 4 and len(current_ids) == 4, "initial proof must execute exactly four scripts")
        delta = 4
        prior_attempt = None
    else:
        require(previous, "missing preceding summary audit")
        prior = max(previous, key=lambda row: row["attempt"])
        require(set(prior["execution_ids"]) <= set(execution_ids), "lost prior immutable executions")
        added = sorted(set(execution_ids) - set(prior["execution_ids"]))
        require(added == current_ids, "REST attempt aliases or inherited jobs were counted as new executions")
        require(prior["original_executions"] == originals, "original failures/report bytes changed")
        delta, prior_attempt = len(added), prior["attempt"]
    report = {"schema_version": 1, "synthetic": True, "partial_graph": True,
              "run_id": archive.inv["run_id"], "attempt": archive.inv["attempt"], "prior_summary_attempt": prior_attempt,
              "execution_count": len(execution_ids), "execution_delta": delta, "execution_ids": execution_ids,
              "current_attempt_execution_ids": current_ids, "summary_only_observed": not current_ids,
              "original_executions": originals, "histories": state["histories"], "raw_gate_exits": exits,
              "gate_outputs": gate_outputs,
              "actual_rest_inventory": "rest-inventory.json", "producers": docs,
              "source_identity": read("proof-evidence/source-check.json"), "limitations": LIMITATIONS,
              "validated_retry_files": sorted(str(path) for path in files),
              "actual_job_scope_audit": "independent REST assertions; production full-graph predicate not invoked"}
    dump("proof-evidence/summary.json", report)
    print(json.dumps({"raw_gate_exits": exits, "execution_count": len(execution_ids), "execution_delta": delta,
                      "summary_only_observed": not current_ids}, sort_keys=True))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("route", "execute", "collect", "summary", "gate"))
    parser.add_argument("--role", choices=("initial", "recheck"))
    parser.add_argument("--case", choices=LABELS)
    parser.add_argument("--state", type=Path)
    args = parser.parse_args()
    os.chdir(ROOT)
    if args.command == "execute":
        return execute(args.role)
    if args.command == "gate":
        return gate(args.case, args.state)
    {"route": route, "collect": collect, "summary": summary}[args.command]()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
