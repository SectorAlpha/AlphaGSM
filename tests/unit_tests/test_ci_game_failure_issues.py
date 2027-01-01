"""Weekly game check: turn CI game results into GitHub issue actions."""
from __future__ import annotations

import hashlib
from pathlib import Path
import sys

import pytest

from tests.ci_execution_fixtures import write_index

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import ci_game_failure_issues as gi  # noqa: E402

STEAM = ("AlphaGSM: Error running command\nCommand '['steamcmd.sh', '+app_update', '1']' "
         "returned non-zero exit status 254.")
QUERY = "AssertionError: Error running Command\nServer does not appear to be responding"
STEAM_GAMES = ["ark", "rust", "valheim", "palworld", "tf2", "gmodserver", "unturned",
               "satisfactory", "soulmask", "enshrouded", "sevendaystodie"]


def case(game, name="lifecycle", message=None, skipped=False):
    body = ""
    if message is not None:
        body = f'<failure message="{message}">traceback mentions steamcmd here</failure>'
    elif skipped:
        body = '<skipped message="skip"/>'
    return (f'<testcase classname="tests.integration_tests.test_{game}" '
            f'name="test_{game}_{name}">{body}</testcase>')


def write_integration(artifacts: Path, artifact: str, cases: list[str]) -> None:
    folder = artifacts / artifact
    folder.mkdir(parents=True)
    code = "1" if any("<failure " in item or "<error " in item for item in cases) else "0"
    (folder / "exit-code.txt").write_text(code)
    (folder / "results.xml").write_text(
        f'<testsuites><testsuite name="pytest">{"".join(cases)}</testsuite></testsuites>', encoding="utf-8")


def recheck_manifest(root, rows=()):
    manifest = root / "ci-rechecks.json"
    manifest.write_text(gi.json.dumps({"schema_version": 1, "outputs": {
        "has_rechecks": str(bool(rows)).lower(), "matrix": gi.json.dumps({"include": list(rows)})}}))
    return manifest


def recheck_metadata(root, source, game):
    test_file = f"tests/integration_tests/test_{game}.py"
    routing = selected_routing(root, [{"label": source.removeprefix("integration-results-standard-"),
                                       "files": test_file, "runtime_backend": "docker"}])
    row = {"source_artifact": source, "nodeid": f"{test_file}::test_{game}_lifecycle",
           "runner_class": "standard", "runtime_backend": "docker",
           "original_report_sha256": hashlib.sha256((root / source / "results.xml").read_bytes()).hexdigest()}
    return routing, recheck_manifest(root, [row])


def write_smoke(artifacts: Path, artifact: str, lines: list[str]) -> None:
    folder = artifacts / artifact
    folder.mkdir(parents=True)
    (folder / "smoke-results.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")


def failing(game, message=QUERY):
    return gi.GameResult(failures=[gi.Failure(f"tests/integration_tests/test_{game}.py::t", "docker", message)])


def passing(game):
    return gi.GameResult(passed=2, seen=set(gi.test_paths(ROOT, game)))


def test_collect_groups_smoke_and_integration_by_game_and_backend(tmp_path):
    write_integration(tmp_path, "integration-results-standard-batch-1-of-2-docker",
                      [case("warbandserver", message=QUERY), case("mumbleserver"), case("ark", skipped=True)])
    write_integration(tmp_path, "integration-results-standard-batch-1-of-2-process",
                      [case("warbandserver", message=QUERY)])
    write_smoke(tmp_path, "smoke-results-standard-batch-1-of-1",
                ["FAILED: tests/smoke_tests/run_warbandserver.sh", "PASSED: tests/smoke_tests/run_mumbleserver.sh",
                 "SKIPPED: tests/smoke_tests/run_ark.sh"])

    results = gi.collect_results(tmp_path).results

    flat = QUERY.replace("\n", " ")  # XML normalises newlines in attribute values
    assert [(f.backend, f.message) for f in results["warbandserver"].failures] == [
        ("smoke", ""), ("docker", flat), ("process", flat)]
    assert (results["mumbleserver"].passed, results["mumbleserver"].failures) == (2, [])
    assert (results["ark"].skipped, results["ark"].passed) == (2, 0)


def test_collect_counts_a_case_that_passed_its_recheck_as_passed(tmp_path):
    source = "integration-results-standard-batch-1-of-2-docker"
    write_integration(tmp_path, source, [case("tf2", message=QUERY)])
    folder = tmp_path / f"integration-recheck-results-{source}-0"
    folder.mkdir()
    (folder / "recheck-results.xml").write_text(f"<testsuites><testsuite>{case('tf2')}</testsuite></testsuites>")

    (folder / "exit-code.txt").write_text("0")
    (tmp_path / source / "exit-code.txt").write_text("1")
    routing, manifest = recheck_metadata(tmp_path, source, "tf2")
    write_index(tmp_path, gi.read_manifest(routing), routing, manifest)
    results = gi.collect_results(tmp_path, routing, manifest).results

    assert (results["tf2"].failures, results["tf2"].passed) == ([], 1)


@pytest.mark.parametrize("recheck", ["extra-failure", "duplicate", "wrong-case", "missing"])
def test_invalid_recheck_keeps_original_failure_and_issue_open(tmp_path, recheck):
    game = "mumbleserver"
    source = "integration-results-standard-batch-1-of-1-docker"
    write_integration(tmp_path, source, [case(game, message=QUERY)])
    cases = {
        "extra-failure": [case(game), case(game, name="another", message=QUERY)],
        "duplicate": [case(game), case(game)],
        "wrong-case": [case(game, name="another")],
    }
    if recheck != "missing":
        folder = tmp_path / f"integration-recheck-results-{source}-0"
        folder.mkdir()
        rows = cases[recheck]
        suite = f'<testsuite tests="{len(rows)}" failures="{int(recheck == "extra-failure")}" errors="0">'
        (folder / "recheck-results.xml").write_text(suite + "".join(rows) + "</testsuite>", encoding="utf-8")

        (folder / "exit-code.txt").write_text("0")
    (tmp_path / source / "exit-code.txt").write_text("1")
    results = gi.collect_results(tmp_path, *recheck_metadata(tmp_path, source, game)).results
    actions = gi.plan_actions(results, {game: 7}, "RUN", ROOT, max_new=15)

    assert [(action.kind, action.number) for action in actions if action.key == game] == [("comment", 7)]
    assert len(results[game].failures) == 1
    assert results[game].passed == 0


@pytest.mark.parametrize("damage", ["missing-manifest", "wrong-index", "wrong-runtime", "wrong-runner",
                                    "nonzero-original-exit", "missing-exit", "nonzero-exit", "wrong-digest"])
