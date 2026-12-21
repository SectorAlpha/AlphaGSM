"""Require real TF2 acceptance through the already-built Linux x64 executable."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

REPO = Path(__file__).resolve().parents[2]
PREPARE = REPO / "scripts/prepare_tf2_binary_ci.sh"


class BinaryTf2WorkflowTests(unittest.TestCase):
    def job(self):
        workflow = yaml.load((REPO / ".github/workflows/binary.yml").read_text(encoding="utf-8"),
                             Loader=yaml.BaseLoader)
        self.assertIn("tf2-binary", workflow["jobs"], "Built-binary TF2 must be a required acceptance job")
        return workflow["jobs"]["tf2-binary"]

    @staticmethod
    def step(job, name):
        return next(item for item in job["steps"] if item.get("name") == name)

    def test_tf2_job_is_required_after_binary_acceptance(self):
        job = self.job()
        self.assertEqual(job["needs"], "binary")
        self.assertEqual(job["runs-on"], "ubuntu-22.04")
        self.assertGreaterEqual(int(job["timeout-minutes"]), 60)
        self.assertNotIn("if", job)
        self.assertNotIn("continue-on-error", job)
        self.assertFalse(any("secrets." in str(value) for value in job.values()))

    def test_tf2_downloads_only_the_current_run_linux_binary(self):
        job = self.job()
        download = next(item for item in job["steps"]
                        if item.get("uses", "").startswith("actions/download-artifact@"))
        workflow = yaml.load((REPO / ".github/workflows/binary.yml").read_text(), Loader=yaml.BaseLoader)
        producer = next(step for step in workflow["jobs"]["binary"]["steps"]
                        if step.get("uses", "").startswith("actions/upload-artifact@")
                        and step.get("with", {}).get("path") == "release-artifacts/*")
        linux_artifact = producer["with"]["name"].replace("${{ matrix.platform }}", "linux").replace(
            "${{ matrix.arch }}", "X64")
        self.assertEqual(download["with"]["name"], linux_artifact)
        self.assertEqual(download["with"]["path"], "binary-tf2-artifacts")
        for option in ("run-id", "repository", "pattern", "github-token"):
            self.assertNotIn(option, download["with"])
        checkout = next(item for item in job["steps"]
                        if item.get("uses", "").startswith("actions/checkout@"))
        self.assertEqual(checkout["with"]["persist-credentials"], "false")

    def test_tf2_runs_the_artifact_with_explicit_budgets_and_no_source_fallback(self):
        job = self.job()
        verify = self.step(job, "Verify real TF2 through the built executable")
        command = verify["run"]
        self.assertNotIn("if", verify)
        self.assertNotIn("continue-on-error", verify)
        self.assertIn('chmod +x "binary-tf2-artifacts/$ARTIFACT_NAME"', command)
        self.assertIn('python scripts/verify_tf2_binary.py "binary-tf2-artifacts/$ARTIFACT_NAME"', command)
        self.assertIn('--expected-version "$RELEASE_VERSION"', command)
        self.assertIn("--setup-timeout 1800", command)
        self.assertIn("--timeout 240", command)
        self.assertIn('--work-dir "$RUNNER_TEMP/alphagsm-binary-tf2"', command)
        all_commands = "\n".join(item.get("run", "") for item in job["steps"])
        for forbidden in ("build_binary.py", "python alphagsm", "--resources-only", "--minecraft-jar"):
            self.assertNotIn(forbidden, all_commands)

    def test_capacity_is_checked_immediately_before_the_real_game_verifier(self):
        job = self.job()
        self.assertEqual(job["env"]["ALPHAGSM_BINARY_TF2_CI"], "1")
        prepare = self.step(job, "Prepare the isolated hosted TF2 runner")
        self.assertIn("bash scripts/prepare_tf2_binary_ci.sh prepare", prepare["run"])
        verify = self.step(job, "Verify real TF2 through the built executable")["run"]
        self.assertLess(verify.index("bash scripts/prepare_tf2_binary_ci.sh check"),
                        verify.index("python scripts/verify_tf2_binary.py"))

    def test_artifacts_exclude_valve_payload_and_all_working_directories(self):
        job = self.job()
        upload = self.step(job, "Retain TF2 binary acceptance diagnostics")
        self.assertEqual(upload["if"], "always()")
        self.assertEqual(upload["with"]["path"].splitlines(), [
            "${{ runner.temp }}/alphagsm-binary-tf2/evidence/", "binary-tf2-storage.json"])
        self.assertNotIn("include-hidden-files", upload["with"])
        self.assertFalse(any(item.get("uses", "").startswith("actions/cache@") for item in job["steps"]))

    def test_all_binary_uploads_are_scoped_to_the_requested_build_version(self):
        # Manual releases run both PR validation and a release-candidate build in one run.
        workflow = yaml.load((REPO / ".github/workflows/binary.yml").read_text(), Loader=yaml.BaseLoader)
        for job in workflow["jobs"].values():
            for step in job["steps"]:
                if step.get("uses", "").startswith("actions/upload-artifact@"):
                    with self.subTest(name=step["with"]["name"]):
                        self.assertIn("${{ inputs.version }}", step["with"]["name"])

    def test_existing_pr_and_release_callers_require_the_reusable_binary_workflow(self):
        self.job()
        pr = yaml.load((REPO / ".github/workflows/unittest.yaml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        release = yaml.load((REPO / ".github/workflows/release.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        for job in (pr["jobs"]["binary-build-smoke"], release["jobs"]["build"]):
            self.assertEqual(job["uses"], "./.github/workflows/binary.yml")
            self.assertNotIn("if", job)
        self.assertIn("build", release["jobs"]["publish"]["needs"])


class BinaryTf2PreparationGuardTests(unittest.TestCase):
    def test_unapproved_contexts_fail_before_any_external_command_or_mutation(self):
        self.assertTrue(PREPARE.is_file(), "TF2 runner preparation needs a guarded implementation")
        cases = ({"GITHUB_ACTIONS": "false"}, {"RUNNER_ENVIRONMENT": "self-hosted"},
                 {"RUNNER_OS": "Windows"}, {"RUNNER_ARCH": "ARM64"},
                 {"ALPHAGSM_BINARY_TF2_CI": ""})
        with tempfile.TemporaryDirectory(prefix="alphagsm-tf2-guard-") as directory:
            root = Path(directory)
            marker = root / "external-command-called"
            command = root / "unexpected"
            command.write_text(f"#!/bin/bash\nprintf called >> '{marker}'\nexit 1\n", encoding="utf-8")
            command.chmod(0o755)
            for name in ("sudo", "uname", "realpath", "mkdir", "python3", "rm", "df"):
                (root / name).symlink_to(command)
            environment = {**os.environ, "GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted",
                           "RUNNER_OS": "Linux", "RUNNER_ARCH": "X64", "ALPHAGSM_BINARY_TF2_CI": "1",
                           "PATH": str(root)}
            environment.pop("BASH_ENV", None)
            for invalid in cases:
                with self.subTest(invalid=invalid):
                    result = subprocess.run(["/bin/bash", str(PREPARE), "prepare"],
                                            env={**environment, **invalid}, capture_output=True,
                                            text=True, timeout=5, check=False)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("hosted", result.stderr)
                    self.assertFalse(marker.exists(), "Invalid contexts must not reach even a preparation helper")

    def test_preparation_script_has_valid_bash_syntax(self):
        self.assertTrue(PREPARE.is_file(), "TF2 runner preparation needs a guarded implementation")
        subprocess.run(["/bin/bash", "-n", str(PREPARE)], check=True, timeout=5)


if __name__ == "__main__":
    unittest.main()
