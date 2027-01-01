"""SS14 smoke jobs need a real .NET 10 runtime without distro-repository prompts."""

from pathlib import Path
import unittest

import yaml


class Ss14DotnetCiTests(unittest.TestCase):
    def jobs_with_ss14(self):
        workflow = yaml.load((Path(__file__).resolve().parents[2] / ".github/workflows/unittest.yaml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        found = []
        for name, job in workflow["jobs"].items():
            for step in job.get("steps", []):
                if step.get("name") == "Install .NET 10 runtime for SS14 smoke coverage":
                    found.append((name, job, step))
        self.assertEqual({name for name, _job, _step in found},
                         {"smoke-test-standard", "smoke-test-heavy", "smoke-flake-recheck"})
        self.assertEqual(len(found), 3, "Both smoke matrices and their fresh recheck must prepare the SS14 runtime")
        return found

    def test_ss14_uses_official_setup_action_for_ga_dotnet10(self):
        for name, _job, step in self.jobs_with_ss14():
            with self.subTest(job=name):
                self.assertEqual(step.get("uses"), "actions/setup-dotnet@v6")
                self.assertEqual(step["with"]["dotnet-version"], "10.0.x")
                self.assertEqual(step["with"]["dotnet-quality"], "ga")
                self.assertEqual(step["env"]["DOTNET_INSTALL_DIR"], "${{ runner.temp }}/alphagsm-dotnet10")
                self.assertNotIn("run", step)
                self.assertNotIn("continue-on-error", step)

    def test_runtime_is_verified_before_smoke_tests_under_the_same_condition(self):
        for name, job, install in self.jobs_with_ss14():
            with self.subTest(job=name):
                verify = next(step for step in job["steps"] if step.get("name") == "Verify .NET 10 runtime for SS14")
                self.assertEqual(verify["if"], install["if"])
                self.assertIn("dotnet --list-runtimes", verify["run"])
                self.assertIn(r"^Microsoft\.NETCore\.App 10\.0\.", verify["run"])
                self.assertNotIn("continue-on-error", verify)
                if name == "smoke-flake-recheck":
                    smoke_index = next(index for index, step in enumerate(job["steps"])
                                       if step.get("name") == "Recheck failed smoke script on a fresh runner")
                else:
                    smoke_index = next(index for index, step in enumerate(job["steps"]) if step.get("name") == "AlphaGSM Smoke Tests")
                self.assertLess(job["steps"].index(install), job["steps"].index(verify))
                self.assertLess(job["steps"].index(verify), smoke_index)

    def test_dotnet_prerequisites_remain_conditional_to_ss14_only(self):
        for name, _job, step in self.jobs_with_ss14():
            with self.subTest(job=name):
                if name == "smoke-flake-recheck":
                    self.assertEqual(step["if"], "contains(matrix.script, 'tests/smoke_tests/run_ss14server.sh')")
                else:
                    self.assertEqual(step["if"], "contains(matrix.scripts, 'tests/smoke_tests/run_ss14server.sh')")


if __name__ == "__main__":
    unittest.main()