def test_unverified_single_case_recheck_cannot_close_issue(tmp_path, damage):
    artifacts = tmp_path / "artifacts"
    metadata = tmp_path / "ci-metadata"
    metadata.mkdir()
    game = "mumbleserver"
    label = "batch-1-of-1-docker"
    source = "integration-results-standard-" + label
    test_file = f"tests/integration_tests/test_{game}.py"
    routing = selected_routing(metadata, [{"label": label, "runtime_backend": "docker", "files": test_file}])
    routing.rename(metadata / "ci-routing.json")
    row = {"source_artifact": source, "nodeid": f"{test_file}::test_{game}_lifecycle",
           "runtime_backend": "process" if damage == "wrong-runtime" else "docker",
           "runner_class": "heavy" if damage == "wrong-runner" else "standard"}
    write_integration(artifacts, source, [case(game, message=QUERY)])
    row["original_report_sha256"] = hashlib.sha256((artifacts / source / "results.xml").read_bytes()).hexdigest()
    if damage == "wrong-digest":
        row["original_report_sha256"] = "0" * 64
    if damage != "missing-manifest":
        recheck_manifest(metadata, [row])
    (artifacts / source / "exit-code.txt").write_text("2" if damage == "nonzero-original-exit" else "1")
    folder = artifacts / f"integration-recheck-results-{source}-{int(damage == 'wrong-index')}"
    folder.mkdir()
    (folder / "recheck-results.xml").write_text(f'<testsuite tests="1">{case(game)}</testsuite>')
    if damage != "missing-exit":
        (folder / "exit-code.txt").write_text("1" if damage == "nonzero-exit" else "0")

    results = gi.collect_results(artifacts, metadata / "ci-routing.json", metadata / "ci-rechecks.json").results
    actions = gi.plan_actions(results, {game: 7}, "RUN", ROOT, max_new=15)

    assert [(action.kind, action.number) for action in actions if action.key == game] == [("comment", 7)]
    assert results[game].passed == 0


def test_categorize_reads_the_message_not_the_traceback(tmp_path):
    write_integration(tmp_path, "integration-results-heavy-batch-1-of-1", [case("terraria_vanilla", message=QUERY)])

    result = gi.collect_results(tmp_path).results["terraria_vanilla"]

    assert gi.game_category(result) == "query"
    assert gi.categorize([STEAM])[0] == "steamcmd"
    assert gi.categorize(["AssertionError: Error running command\nHTTP Error 404: Not Found"])[0] == "download"
    assert gi.categorize(["Failed: Server x exited before readiness"])[0] == "start"
    assert gi.categorize(["boom"])[0] == "other"


def test_new_failure_is_filed_repeat_is_commented_and_recovery_is_closed():
    results = {"warbandserver": failing("warbandserver"), "terraria_vanilla": failing("terraria_vanilla"),
               "mumbleserver": passing("mumbleserver")}
    open_issues = {"terraria_vanilla": 7, "mumbleserver": 8}

    actions = gi.plan_actions(results, open_issues, "RUN", ROOT, max_new=15)

    plan = [(a.kind, a.key, a.number) for a in actions]
    assert ("create", "warbandserver", None) in plan
    assert ("comment", "terraria_vanilla", 7) in plan
    assert ("close", "mumbleserver", 8) in plan
    assert ("create", "summary", None) in plan
    created = next(a for a in actions if a.key == "warbandserver")
    assert created.title == "Weekly game check: warbandserver fails (query)"
    assert gi.MARKER.format(key="warbandserver") in created.body
    assert "src/gamemodules/warbandserver" in created.body
    assert '--ref <your-branch> -f game_test_paths="tests/integration_tests/test_warbandserver.py' in created.body


def test_a_game_that_only_skipped_keeps_its_issue_open():
    results = {"ark": gi.GameResult(skipped=3), "mumbleserver": passing("mumbleserver")}

    actions = gi.plan_actions(results, {"ark": 3}, "RUN", ROOT, max_new=15)

    assert actions == []


def test_new_issues_are_capped_but_open_ones_still_get_comments():
    games = ["warbandserver", "terraria_vanilla", "codwawserver", "trackmaniaserver"]
    results = {game: failing(game) for game in games}

    actions = gi.plan_actions(results, {"trackmaniaserver": 4}, "RUN", ROOT, max_new=2)

    assert [a.key for a in actions if a.kind == "create" and a.key != "summary"] == ["codwawserver", "terraria_vanilla"]
    assert [(a.kind, a.number) for a in actions if a.key == "trackmaniaserver"] == [("comment", 4)]


def test_a_widespread_cause_files_only_the_summary_for_those_games():
    results = {game: failing(game, STEAM) for game in STEAM_GAMES}
    results["warbandserver"] = failing("warbandserver", "Failed: Server x exited before readiness")

    actions = gi.plan_actions(results, {"ark": 2}, "RUN", ROOT, max_new=15)

    assert [(a.kind, a.key) for a in actions] == [("create", "warbandserver"), ("create", "summary")]
    body = gi.summary_body({g: r for g, r in results.items()}, 12, "RUN", {}, ROOT)
    assert "**11 games failed for the same cause (steamcmd).**" in body
    assert "| ark | steamcmd | 1 | widespread cause, see above |" in body


def test_fewer_than_the_threshold_still_get_their_own_issues():
    results = {game: failing(game, STEAM) for game in STEAM_GAMES[:3]}

    actions = gi.plan_actions(results, {}, "RUN", ROOT, max_new=15)

    assert sorted(a.key for a in actions if a.kind == "create") == ["ark", "rust", "summary", "valheim"]


def test_a_failing_test_that_is_not_a_game_module_is_only_in_the_summary():
    results = {"port_manager_source_collision": failing("port_manager_source_collision")}

    actions = gi.plan_actions(results, {}, "RUN", ROOT, max_new=15)

    assert [(a.kind, a.key) for a in actions] == [("create", "summary")]
    assert "not a game module" in gi.summary_body(results, 1, "RUN", {}, ROOT)


def test_summary_is_updated_while_failing_and_closed_once_all_pass():
    update = gi.plan_actions({"warbandserver": failing("warbandserver")}, {"summary": 1, "warbandserver": 2},
                             "RUN", ROOT, max_new=15)
    prior = StoredGitHub([summary_row(generated_summary(["warbandserver"])),
                          {"number": 2, "body": gi.MARKER.format(key="warbandserver")}])
    close = gi.plan_actions({"warbandserver": passing("warbandserver")}, prior.open_issues(), "RUN", ROOT, max_new=15)

    assert ("update", "summary", 1) in [(a.kind, a.key, a.number) for a in update]
    assert sorted((a.kind, a.key, a.number) for a in close) == [("close", "summary", 1), ("close", "warbandserver", 2)]


def test_an_incomplete_run_files_and_comments_but_never_closes():
    results = {"warbandserver": passing("warbandserver"), "terraria_vanilla": failing("terraria_vanilla"),
               "codwawserver": failing("codwawserver")}

    actions = gi.plan_actions(results, {"summary": 1, "warbandserver": 2, "terraria_vanilla": 3}, "RUN", ROOT,
                              max_new=15, complete=False)

    assert [(a.kind, a.key) for a in actions] == [("create", "codwawserver"), ("comment", "terraria_vanilla")]


