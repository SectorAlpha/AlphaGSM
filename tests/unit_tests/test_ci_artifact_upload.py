"""Keep transient artifact failures recoverable without losing required evidence."""

from pathlib import Path
import re


def test_test_artifact_upload_retries_once_and_preserves_final_failure():
    action = Path('.github/actions/upload-test-artifact/action.yml')
    assert action.exists()
    text = action.read_text()
    first, retry = text.split('    - name: Retry artifact upload')
    assert text.count('uses: actions/upload-artifact@v4') == 2
    assert 'continue-on-error: true' in first
    assert "always() && steps.first.outcome == 'failure'" in retry
    assert 'continue-on-error' not in retry
    assert 'overwrite: true' not in retry
    for block in (first, retry):
        assert 'name: ${{ steps.scope.outputs.name || inputs.name }}' in block
        for field in ('path', 'if-no-files-found'):
            assert field + ': ${{ inputs.' + field + ' }}' in block


def test_smoke_results_survive_in_step_summary_before_artifact_upload():
    workflow = Path('.github/workflows/unittest.yaml').read_text()
    for job_name in ('smoke-test-standard', 'smoke-test-heavy'):
        # Job contents use four or more spaces, so split only an unindented job key.
        start = workflow.index('\n  ' + job_name + ':\n')
        next_job = workflow.find('\n  ', start + len('\n  ' + job_name + ':\n'))
        while next_job >= 0 and workflow[next_job + 3] == ' ':
            next_job = workflow.find('\n  ', next_job + 3)
        job = workflow[start:next_job if next_job >= 0 else None]
        summary = job.split('- name: Summarize smoke results', 1)[1].split('      - name:', 1)[0]
        assert 'if: always()' in summary
        assert 'GITHUB_STEP_SUMMARY' in summary
        assert 'smoke-results.txt' in summary
        assert job.index('Summarize smoke results') < job.index('Upload smoke test results')
        upload = job.split('- name: Upload smoke test results', 1)[1]
        assert 'uses: ./.github/actions/upload-test-artifact' in upload
        assert 'if-no-files-found: error' in upload


def test_explicit_cancellation_stops_rechecks_but_retains_the_required_summary():
    """Only an explicit cancellation should stop expensive queued rechecks."""
    workflow = Path('.github/workflows/unittest.yaml').read_text()
    jobs = dict(re.findall(r'^  ([\w-]+):\n(.*?)(?=^  [\w-]+:|\Z)',
                           workflow, re.MULTILINE | re.DOTALL))
    for name in ('collect-integration-rechecks', 'integration-flake-recheck'):
        condition = re.search(r'^    if: (.+)$', jobs[name], re.MULTILINE).group(1)
        assert '!cancelled()' in condition
        assert 'always()' not in condition
    assert "needs.collect-integration-rechecks.outputs.has_rechecks == 'true'" in jobs['integration-flake-recheck']
    # Individual diagnostic uploads still preserve the evidence available after failure.
    assert '    if: always()' in jobs['summarize-tests']
    assert '        if: always()' in jobs['integration-flake-recheck']


def test_cancelled_backend_job_does_not_start_docker_integration_suite():
    """A superseded process lane must not launch the expensive Docker lane."""

    workflow = Path('.github/workflows/unittest.yaml').read_text()
    backend_job = workflow.split('  backend-integration-test:', 1)[1].split(
        '\n  windows-minecraft-integration:', 1
    )[0]
    docker_step = backend_job.split(
        '- name: Backend Docker Integration Tests (active matrix cases)', 1
    )[1].split('\n      - name:', 1)[0]

    condition = re.search(r'^        if: (.+)$', docker_step, re.MULTILINE).group(1)
    assert 'always()' in condition
    assert '!cancelled()' in condition


def test_immutable_upload_reuses_one_physical_name_and_never_deletes_evidence():
    import yaml

    action = yaml.load(Path(".github/actions/upload-test-artifact/action.yml").read_text(), Loader=yaml.BaseLoader)
    assert "immutable" in action["inputs"]
    uploads = [step for step in action["runs"]["steps"] if step.get("uses", "").startswith("actions/upload-artifact@")]
    assert len(uploads) == 2
    first, retry = uploads
    assert first["with"]["name"] == retry["with"]["name"]
    assert first["with"]["path"] == retry["with"]["path"]
    assert all(step["with"].get("overwrite", "false") == "false" for step in uploads)
    assert all("delete-artifact" not in step.get("uses", "") for step in action["runs"]["steps"])


def test_results_and_metadata_opt_in_without_changing_release_payload_contracts():
    import yaml

    workflows = Path(".github/workflows")
    for filename in ("unittest.yaml", "windows-native-unit.yaml"):
        jobs = yaml.load((workflows / filename).read_text(), Loader=yaml.BaseLoader)["jobs"]
        producers = [step for job in jobs.values() for step in job.get("steps", [])
                     if step.get("uses") == "./.github/actions/upload-test-artifact"]
        assert producers
        for step in producers:
            assert step["with"].get("immutable") == "true", step["name"]
    assert "./.github/actions/upload-test-artifact" not in (workflows / "binary.yml").read_text()


def test_history_downloads_are_separate_from_raw_reports_and_keep_pattern_layout():
    import yaml

    workflows = Path(".github/workflows")
    for filename, consumers in (("unittest.yaml", ("collect-integration-rechecks", "summarize-tests")),
                                ("game-failure-issues.yml", ("report",))):
        jobs = yaml.load((workflows / filename).read_text(), Loader=yaml.BaseLoader)["jobs"]
        for key in consumers:
            job = jobs[key]
            assert job["permissions"]["actions"] == "read"
            if key != "report":
                assert "issues" not in job["permissions"]
            downloads = [step for step in job["steps"] if step.get("uses", "").startswith("actions/download-artifact@")]
            raw, = [step for step in job["steps"] if "-results-" in step.get("with", {}).get("pattern", "")]
            assert raw["uses"] == "./.github/actions/download-raw-artifacts"
            action = yaml.load(Path(raw["uses"], "action.yml").read_text(), Loader=yaml.BaseLoader)
            sdk, = [step for step in action["runs"]["steps"] if "uses" in step]
            assert sdk["uses"] == "actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333"
            assert sdk["with"]["merge-multiple"] == "false"
            assert raw["with"]["merge-multiple"] == "false"
            assert raw["with"]["path"] != "artifacts"
            metadata = [step for step in downloads if step["with"].get("pattern", "").startswith("ci-meta-")]
            assert metadata and all(step["uses"].endswith("@v8") for step in metadata)
            assert all(step["with"]["path"] != raw["with"]["path"] for step in metadata)
            assert any("ci_execution_ledger.py" in step.get("run", "") for step in job["steps"])
