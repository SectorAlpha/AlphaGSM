"""Empyrion failure evidence survives stop/teardown without publishing raw data.

All fixtures are synthetic. The real canonical lifecycle is driven only through
in-process fake CLI adapters; no server, Docker or network operation is needed.
Missing implementation is an assertion failure inside tests, never an import
failure during collection. This file is authored before the production helper.
"""

import builtins
import importlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sys
from types import ModuleType, SimpleNamespace

import pytest

from tests.helpers import REPO_ROOT


SECRET = "private-credential-never-publish"
MANIFEST_LIMIT = 16384
LOG_READ_LIMIT = 65536
LOG_SIZE_LIMIT = 16 * 1024 * 1024


def _helpers():
    path = REPO_ROOT / "tests/integration_tests/empyrion_diagnostics.py"
    assert path.is_file(), "Empyrion bounded failure-metadata reader/context is missing"
    module = importlib.import_module("tests.integration_tests.empyrion_diagnostics")
    assert callable(getattr(module, "read_empyrion_failure_metadata", None)), "Missing bounded Empyrion metadata reader"
    assert callable(getattr(module, "empyrion_failure_capture", None)), "Missing Empyrion failure-capture context"
    return module


def _install(tmp_path):
    root = tmp_path / "server"
    (root / "steamapps").mkdir(parents=True)
    (root / "DedicatedServer").mkdir()
    (root / "Logs").mkdir()
    (root / "steamapps/appmanifest_530870.acf").write_text(
        '"AppState" { "appid" "530870" "buildid" "27413867" '
        '"UserConfig" { "credential" "' + SECRET + '" } }', encoding="utf-8")
    (root / "DedicatedServer/EmpyrionDedicated.exe").write_bytes(SECRET.encode())
    (root / "Logs/alphagsm-dedicated.log").write_text(SECRET + "\n", encoding="utf-8")
    (root / "dedicated.yaml").write_text("Srv_Port: 27120\npassword: " + SECRET, encoding="utf-8")
    return root


def _safe(payload, root):
    rendered = json.dumps(payload, sort_keys=True)
    for forbidden in (SECRET, str(root), "dedicated.yaml", "EmpyrionDedicated.exe", "UserConfig",
                      "PRIVATE_ENV_VALUE", "PRIVATE_ARGV_VALUE", "raw-memory-private"):
        assert forbidden not in rendered
    return payload


def _read(root):
    return _safe(_helpers().read_empyrion_failure_metadata(root), root)


def _records(directory):
    if not directory.exists():
        return []
    paths = list(directory.iterdir())
    assert all(path.is_file() and not path.is_symlink() and path.suffix == ".json" for path in paths)
    return [json.loads(path.read_text(encoding="utf-8")) for path in paths]


def test_reader_retains_public_build_and_numeric_stat_identity(tmp_path):
    root = _install(tmp_path)
    result = _read(root)
    assert set(result) == {"schema_version", "status", "module", "game", "log"}
    assert result["schema_version"] == 1 and result["status"] == "observed"
    assert result["module"] == "empyrionserver"
    game = result["game"]
    assert set(game) == {"status", "appid", "build_id", "install", "executable"}
    assert game["status"] == "observed" and game["appid"] == 530870
    assert game["build_id"] == "27413867"
    assert set(game["install"]) == {"device", "inode"}
    assert set(game["executable"]) == {"device", "inode", "size_bytes", "mtime_ns"}
    assert all(type(value) is int and value >= 0 for field in ("install", "executable") for value in game[field].values())
    log = result["log"]
    assert log["status"] == "observed" and log["bytes_read"] == len((SECRET + "\n").encode())
    assert log["observations"] == [] and log["public_error_codes"] == []
    assert log["truncated"] is False
    assert "healthy" not in json.dumps(result), "unknown log text must not imply healthy startup"