def test_an_issue_stays_open_until_every_test_file_for_the_game_reported():
    smoke_only = gi.GameResult(passed=1, seen={"tests/smoke_tests/run_warbandserver.sh"})

    actions = gi.plan_actions({"warbandserver": smoke_only}, {"warbandserver": 2}, "RUN", ROOT, max_new=15)

    assert actions == []


def test_excerpt_redacts_tokens_and_cannot_break_out_of_its_code_block():
    text = "\x1b[31mERROR\x1b[0m ghp_" + "a" * 30 + "\n```\n@someone\n" + "x" * 3000

    cleaned = gi.clean_excerpt(text)

    assert "ghp_" not in cleaned and "[redacted]" in cleaned
    assert "```" not in cleaned and "\x1b" not in cleaned
    assert cleaned.endswith("[...]") and len(cleaned) <= gi.EXCERPT_LIMIT + 6


class FakeGitHub:
    def __init__(self, open_issues=None):
        self.calls = []
        self.issues = dict(open_issues or {})
        self.next_number = 100
        self.commented = set()
        self.fail_paths = set()

    def open_issues(self):
        return dict(self.issues)

    def has_comment_with(self, number, text):
        return number in self.commented

    def request(self, method, path, payload=None):
        self.calls.append((method, path, payload))
        if path in self.fail_paths:
            raise gi.urllib.error.URLError("boom")
        if method == "POST" and path == "/issues":
            self.next_number += 1
            return {"number": self.next_number}
        return {}


def test_apply_files_games_first_so_the_summary_links_their_issues():
    results = {"warbandserver": failing("warbandserver"), "mumbleserver": passing("mumbleserver")}
    github = FakeGitHub({"mumbleserver": 5})
    actions = gi.plan_actions(results, github.open_issues(), "RUN", ROOT, max_new=15)

    gi.apply_actions(github, actions, results, "RUN", ROOT)

    methods = [(m, p) for m, p, _ in github.calls]
    assert methods == [("POST", "/issues"), ("POST", "/issues/5/comments"), ("PATCH", "/issues/5"),
                       ("POST", "/issues")]
    summary = github.calls[-1][2]
    assert summary["labels"] == [gi.LABEL]
    assert "| warbandserver | query | 1 | #101 |" in summary["body"]
    assert github.calls[2][2] == {"state": "closed", "state_reason": "completed"}


def test_dry_run_without_results_files_nothing(tmp_path, capsys):
    assert gi.main([str(tmp_path), "--run-url", "RUN", "--dry-run"]) == 0
    assert "filing nothing" in capsys.readouterr().out


def test_a_targeted_run_found_through_its_routing_manifest_skips_the_summary(tmp_path, capsys):
    write_integration(tmp_path, "integration-results-standard-batch-1-of-1", [case("warbandserver", message=QUERY)])
    routing = tmp_path / "ci-routing.json"
    routing.write_text('{"schema_version": 1, "outputs": {"game_test_mode": "targeted"}}')

    assert gi.main([str(tmp_path), "--run-url", "RUN", "--routing", str(routing), "--dry-run"]) == 0

    out = capsys.readouterr().out
    assert "would create: warbandserver" in out and "would create: summary" not in out
    assert "the run did not select all game tests" in out


def test_a_truncated_report_is_skipped_not_fatal(tmp_path, capsys):
    folder = tmp_path / "integration-results-standard-batch-1-of-2"
    folder.mkdir()
    (folder / "results.xml").write_text("<testsuites><testsuite>")
    write_integration(tmp_path, "integration-results-standard-batch-2-of-2", [case("warbandserver", message=QUERY)])

    collection = gi.collect_results(tmp_path)

    assert list(collection.results) == ["warbandserver"]
    assert collection.problems and "unreadable report" in collection.problems[0]
    assert "skipping unreadable report" in capsys.readouterr().out


def routing_for(tmp_path, smoke_labels=(), integration_labels=(), *, selections=False):
    def matrix(labels, field_name):
        path = ("tests/smoke_tests/run_warbandserver.sh" if field_name == "scripts"
                else "tests/integration_tests/test_warbandserver.py")
        return gi.json.dumps({"include": [dict(label=label, **({field_name: path} if selections else {}))
                                          for label in labels]})
    routing = tmp_path / "ci-routing.json"
    # The real shape written by scripts/ci_game_test_routing.py.
    routing.write_text(gi.json.dumps({"schema_version": 1, "outputs": {
        "game_test_mode": "all",
        "has_smoke_standard_tests": str(bool(smoke_labels)).lower(), "has_smoke_heavy_tests": "false",
        "has_integration_standard_tests": str(bool(integration_labels)).lower(), "has_integration_heavy_tests": "false",
        "smoke_standard_matrix": matrix(smoke_labels, "scripts"), "smoke_heavy_matrix": matrix([], "scripts"),
        "integration_standard_matrix": matrix(integration_labels, "files"), "integration_heavy_matrix": matrix([], "files"),
    }}))
    return routing


def test_a_run_is_complete_only_with_a_full_manifest_and_every_artifact(tmp_path):
    artifacts = tmp_path / "artifacts"
    write_integration(artifacts, "integration-results-standard-a", [case("warbandserver")])
    write_smoke(artifacts, "smoke-results-standard-s", ["PASSED: tests/smoke_tests/run_warbandserver.sh"])
    routing = routing_for(tmp_path, ["s"], ["a"], selections=True)
    manifest = recheck_manifest(tmp_path)
    write_index(artifacts, gi.read_manifest(routing), routing, manifest)
    collection = gi.collect_results(artifacts, routing, manifest)

    assert gi.run_is_complete(artifacts, routing, collection) == (True, "")
    complete, reason = gi.run_is_complete(artifacts, routing_for(tmp_path, ["s"], ["a", "b"]), collection)
    assert not complete and "integration-results-standard-b" in reason
    assert not gi.run_is_complete(artifacts, tmp_path / "absent.json", collection)[0]
    assert not gi.run_is_complete(artifacts, routing_for(tmp_path, ["s"], ["a"]),
                                  gi.Collection(collection.results, ["unreadable report x"]))[0]


def test_comments_are_posted_once_per_run_and_one_failure_does_not_stop_the_rest():
    results = {"warbandserver": failing("warbandserver"), "terraria_vanilla": failing("terraria_vanilla"),
               "codwawserver": failing("codwawserver")}
    github = FakeGitHub({"warbandserver": 5, "terraria_vanilla": 6})
    github.commented = {5}
    github.fail_paths = {"/issues/6/comments"}
    actions = gi.plan_actions(results, github.open_issues(), "RUN", ROOT, max_new=15)

    errors = gi.apply_actions(github, actions, results, "RUN", ROOT)

    paths = [p for _, p, _ in github.calls]
    assert errors == 1
    assert "/issues/5/comments" not in paths
    assert paths[-1] == "/issues"  # the summary is still written
    assert "| codwawserver | query | 1 | #101 |" in github.calls[-1][2]["body"]


