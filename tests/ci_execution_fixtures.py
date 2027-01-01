"""Report-bound synthetic Actions records for gate and weekly reporter tests."""
import json

from scripts import ci_execution_ledger as ledger


def game_index(root, routing):
    sources = ledger.selected_sources(routing)
    index = {"schema_version": 1, "run_id": 102, "attempt": 1, "run_head_sha": "a" * 40, "producers": []}
    originals = {}
    for folder in sorted(root.iterdir(), key=lambda path: (bool(ledger.RETRY.fullmatch(path.name)), path.name)):
        name = folder.name
        retry = ledger.RETRY.fullmatch(name)
        source = retry[1] if retry else name
        match = ledger.GAME.fullmatch(source)
        if not match:
            continue
        job, files = ledger.contract(name)
        smoke = match[1] == "smoke"
        selection = sources[source][1] if not smoke else "script"
        backend = "process" if selection in ("auto", "script") else selection
        cases = list(ledger.report_rows(folder, files[0]))
        offset = len(index["producers"]) * 2 + 1
        base = {"run_id": 102, "producer_attempt": 1, "logical_job_key": job, "job_id": 1000 + offset,
                "matrix_key": ledger.retry_key(source, cases[0][0]) if retry else match[3],
                "role": "recheck" if retry else "initial", "run_head_sha": "a" * 40,
                "tested_checkout_sha": "b" * 40, "workflow_sha": "c" * 40}
        doc = {**base, "canonical": name, "schema_version": 1, "executions": [],
               "upstream": dict.fromkeys(ledger.dependencies(name), 1),
               "files": {f: ledger.digest((folder / f).read_bytes()) for f in files}}
        for number, kind in enumerate(("result", "metadata")):
            doc[kind + "_artifact"] = {"name": ledger.physical_name(doc, kind), "id": offset + number,
                                      "digest": "sha256:" + "1" * 64}
        for case, status in cases:
            original = originals.get((source, case))
            row = {**base, "case": case, "logical_source": source, "selected_backend": selection,
                   "required_skip": False, "effective_backend": backend, "runner_class": match[2], "phase": "script" if smoke else "call",
                   "runtime": {"family": "java" if backend == "docker" else None,
                               "process_adapter": "screen" if backend == "process" else None,
                               "game_image_id": "inapplicable" if backend == "process" else "sha256:" + "2" * 64,
                               "job_image_id": "inapplicable" if smoke else "sha256:" + "3" * 64,
                               "os": "Linux", "architecture": "x86_64", "python_version": "3.10.5"},
                   "outcome": status, "raw_exit": 0 if smoke else int((folder / files[1]).read_text()),
                   "report_file": files[0], "report_sha256": doc["files"][files[0]],
                   "original_report_sha256": original["report_sha256"] if retry else doc["files"][files[0]],
                   "original_execution_id": original["execution_id"] if retry else None}
            row["execution_id"] = ledger.execution_id(row)
            doc["executions"].append(row)
            if not retry:
                originals[source, case] = row
        index["producers"].append(doc)
    return index


def job_record(doc):
    return {"name": ledger.job_name(doc), "run_id": 102, "job_id": doc["job_id"],
            "conclusion": "success", "producer_attempt": doc["producer_attempt"]}


def fixed_producers(root):
    """Index the same fixed reports the summary inspects, including all image inputs."""
    from tests.unit_tests.test_ci_summary import backend

    names = ("backend-integration-results-linux", "windows-native-unit-results-windows")
    if not any((root / name).exists() for name in names):
        backend(root)
    documents = []
    for number, name in enumerate(names, 9100):
        job, files = ledger.contract(name)
        builds = ("build-integration-image", "build-java-runtime", "build-quake-linux-runtime",
                  "build-wine-proton-runtime", "build-simple-tcp-runtime", "build-steamcmd-linux-runtime")
        doc = {"schema_version": 1, "run_id": 102, "producer_attempt": 1, "job_id": number,
               "run_head_sha": "a" * 40, "tested_checkout_sha": "b" * 40, "workflow_sha": "c" * 40,
               "canonical": name, "logical_job_key": job, "matrix_key": "single", "role": "initial",
               "upstream": dict.fromkeys(builds, 1) if job == "backend-integration-test" else {},
               "executions": [], "files": {file: ledger.digest((root / name / file).read_bytes()) for file in files}}
        for offset, kind in enumerate(("result", "metadata")):
            doc[kind + "_artifact"] = {"name": ledger.physical_name(doc, kind), "id": number * 2 + offset,
                                      "digest": "sha256:" + "5" * 64}
        documents.append(doc)
    return documents


def write_index(root, routing, routing_path, recheck_path=None):
    index = game_index(root, routing)
    index["jobs"] = [{"name": name, "run_id": 102, "producer_attempt": 1, "job_id": number,
                      "conclusion": "success"} for number, name in enumerate(sorted(ledger.BUILDS), 30)]
    for number, (name, path) in enumerate(((ledger.ROUTING, routing_path), (ledger.COLLECTOR, recheck_path)), 9000):
        if path is None:
            continue
        job, files = ledger.contract(name)
        doc = {"schema_version": 1, "run_id": 102, "producer_attempt": 1, "job_id": number,
               "run_head_sha": "a" * 40, "tested_checkout_sha": "b" * 40, "workflow_sha": "c" * 40,
               "canonical": name, "logical_job_key": job, "matrix_key": "single", "role": "initial",
               "manifest_text": path.read_bytes().decode("utf-8"),
               "upstream": {}, "executions": [], "files": {files[0]: ledger.digest(path.read_bytes())}}
        for offset, kind in enumerate(("result", "metadata")):
            doc[kind + "_artifact"] = {"name": ledger.physical_name(doc, kind), "id": number * 2 + offset,
                                      "digest": "sha256:" + "4" * 64}
        if name == ledger.COLLECTOR:
            doc["inputs"] = ledger.collector_inputs(index["producers"])
        index["producers"].append(doc)
    if recheck_path is not None:
        index["producers"].extend(fixed_producers(root))
    index["jobs"].extend(job_record(doc) for doc in index["producers"])
    index["selected"] = ledger.producer_references(index["producers"])
    path = root / "ci-index.json"
    path.write_text(json.dumps(index))
    return path