@pytest.mark.parametrize("line,category", [
    ("Application tried to create a window, but no driver could be loaded.", "wine_display_driver_unavailable"),
    ('0024:err:module:loader_init Importing dlls for L"PRIVATE_ARGV_VALUE" failed, status c0000135', "wine_dll_import_failed"),
    ("System.DllNotFoundException: " + SECRET, "managed_missing_dll"),
    ("YamlDotNet.Core.YamlException: " + SECRET, "yaml_parse_error"),
    ("YamlDotNet.Core.SyntaxErrorException: " + SECRET, "yaml_parse_error"),
    ("YamlDotNet.Core.SemanticErrorException: " + SECRET, "yaml_parse_error"),
    ("Unhandled Exception: " + SECRET, "managed_unhandled_exception"),
    ("NullReferenceException: " + SECRET, "managed_exception_seen"),
    ("TypeInitializationException: " + SECRET, "managed_exception_seen"),
    ("System.IO.FileNotFoundException: " + SECRET, "managed_file_not_found_seen"),
    ("System.IO.DirectoryNotFoundException: " + SECRET, "managed_directory_not_found_seen"),
    ("System.BadImageFormatException: " + SECRET, "managed_bad_image_seen"),
    ("System.OutOfMemoryException: " + SECRET, "managed_out_of_memory_seen"),
    ("Fatal error: " + SECRET, "fatal_error_marker"),
    ("Initialize engine version: " + SECRET, "engine_version_banner"),
    ("Mono JIT compiler version " + SECRET, "mono_runtime_banner"),
])
def test_reader_emits_only_fixed_known_observation_categories(tmp_path, line, category):
    root = _install(tmp_path)
    (root / "Logs/alphagsm-dedicated.log").write_text(line, encoding="utf-8")
    assert _read(root)["log"]["observations"] == [category]


def test_public_codes_require_import_failure_and_explicit_allowlist(tmp_path):
    root = _install(tmp_path)
    log = root / "Logs/alphagsm-dedicated.log"
    log.write_text("\n".join([
        '0024:err:module:loader_init Importing dlls for PRIVATE_ARGV_VALUE failed, status c0000135',
        '0024:err:module:LdrInitializeThunk Importing dlls for PRIVATE_ARGV_VALUE failed, status c000007b',
        '0024:err:module:loader_init Importing dlls for PRIVATE_ARGV_VALUE failed, status c0000142',
        '0024:err:module:loader_init Importing dlls for PRIVATE_ARGV_VALUE failed, status deadbeef',
        'unrelated status 0xc0000005 ' + SECRET,
    ]), encoding="utf-8")
    result = _read(root)["log"]
    assert result["observations"] == ["wine_dll_import_failed"]
    assert result["public_error_codes"] == ["0xc000007b", "0xc0000135", "0xc0000142"]


@pytest.mark.parametrize("damage", ["missing-manifest", "missing-executable", "malformed-manifest", "wrong-app", "nested-only", "duplicate", "oversized-manifest"])
def test_unavailable_game_identity_does_not_discard_native_log(tmp_path, damage):
    root = _install(tmp_path)
    manifest = root / "steamapps/appmanifest_530870.acf"
    if damage == "missing-manifest":
        manifest.unlink()
    elif damage == "missing-executable":
        (root / "DedicatedServer/EmpyrionDedicated.exe").unlink()
    elif damage == "malformed-manifest":
        manifest.write_text(SECRET, encoding="utf-8")
    elif damage == "wrong-app":
        manifest.write_text('"AppState" { "appid" "1" "buildid" "27413867" }', encoding="utf-8")
    elif damage == "nested-only":
        manifest.write_text('"AppState" { "UserConfig" { "appid" "530870" "buildid" "27413867" } }', encoding="utf-8")
    elif damage == "duplicate":
        manifest.write_text('"AppState" { "appid" "530870" "appid" "530870" "buildid" "27413867" }', encoding="utf-8")
    else:
        manifest.write_bytes(b"x" * (MANIFEST_LIMIT + 1))
    (root / "Logs/alphagsm-dedicated.log").write_text("System.IO.FileNotFoundException: " + SECRET, encoding="utf-8")
    result = _read(root)
    assert result["status"] == "observed"
    assert result["game"]["status"] == "unavailable"
    assert set(result["game"]) == {"status", "reason"}
    assert result["game"]["reason"] in {"manifest_unavailable", "executable_unavailable", "invalid_manifest", "file_limit"}
    assert result["log"]["observations"] == ["managed_file_not_found_seen"]


def test_manifest_cannot_take_public_identity_from_trailing_or_unbounded_content(tmp_path):
    root = _install(tmp_path)
    manifest = root / "steamapps/appmanifest_530870.acf"
    for content in (
        '"AppState" { "appid" "530870" "buildid" "27413867" } trailing',
        '"AppState" { "appid" "530870" "buildid" "' + SECRET + '" }',
        '"AppState" { "appid" "530870" "buildid" "' + "9" * 21 + '" }',
        '"AppState" {' + '"nested" {' * 30 + '"appid" "530870" "buildid" "1"' + '}' * 31,
    ):
        manifest.write_text(content, encoding="utf-8")
        assert _read(root)["game"]["status"] == "unavailable"