def test_rate_limited_writes_are_retried_after_the_given_wait(monkeypatch):
    waits = []
    replies = iter([gi.urllib.error.HTTPError("u", 403, "limited", {"Retry-After": "7"}, None), b'{"number": 9}'])

    class Response:
        def __init__(self, body):
            self.body = body

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return self.body

    def fake_urlopen(request, timeout):
        reply = next(replies)
        if isinstance(reply, Exception):
            raise reply
        return Response(reply)

    monkeypatch.setattr(gi.urllib.request, "urlopen", fake_urlopen)
    github = gi.GitHub("o/r", "token", sleep=waits.append)

    assert github.request("POST", "/issues", {"title": "t"}) == {"number": 9}
    assert waits == [gi.WRITE_PAUSE_SECONDS, 7]


def test_tf2_test_names_map_to_the_teamfortress2_module():
    assert gi.module_paths(ROOT, "tf2") == ["src/gamemodules/teamfortress2"]


def test_test_names_cannot_inject_markdown_or_mentions():
    name = "tests/integration_tests/test_x.py::t[a`b\n@team <b>]"

    assert gi.safe_name(name) == "tests/integration_tests/test_x.py::t[a_b__team__b_]"


def test_smoke_only_failures_count_toward_a_widespread_cause():
    results = {game: gi.GameResult(failures=[gi.Failure(f"tests/smoke_tests/run_{game}.sh", "smoke", "")])
               for game in STEAM_GAMES}

    assert gi.widespread_category(results) == "smoke"
    assert [a.key for a in gi.plan_actions(results, {}, "RUN", ROOT, max_new=15)] == ["summary"]


def test_the_real_weekly_routing_manifest_reads_as_a_full_run(tmp_path):
    from ci_game_test_routing import build_outputs_for_event

    outputs = build_outputs_for_event("schedule", "", "", repo_root=ROOT)
    manifest = tmp_path / "ci-routing.json"
    # Written exactly as scripts/ci_game_test_routing.py main() writes it.
    manifest.write_text(gi.json.dumps({"schema_version": 1, "outputs": outputs}) + "\n", encoding="utf-8")
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    write_integration(artifacts, "integration-results-standard-x", [case("warbandserver")])

    complete, reason = gi.run_is_complete(artifacts, manifest, gi.collect_results(artifacts))

    assert outputs["game_test_mode"] == "all"
    assert not complete and "expected result artifact(s) are missing" in reason


def test_a_secondary_rate_limit_without_headers_waits_a_minute(monkeypatch):
    waits = []
    replies = iter([gi.urllib.error.HTTPError("u", 403, "You have exceeded a secondary rate limit", {}, None)])

    def fake_urlopen(request, timeout):
        reply = next(replies, None)
        if reply is None:
            raise gi.urllib.error.HTTPError("u", 404, "Not Found", {}, None)
        raise reply

    monkeypatch.setattr(gi.urllib.request, "urlopen", fake_urlopen)
    github = gi.GitHub("o/r", "token", sleep=waits.append)

    try:
        github.request("GET", "/issues")
    except gi.urllib.error.HTTPError as exc:
        assert exc.code == 404
    assert waits == [60]


def selected_routing(tmp_path, integration_rows):
    """Describe the actual file/backend selections, not inferred test coverage."""
    routing = tmp_path / "selected-routing.json"
    empty = gi.json.dumps({"include": []})
    routing.write_text(gi.json.dumps({"schema_version": 1, "outputs": {
        "game_test_mode": "all",
        "has_smoke_standard_tests": "false", "has_smoke_heavy_tests": "false",
        "has_integration_standard_tests": str(bool(integration_rows)).lower(), "has_integration_heavy_tests": "false",
        "smoke_standard_matrix": empty, "smoke_heavy_matrix": empty,
        "integration_standard_matrix": gi.json.dumps({"include": integration_rows}),
        "integration_heavy_matrix": empty,
    }}), encoding="utf-8")
    return routing


def assert_no_destructive_plan(artifacts, routing, collection):
    complete, reason = gi.run_is_complete(artifacts, routing, collection)
    assert not complete, "Incomplete evidence must not authorize issue closure or summary updates"
    assert reason
    actions = gi.plan_actions(collection.results, {"warbandserver": 5, "summary": 6},
                             "RUN", ROOT, max_new=15, complete=complete)
    assert not any(action.kind == "close" or action.key == "summary" for action in actions)


def test_empty_backend_report_cannot_close_a_game_that_passed_in_another_lane(tmp_path):
    artifacts = tmp_path / "artifacts"
    write_integration(artifacts, "integration-results-standard-process", [case("warbandserver")])
    write_integration(artifacts, "integration-results-standard-docker", [])
    rows = [{"label": backend, "runtime_backend": backend,
             "files": "tests/integration_tests/test_warbandserver.py"}
            for backend in ("process", "docker")]

    routing = selected_routing(tmp_path, rows)
    assert_no_destructive_plan(artifacts, routing, gi.collect_results(artifacts, routing, recheck_manifest(tmp_path)))


def test_a_report_missing_a_selected_file_cannot_authorize_closure(tmp_path):
    artifacts = tmp_path / "artifacts"
    write_integration(artifacts, "integration-results-standard-a", [case("warbandserver")])
    rows = [{"label": "a", "files": "tests/integration_tests/test_warbandserver.py "
             "tests/integration_tests/test_mumbleserver.py"}]

    routing = selected_routing(tmp_path, rows)
    assert_no_destructive_plan(artifacts, routing, gi.collect_results(artifacts, routing, recheck_manifest(tmp_path)))


def test_valid_xml_with_missing_declared_cases_cannot_authorize_closure(tmp_path):
    artifacts = tmp_path / "artifacts"
    folder = artifacts / "integration-results-standard-a"
    folder.mkdir(parents=True)
    (folder / "results.xml").write_text(
        f'<testsuites><testsuite tests="2" failures="0" errors="0" skipped="0">'
        f'{case("warbandserver")}</testsuite></testsuites>', encoding="utf-8")
    rows = [{"label": "a", "files": "tests/integration_tests/test_warbandserver.py"}]

    routing = selected_routing(tmp_path, rows)
    assert_no_destructive_plan(artifacts, routing, gi.collect_results(artifacts, routing, recheck_manifest(tmp_path)))


def test_missing_matrix_selection_metadata_cannot_authorize_closure(tmp_path):
    artifacts = tmp_path / "artifacts"
    write_integration(artifacts, "integration-results-standard-a", [case("warbandserver")])

    routing = routing_for(tmp_path, integration_labels=["a"])
    assert_no_destructive_plan(artifacts, routing, gi.collect_results(artifacts, routing, recheck_manifest(tmp_path)))


