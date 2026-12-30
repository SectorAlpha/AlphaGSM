"""Keep game CI on the declared Ubuntu image instead of a moving Docker host."""
from pathlib import Path
import unittest

import yaml


class CiRunnerBaselineTests(unittest.TestCase):
    @staticmethod
    def jobs():
        return yaml.load(Path(".github/workflows/unittest.yaml").read_text(encoding="utf-8"),
                         Loader=yaml.BaseLoader)["jobs"]

    def test_every_linux_selection_uses_the_supported_ubuntu_baseline(self):
        selections = {name: job["runs-on"] for name, job in self.jobs().items()
                      if "ubuntu" in str(job.get("runs-on", ""))}
        self.assertTrue(selections, "The Linux CI selections must remain present")
        for name, runner in selections.items():
            with self.subTest(job=name):
                self.assertNotIn("ubuntu-latest", runner)
                self.assertIn("ubuntu-24.04", runner)

    def test_explicit_heavy_runner_overrides_and_recheck_routing_are_preserved(self):
        jobs = self.jobs()
        for name in ("smoke-test-heavy", "integration-test-heavy", "integration-flake-recheck"):
            with self.subTest(job=name):
                runner = jobs[name]["runs-on"]
                self.assertIn("vars.ALPHAGSM_HEAVY_RUNNER_LABELS_JSON", runner)
                self.assertIn("'[\"ubuntu-24.04\"]'", runner)
        self.assertIn("matrix.runner_class == 'heavy'", jobs["integration-flake-recheck"]["runs-on"])

    def test_windows_and_macos_selections_are_unchanged(self):
        jobs = self.jobs()
        self.assertEqual(jobs["windows-minecraft-integration"]["runs-on"], "windows-latest")
        self.assertEqual(jobs["macos-minecraft-integration"]["runs-on"], "macos-latest")


if __name__ == "__main__":
    unittest.main()