def test_fixed_log_tail_and_file_limits(tmp_path):
    root = _install(tmp_path)
    log = root / "Logs/alphagsm-dedicated.log"
    log.write_bytes(b"NullReferenceException: outside-bounded-tail\n" + b"x" * LOG_READ_LIMIT)
    result = _read(root)["log"]
    assert result["bytes_read"] == LOG_READ_LIMIT and result["truncated"] is True
    assert result["observations"] == []
    with log.open("wb") as handle:
        handle.truncate(LOG_SIZE_LIMIT + 1)
    result = _read(root)
    assert result["status"] == "refused" or result["log"]["status"] == "unavailable"
    assert SECRET not in json.dumps(result)


def test_absent_fixed_log_is_unknown_and_other_logs_are_not_searched(tmp_path):
    root = _install(tmp_path)
    (root / "Logs/alphagsm-dedicated.log").unlink()
    (root / "Logs/private-other.log").write_text("System.OutOfMemoryException: " + SECRET, encoding="utf-8")
    result = _read(root)
    assert result["log"]["status"] == "unavailable"
    assert result["log"]["observations"] == []


def test_configs_executables_and_crash_files_are_never_opened(tmp_path, monkeypatch):
    helper = _helpers()
    root = _install(tmp_path)
    (root / "core.1").write_text("raw-memory-private", encoding="utf-8")
    original_os_open, original_builtin_open, original_path_open = os.open, builtins.open, Path.open
    forbidden = {"dedicated.yaml", "EmpyrionDedicated.exe", "core.1"}

    def guard(value):
        if isinstance(value, (str, bytes, os.PathLike)):
            assert Path(os.fsdecode(value)).name not in forbidden, "diagnostics opened private/stat-only input"

    def os_open(value, *args, **kwargs):
        guard(value)
        return original_os_open(value, *args, **kwargs)

    def builtin_open(value, *args, **kwargs):
        guard(value)
        return original_builtin_open(value, *args, **kwargs)

    def path_open(value, *args, **kwargs):
        guard(value)
        return original_path_open(value, *args, **kwargs)

    monkeypatch.setattr(os, "open", os_open)
    monkeypatch.setattr(builtins, "open", builtin_open)
    monkeypatch.setattr(Path, "open", path_open)
    result = _safe(helper.read_empyrion_failure_metadata(root), root)
    assert result["status"] == "observed"


@pytest.mark.parametrize("entry", ["steamapps", "DedicatedServer", "Logs", "steamapps/appmanifest_530870.acf",
                                  "DedicatedServer/EmpyrionDedicated.exe", "Logs/alphagsm-dedicated.log"])
def test_symlink_entry_is_refused(tmp_path, entry):
    root = _install(tmp_path)
    target = root / entry
    outside = tmp_path / "outside-private"
    if target.is_dir():
        target.rename(outside)
        target.symlink_to(outside, target_is_directory=True)
    else:
        target.rename(outside)
        target.symlink_to(outside)
    assert _read(root)["status"] == "refused"


def test_symlink_install_root_or_ancestor_is_refused(tmp_path):
    root = _install(tmp_path)
    alias = tmp_path / "private-alias"
    alias.symlink_to(tmp_path, target_is_directory=True)
    assert _read(alias / "server")["status"] == "refused"
    direct = tmp_path / "server-alias"
    direct.symlink_to(root, target_is_directory=True)
    assert _read(direct)["status"] == "refused"


@pytest.mark.parametrize("entry", ["steamapps/appmanifest_530870.acf", "DedicatedServer/EmpyrionDedicated.exe", "Logs/alphagsm-dedicated.log"])
@pytest.mark.parametrize("kind", ["fifo", "directory", "hardlink"])
def test_nonregular_and_hardlinked_inputs_are_refused(tmp_path, entry, kind):
    root = _install(tmp_path)
    target = root / entry
    if kind == "hardlink":
        os.link(target, tmp_path / "linked-private")
    else:
        target.unlink()
        if kind == "fifo":
            os.mkfifo(target)
        else:
            target.mkdir()
    assert _read(root)["status"] == "refused"


@pytest.mark.parametrize("enabled,failed", [(False, False), (False, True), (True, False), (True, True)])
def test_capture_is_opt_in_and_failures_only(tmp_path, enabled, failed, capsys):
    helper = _helpers()
    root = _install(tmp_path)
    destination = tmp_path / "diagnostics"
    env = {"PRIVATE_ENV_VALUE": SECRET}
    if enabled:
        env["ALPHAGSM_DIAGNOSTICS_DIR"] = str(destination)
    original = AssertionError(SECRET)
    try:
        with helper.empyrion_failure_capture(env, root):
            if failed:
                raise original
    except AssertionError as caught:
        assert caught is original
    records = _records(destination)
    assert len(records) == int(enabled and failed)
    for record in records:
        _safe(record, root)
        assert record["module"] == "empyrionserver"
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