def test_an_older_manual_replay_does_not_write_over_a_newer_scheduled_run(tmp_path, monkeypatch):
    artifacts = tmp_path / "artifacts"
    write_integration(artifacts, "integration-results-standard-a", [case("warbandserver")])
    routing = routing_for(tmp_path, integration_labels=["a"])

    class RunAwareGitHub(FakeGitHub):
        def ensure_label(self):
            self.request("POST", "/labels", {"name": gi.LABEL})

        def request(self, method, path, payload=None):
            if method == "GET" and "/actions/" in path:
                self.calls.append((method, path, payload))
                return {"workflow_runs": [{
                    "id": 200, "name": "AlphaGSM PR", "path": ".github/workflows/unittest.yaml",
                    "event": "schedule", "status": "completed", "conclusion": "success",
                    "head_branch": "master", "head_repository": {"full_name": "SectorAlpha/AlphaGSM"},
                    "created_at": "2026-12-28T04:00:00Z",
                }]}
            return super().request(method, path, payload)

    github = RunAwareGitHub({"warbandserver": 5, "summary": 6})
    monkeypatch.setattr(gi, "GitHub", lambda *_args, **_kwargs: github)
    monkeypatch.setenv("GITHUB_TOKEN", "disposable-test-token")
    monkeypatch.setenv("GITHUB_REPOSITORY", "SectorAlpha/AlphaGSM")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setenv("SOURCE_RUN_ID", "100")

    try:
        gi.main([str(artifacts), "--routing", str(routing), "--run-url",
                 "https://github.com/SectorAlpha/AlphaGSM/actions/runs/100"])
    except SystemExit as exc:
        assert exc.code != 0  # Refusing a mutating manual replay is also safe.

    assert not [call for call in github.calls if call[0] != "GET"], \
        "An older run must not create labels/issues/comments, close issues, or overwrite the summary"


def test_oversized_xml_report_is_rejected_before_parsing(tmp_path, monkeypatch):
    monkeypatch.setattr(gi, "MAX_REPORT_BYTES", 1024, raising=False)
    write_integration(tmp_path, "integration-results-standard-a", [case("warbandserver", name="x" * 2048)])

    collection = gi.collect_results(tmp_path)

    assert collection.problems, "An oversized XML report must mark the source evidence incomplete"
    assert not collection.results


def test_oversized_smoke_report_is_rejected_before_reading(tmp_path, monkeypatch):
    monkeypatch.setattr(gi, "MAX_REPORT_BYTES", 1024, raising=False)
    write_smoke(tmp_path, "smoke-results-standard-a",
                ["PASSED: tests/smoke_tests/run_warbandserver.sh"] * 100)

    collection = gi.collect_results(tmp_path)

    assert collection.problems, "The same byte budget must cover smoke text and JUnit XML"
    assert not collection.results


def test_excessive_xml_case_count_cannot_supply_partial_pass_evidence(tmp_path, monkeypatch):
    monkeypatch.setattr(gi, "MAX_REPORT_CASES", 2, raising=False)
    write_integration(tmp_path, "integration-results-standard-a",
                      [case("warbandserver", name=str(index)) for index in range(3)])

    collection = gi.collect_results(tmp_path)

    assert collection.problems, "A report exceeding the case budget must be rejected as a whole"
    assert not collection.results


def test_excessive_report_count_cannot_authorize_closure(tmp_path, monkeypatch):
    monkeypatch.setattr(gi, "MAX_REPORT_FILES", 2, raising=False)
    labels = ["a", "b", "c"]
    for label in labels:
        write_integration(tmp_path, f"integration-results-standard-{label}", [case("warbandserver")])
    rows = [{"label": label, "files": "tests/integration_tests/test_warbandserver.py"} for label in labels]

    collection = gi.collect_results(tmp_path)

    assert collection.problems, "The total number of reports must also be bounded"
    assert_no_destructive_plan(tmp_path, selected_routing(tmp_path, rows), collection)


def test_rejected_report_diagnostics_do_not_publish_raw_paths_or_control_commands(tmp_path, capsys):
    token = "ghp_" + "a" * 30
    folder = tmp_path / f"integration-results-{token}\n::error::untrusted"
    folder.mkdir()
    (folder / "results.xml").write_text("<testsuites><testsuite>", encoding="utf-8")

    collection = gi.collect_results(tmp_path)

    diagnostics = "\n".join(collection.problems) + capsys.readouterr().out
    assert collection.problems
    assert token not in diagnostics
    assert "::error::" not in diagnostics
    assert str(tmp_path) not in diagnostics


def test_game_issue_body_stays_within_the_github_body_budget():
    result = gi.GameResult(failures=[
        gi.Failure("tests/integration_tests/test_warbandserver.py::" + "x" * 200 + str(index),
                   "docker", QUERY) for index in range(1000)
    ])

    body = gi.game_issue_body("warbandserver", result, "RUN", ROOT)

    assert len(body) <= 60000
    assert gi.MARKER.format(key="warbandserver") in body
    assert "RUN" in body and "warbandserver" in body


def test_summary_body_stays_within_the_github_body_budget():
    results = {f"game_{index:05}": failing("warbandserver") for index in range(3000)}

    body = gi.summary_body(results, len(results), "RUN", {}, ROOT)

    assert len(body) <= 60000
    assert gi.MARKER.format(key=gi.SUMMARY_KEY) in body
    assert "3000" in body and "RUN" in body


def test_complete_reports_from_both_selected_backends_authorize_recovery(tmp_path):
    artifacts = tmp_path / "artifacts"
    rows = []
    for backend in ("process", "docker"):
        write_integration(artifacts, f"integration-results-standard-{backend}", [case("warbandserver")])
        rows.append({"label": backend, "runtime_backend": backend,
                     "files": "tests/integration_tests/test_warbandserver.py"})
    routing = selected_routing(tmp_path, rows)
    manifest = recheck_manifest(tmp_path)
    write_index(artifacts, gi.read_manifest(routing), routing, manifest)
    collection = gi.collect_results(artifacts, routing, manifest)
    complete, reason = gi.run_is_complete(artifacts, routing, collection)
    assert complete and not reason


def test_extra_original_xml_cannot_recover_an_open_game_issue(tmp_path):
    game = "mumbleserver"
    source = "integration-results-standard-batch-1-of-1-docker"
    write_integration(tmp_path, source, [case(game, message=QUERY)])
    (tmp_path / source / "other.xml").write_text(f"<testsuite>{case(game, message=QUERY)}</testsuite>")
    recheck = tmp_path / f"integration-recheck-results-{source}-0"
    recheck.mkdir()
    (recheck / "recheck-results.xml").write_text(f"<testsuite>{case(game)}</testsuite>")
    (recheck / "exit-code.txt").write_text("0")
    routing, manifest = recheck_metadata(tmp_path, source, game)
    collection = gi.collect_results(tmp_path, routing, manifest)

    assert_no_destructive_plan(tmp_path, routing, collection)
    assert collection.results[game].failures and collection.results[game].passed == 0


