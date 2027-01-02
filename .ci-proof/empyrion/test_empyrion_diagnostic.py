"""Synthetic only: no project imports, network, Docker or game execution."""
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest

import empyrion_diagnostic as diagnostic


class CollectorTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.work = Path(self.temporary.name)
        self.parent = self.work / "pytest-integration"
        self.server = self.parent / "test_empyrionserver_lifecycle-fixture" / "server"
        (self.server / "steamapps").mkdir(parents=True)
        (self.server / "DedicatedServer").mkdir()
        (self.server / "Logs").mkdir()
        (self.server / "DedicatedServer/EmpyrionDedicated.exe").write_bytes(b"synthetic-executable-never-open")
        self.manifest = self.server / "steamapps/appmanifest_530870.acf"
        self.manifest.write_text('"AppState" { "appid" "530870" "buildid" "123456" "UserConfig" { "secret" "never-output-credential" } }')
        self.log = self.server / "Logs/alphagsm-dedicated.log"
        self.log.write_text("never-output-credential\n")
        (self.server / "dedicated.yaml").write_text("password: never-output-credential\n")

    def collect(self):
        result = diagnostic.collect(str(self.work))
        rendered = json.dumps(result)
        self.assertNotIn("never-output", rendered)
        self.assertNotIn(str(self.work), rendered)
        self.assertNotIn("synthetic-executable", rendered)
        return result

    def test_public_build_and_stat_only_identity(self):
        result = self.collect()
        self.assertEqual(result["status"], "observed")
        self.assertEqual(result["game"]["status"], "observed")
        self.assertEqual(result["game"]["appid"], 530870)
        self.assertEqual(result["game"]["build_id"], "123456")
        self.assertGreater(result["game"]["executable"]["size_bytes"], 0)
        self.assertEqual(result["log"]["observations"], [])
        self.assertEqual(result["launcher"], {"policy": "unavailable", "display": "unavailable", "actual": "unavailable"})

    def test_categories_discard_all_surrounding_text(self):
        self.log.write_text("\n".join([
            "never-output-credential Application tried to create a window, but no driver could be loaded.",
            '0024:err:module:loader_init Importing dlls for L"never-output-path" failed, status c0000135',
            "System.DllNotFoundException: never-output-private-name",
            "YamlDotNet.Core.SyntaxErrorException: never-output-config-value",
            "Unhandled Exception: never-output-exception-body",
            "NullReferenceException: never-output-stack-frame",
        ]))
        result = self.collect()
        self.assertEqual(set(result["log"]["observations"]), {
            "wine_display_driver_unavailable", "wine_dll_import_failed", "managed_missing_dll",
            "yaml_parse_error", "managed_unhandled_exception", "managed_exception_seen"})
        self.assertEqual(result["log"]["public_error_codes"], ["0xc0000135"])

    def test_unknown_text_and_error_numbers_are_not_copied(self):
        self.log.write_text('password never-output-credential deadbeef\n0024:err:module:loader_init Importing dlls for X failed, status deadbeef\nmyNullReferenceException: ignored\n')
        result = self.collect()
        self.assertEqual(result["log"]["public_error_codes"], [])
        self.assertEqual(result["log"]["observations"], ["wine_dll_import_failed"])

    def test_known_exception_and_boot_markers_emit_only_fixed_observations(self):
        self.log.write_text("\n".join([
            "System.IO.FileNotFoundException: never-output-private-file",
            "System.IO.DirectoryNotFoundException: never-output-private-directory",
            "System.BadImageFormatException: never-output-private-module",
            "System.OutOfMemoryException: never-output-private-message",
            "Fatal error: never-output-private-message",
            "Initialize engine version: never-output-private-version",
            "Mono JIT compiler version never-output-private-version",
        ]))
        self.assertEqual(set(self.collect()["log"]["observations"]), {
            "managed_file_not_found_seen", "managed_directory_not_found_seen",
            "managed_bad_image_seen", "managed_out_of_memory_seen", "fatal_error_marker",
            "engine_version_banner", "mono_runtime_banner"})

    def test_dedicated_config_is_never_opened_even_when_fifo(self):
        config = self.server / "dedicated.yaml"
        config.unlink()
        os.mkfifo(config)
        self.assertEqual(self.collect()["status"], "observed")

    def test_config_error_tokens_do_not_contaminate_log_observations(self):
        (self.server / "dedicated.yaml").write_text("YamlDotNet.Core.YamlException: never-output-credential\n")
        self.assertEqual(self.collect()["log"]["observations"], [])

    def test_ambiguous_roots_are_refused(self):
        (self.parent / "test_empyrionserver_lifecycle-second" / "server").mkdir(parents=True)
        self.assertEqual(self.collect()["reason"], "ambiguous_test_root")

    def test_matching_symlink_root_is_refused(self):
        (self.parent / "test_empyrionserver_lifecycle-second").symlink_to(self.server.parent, target_is_directory=True)
        self.assertEqual(self.collect()["status"], "refused")

    def test_symlink_workroot_component_is_refused(self):
        link = self.work / "alias"
        link.symlink_to(self.work, target_is_directory=True)
        self.assertEqual(diagnostic.collect(str(link))["reason"], "unsafe_filesystem")

    def test_symlink_intermediate_log_directory_is_refused(self):
        self.log.unlink()
        (self.server / "Logs").rmdir()
        (self.server / "Logs").symlink_to(self.server / "steamapps", target_is_directory=True)
        self.assertEqual(self.collect()["reason"], "unsafe_filesystem")

    def test_fifo_log_is_refused_without_opening(self):
        self.log.unlink()
        os.mkfifo(self.log)
        self.assertEqual(self.collect()["reason"], "unsafe_filesystem")

    def test_hardlinked_log_is_refused(self):
        os.link(self.log, self.server / "duplicate")
        self.assertEqual(self.collect()["reason"], "unsafe_filesystem")

    def test_symlink_manifest_and_executable_are_refused(self):
        for target in (self.manifest, self.server / "DedicatedServer/EmpyrionDedicated.exe"):
            with self.subTest(filename=target.name):
                original = target.read_bytes()
                target.unlink()
                target.symlink_to(self.server / "dedicated.yaml")
                self.assertEqual(self.collect()["reason"], "unsafe_filesystem")
                target.unlink()
                target.write_bytes(original)

    def test_fifo_manifest_is_refused_without_opening(self):
        self.manifest.unlink()
        os.mkfifo(self.manifest)
        self.assertEqual(self.collect()["reason"], "unsafe_filesystem")

    def test_manifest_wrong_app_duplicate_nested_and_malformed_rejected(self):
        bad = [
            '"AppState" { "appid" "1" "buildid" "123" }',
            '"AppState" { "appid" "530870" "appid" "530870" "buildid" "123" }',
            '"AppState" { "UserConfig" { "appid" "530870" "buildid" "123" } }',
            '"AppState" { "appid" "530870" "buildid" "123" } trailing',
            '"AppState" { "appid" "530870" "buildid" "never-output-credential" }',
        ]
        for value in bad:
            with self.subTest(value=value):
                self.manifest.write_text(value)
                self.assertEqual(self.collect()["game"], {"status": "unavailable", "reason": "invalid_manifest"})

    def test_manifest_limit_and_log_tail_are_bounded(self):
        self.manifest.write_bytes(b"x" * (diagnostic.MANIFEST_LIMIT + 1))
        self.assertEqual(self.collect()["game"], {"status": "unavailable", "reason": "file_limit"})
        self.manifest.write_text('"AppState" { "appid" "530870" "buildid" "123" }')
        self.log.write_bytes(b"NullReferenceException: ignored-prefix\n" + b"x" * (diagnostic.LOG_READ_LIMIT + 1))
        result = self.collect()
        self.assertEqual(result["log"]["observations"], [])
        self.assertEqual(result["log"]["bytes_read"], diagnostic.LOG_READ_LIMIT)
        self.assertTrue(result["log"]["truncated"])

    def test_oversized_log_and_directory_scan_refused(self):
        with self.log.open("wb") as handle:
            handle.truncate(diagnostic.LOG_SIZE_LIMIT + 1)
        self.assertEqual(self.collect()["reason"], "file_limit")
        self.log.write_bytes(b"")
        for number in range(diagnostic.ENTRY_LIMIT):
            (self.parent / str(number)).touch()
        self.assertEqual(self.collect()["reason"], "directory_limit")

    def test_missing_log_is_unknown_not_clean(self):
        self.log.unlink()
        result = self.collect()
        self.assertEqual(result["log"]["status"], "unavailable")
        self.assertEqual(result["log"]["observations"], [])

    def test_missing_manifest_preserves_native_log_observations(self):
        self.manifest.unlink()
        self.log.write_text("System.IO.FileNotFoundException: never-output-credential")
        result = self.collect()
        self.assertEqual(result["status"], "observed")
        self.assertEqual(result["game"], {"status": "unavailable", "reason": "manifest_unavailable"})
        self.assertEqual(result["log"]["observations"], ["managed_file_not_found_seen"])

    def test_missing_executable_preserves_native_log_observations(self):
        (self.server / "DedicatedServer/EmpyrionDedicated.exe").unlink()
        self.log.write_text("System.BadImageFormatException: never-output-credential")
        result = self.collect()
        self.assertEqual(result["game"], {"status": "unavailable", "reason": "executable_unavailable"})
        self.assertEqual(result["log"]["observations"], ["managed_bad_image_seen"])

    def test_invalid_manifest_preserves_native_log_observations(self):
        self.manifest.write_text("never-output-malformed-manifest")
        self.log.write_text("System.OutOfMemoryException: never-output-credential")
        result = self.collect()
        self.assertEqual(result["game"], {"status": "unavailable", "reason": "invalid_manifest"})
        self.assertEqual(result["log"]["observations"], ["managed_out_of_memory_seen"])

    def test_docker_policy_requires_explicit_verified_input_and_rejects_duplicates(self):
        values = ["PRIVATE_TOKEN=never-output-credential", "ALPHAGSM_PREFER_PROTON=0", "ALPHAGSM_XVFB=0"]
        result = diagnostic.classify_docker_env(values)
        self.assertEqual(result, {"policy": "wine_auto", "display": "headless", "actual": "unavailable"})
        self.assertNotIn("never-output", json.dumps(result))
        self.assertEqual(diagnostic.classify_docker_env(values + ["ALPHAGSM_XVFB=1"])["display"], "unavailable")
        self.assertEqual(diagnostic.classify_docker_env(["ALPHAGSM_PREFER_PROTON=never-output-credential"])["policy"], "unavailable")
        self.assertEqual(diagnostic.classify_docker_env(["ALPHAGSM_PREFER_PROTON=1", "ALPHAGSM_XVFB=1"]),
                         {"policy": "proton_preferred", "display": "xvfb", "actual": "unavailable"})

    def test_cli_errors_have_fixed_schema_and_no_argument_echo(self):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            code = diagnostic.main(["--unknown-never-output-credential"])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(output.getvalue()), {"schema_version": 1, "status": "refused", "reason": "invalid_arguments"})
        self.assertEqual(errors.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
