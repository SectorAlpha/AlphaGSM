"""Symbol categories and identity checks for the disposable native stack probe."""
import importlib.util
from pathlib import Path
import os

import pytest

PATH = Path(__file__).resolve().parents[1] / "smoke_tests" / "frozenflame_stack_probe.py"


def load_probe():
    spec = importlib.util.spec_from_file_location("stack_probe", PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("symbol,category", [
    ("FEngineLoop::Tick()", "engine-tick"),
    ("UWorld::Tick(ELevelTick, float)", "world-tick"),
    ("FEngineLoop::Init()", "engine-init"),
    ("FEngineLoop::UpdateTimeAndHandleMaxTickRate()", "tick-rate"),
    ("clock_nanosleep", "timer-wait"),
    ("SteamGameServer_RunCallbacks", "steam-callback"),
    ("LoadPackageInternal", "package-loading"),
    ("pthread_cond_wait", "task-wait"),
    ("secret-password-value", "unknown"),
    (None, "unknown"),
])
def test_only_fixed_categories_leave_probe(symbol, category):
    assert load_probe().classify_symbol(symbol) == category


def test_unrelated_process_is_rejected_before_any_debugger(tmp_path):
    probe = load_probe()
    expected = tmp_path / "different-executable"
    expected.write_text("not this process")
    with pytest.raises(ValueError):
        probe.identity(os.getpid(), expected, os.getuid())


def test_actual_process_identity_is_numeric_and_exact():
    probe = load_probe()
    result = probe.identity(os.getpid(), Path("/proc/self/exe").resolve(), os.getuid())
    assert set(result) == {"start", "state", "tracer"}
    assert result["start"] > 0
    assert result["tracer"] == 0


def test_different_uid_is_rejected():
    probe = load_probe()
    with pytest.raises(ValueError):
        probe.identity(os.getpid(), Path("/proc/self/exe").resolve(), os.getuid() + 1)


def test_stack_trial_is_opt_in_only_after_latched_failure_and_cannot_pass_gate():
    smoke = (PATH.parent / "run_frozenflameserver.sh").read_text()
    after_wait = smoke.split('if ! wait_for_ready "$LOG_PATH" "$START_TIMEOUT_SECONDS"; then', 1)[1]
    failure, _, success = after_wait.partition("\nfi")
    assert 'ALPHAGSM_FROZENFLAME_STACK_TRIAL' in failure
    assert 'sudo -n --preserve-env=GITHUB_ACTIONS /usr/bin/python3' in failure
    assert 'frozenflame_stack_probe.py" "$INSTALL_DIR"' in failure
    assert failure.rstrip().endswith('exit 1')
    assert 'frozenflame_stack_probe.py' not in success


@pytest.mark.parametrize("symbol,expected", [
    ("FEngineLoop::Tick()", "FEngineLoop::Tick"),
    ("_ZN11FEngineLoop4TickEv", "_ZN11FEngineLoop4TickEv"),
    ("main", "main"),
    (None, None),
    ("0x7fff12345678", None),
    ("/home/private/path", None),
    ("function with spaces", None),
    ("name\\nprivate", None),
    ("x" * 161, None),
])
def test_function_identifier_excludes_arguments_paths_addresses_and_unbounded_text(symbol, expected):
    assert load_probe().symbol_identifier(symbol) == expected


def test_save_inventory_reports_counts_and_magic_without_names_or_contents(tmp_path):
    probe = load_probe()
    root = tmp_path / "FrozenFlame/Saved/SaveGames"
    root.mkdir(parents=True)
    (root / "private-world.sav").write_bytes(b"GVASprivate world contents")
    (root / "private-profile.dat").write_bytes(b"other private contents")
    result = probe.save_inventory(tmp_path)
    assert result["files"] == 2 and result["unreal_headers"] == 1
    assert result["bytes"] == 48
    assert set(result) == {"files", "bytes", "unreal_headers"}


def test_save_inventory_does_not_follow_links_outside_fixture(tmp_path):
    probe = load_probe()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "private.sav").write_bytes(b"GVASprivate contents")
    install = tmp_path / "install"
    root = install / "FrozenFlame/Saved/SaveGames"
    root.mkdir(parents=True)
    (root / "linked.sav").symlink_to(outside / "private.sav")
    (root / "linked-directory").symlink_to(outside, target_is_directory=True)
    assert probe.save_inventory(install) == {"files": 0, "bytes": 0, "unreal_headers": 0}


def test_save_inventory_is_bounded_and_absent_folder_is_zero(tmp_path):
    probe = load_probe()
    assert probe.save_inventory(tmp_path) == {"files": 0, "bytes": 0, "unreal_headers": 0}
    root = tmp_path / "FrozenFlame/Saved/SaveGames"
    root.mkdir(parents=True)
    for index in range(100):
        (root / f"world-{index}.sav").write_bytes(b"GVAS")
    assert probe.save_inventory(tmp_path) == {"files": 64, "bytes": 256, "unreal_headers": 64}


def test_module_identifiers_require_exact_file_not_same_basename(tmp_path):
    probe = load_probe()
    expected = tmp_path / "install/fixture"
    expected.parent.mkdir()
    expected.write_bytes(b"native executable")
    other = tmp_path / "different/fixture"
    other.parent.mkdir()
    other.write_bytes(b"unrelated same basename")
    assert probe.module_tag(expected, expected) == "fixture"
    assert probe.module_tag(other, expected) == "other"
    assert probe.module_tag(tmp_path / "missing/fixture", expected) == "other"