@pytest.mark.parametrize("extra", ["smoke-result", "smoke-artifact", "integration-result"])
def test_full_run_with_unselected_game_evidence_cannot_close_issues(tmp_path, extra):
    artifacts = tmp_path / "artifacts"
    cases = [case("warbandserver")]
    lines = ["PASSED: tests/smoke_tests/run_warbandserver.sh"]
    if extra == "integration-result":
        cases.append(case("mumbleserver"))
    elif extra == "smoke-result":
        lines.append("PASSED: tests/smoke_tests/run_mumbleserver.sh")
    else:
        write_smoke(artifacts, "smoke-results-standard-other", ["PASSED: tests/smoke_tests/run_mumbleserver.sh"])
    write_integration(artifacts, "integration-results-standard-a", cases)
    write_smoke(artifacts, "smoke-results-standard-s", lines)
    routing = routing_for(tmp_path, ["s"], ["a"], selections=True)

    assert_no_destructive_plan(artifacts, routing, gi.collect_results(artifacts, routing, recheck_manifest(tmp_path)))


def test_direct_pass_without_recheck_manifest_cannot_authorize_closure(tmp_path):
    artifacts = tmp_path / "artifacts"
    write_integration(artifacts, "integration-results-standard-process", [case("warbandserver")])
    routing = selected_routing(tmp_path, [{"label": "process", "runtime_backend": "process",
                                          "files": "tests/integration_tests/test_warbandserver.py"}])

    assert_no_destructive_plan(artifacts, routing, gi.collect_results(artifacts, routing))


def test_latest_scheduled_run_is_allowed_and_unknown_source_is_refused():
    class Runs:
        def request(self, method, path):
            assert method == "GET" and "event=schedule" in path and "branch=master" in path
            return {"workflow_runs": [{"id": 200}]}
    assert gi.latest_scheduled_run(Runs(), "200")
    assert not gi.latest_scheduled_run(Runs(), "100")
    assert not gi.latest_scheduled_run(Runs(), "")


def test_declared_failure_without_failure_case_cannot_authorize_recovery(tmp_path):
    artifacts = tmp_path / "artifacts"
    folder = artifacts / "integration-results-standard-a"
    folder.mkdir(parents=True)
    (folder / "results.xml").write_text(
        '<testsuites><testsuite tests="1" failures="1" errors="0" skipped="0">'
        + case("warbandserver") + '</testsuite></testsuites>', encoding="utf-8")
    rows = [{"label": "a", "files": "tests/integration_tests/test_warbandserver.py"}]
    collection = gi.collect_results(artifacts)
    assert not collection.results
    assert_no_destructive_plan(artifacts, selected_routing(tmp_path, rows), collection)


def test_duplicate_case_identities_reject_the_entire_report(tmp_path):
    write_integration(tmp_path, "integration-results-standard-a", [case("warbandserver")] * 2)
    collection = gi.collect_results(tmp_path)
    assert collection.problems and not collection.results


def test_oversized_routing_manifest_cannot_authorize_recovery(tmp_path, monkeypatch):
    artifacts = tmp_path / "artifacts"
    write_integration(artifacts, "integration-results-standard-a", [case("warbandserver")])
    collection = gi.collect_results(artifacts)
    routing = selected_routing(tmp_path, [{"label": "a", "files":
                                          "tests/integration_tests/test_warbandserver.py"}])
    monkeypatch.setattr(gi, "MAX_REPORT_BYTES", 16)
    assert_no_destructive_plan(artifacts, routing, collection)


class StoredGitHub(gi.GitHub):
    """Exercise the real issue reader and writer pipeline without any network."""
    def __init__(self, issues=()):
        super().__init__("fixture/repo", "unused", sleep=lambda _seconds: None)
        self.rows = {issue["number"]: dict(issue) for issue in issues}
        self.calls = []
        self.next_number = max(self.rows, default=100)

    def has_comment_with(self, number, text):
        return False

    def request(self, method, path, payload=None):
        self.calls.append((method, path, payload))
        if method == "GET":
            assert path.startswith("/issues?")
            return [dict(row) for row in self.rows.values() if row.get("state", "open") == "open"]
        if method == "POST" and path == "/issues":
            self.next_number += 1
            self.rows[self.next_number] = dict(payload, number=self.next_number, state="open")
            return self.rows[self.next_number]
        if method == "PATCH":
            number = int(path.rsplit("/", 1)[1])
            self.rows[number].update(payload)
            return self.rows[number]
        assert method == "POST" and path.endswith("/comments")
        return {}


def summary_row(body, number=1):
    return {"number": number, "body": body, "state": "open"}


def run_stored(github, results, run="RUN", *, complete=True, max_new=0):
    actions = gi.plan_actions(results, github.open_issues(), run, ROOT, max_new=max_new, complete=complete)
    assert gi.apply_actions(github, actions, results, run, ROOT) == 0
    return actions


def generated_summary(games):
    results = {game: failing(game) for game in games}
    return gi.summary_body(results, len(results), "PRIOR", {}, ROOT)


def assert_summary_open(github, number=1):
    assert github.rows[number]["state"] == "open", "Skips and missing history are not recovery evidence"


def test_all_skipped_complete_run_keeps_summary_open():
    actions = gi.plan_actions({"ark": gi.GameResult(skipped=2)}, {"summary": 1}, "RUN", ROOT, max_new=0)
    assert not any(a.kind == "close" and a.key == "summary" for a in actions)


def test_unrelated_pass_does_not_recover_open_skipped_game_or_summary():
    actions = gi.plan_actions({"ark": gi.GameResult(skipped=2), "mumbleserver": passing("mumbleserver")},
                             {"summary": 1, "ark": 2}, "RUN", ROOT, max_new=0)
    assert not any(a.kind == "close" for a in actions)


def test_summary_only_pending_failures_survive_every_update_until_positive_recovery():
    github = StoredGitHub()
    run_stored(github, {"warbandserver": failing("warbandserver"), "mumbleserver": failing("mumbleserver")}, "A")
    number = github.open_issues()["summary"]
    assert set(github.open_issues()) == {"summary"}  # both failures exceeded the issue cap
    run_stored(github, {"warbandserver": gi.GameResult(skipped=2), "mumbleserver": failing("mumbleserver")}, "B")
    run_stored(github, {"warbandserver": gi.GameResult(skipped=2), "mumbleserver": passing("mumbleserver")}, "C")
    assert_summary_open(github, number)
    run_stored(github, {"warbandserver": passing("warbandserver"), "ark": gi.GameResult(skipped=3)}, "D")
    assert github.rows[number]["state"] == "closed"


def test_widespread_summary_only_failures_require_recovery_of_each_game():
    github = StoredGitHub()
    run_stored(github, {game: failing(game, STEAM) for game in STEAM_GAMES}, max_new=15)
    assert set(github.open_issues()) == {"summary"}
    number = github.open_issues()["summary"]
    results = {game: passing(game) for game in STEAM_GAMES[1:]}
    results[STEAM_GAMES[0]] = gi.GameResult(skipped=2)
    run_stored(github, results, "B")
    assert_summary_open(github, number)
    run_stored(github, {STEAM_GAMES[0]: passing(STEAM_GAMES[0])}, "C")
    assert github.rows[number]["state"] == "closed"