@pytest.mark.parametrize("exception_type", [RuntimeError, AssertionError, pytest.fail.Exception])
def test_original_failure_identity_survives_successful_capture(tmp_path, exception_type):
    helper = _helpers()
    root = _install(tmp_path)
    destination = tmp_path / "diagnostics"
    original = exception_type(SECRET)
    with pytest.raises(exception_type) as caught:
        with helper.empyrion_failure_capture({"ALPHAGSM_DIAGNOSTICS_DIR": str(destination)}, root):
            raise original
    assert caught.value is original
    assert len(_records(destination)) == 1


@pytest.mark.parametrize("exception_type", [KeyboardInterrupt, SystemExit, GeneratorExit, pytest.skip.Exception])
def test_interrupts_and_skips_do_not_trigger_failure_capture(tmp_path, exception_type, monkeypatch):
    helper = _helpers()
    root = _install(tmp_path)
    calls = []
    monkeypatch.setattr(helper, "read_empyrion_failure_metadata", lambda *_args: calls.append("read"))
    destination = tmp_path / "diagnostics"
    original = exception_type(SECRET)
    with pytest.raises(exception_type) as caught:
        with helper.empyrion_failure_capture({"ALPHAGSM_DIAGNOSTICS_DIR": str(destination)}, root):
            raise original
    assert caught.value is original and calls == [] and _records(destination) == []


def test_opted_out_capture_does_not_read_any_metadata(tmp_path, monkeypatch):
    helper = _helpers()
    root = _install(tmp_path)
    calls = []
    monkeypatch.setattr(helper, "read_empyrion_failure_metadata", lambda *_args: calls.append("read"))
    original = AssertionError(SECRET)
    with pytest.raises(AssertionError) as caught:
        with helper.empyrion_failure_capture({}, root):
            raise original
    assert caught.value is original and calls == []


@pytest.mark.parametrize("damage", ["destination-file", "destination-symlink", "reader-error"])
def test_recording_failure_preserves_original_exception_and_prints_nothing(tmp_path, monkeypatch, damage, capsys):
    helper = _helpers()
    root = _install(tmp_path)
    destination = tmp_path / "diagnostics"
    if damage == "destination-file":
        destination.write_text(SECRET, encoding="utf-8")
    elif damage == "destination-symlink":
        outside = tmp_path / "outside-diagnostics"
        outside.mkdir()
        destination.symlink_to(outside, target_is_directory=True)
    else:
        def fail(_root):
            raise OSError(SECRET)
        monkeypatch.setattr(helper, "read_empyrion_failure_metadata", fail)
    original = AssertionError(SECRET)
    with pytest.raises(AssertionError) as caught:
        with helper.empyrion_failure_capture({"ALPHAGSM_DIAGNOSTICS_DIR": str(destination)}, root):
            raise original
    assert caught.value is original
    if damage == "destination-symlink":
        assert list(outside.iterdir()) == []
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


def test_missing_safe_filesystem_primitives_fail_closed_and_preserve_failure(tmp_path, monkeypatch, capsys):
    _helpers()
    root = _install(tmp_path)
    destination = tmp_path / "diagnostics"
    monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)
    monkeypatch.setattr(os, "supports_dir_fd", set())
    # Import afresh under absent Windows-style capabilities: no import-time
    # flag access and no zero-valued no-follow fallback are safe alternatives.
    path = REPO_ROOT / "tests/integration_tests/empyrion_diagnostics.py"
    spec = importlib.util.spec_from_file_location("empyrion_unsupported_platform_fixture", path)
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    opens = []

    def reject_unsafe_open(*_args, **_kwargs):
        opens.append("unsafe-open")
        raise AssertionError("unsupported reader attempted unsafe filesystem fallback")

    monkeypatch.setattr(os, "open", reject_unsafe_open)
    result = _safe(helper.read_empyrion_failure_metadata(root), root)
    assert result["status"] == "unavailable" and result["reason"] == "unsupported_platform"
    assert opens == []
    original = AssertionError(SECRET)
    with pytest.raises(AssertionError) as caught:
        with helper.empyrion_failure_capture({"ALPHAGSM_DIAGNOSTICS_DIR": str(destination)}, root):
            raise original
    assert caught.value is original
    assert opens == [], "unsupported diagnostic capture must not weaken path safety"
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


