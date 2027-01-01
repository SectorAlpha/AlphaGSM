#!/usr/bin/env python3
"""File GitHub issues for game servers that failed the weekly CI run.

The weekly scheduled run of the PR workflow installs, starts and queries every
game server. This script reads that run's smoke and integration artifacts and
keeps one open issue per failing game, so the failure can be picked up later
(for example when a game's download or version lookup has changed):

* a game that fails and has no open issue gets a new one (at most
  ``--max-new`` per run, so a widespread outage cannot flood the board);
* a game that fails again gets a comment on its open issue (once per run);
* a game gets its issue closed when every required file reports and every
  observed case for that game passes. A skipped case keeps its issue open;
* one summary issue lists every failing game and is closed when all pass.

Nothing is closed and the summary is left alone unless the run is known to be
complete. The routing manifest must select every game, and the recheck manifest
must match the original integration reports. Both manifests are required even
when the recheck matrix is empty. The reported artifacts must match the selections.

When one cause hits many games at once (``WIDESPREAD_MIN_GAMES`` or more, and at
least half of the failing games), it is almost always the CI environment, such
as SteamCMD being unable to reach Steam, rather than each game. Games failing
only for that cause are listed in the summary issue instead of getting issues of
their own. Only test files named after a game module get per-game issues.

Issues are found again by a hidden marker in their body, not by title.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import json
import itertools
import os
from pathlib import Path
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ci_recovery_evidence import (  # noqa: E402
    has_smoke_recheck_evidence, matrix_rows, parse_cases, pytest_nodeid_from_testcase, read_manifest as read_ci_manifest,
    routing_rows, runtime_backend_from_artifact, smoke_record, verified_history, verified_smoke_history)
from ci_execution_ledger import describe  # noqa: E402
from collect_integration_rechecks import collect_failed_rechecks  # noqa: E402
from collect_smoke_rechecks import collect_failed_rechecks as collect_smoke  # noqa: E402

LABEL = "game-check"
LABEL_COLOR = "d93f0b"
MARKER = "<!-- alphagsm-game-check: {key} -->"
MARKER_RE = re.compile(r"<!-- alphagsm-game-check: ([A-Za-z0-9_.-]+) -->")
SUMMARY_KEY = "summary"
EXCERPT_LIMIT = 1500
WIDESPREAD_MIN_GAMES = 10
WRITE_PAUSE_SECONDS = 1.0
RETRY_LIMIT = 3
MAX_REPORT_BYTES = 16 * 1024 * 1024
MAX_REPORT_CASES = 50000
MAX_REPORT_FILES = 2000
MAX_BODY_CHARS = 60000
MAX_RECOVERY_CHARS = 12000
MAX_RECOVERY_GAMES = 2000
RECOVERY_PREFIX = "<!-- alphagsm-game-check-recovery: "
RECOVERY_KEY_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,199}")
INTEGRATION_RE = re.compile(r"^tests/integration_tests/test_([A-Za-z0-9_]+)\.py$")
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
TOKEN_RE = re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")
UNSAFE_NAME_RE = re.compile(r"[^A-Za-z0-9_./:\[\]=,+-]")
# Test names whose game module lives under a different name.
MODULE_ALIASES = {"tf2": "teamfortress2", "tf2_mods": "teamfortress2"}

# Ordered: the first category whose pattern matches a failure message wins.
CATEGORIES = (
    ("steamcmd", re.compile(r"steamcmd|state is 0x|Missing configuration|No subscription|Try another CM", re.I),
     "SteamCMD could not install or update the server. Check the app id, platform, branch and whether "
     "the app still allows anonymous download."),
    ("download", re.compile(r"download|HTTP Error|urlopen|Connection refused|\b40[34]\b|checksum|sha256", re.I),
     "A download failed. Check whether the release URL, version lookup or file name has changed upstream."),
    ("query", re.compile(r"query|a2s|port is open|wait_for_(tcp|udp)|respond|protocol", re.I),
     "The server installed but did not answer a query. Check its ports, query protocol and start arguments."),
    ("start", re.compile(r"\bstart\b|exited|isn't running|not running|crash", re.I),
     "The server installed but did not stay running. Check its last log lines and start command."),
    ("setup", re.compile(r"setup", re.I),
     "Setup failed. Check the module's configure and install steps."),
)
SMOKE_ONLY_HINT = "Only the smoke test failed; its output is in the run's smoke job log."
OTHER_HINT = "Read the failure output and the module's code to find the cause."


@dataclass
class Failure:
    test: str
    backend: str
    message: str


@dataclass
class GameResult:
    failures: list[Failure] = field(default_factory=list)
    passed: int = 0
    skipped: int = 0
    seen: set[str] = field(default_factory=set)  # test files that reported this run
    history: list[str] = field(default_factory=list)
    unverified_pass: bool = False


@dataclass
class Collection:
    results: dict[str, GameResult]
    problems: list[str]  # unreadable reports; any problem means the run is incomplete
    reported_files: dict[str, set[str]] = field(default_factory=dict)


def _game(results: dict[str, GameResult], key: str) -> GameResult:
    return results.setdefault(key, GameResult())


def clean_excerpt(text: str, limit: int = EXCERPT_LIMIT) -> str:
    """Return log text that is safe to paste into a Markdown code block."""
    text = ANSI_RE.sub("", text).replace("\r", "\n")
    text = TOKEN_RE.sub("[redacted]", text)
    text = text.replace("```", "'''")
    lines = [line.rstrip() for line in text.splitlines() if line.strip()]
    text = "\n".join(lines)
    if len(text) > limit:
        text = text[:limit].rstrip() + "\n[...]"
    return text


def safe_name(text: str) -> str:
    """Return a test name that cannot break out of inline code or mention anyone."""
    return UNSAFE_NAME_RE.sub("_", text)[:200]


def categorize(messages: list[str]) -> tuple[str, str]:
    """Classify by the failure messages only, never the traceback's source lines."""
    joined = "\n".join(messages)
    if not joined.strip():
        return "smoke", SMOKE_ONLY_HINT
    for name, pattern, hint in CATEGORIES:
        if pattern.search(joined):
            return name, hint
    return "other", OTHER_HINT


