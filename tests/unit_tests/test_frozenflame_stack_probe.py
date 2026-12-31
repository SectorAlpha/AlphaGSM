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