def _canonical_lifecycle(monkeypatch, root, destination, failure_stage, original, events):
    """Load the actual canonical test with fake adapters, retaining its body."""
    helper = _helpers()
    fake = ModuleType("conftest")
    port = 27120
    env = {"ALPHAGSM_DIAGNOSTICS_DIR": str(destination), "PRIVATE_ENV_VALUE": SECRET}
    for name in ("require_integration_opt_in", "require_steamcmd_opt_in", "require_command",
                 "require_command_for_runtime", "require_proton", "write_config", "skip_for_known_steamcmd_issue"):
        setattr(fake, name, lambda *_args, **_kwargs: None)
    fake.default_runtime_backend = lambda: "docker"
    fake.effective_runtime_backend = lambda *_args, **_kwargs: "docker"
    fake.resolve_runtime_image = lambda *_args: "synthetic-image-never-launched"
    fake.pick_free_tcp_port = lambda: port
    fake.alphagsm_env = lambda *_args: env
    fake.log_command_result = lambda *_args, **_kwargs: None
    fake.wait_for_tcp_closed = lambda *_args: events.append("closed")

    def setup(_env, _name, selected_port, install):
        assert install == root and selected_port == port
        return SimpleNamespace(returncode=0), port

    def command(_env, _name, operation, *arguments):
        events.append(operation)
        if operation == failure_stage:
            raise original
        if operation == "info" and arguments == ("--json",):
            stdout = json.dumps({"protocol": "tcp", "port": port + 3})
        else:
            stdout = f"Server port is open (TCP ping on port {port + 3}"
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    def readiness(*_args):
        events.append("readiness")
        if failure_stage == "readiness":
            raise original
        return {"protocol": "tcp", "port": port + 3}

    def stop(_env, _name, operation):
        assert operation == "stop"
        events.append("stop")
        assert len(_records(destination)) == int(failure_stage is not None), (
            "capture failed lifecycle evidence before stop; successful lifecycle must capture nothing")
        (root / "Logs/alphagsm-dedicated.log").unlink()
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    reader = helper.read_empyrion_failure_metadata

    def observe_reader(install):
        events.append("capture")
        assert (root / "Logs/alphagsm-dedicated.log").is_file(), "capture ran after native evidence loss"
        return reader(install)

    monkeypatch.setattr(helper, "read_empyrion_failure_metadata", observe_reader)
    fake.run_setup_with_port_retry = setup
    fake.run_and_assert_ok = command
    fake.run_alphagsm = stop
    fake.wait_for_info_protocol = readiness
    monkeypatch.setitem(sys.modules, "conftest", fake)
    game = ModuleType("gamemodules.empyrionserver")
    game.steam_app_id = 530870
    monkeypatch.setitem(sys.modules, "gamemodules.empyrionserver", game)
    path = REPO_ROOT / "tests/integration_tests/test_empyrionserver.py"
    spec = importlib.util.spec_from_file_location("empyrion_canonical_failure_wiring_fixture", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.test_empyrionserver_lifecycle


@pytest.mark.parametrize("failure_stage", ["start", "readiness", "query"])
def test_actual_canonical_lifecycle_captures_before_stop_and_temp_cleanup(tmp_path, monkeypatch, failure_stage):
    _helpers()
    root = _install(tmp_path)
    destination = tmp_path / "diagnostics"
    original = AssertionError(SECRET)
    events = []
    lifecycle = _canonical_lifecycle(monkeypatch, root, destination, failure_stage, original, events)
    try:
        with pytest.raises(AssertionError) as caught:
            lifecycle(tmp_path)
        assert caught.value is original, "diagnostics must preserve the actual canonical failure"
    finally:
        events.append("cleanup")
        assert len(_records(destination)) == 1, "fixture cleanup would erase missing evidence"
        shutil.rmtree(root)
    assert events.count("capture") == 1
    assert events.index("capture") < events.index("cleanup")
    if failure_stage == "start":
        assert "stop" not in events, "preserve existing start-failure cleanup behavior"
    else:
        assert events.index("capture") < events.index("stop") < events.index("cleanup")
    record, = _records(destination)
    assert record["game"]["build_id"] == "27413867"
    assert record["log"]["status"] == "observed"
    _safe(record, root)


def test_actual_canonical_success_does_not_capture_failure_metadata(tmp_path, monkeypatch):
    _helpers()
    root = _install(tmp_path)
    destination = tmp_path / "diagnostics"
    events = []
    lifecycle = _canonical_lifecycle(monkeypatch, root, destination, None, None, events)
    lifecycle(tmp_path)
    assert "capture" not in events
    assert _records(destination) == []
    assert events.count("start") == events.count("readiness") == events.count("query") == 1
    assert events.count("info") == 2, "execute canonical text and JSON info assertions"
    assert events[-2:] == ["stop", "closed"], "preserve canonical shutdown verification"