def test_positive_recovery_and_unrelated_auth_or_byo_skips_allow_summary_close():
    github = StoredGitHub([summary_row(generated_summary(["warbandserver"])),
                           {"number": 2, "body": gi.MARKER.format(key="warbandserver")}])
    run_stored(github, {"warbandserver": passing("warbandserver"), "ark": gi.GameResult(skipped=4),
                        "rust": gi.GameResult(skipped=2)})
    assert github.rows[1]["state"] == github.rows[2]["state"] == "closed"


def test_open_game_issue_joins_prior_summary_recovery_targets():
    github = StoredGitHub([summary_row(generated_summary(["mumbleserver"])),
                           {"number": 2, "body": gi.MARKER.format(key="warbandserver")}])
    run_stored(github, {"mumbleserver": passing("mumbleserver"), "warbandserver": gi.GameResult(skipped=2)})
    assert_summary_open(github)
    run_stored(github, {"warbandserver": passing("warbandserver")}, "B")
    assert github.rows[1]["state"] == "closed"


def test_unknown_summary_history_stays_unknown_after_failure_and_pass_updates():
    github = StoredGitHub([summary_row(gi.MARKER.format(key="summary") + "\nOld body unavailable")])
    run_stored(github, {"warbandserver": failing("warbandserver")}, "A")
    run_stored(github, {"warbandserver": passing("warbandserver")}, "B")
    assert_summary_open(github)
    run_stored(github, {"mumbleserver": failing("mumbleserver")}, "C")
    run_stored(github, {"mumbleserver": passing("mumbleserver")}, "D")
    assert_summary_open(github)


def test_summary_recovery_requires_every_required_file_to_pass():
    github = StoredGitHub([summary_row(generated_summary(["warbandserver"]))])
    run_stored(github, {"warbandserver": gi.GameResult(passed=1, seen={"tests/smoke_tests/run_warbandserver.sh"})})
    assert_summary_open(github)
    run_stored(github, {"warbandserver": passing("warbandserver")}, "B")
    assert github.rows[1]["state"] == "closed"


def test_incomplete_run_preserves_summary_body_and_pending_history():
    body = generated_summary(["warbandserver"])
    github = StoredGitHub([summary_row(body)])
    run_stored(github, {"warbandserver": passing("warbandserver")}, complete=False)
    assert github.rows[1]["body"] == body
    assert_summary_open(github)


def test_oldest_summary_body_is_used_even_if_duplicate_arrives_first():
    github = StoredGitHub([summary_row(generated_summary(["mumbleserver"]), 9),
                           summary_row(generated_summary(["warbandserver"]), 1)])
    run_stored(github, {"mumbleserver": passing("mumbleserver"), "warbandserver": gi.GameResult(skipped=2)})
    assert_summary_open(github)
    run_stored(github, {"warbandserver": passing("warbandserver")}, "B")
    assert github.rows[1]["state"] == "closed"
    assert_summary_open(github, 9)


def test_invalid_recovery_history_is_never_upgraded_to_known_empty():
    marker = gi.MARKER.format(key="summary")
    metadata = '<!-- alphagsm-game-check-recovery: '
    invalid_bodies = [
        marker,
        marker + '\n' + metadata + '[["version",1],["pending",[]],["unknown",false]] -->',
        marker + '\n' + metadata + '{"version":1,"pending":["ark"],"pending":[],"unknown":false} -->',
        marker + '\n' + metadata + '{"version":true,"pending":[],"unknown":false} -->',
        marker + '\n' + metadata + '{"version":1,"pending":[],"unknown":"false"} -->',
        marker + '\n' + metadata + '{"version":1,"pending":{},"unknown":false} -->',
        marker + '\n' + metadata + '{"version":1,"pending":[],"unknown":false} -->\n' + 'x' * 60000,
        marker + '\n' + metadata + '{broken} -->',
        marker + '\n' + metadata + '{"version":99,"pending":[],"unknown":false} -->',
        marker + '\n' + metadata + '{"version":1,"pending":["ark","ark"],"unknown":false} -->',
        marker + '\n' + metadata + '{"version":1,"pending":["@unsafe"],"unknown":false} -->',
        marker + '\n' + metadata + '{"version":1,"pending":[],"unknown":false}',
        marker + '\n' + metadata + '{"version":1,"pending":[],"unknown":false} -->\n' +
        metadata + '{"version":1,"pending":[],"unknown":false} -->',
        marker + '\n' + metadata + '{"version":1,"pending":[],"unknown":false,"padding":"' + 'x' * 20000 + '"} -->',
        marker + '\nThe weekly CI run found **2 of 2** tested game servers failing.\n\n' +
        '| Game | Likely area | Failed tests | Issue |\n| --- | --- | --- | --- |\n| ark | query | 1 | #2 |',
        marker + '\nThe weekly CI run found **2 of 2** tested game servers failing.\n\n' +
        '| Game | Likely area | Failed tests | Issue |\n| --- | --- | --- | --- |\n' +
        '| ark | query | 1 | #2 |\n| ark | query | 1 | #2 |',
        marker + '\nThe weekly CI run found **1 of 1** tested game servers failing.\n\n' +
        '| Game | Likely area | Failed tests | Issue |\n| --- | --- | --- | --- |\n| broken',
    ]
    for body in invalid_bodies:
        github = StoredGitHub([summary_row(body)])
        run_stored(github, {"warbandserver": failing("warbandserver")}, "A")
        run_stored(github, {"warbandserver": passing("warbandserver"), "ark": passing("ark")}, "B")
        assert_summary_open(github)


def test_rendering_overflow_preserves_unknown_history_and_body_limit():
    games = [f"game_{index:05}_" + "x" * 100 for index in range(3000)]
    body = generated_summary(games)
    assert len(body) <= gi.MAX_BODY_CHARS
    github = StoredGitHub([summary_row(body)])
    run_stored(github, {"mumbleserver": failing("mumbleserver")}, "A")
    assert len(github.rows[1]["body"]) <= gi.MAX_BODY_CHARS
    run_stored(github, {"mumbleserver": passing("mumbleserver")}, "B")
    assert_summary_open(github)


def test_same_game_pass_and_skip_keep_game_and_summary_pending():
    game = "warbandserver"
    issues = gi.OpenIssues({game: 7, "summary": 8})
    issues.recovery = gi.RecoveryState(frozenset({game}))
    mixed = gi.GameResult(passed=1, skipped=1, seen=set(gi.test_paths(ROOT, game)))

    actions = gi.plan_actions({game: mixed}, issues, "RUN", ROOT, max_new=0)

    assert not any(action.kind == "close" for action in actions)
    summary = next(action for action in actions if action.key == "summary")
    assert summary.kind == "update" and game in summary.recovery.pending


def passing_routed_game(root, script="tests/smoke_tests/run_warbandserver.sh"):
    artifacts = root / "artifacts"
    write_integration(artifacts, "integration-results-standard-a", [case("warbandserver")])
    write_smoke(artifacts, "smoke-results-standard-s", ["PASSED: " + script])
    routing = routing_for(root, ["s"], ["a"], selections=True)
    return artifacts, routing