def game_category(result: GameResult) -> str:
    return categorize([failure.message for failure in result.failures])[0]


def widespread_category(failing: dict[str, GameResult]) -> str | None:
    """Return the cause that hit too many games at once to be each game's fault."""
    counts: dict[str, int] = {}
    for result in failing.values():
        category = game_category(result)
        counts[category] = counts.get(category, 0) + 1
    for category, count in counts.items():
        if category != "other" and count >= WIDESPREAD_MIN_GAMES and count * 2 >= len(failing):
            return category
    return None


def _read_report(path: Path, problems: list[str]) -> bytes | None:
    """Bound reads before decoding/parsing, without echoing untrusted paths/errors."""
    try:
        with path.open("rb") as source:
            data = source.read(MAX_REPORT_BYTES + 1)
        if len(data) > MAX_REPORT_BYTES:
            raise ValueError("report byte budget exceeded")
        return data
    except (OSError, ValueError):
        problems.append("unreadable report: rejected input")
        print("Warning: skipping unreadable report: rejected input")
        return None


def read_manifest(path: Path) -> dict:
    """Bound metadata just as strictly as the result artifacts it authorizes."""
    outputs = read_ci_manifest(path, MAX_REPORT_BYTES)
    rows = selections = 0
    for kind, field_name in (("smoke", "scripts"), ("integration", "files")):
        for runner_class in ("standard", "heavy"):
            entries = matrix_rows(outputs.get(f"{kind}_{runner_class}_matrix", '{"include": []}'))
            rows += len(entries)
            if rows > MAX_REPORT_FILES:
                raise ValueError("routing row budget exceeded")
            for row in entries:
                if (not isinstance(row, dict) or not isinstance(row.get("label"), str)
                        or not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", row["label"])):
                    raise ValueError("invalid routing row")
                files = row.get(field_name, "")
                if not isinstance(files, str):
                    raise ValueError("invalid selection metadata")
                selections += len(files.split())
                if selections > MAX_REPORT_CASES:
                    raise ValueError("routing selection budget exceeded")
    return outputs


def _cases(path: Path, problems: list[str]) -> list[ET.Element]:
    """Reject a whole report when malformed, inconsistent or over budget."""
    data = _read_report(path, problems)
    if data is None:
        return []
    try:
        return parse_cases(data, MAX_REPORT_CASES)
    except (ET.ParseError, ValueError):
        problems.append("unreadable report: invalid or incomplete XML")
        print("Warning: skipping unreadable report: invalid or incomplete XML")
        return []


def collect_results(artifacts: Path, routing_path: Path | None = None,
                    recheck_manifest: Path | None = None, smoke_recheck_manifest: Path | None = None) -> Collection:
    """Group smoke and integration outcomes by game, ignoring recovered flakes."""
    results: dict[str, GameResult] = {}
    problems: list[str] = []
    recovered: set[tuple[str, str]] = set()
    smoke_failures = {}
    reported_files: dict[str, set[str]] = {}
    patterns = ("integration-recheck-results-*/recheck-results.xml",
                "smoke-recheck-results-*/smoke-results.txt",
                "smoke-results-*/smoke-results.txt", "integration-results-*/results.xml")
    reports = list(itertools.islice(itertools.chain.from_iterable(
        artifacts.glob(pattern) for pattern in patterns), MAX_REPORT_FILES + 1))
    if len(reports) > MAX_REPORT_FILES:
        return Collection({}, ["report count budget exceeded"])
    for path in reports:
        if path.parent.name.startswith("smoke-recheck-results-"):
            _read_report(path, problems)
    for path in sorted(path for path in reports if path.name == "smoke-results.txt"
                       and path.parent.name.startswith("smoke-results-")):
        data = _read_report(path, problems)
        if data is None:
            continue
        lines = data.decode("utf-8", errors="replace").splitlines()
        if not lines or len(lines) > MAX_REPORT_CASES:
            problems.append("invalid smoke report case count")
            continue
        seen = reported_files.setdefault(path.parent.name, set())
        for line in lines:
            try:
                status, script = smoke_record(line)
            except ValueError:
                problems.append("invalid smoke result")
                continue
            if script in seen:
                problems.append("invalid or duplicate smoke result")
                continue
            seen.add(script)
            game = _game(results, Path(script).stem.removeprefix("run_"))
            game.seen.add(script)
            if status == "FAILED":
                failure = Failure(script, "smoke", "")
                game.failures.append(failure)
                smoke_failures[path.parent.name, script] = failure
            elif status == "PASSED":
                game.passed += 1
            else:
                game.skipped += 1

    evidence_verified = False
    if not problems and routing_path is not None and recheck_manifest is not None:
        try:
            routing = read_manifest(routing_path)
            expected_smoke = selected_files(routing, "smoke", "scripts")
            actual_smoke = {path.name for path in artifacts.glob("smoke-results-*")}
            if actual_smoke != set(expected_smoke) or expected_smoke != reported_files:
                raise ValueError("missing or unexpected smoke evidence")
            if any(child.name != "smoke-results.txt" for name in expected_smoke
                   for child in (artifacts / name).iterdir()):
                raise ValueError("unexpected smoke result file")
            originals = collect_failed_rechecks(artifacts, routing)
            history, recovered, _ = verified_history(
                artifacts, routing, read_manifest(recheck_manifest), originals, routing_path, recheck_manifest,
                smoke_recheck_manifest)
            if smoke_recheck_manifest is not None:
                smoke_history, smoke_recovered, _ = verified_smoke_history(
                    artifacts, routing, read_manifest(smoke_recheck_manifest), collect_smoke(artifacts, routing),
                    routing_path, recheck_manifest, smoke_recheck_manifest)
                history.update(smoke_history)
                recovered.update(smoke_recovered)
            elif has_smoke_recheck_evidence(artifacts):
                raise ValueError("missing smoke recheck manifest")
            for (_, case), item in history.items():
                game = Path(case.split("::")[0]).stem.removeprefix("test_").removeprefix("run_")
                result = _game(results, game)
                entry = f"{safe_name(case)} {describe(item)}"
                result.history.append(entry)
                print(entry)
                if not item["verified"] and item["executions"][-1]["outcome"] == "passed":
                    result.unverified_pass = True
            evidence_verified = True
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            recovered.clear()

    if evidence_verified:
        for key in recovered:
            failure = smoke_failures.get(key)
            if failure is not None:
                game = _game(results, Path(key[1]).stem.removeprefix("run_"))
                # Identical scripts in two routed lanes are separate outcomes.
                game.failures = [item for item in game.failures if item is not failure]
                game.passed += 1

    for path in sorted(path for path in reports if path.name == "results.xml"):
        artifact = path.parent.name
        backend = runtime_backend_from_artifact(artifact)
        seen = reported_files.setdefault(artifact, set())
        for case in _cases(path, problems):
            nodeid = pytest_nodeid_from_testcase(case)
            test_file = nodeid.split("::")[0]
            seen.add(test_file)
            match = INTEGRATION_RE.match(test_file)
            if not match:
                continue
            game = _game(results, match.group(1))
            game.seen.add(test_file)
            problem = case.find("failure")
            if problem is None:
                problem = case.find("error")
            if problem is not None and (artifact, nodeid) not in recovered:
                game.failures.append(Failure(nodeid, backend, problem.get("message") or ""))
            elif problem is not None or case.find("skipped") is None:
                game.passed += 1
            else:
                game.skipped += 1
    if not evidence_verified:
        problems.append("unverified integration recheck evidence")
    return Collection(results, problems, reported_files)


def selected_files(routing, kind, field):
    selected = {}
    for runner in ("standard", "heavy"):
        for row in routing_rows(routing, f"{kind}_{runner}"):
            artifact = f"{kind}-results-{runner}-{row['label']}"
            files = set(row[field].split())
            if not files or artifact in selected:
                raise ValueError("missing or duplicate matrix selection metadata")
            selected[artifact] = files
    return selected


def missing_artifacts(artifacts: Path, routing: dict) -> list[str]:
    """Return expected result artifacts that the run did not produce."""
    missing = []
    for kind, filename in (("smoke", "smoke-results.txt"), ("integration", "results.xml")):
        for runner_class in ("standard", "heavy"):
            for row in routing_rows(routing, f"{kind}_{runner_class}"):
                name = f"{kind}-results-{runner_class}-{row['label']}"
                if not (artifacts / name / filename).is_file():
                    missing.append(name)
    return missing


def module_paths(root: Path, game: str) -> list[str]:
    base = MODULE_ALIASES.get(game, game)
    found = []
    for name in (base, base.replace("_", "/", 1)):
        for path in (root / "src/gamemodules" / name, root / "src/gamemodules" / f"{name}.py"):
            if path.exists():
                found.append(path.relative_to(root).as_posix())
    return sorted(set(found))


def test_paths(root: Path, game: str) -> list[str]:
    paths = [f"tests/integration_tests/test_{game}.py", f"tests/smoke_tests/run_{game}.sh"]
    return [path for path in paths if (root / path).exists()]


def bounded_body(body: str) -> str:
    if len(body) <= MAX_BODY_CHARS:
        return body
    suffix = "\n\n[Further entries omitted; see the linked CI run for the full results.]"
    return body[:MAX_BODY_CHARS - len(suffix)] + suffix


def game_issue_body(game: str, result: GameResult, run_url: str, root: Path) -> str:
    category, hint = categorize([failure.message for failure in result.failures])
    tests = test_paths(root, game)
    lines = [
        MARKER.format(key=game),
        f"The weekly CI run found that **{game}** failed. ([run]({run_url}))",
        "",
        f"**Likely area:** {category}. {hint}",
        "",
        "**Failed tests:**",
    ]
    lines += [f"- `{safe_name(failure.test)}` ({failure.backend})" for failure in result.failures]
    if result.history:
        lines += ["", "**Execution history**", *[f"- {line}" for line in result.history]]
    excerpts = [failure for failure in result.failures if failure.message.strip()]
    if excerpts:
        lines += ["", "**First failure message:**", "", "```text", clean_excerpt(excerpts[0].message), "```"]
    paths = module_paths(root, game)
    lines += ["", "**Where to look:**"]
    lines += [f"- `{path}`" for path in paths] or ["- (no module path found for this test name)"]
    lines += [f"- `{path}`" for path in tests]
    if tests:
        lines += [
            "",
            "**Re-run only this game in CI** (from a branch, so the weekly run on `master` is not interrupted):",
            "",
            "```sh",
            "gh workflow run unittest.yaml --repo SectorAlpha/AlphaGSM --ref <your-branch> "
            f'-f game_test_paths="{" ".join(tests)}"',
            "```",
        ]
    lines += [
        "",
        "Before changing the module, read `AGENTS.md` (Server Enablement Goal and Integration Test Timeout "
        "Policy) and update `docs/TEST_STATUS.md` with the result.",
        "",
        "This issue was filed by the weekly game check. It gets a comment each week the game still fails "
        "and is closed automatically once all of its tests pass again.",
    ]
    return bounded_body("\n".join(lines))


@dataclass(frozen=True)
class RecoveryState:
    pending: frozenset[str] = frozenset()
    unknown: bool = False


class OpenIssues(dict):
    """Issue numbers with recovery history from the same oldest summary."""
    recovery: RecoveryState = RecoveryState(unknown=True)


def read_recovery(body: str) -> RecoveryState:
    """Accept only complete bounded versioned history; legacy bodies stay unknown."""
    unknown = RecoveryState(unknown=True)
    if not isinstance(body, str) or len(body) > MAX_BODY_CHARS:
        return unknown
    lines = body.splitlines()
    if (len(lines) < 2 or lines[0] != MARKER.format(key=SUMMARY_KEY)
            or body.count(RECOVERY_PREFIX) != 1):
        return unknown
    line = lines[1]
    if (not line.startswith(RECOVERY_PREFIX) or not line.endswith(" -->")
            or len(line) > MAX_RECOVERY_CHARS):
        return unknown
    try:
        # Tuples distinguish JSON objects from arrays; retain pairs to reject duplicate fields.
        pairs = json.loads(line[len(RECOVERY_PREFIX):-4], object_pairs_hook=tuple)
        if not isinstance(pairs, tuple) or len(pairs) != 3:
            return unknown
        data = dict(pairs)
        if (set(data) != {"version", "pending", "unknown"}
                or type(data["version"]) is not int or data["version"] != 1
                or type(data["unknown"]) is not bool or not isinstance(data["pending"], list)):
            return unknown
        pending = data["pending"]
        if (len(pending) > MAX_RECOVERY_GAMES
                or any(not isinstance(game, str) or game == SUMMARY_KEY
                       or not RECOVERY_KEY_RE.fullmatch(game) for game in pending)
                or len(set(pending)) != len(pending)):
            return unknown
        return RecoveryState(frozenset(pending), data["unknown"])
    except (ValueError, TypeError, RecursionError):
        return unknown


def recovery_line(state: RecoveryState) -> str:
    """Overflow is explicitly unknown, never a truncated apparently empty history."""
    pending = sorted(state.pending)
    valid = (len(pending) <= MAX_RECOVERY_GAMES
             and all(game != SUMMARY_KEY and RECOVERY_KEY_RE.fullmatch(game) for game in pending))
    data = {"version": 1, "pending": pending if valid else [], "unknown": state.unknown or not valid}
    line = RECOVERY_PREFIX + json.dumps(data, separators=(",", ":")) + " -->"
    if len(line) > MAX_RECOVERY_CHARS:
        return RECOVERY_PREFIX + '{"version":1,"pending":[],"unknown":true} -->'
    return line


def summary_body(failing: dict[str, GameResult], tested: int, run_url: str, issues: dict[str, int],
                 root: Path, recovery: RecoveryState | None = None) -> str:
    widespread = widespread_category(failing)
    lines = [
        MARKER.format(key=SUMMARY_KEY),
        recovery_line(recovery if recovery is not None else RecoveryState(frozenset(failing))),
        f"The weekly CI run found **{len(failing)} of {tested}** tested game servers failing. ([run]({run_url}))",
    ]
    if widespread:
        hint = SMOKE_ONLY_HINT if widespread == "smoke" else next(
            text for name, _, text in CATEGORIES if name == widespread)
        count = sum(1 for result in failing.values() if game_category(result) == widespread)
        lines += [
            "",
            f"**{count} games failed for the same cause ({widespread}).** That many at once usually means the CI "
            f"environment rather than each game, so those games get no issues of their own. {hint} "
            "Look at one of them first; if it is the environment, fix that rather than each game.",
        ]
    lines += ["", "| Game | Likely area | Failed tests | Issue |", "| --- | --- | --- | --- |"]
    for game in sorted(failing):
        category = game_category(failing[game])
        if game in issues:
            issue = f"#{issues[game]}"
        elif category == widespread:
            issue = "widespread cause, see above"
        elif not module_paths(root, game):
            issue = "not a game module"
        else:
            issue = "not filed yet (weekly cap)"
        lines.append(f"| {game} | {category} | {len(failing[game].failures)} | {issue} |")
    lines += ["", "This summary is updated by every weekly game check and closed when every game passes."]
    return bounded_body("\n".join(lines))


@dataclass
class Action:
    kind: str  # create, comment, close, update
    key: str
    title: str = ""
    body: str = ""
    number: int | None = None
    recovery: RecoveryState | None = None


def _fixed(root: Path, game: str, result: GameResult | None) -> bool:
    """Require every game file to report and every observed case to pass."""
    if result is None or result.failures or result.skipped or result.unverified_pass or not result.passed:
        return False
    return all(path in result.seen for path in test_paths(root, game))


def plan_actions(
    results: dict[str, GameResult],
    open_issues: dict[str, int],
    run_url: str,
    root: Path,
    max_new: int,
    complete: bool = True,
) -> list[Action]:
    """Decide which issues to open, comment on and close. Pure: no network.

    ``complete=False`` is for runs that did not test every game, or whose
    results are partly missing: games still get filed and commented on, but
    nothing is closed and the fleet-wide summary issue is left alone.
    """
    failing = {game: result for game, result in results.items() if result.failures}
    tested = sum(1 for result in results.values() if result.failures or result.passed)
    widespread = widespread_category(failing)
    actions: list[Action] = []
    created = 0
    for game in sorted(failing):
        category = game_category(failing[game])
        if category == widespread or not module_paths(root, game):
            continue  # listed in the summary issue instead
        body = game_issue_body(game, failing[game], run_url, root)
        if game in open_issues:
            actions.append(Action("comment", game, body=body, number=open_issues[game]))
        elif created < max_new:
            created += 1
            actions.append(Action("create", game, title=f"Weekly game check: {game} fails ({category})", body=body))
    if not complete:
        return actions
    for game, number in sorted(open_issues.items()):
        if game != SUMMARY_KEY and _fixed(root, game, results.get(game)):
            actions.append(Action("close", game, number=number,
                                  body=bounded_body(f"All tests for **{game}** passed in the weekly run ({run_url}). Closing."
                                                    + "\n".join(["", *results[game].history]))))
    prior = (getattr(open_issues, "recovery", RecoveryState(unknown=True))
             if SUMMARY_KEY in open_issues else RecoveryState())
    targets = prior.pending | (set(open_issues) - {SUMMARY_KEY}) | set(failing)
    recovery = RecoveryState(frozenset(game for game in targets
                                      if not _fixed(root, game, results.get(game))), prior.unknown)
    recovered = (not failing and any(result.passed and not result.unverified_pass for result in results.values())
                 and not recovery.pending and not recovery.unknown)
    if SUMMARY_KEY in open_issues and recovered:
        actions.append(Action("close", SUMMARY_KEY, number=open_issues[SUMMARY_KEY],
                              body=f"Every previously failing game server passed in {run_url}. Closing."))
    elif failing or SUMMARY_KEY in open_issues:
        title = f"Weekly game check: {len(failing)} of {tested} game servers failing"
        if SUMMARY_KEY in open_issues:
            actions.append(Action("update", SUMMARY_KEY, title=title, number=open_issues[SUMMARY_KEY], recovery=recovery))
        else:
            actions.append(Action("create", SUMMARY_KEY, title=title, recovery=recovery))
    return actions


class GitHub:
    def __init__(self, repo: str, token: str, api: str = "https://api.github.com", sleep=time.sleep):
        self.repo, self.token, self.api, self.sleep = repo, token, api.rstrip("/"), sleep

    def request(self, method: str, path: str, payload: dict | None = None):
        """Send one request, pausing between writes and retrying rate limits."""
        data = None if payload is None else json.dumps(payload).encode()
        if method != "GET":
            self.sleep(WRITE_PAUSE_SECONDS)  # stay under GitHub's content-creation limits
        for attempt in range(RETRY_LIMIT + 1):
            request = urllib.request.Request(
                f"{self.api}/repos/{self.repo}{path}", data=data, method=method,
                headers={"Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json",
                         "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "alphagsm-game-check"})
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    body = response.read()
                return json.loads(body) if body else None
            except urllib.error.HTTPError as exc:
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                limited = exc.code == 429 or (exc.code == 403 and (
                    retry_after or exc.headers.get("X-RateLimit-Remaining") == "0"
                    or "rate limit" in (exc.reason or "").lower()))
                if not limited or attempt == RETRY_LIMIT:
                    raise
                # GitHub asks for at least a minute when it gives no usable wait.
                wait = int(retry_after) if retry_after and retry_after.isdigit() else 60
                self.sleep(min(max(wait, 1), 300))
        return None

    def ensure_label(self) -> None:
        try:
            self.request("POST", "/labels", {"name": LABEL, "color": LABEL_COLOR,
                                             "description": "Found by the weekly game server check"})
        except urllib.error.HTTPError as exc:
            if exc.code != 422:  # 422: the label already exists
                raise

    def open_issues(self) -> OpenIssues:
        """Map each marker to its oldest open issue."""
        found = OpenIssues()
        page = 1
        while True:
            issues = self.request("GET", f"/issues?labels={LABEL}&state=open&per_page=100&page={page}")
            for issue in issues:
                match = MARKER_RE.search(issue.get("body") or "")
                if match and "pull_request" not in issue:
                    key = match.group(1)
                    if key not in found or issue["number"] < found[key]:
                        found[key] = issue["number"]
                        if key == SUMMARY_KEY:
                            found.recovery = read_recovery(issue.get("body") or "")
            if len(issues) < 100:
                return found
            page += 1

    def has_comment_with(self, number: int, text: str) -> bool:
        page = 1
        while True:
            comments = self.request("GET", f"/issues/{number}/comments?per_page=100&page={page}")
            if any(text in (comment.get("body") or "") for comment in comments):
                return True
            if len(comments) < 100:
                return False
            page += 1


def apply_actions(github, actions: list[Action], results: dict[str, GameResult], run_url: str,
                  root: Path) -> int:
    """Apply the plan; one failed request does not stop the rest. Returns the error count."""
    numbers = github.open_issues()
    summary = None
    errors = 0
    for action in actions:
        if action.key == SUMMARY_KEY and action.kind in ("create", "update"):
            summary = action
            continue
        try:
            if action.kind == "create":
                issue = github.request("POST", "/issues",
                                       {"title": action.title, "body": action.body, "labels": [LABEL]})
                numbers[action.key] = issue["number"]
            elif action.kind == "comment":
                if github.has_comment_with(action.number, run_url):
                    print(f"skip: {action.key} #{action.number} already has this run")
                    continue
                github.request("POST", f"/issues/{action.number}/comments", {"body": action.body})
            elif action.kind == "close":
                github.request("POST", f"/issues/{action.number}/comments", {"body": action.body})
                github.request("PATCH", f"/issues/{action.number}", {"state": "closed", "state_reason": "completed"})
            print(f"{action.kind}: {action.key}" + (f" #{action.number}" if action.number else ""))
        except (urllib.error.URLError, OSError, KeyError, TypeError) as exc:
            errors += 1
            print(f"Error: {action.kind} {action.key} failed: {exc}")
    if summary is not None:
        failing = {game: result for game, result in results.items() if result.failures}
        tested = sum(1 for result in results.values() if result.failures or result.passed)
        body = summary_body(failing, tested, run_url, numbers, root, summary.recovery)
        try:
            if summary.kind == "update":
                github.request("PATCH", f"/issues/{summary.number}", {"title": summary.title, "body": body})
            else:
                github.request("POST", "/issues", {"title": summary.title, "body": body, "labels": [LABEL]})
            print(f"{summary.kind}: {SUMMARY_KEY}")
        except (urllib.error.URLError, OSError) as exc:
            errors += 1
            print(f"Error: {summary.kind} summary failed: {exc}")
    return errors


def run_is_complete(artifacts: Path, routing_path: Path | None, collection: Collection) -> tuple[bool, str]:
    """Return whether closes and summary changes are safe for this run, and why not."""
    if routing_path is None or not routing_path.is_file():
        return False, "no routing manifest, so the run can't be shown to cover every game"
    try:
        routing = read_manifest(routing_path)
    except (OSError, ValueError, TypeError):
        return False, "unreadable routing manifest"
    mode = routing.get("game_test_mode")
    if mode != "all":
        return False, "the run did not select all game tests"
    try:
        missing = missing_artifacts(artifacts, routing)
    except (ValueError, TypeError, KeyError):
        return False, "invalid routing matrix"
    if missing:
        example = safe_name(TOKEN_RE.sub("redacted", missing[0])).replace(":", "_")
        return False, f"{len(missing)} expected result artifact(s) are missing, for example {example}"
    if collection.problems:
        return False, collection.problems[0]
    try:
        selected = {**selected_files(routing, "smoke", "scripts"), **selected_files(routing, "integration", "files")}
    except (KeyError, TypeError, ValueError, AttributeError):
        return False, "missing or invalid matrix selection metadata"
    if selected != collection.reported_files:
        return False, "missing or unexpected results in the selected runtime lanes"
    return (True, "") if selected else (False, "no selected game tests")


def latest_scheduled_run(github: GitHub, source_run_id: str) -> bool:
    """Refuse historical replay before any write, even label initialization."""
    if not source_run_id.isdigit():
        return False
    runs = github.request("GET", "/actions/workflows/unittest.yaml/runs?event=schedule&branch=master&per_page=1")
    latest = runs.get("workflow_runs", [])
    return bool(latest and str(latest[0]["id"]) == source_run_id)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("artifacts", type=Path)
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--run-url", required=True)
    parser.add_argument("--max-new", type=int, default=15)
    parser.add_argument("--routing", type=Path,
                        help="the run's ci-routing.json; without it nothing is closed and the summary is left alone")
    parser.add_argument("--recheck-manifest", type=Path, help="the run's ci-rechecks.json")
    parser.add_argument("--smoke-recheck-manifest", type=Path, help="the run's ci-smoke-rechecks.json")
    parser.add_argument("--dry-run", action="store_true", help="print the planned actions without calling GitHub")
    args = parser.parse_args(argv)
    root = Path(__file__).resolve().parents[1]
    if args.routing and args.routing.is_file():
        try:
            mode = read_manifest(args.routing).get("game_test_mode")
        except (OSError, ValueError, TypeError):
            mode = None
        if mode == "skip":
            print("The run tested no games; filing nothing.")
            return 0
    collection = collect_results(args.artifacts, args.routing, args.recheck_manifest, args.smoke_recheck_manifest)
    if not collection.results:
        print("No game results found; filing nothing.")
        return 0
    complete, reason = run_is_complete(args.artifacts, args.routing, collection)
    if not complete:
        print(f"Not closing issues or touching the summary: {reason}.")
    failing = sorted(game for game, result in collection.results.items() if result.failures)
    print(f"{len(failing)} failing game(s): {' '.join(failing) or '-'}")
    if args.dry_run:
        for action in plan_actions(collection.results, {}, args.run_url, root, args.max_new, complete):
            print(f"would {action.kind}: {action.key} {action.title}".rstrip())
        return 0
    token = os.environ.get("GITHUB_TOKEN", "")
    if not token or not args.repo:
        parser.error("GITHUB_TOKEN and --repo (or GITHUB_REPOSITORY) are required unless --dry-run")
    github = GitHub(args.repo, token)
    source_id = os.environ.get("SOURCE_RUN_ID", "")
    if not latest_scheduled_run(github, source_id):
        print("Refusing writes: the source is not the latest scheduled game run.")
        return 1
    github.ensure_label()
    actions = plan_actions(collection.results, github.open_issues(), args.run_url, root, args.max_new, complete)
    return 1 if apply_actions(github, actions, collection.results, args.run_url, root) else 0


if __name__ == "__main__":
    raise SystemExit(main())
