"""Validate original integration reports and their isolated CI rechecks."""

import hashlib
import io
import json
import re
import xml.etree.ElementTree as ET
from xml.parsers import expat


MAX_REPORT_BYTES = 16 * 1024 * 1024
MAX_REPORT_CASES = 50000


def read_bytes(path, limit=MAX_REPORT_BYTES):
    with path.open("rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ValueError("report byte budget exceeded")
    return data


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate JSON field")
        obj[key] = value
    return obj


def strict_json(data):
    def invalid_constant(_value):
        raise ValueError("invalid JSON number")

    try:
        return json.loads(data, object_pairs_hook=_unique_object, parse_constant=invalid_constant)
    except RecursionError as exc:
        raise ValueError("excessive JSON nesting") from exc


def read_manifest(path, limit=MAX_REPORT_BYTES):
    return parse_manifest(read_bytes(path, limit))


def parse_manifest(data):
    """Use the same strict schema for downloaded and historical manifest bytes."""
    manifest = strict_json(data)
    if (not isinstance(manifest, dict) or set(manifest) != {"schema_version", "outputs"}
            or type(manifest["schema_version"]) is not int or manifest["schema_version"] != 1
            or not isinstance(manifest["outputs"], dict)):
        raise ValueError("invalid CI manifest")
    return manifest["outputs"]


def matrix_rows(payload):
    matrix = strict_json(payload)
    if (not isinstance(matrix, dict) or set(matrix) != {"include"}
            or not isinstance(matrix["include"], list)
            or any(not isinstance(row, dict) for row in matrix["include"])):
        raise ValueError("invalid CI matrix")
    return matrix["include"]


def routing_rows(routing, lane):
    """Accept selected rows only when their routing flag agrees."""
    rows = matrix_rows(routing[f"{lane}_matrix"])
    if routing.get(f"has_{lane}_tests") != str(bool(rows)).lower():
        raise ValueError(f"{lane}: matrix and selection flag disagree")
    return rows


def smoke_record(line):
    """Preserve the reported script identity exactly as the smoke runner wrote it."""
    status, separator, script = line.partition(": ")
    if (not separator or status not in ('PASSED', 'SKIPPED', 'FAILED')
            or not re.fullmatch(r"tests/smoke_tests/run_[A-Za-z0-9_]+\.sh", script)):
        raise ValueError("invalid smoke result")
    return status, script


def pytest_nodeid_from_testcase(testcase: ET.Element) -> str:
    """Return the pytest node id represented by one JUnit testcase element."""

    classname = testcase.attrib.get("classname", "")
    name = testcase.attrib.get("name", "")
    if not classname:
        return name.replace(".", "/") + ".py" if name.startswith("tests.") else name

    parts = classname.split(".")
    module_index = next(
        (index for index, part in enumerate(parts) if part.startswith("test_")),
        None,
    )
    if module_index is None:
        module_parts, class_parts = parts, []
    else:
        module_parts, class_parts = parts[: module_index + 1], parts[module_index + 1 :]

    segments = ["/".join(module_parts) + ".py"] if module_parts else []
    segments.extend(class_parts)
    if name:
        segments.append(name)
    return "::".join(segments)


def runtime_backend_from_artifact(artifact_name: str) -> str:
    """Return the runtime setting that produced an integration artifact."""

    if artifact_name.endswith("-docker"):
        return "docker"
    if artifact_name.endswith("-process"):
        return "process"
    return "auto"


_CHUNK = 64 * 1024
_MAX_TOKEN = 1024 * 1024
_MAX_DEPTH = 64


def _blocks(source):
    # Scan finite artifacts to EOF, including after short reads. Only retained
    # semantics, not raw output, have a total size limit.
    return iter(lambda: source.read(_CHUNK), b"")


def junit_digest(path):
    """Check immutable file identity independently of the testcase contract."""
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in _blocks(source):
            digest.update(block)
    return digest.hexdigest()


class _JUnitTree:
    """Capture structure and diagnostic details, never buffered stdout/stderr."""

    def __init__(self, max_cases, max_bytes):
        self.tree = ET.TreeBuilder()
        self.stack = []
        self.cases_left = max_cases
        self.bytes_left = max_bytes

    def charge(self, size):
        self.bytes_left -= size
        if self.bytes_left < 0:
            raise ValueError("JUnit semantic byte budget exceeded")

    def namespace(self, prefix, uri):
        # Expat expands a URI into every qualified attribute before start().
        # Bound that multiplier as well as the input token itself.
        if uri and len(uri) > 256:
            raise ValueError("excessive JUnit namespace")
        self.charge(8 + len((prefix or "").encode()) + len((uri or "").encode()))

    def start(self, tag, attrs):
        if len(self.stack) >= _MAX_DEPTH or len(attrs) > 128:
            raise ValueError("excessive JUnit depth or attributes")
        if tag == "testcase":
            self.cases_left -= 1
            if self.cases_left < 0:
                raise ValueError("invalid JUnit case count")
        # Include a structural cost even for arbitrarily many empty elements.
        self.charge(32 + len(tag.encode()) + sum(4 + len(k.encode()) + len(v.encode()) for k, v in attrs.items()))
        self.stack.append(tag)
        self.tree.start(tag, attrs)

    def end(self, tag):
        self.tree.end(tag)
        self.stack.pop()

    def text(self, value):
        if self.stack and self.stack[-1] not in ("system-out", "system-err"):
            self.charge(len(value.encode()))
            self.tree.data(value)


def _reject_doctype(*_args):
    raise ValueError("unsupported JUnit declaration")


def _xml_declaration(_version, encoding, _standalone):
    if encoding and encoding.lower() not in ("utf-8", "utf8"):
        raise ValueError("JUnit must be UTF-8")


def _read_junit(source, max_cases, max_bytes):
    target = _JUnitTree(max_cases, max_bytes)
    parser = expat.ParserCreate("UTF-8", "}", None)
    parser.buffer_text = True
    parser.XmlDeclHandler = _xml_declaration
    parser.StartDoctypeDeclHandler = _reject_doctype
    parser.EntityDeclHandler = _reject_doctype
    parser.StartNamespaceDeclHandler = target.namespace
    parser.StartElementHandler = target.start
    parser.EndElementHandler = target.end
    parser.CharacterDataHandler = target.text
    digest = hashlib.sha256()
    fed = 0
    try:
        for block in _blocks(source):
            digest.update(block)
            # Expat may keep an unfinished tag, comment, reference or processing
            # instruction across feeds. Bound the pending token *before* feeding
            # another chunk, independently of text callbacks or XML delimiters.
            fed += len(block)
            if b"\0" in block or fed - parser.CurrentByteIndex > _MAX_TOKEN:
                raise ValueError("unsupported or excessive JUnit token")
            parser.Parse(block, False)
        parser.Parse(b"", True)
    except expat.ExpatError as exc:
        raise ValueError("Malformed JUnit report") from exc
    return _validated_cases(target.tree.close(), max_cases), digest.hexdigest()


def read_junit(path, max_cases=MAX_REPORT_CASES, max_bytes=MAX_REPORT_BYTES):
    """Return the validated semantic view and raw SHA256 from the same scan."""
    with path.open("rb") as source:
        return _read_junit(source, max_cases, max_bytes)


def parse_cases(data, max_cases=MAX_REPORT_CASES):
    """Validate in-memory fixtures with the same rules as file artifacts."""
    return _read_junit(io.BytesIO(data), max_cases, MAX_REPORT_BYTES)[0]


def _validated_cases(root, max_cases):
    """Preserve error versus call failure and reject ambiguous positive evidence."""
    if root.tag not in ("testsuite", "testsuites"):
        raise ValueError("invalid JUnit root")
    children_by_tag = {
        "testsuites": {"testsuite"},
        "testsuite": {"testsuite", "testcase", "properties", "system-out", "system-err"},
        "testcase": {"failure", "error", "skipped", "properties", "system-out", "system-err"},
        "properties": {"property"},
    }
    for element in root.iter():
        allowed = children_by_tag.get(element.tag, ())
        if any(child.tag not in allowed for child in element):
            raise ValueError("misplaced or unknown JUnit element")
    cases = list(root.iter("testcase"))
    if not 0 < len(cases) <= max_cases:
        raise ValueError("invalid JUnit case count")
    identities = set()
    for case in cases:
        nodeid = pytest_nodeid_from_testcase(case)
        if not nodeid or not case.get("name") or not case.get("classname") or nodeid in identities:
            raise ValueError("missing or duplicate testcase identity")
        identities.add(nodeid)
        if sum(child.tag in ("failure", "error", "skipped") for child in case) > 1:
            raise ValueError("ambiguous JUnit outcome")
    for suite in root.iter():
        if suite.tag in ("testsuite", "testsuites"):
            children = list(suite.iter("testcase"))
            counts = {"tests": len(children)}
            for key, tag in (("failures", "failure"), ("errors", "error"), ("skipped", "skipped")):
                counts[key] = sum(case.find(tag) is not None for case in children)
            if any(int(suite.get(key)) != count for key, count in counts.items() if key in suite.attrib):
                raise ValueError("Inconsistent JUnit counts")
    return cases


def outcome(case):
    for tag, status in (("error", "error"), ("failure", "failed"), ("skipped", "skipped")):
        if case.find(tag) is not None:
            return status
    return "passed"


def selected_sources(routing):
    sources = {}
    for runner in ("standard", "heavy"):
        routing_rows(routing, f"smoke_{runner}")
        for row in routing_rows(routing, f"integration_{runner}"):
            label = row["label"]
            if not isinstance(label, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", label):
                raise ValueError("invalid integration source")
            source = f"integration-results-{runner}-{label}"
            backend = row.get("runtime_backend", "auto")
            if source in sources or backend not in ("auto", "process", "docker"):
                raise ValueError("invalid integration routing")
            sources[source] = (runner, backend, set(row["files"].split()))
    return sources


def failed_rows(source, report_sha256, cases, selection):
    files = {pytest_nodeid_from_testcase(case).split("::")[0] for case in cases}
    metadata = {"runtime_backend": runtime_backend_from_artifact(source)}
    if selection is not None:
        runner, backend, selected_files = selection
        if files != selected_files:
            raise ValueError("missing or unexpected integration test files")
        metadata.update(runtime_backend=backend, runner_class=runner,
                        original_report_sha256=report_sha256)
    return [{"source_artifact": source, "nodeid": pytest_nodeid_from_testcase(case), **metadata}
            for case in cases if outcome(case) == "failed"]


def validate_recheck_matrix(outputs, expected_rows):
    """Validate the same ordered dispatch contract for archived and downloaded manifests."""
    rows = matrix_rows(outputs["matrix"])
    if not isinstance(rows, list) or rows != expected_rows:
        raise ValueError("Recheck matrix does not match original failures and runner metadata")
    if outputs.get("has_rechecks") != str(bool(rows)).lower():
        raise ValueError("Recheck matrix and selection flag disagree")
    return rows


def validate_rechecks(artifacts, outputs, expected_rows):
    """Match the entire manifest and artifact inventory before crediting any pass."""
    rows = validate_recheck_matrix(outputs, expected_rows)
    folders = [artifacts / f"integration-recheck-results-{row['source_artifact']}-{index}"
               for index, row in enumerate(rows)]
    remaining = set(folders)
    for folder in artifacts.glob("integration-recheck-results-*"):
        if folder not in remaining:
            raise ValueError("unexpected integration recheck artifact")
        remaining.remove(folder)
    if remaining:
        raise ValueError("missing or unexpected integration recheck artifacts")
    recovered = set()
    expected_files = set()
    original_exits = {}
    for row, folder in zip(rows, folders):
        source = row["source_artifact"]
        if source not in original_exits:
            original_exits[source] = read_bytes(artifacts / source / "exit-code.txt", 32).strip()
        xml = folder / "recheck-results.xml"
        status = folder / "exit-code.txt"
        if any(path not in (xml, status) for path in folder.iterdir()):
            raise ValueError("missing or unexpected recheck evidence")
        expected_files.update((xml, status))
        cases, _ = read_junit(xml)
        if (original_exits[source] != b"1" or len(cases) != 1
                or pytest_nodeid_from_testcase(cases[0]) != row["nodeid"]):
            raise ValueError("recheck did not report exactly the requested test")
        status_value = read_bytes(status, 32).strip()
        result = outcome(cases[0])
        if result == "passed" and status_value == b"0":
            recovered.add((source, row["nodeid"]))
        elif result not in ("failed", "error") or status_value != b"1":
            raise ValueError("recheck outcome or exit status is invalid")
    return recovered, expected_files


def eligible_rechecks(rows, records):
    """A failed XML case alone cannot establish an observed, retryable call."""
    eligible = []
    for row in rows:
        history = records[row["source_artifact"], row["nodeid"]]
        original = next(item for item in reversed(history["executions"])
                        if item["logical_job_key"] != "integration-flake-recheck")
        if (history["verified"] and original["phase"] == "call" and original["required_skip"] is False
                and original["outcome"] == "failed" and original["raw_exit"] == 1
                and original["report_sha256"] == row["original_report_sha256"]):
            eligible.append(row)
    return eligible


def verified_history(artifacts, routing, outputs, originals, routing_path, recheck_path, smoke_recheck_path=None):
    """Require the same collector inputs and eligibility in the gate and weekly reporter."""
    from ci_execution_ledger import histories
    records = histories(artifacts, routing, routing_path, recheck_path, smoke_recheck_path)
    recovered, files = validate_rechecks(artifacts, outputs, eligible_rechecks(originals, records))
    for key in recovered:
        history = records[key]
        if not history["verified"] or history["classification"] != "passed-after-retry":
            raise ValueError("unverified isolated recheck")
    return records, recovered, files


def selected_smoke_sources(routing):
    """Keep script identity, routing lane and every selected shard unambiguous."""
    sources = {}
    for runner in ("standard", "heavy"):
        for row in routing_rows(routing, "smoke_" + runner):
            label = row["label"]
            scripts = row["scripts"].split()
            source = f"smoke-results-{runner}-{label}"
            if (not isinstance(label, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", label)
                    or source in sources or not scripts or len(scripts) != len(set(scripts))):
                raise ValueError("invalid smoke routing")
            for script in scripts:
                smoke_record("PASSED: " + script)
            sources[source] = (runner, "script", set(scripts))
    return sources


def smoke_results(data):
    """Strict report parser shared by original and single-script retry evidence."""
    lines = data.decode("utf-8").splitlines()
    if not 0 < len(lines) <= MAX_REPORT_CASES:
        raise ValueError("invalid smoke report case count")
    records = {}
    for line in lines:
        status, script = smoke_record(line)
        if script in records:
            raise ValueError("duplicate smoke result")
        records[script] = status.lower()
    return records


def live_smoke_failure(row):
    """A terminal, unhandled, call-local command result, never a log inference."""
    call = row.get("smoke_failure")
    fields = {"kind", "script", "command_id", "operation", "phase", "raw_exit", "terminal", "handled"}
    return bool(isinstance(call, dict) and set(call) == fields
                and call["kind"] == "live-command" and call["script"] == row["case"]
                and isinstance(call["command_id"], str) and re.fullmatch(r"[a-f0-9]{32}", call["command_id"])
                and call["operation"] in ("start", "stop", "restart", "status", "query", "info", "send")
                and call["phase"] == "call" and row["phase"] == "script"
                and call["terminal"] is True and call["handled"] is False
                and type(call["raw_exit"]) is int and type(row["raw_exit"]) is int
                and call["raw_exit"] == row["raw_exit"] and 0 < row["raw_exit"] <= 255
                and row["raw_exit"] != 77 and row["outcome"] == "failed"
                and row["required_skip"] is False)


def has_smoke_recheck_evidence(artifacts):
    """An omitted optional argument cannot hide a present smoke retry contract."""
    return bool((artifacts / "ci-smoke-rechecks.json").exists()
                or any(artifacts.glob("ci-smoke-rechecks-manifest*"))
                or any(artifacts.glob("smoke-recheck-results-*")))


def eligible_smoke_rechecks(rows, records):
    """Bind raw failed reports to observed live calls and actual runtime inputs."""
    from ci_execution_ledger import runtime_observed
    selected = []
    for row in rows:
        item = records[row["source_artifact"], row["script"]]
        original = next(value for value in reversed(item["executions"])
                        if value["logical_job_key"] != "smoke-flake-recheck")
        if (item["verified"] and runtime_observed(original) and live_smoke_failure(original)
                and original["report_sha256"] == row["original_report_sha256"]):
            selected.append(dict(row, runtime_backend=original["effective_backend"]))
    return selected


def validate_smoke_rechecks(artifacts, outputs, expected_rows):
    """Validate the complete ordered dispatch, original bytes and exact retry inventory."""
    rows = validate_recheck_matrix(outputs, expected_rows)
    folders = [artifacts / f"smoke-recheck-results-{row['source_artifact']}-{number}"
               for number, row in enumerate(rows)]
    if set(folders) != set(artifacts.glob("smoke-recheck-results-*")):
        raise ValueError("missing or unexpected smoke retry artifacts")
    recovered, files = set(), set()
    for row, folder in zip(rows, folders):
        source = artifacts / row["source_artifact"] / "smoke-results.txt"
        original = read_bytes(source)
        if (source.is_symlink() or hashlib.sha256(original).hexdigest() != row["original_report_sha256"]
                or smoke_results(original).get(row["script"]) != "failed"):
            raise ValueError("changed original smoke failure")
        report, code = folder / "smoke-results.txt", folder / "exit-code.txt"
        if (folder.is_symlink() or set(folder.iterdir()) != {report, code}
                or report.is_symlink() or code.is_symlink()):
            raise ValueError("unexpected smoke retry inventory")
        records = smoke_results(read_bytes(report))
        if set(records) != {row["script"]}:
            raise ValueError("retry did not report exactly the selected script")
        raw = read_bytes(code, 32).strip()
        if not re.fullmatch(rb"[0-9]{1,3}", raw):
            raise ValueError("invalid smoke retry exit")
        result = records[row["script"]]
        if result == "passed" and raw == b"0":
            recovered.add((row["source_artifact"], row["script"]))
        elif result != "failed" or not 0 < int(raw) <= 255 or int(raw) == 77:
            raise ValueError("invalid smoke retry outcome")
        files.update((report, code))
    return recovered, files


def verified_smoke_history(artifacts, routing, outputs, originals, routing_path, recheck_path,
                           smoke_recheck_path):
    """Use identical provenance and eligibility for the required gate and reporter."""
    from ci_execution_ledger import histories
    records = histories(artifacts, routing, routing_path, recheck_path, smoke_recheck_path)
    recovered, files = validate_smoke_rechecks(artifacts, outputs, eligible_smoke_rechecks(originals, records))
    for key in recovered:
        if not records[key]["verified"] or records[key]["classification"] != "passed-after-retry":
            raise ValueError("unverified smoke recovery")
    return records, recovered, files