@pytest.mark.parametrize("lane", ["smoke_standard", "integration_standard", "smoke_heavy", "integration_heavy"])
@pytest.mark.parametrize("damage", ["missing", "contradictory"])
def test_missing_or_contradictory_selection_flag_blocks_weekly_closure(tmp_path, lane, damage):
    artifacts, routing = passing_routed_game(tmp_path)
    document = gi.json.loads(routing.read_text())
    flag = f"has_{lane}_tests"
    if damage == "missing":
        del document["outputs"][flag]
    else:
        document["outputs"][flag] = "false" if document["outputs"][flag] == "true" else "true"
    routing.write_text(gi.json.dumps(document))

    assert_no_destructive_plan(artifacts, routing, gi.collect_results(artifacts, routing, recheck_manifest(tmp_path)))


@pytest.mark.parametrize("script", [" tests/smoke_tests/run_warbandserver.sh", "tests/smoke_tests/run_warbandserver.sh "])
def test_unselected_whitespace_in_smoke_script_blocks_weekly_closure(tmp_path, script):
    artifacts, routing = passing_routed_game(tmp_path, script)

    assert_no_destructive_plan(artifacts, routing, gi.collect_results(artifacts, routing, recheck_manifest(tmp_path)))


@pytest.mark.parametrize("rechecked", [False, True])
def test_unindexed_reports_are_triage_only_even_with_complete_manifests(tmp_path, rechecked):
    game = "warbandserver"
    source = "integration-results-standard-batch-1-of-1-docker"
    write_integration(tmp_path, source, [case(game, message=QUERY if rechecked else None)])
    routing, manifest = recheck_metadata(tmp_path, source, game)
    if rechecked:
        retry = tmp_path / f"integration-recheck-results-{source}-0"
        retry.mkdir()
        (retry / "recheck-results.xml").write_text(f"<testsuite>{case(game)}</testsuite>")
        (retry / "exit-code.txt").write_text("0")
    else:
        manifest = recheck_manifest(tmp_path)

    collection = gi.collect_results(tmp_path, routing, manifest)

    result = collection.results[game]
    if rechecked:
        assert result.failures and result.passed == 0
        assert result.failures[0].message == QUERY.replace("\n", " ")
    else:
        assert result.passed == 1
    assert_no_destructive_plan(tmp_path, routing, collection)


@pytest.mark.parametrize("damage", ["runtime", "source", "original", "bytes", "duplicate"])
def test_indexed_retry_cannot_erase_original_failure_when_history_changes(tmp_path, damage):
    source = "integration-results-standard-alpha-docker"
    game = "warbandserver"
    write_integration(tmp_path, source, [case(game, message=QUERY)])
    retry = tmp_path / f"integration-recheck-results-{source}-0"
    retry.mkdir()
    (retry / "recheck-results.xml").write_text(f"<testsuite>{case(game)}</testsuite>")
    (retry / "exit-code.txt").write_text("0")
    routing, manifest = recheck_metadata(tmp_path, source, game)
    path = write_index(tmp_path, gi.read_manifest(routing), routing, manifest)
    index = gi.json.loads(path.read_text())
    doc = next(item for item in index["producers"] if item["canonical"] == retry.name)
    row = doc["executions"][0]
    if damage == "runtime":
        row["runtime"]["game_image_id"] = "sha256:" + "7" * 64
    elif damage == "source":
        row["tested_checkout_sha"] = doc["tested_checkout_sha"] = "8" * 40
    elif damage == "original":
        row["original_execution_id"] = "9" * 64
    elif damage == "bytes":
        (retry / "recheck-results.xml").write_text(f"<testsuite>{case(game)}</testsuite>\n")
    else:
        index["producers"].append(doc)
    path.write_text(gi.json.dumps(index))
    collection = gi.collect_results(tmp_path, routing, manifest)
    assert collection.results[game].failures and collection.results[game].passed == 0
    assert_no_destructive_plan(tmp_path, routing, collection)


@pytest.mark.parametrize("scenario", ["cli-only", "same-game", "missing-index", "changed-report"])
def test_weekly_unobserved_pass_is_scoped_to_its_game(tmp_path, scenario):
    game = "warbandserver"
    other = game if scenario == "same-game" else "first_run_tour"
    artifacts = tmp_path / "artifacts"
    source = "integration-results-standard-a"
    command = "test_piped_invocation_keeps_help_behavior_without_state"
    second = f'<testcase classname="tests.integration_tests.test_{other}" name="{command}"/>'
    write_integration(artifacts, source, [case(game), second])
    write_smoke(artifacts, "smoke-results-standard-s", ["PASSED: tests/smoke_tests/run_warbandserver.sh"])
    routing = routing_for(tmp_path, ["s"], ["a"], selections=True)
    payload = gi.json.loads(routing.read_text())
    outputs = payload["outputs"]
    matrix = gi.json.loads(outputs["integration_standard_matrix"])
    if other != game:
        matrix["include"][0]["files"] += " tests/integration_tests/test_first_run_tour.py"
    outputs["integration_standard_matrix"] = gi.json.dumps(matrix)
    routing.write_text(gi.json.dumps(payload))
    manifest = recheck_manifest(tmp_path)
    path = write_index(artifacts, outputs, routing, manifest)
    index = gi.json.loads(path.read_text())
    doc = next(item for item in index["producers"] if item["canonical"] == source)
    row = next(item for item in doc["executions"] if item["case"].endswith("::" + command))
    row["effective_backend"] = None
    row["runtime"] = {key: value if key == "job_image_id" else None for key, value in row["runtime"].items()}
    path.write_text(gi.json.dumps(index))
    if scenario == "missing-index":
        path.unlink()
    elif scenario == "changed-report":
        report = artifacts / source / "results.xml"
        report.write_bytes(report.read_bytes() + b"\n")

    collection = gi.collect_results(artifacts, routing, manifest)
    complete, reason = gi.run_is_complete(artifacts, routing, collection)
    issues = gi.OpenIssues({game: 7, "summary": 8})
    if other != game:
        issues[other] = 9
    issues.recovery = gi.RecoveryState(frozenset({game, other}))
    actions = gi.plan_actions(collection.results, issues, "RUN", ROOT, max_new=0, complete=complete)
    if scenario in ("missing-index", "changed-report"):
        assert not complete and collection.problems
        assert not any(action.kind in ("close", "update") for action in actions)
        return
    assert complete and not collection.problems, reason
    assert collection.results[other].passed >= 1  # Preserve the raw CLI result.
    assert any(command in entry and "unverified" in entry.lower() for entry in collection.results[other].history)
    closed = {action.key for action in actions if action.kind == "close"}
    assert closed == ({game} if other != game else set())
    update, = [action for action in actions if action.key == "summary"]
    assert update.kind == "update" and update.recovery.pending == frozenset({other})
