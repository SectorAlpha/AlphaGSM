"""Failure-only native activity observations must be numeric, bounded and private."""

from importlib import util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.helpers import REPO_ROOT


spec = util.spec_from_file_location(
    "frozenflame_native_diagnostics", REPO_ROOT / "tests/smoke_tests/frozenflameserver_diagnostics.py")
diagnostics = util.module_from_spec(spec)
spec.loader.exec_module(diagnostics)
NATIVE = "FrozenFlame/Binaries/Linux/FrozenFlameServer-Linux-Shipping"


def write_stat(path, pid, ticks, *, start=123, name="private) name", state="S"):
    fields = [state] + ["0"] * 49
    fields[11], fields[12], fields[19] = str(ticks), "0", str(start)
    path.write_text(f"{pid} ({name}) " + " ".join(fields))


def write_status(path, *, uid=1001, voluntary=10, involuntary=2):
    path.write_text(
        f"Name:\tprivate\nUid:\t{uid} {uid} {uid} {uid}\n"
        "VmRSS:\t100 kB\nVmHWM:\t200 kB\nVmSwap:\t0 kB\nThreads:\t2\n"
        f"voluntary_ctxt_switches:\t{voluntary}\nnonvoluntary_ctxt_switches:\t{involuntary}\n")


@pytest.fixture
def fixture(tmp_path):
    install = tmp_path / "install"
    exe = install / NATIVE
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"not executed")
    root = tmp_path / "proc"
    process = root / "42"
    process.mkdir(parents=True)
    (process / "exe").symlink_to(exe)
    write_stat(process / "stat", 42, 15)
    write_status(process / "status")
    for tid, ticks, name, wait in [(42, 8, "private) name", "hrtimer_nanosleep"),
                                    (43, 7, "GameThread", "futex_wait_queue")]:
        thread = process / "task" / str(tid)
        thread.mkdir(parents=True)
        write_stat(thread / "stat", tid, ticks, name=name)
        (thread / "wchan").write_text(wait)
    row = {"pid": 42, "executable": NATIVE}
    return install, root, process, row


def collect(monkeypatch, fixture, mutate=lambda: None, *, debugger=False):
    install, root, _process, row = fixture
    elapsed, waits = [0.0], []

    def sleep(seconds):
        waits.append(seconds)
        elapsed[0] += seconds
        mutate()

    monkeypatch.setattr(diagnostics, "time", SimpleNamespace(monotonic=lambda: elapsed[0], sleep=sleep))
    monkeypatch.setattr(diagnostics.os, "getuid", lambda: 1001)
    monkeypatch.setattr(diagnostics, "shutil", SimpleNamespace(
        which=lambda _name: "/private/lldb-18" if debugger else None), raising=False)
    return diagnostics.collect_native_profile([row], install, root), waits


def test_two_samples_report_numeric_activity_without_thread_names_or_paths(monkeypatch, fixture):
    _install, _root, process, _row = fixture

    def advance():
        write_stat(process / "stat", 42, 21)
        write_status(process / "status", voluntary=20, involuntary=3)
        write_stat(process / "task/42/stat", 42, 12)
        write_stat(process / "task/43/stat", 43, 9, name="GameThread")

    result, waits = collect(monkeypatch, fixture, advance, debugger=True)
    assert waits == [1.0]
    assert result["status"] == "observed"
    assert result["interval_ms"] == 1000
    assert result["cpu_ticks_delta"] == 6
    assert result["main_context_switch_delta"] == {"voluntary": 10, "involuntary": 1}
    assert result["memory_kib"] == {"rss": 100, "high_water": 200, "swap": 0}
    assert result["thread_count"] == 2
    assert result["threads"]["sampled"] == 2
    assert result["threads"]["cpu_ticks_delta_by_role"] == {"main": 4, "game": 2}
    assert result["threads"]["state_counts"] == {"sleeping": 2}
    assert result["threads"]["wait_counts"] == {"timer": 1, "futex": 1}
    assert result["debugger"] == {"lldb18_available": True, "stack": "not-collected"}
    assert "private" not in json.dumps(result) and "GameThread" not in json.dumps(result)
    assert "healthy" not in json.dumps(result)


@pytest.mark.parametrize("change", ["wrapper", "bool-pid", "different-exe", "different-uid", "oversized-status"])
def test_invalid_initial_identity_or_input_is_not_sampled(monkeypatch, fixture, change):
    _install, _root, process, row = fixture
    if change == "wrapper":
        row["executable"] = "dash"
    elif change == "bool-pid":
        row["pid"] = True
    elif change == "different-exe":
        (process / "exe").unlink()
        (process / "exe").symlink_to(Path(__file__))
    elif change == "different-uid":
        write_status(process / "status", uid=1002)
    else:
        (process / "status").write_text("private" * 2000)
    result, waits = collect(monkeypatch, fixture)
    assert waits == []
    assert result == {"status": "unavailable"}


@pytest.mark.parametrize("change", ["start-time", "uid", "missing-stat", "malformed-stat"])
def test_identity_is_rechecked_after_the_sampling_interval(monkeypatch, fixture, change):
    _install, _root, process, _row = fixture

    def replace():
        if change == "start-time":
            write_stat(process / "stat", 42, 30, start=999)
        elif change == "uid":
            write_status(process / "status", uid=1002)
        elif change == "missing-stat":
            (process / "stat").unlink()
        else:
            (process / "stat").write_text("private path /secret 192.0.2.1")

    result, waits = collect(monkeypatch, fixture, replace)
    assert waits == [1.0]
    assert result == {"status": "process-changed"}


def test_counter_rollback_does_not_publish_negative_activity(monkeypatch, fixture):
    _install, _root, process, _row = fixture
    result, _waits = collect(monkeypatch, fixture,
                             lambda: write_stat(process / "stat", 42, 1))
    assert result == {"status": "counter-reset"}


def test_thread_reads_and_output_are_bounded(monkeypatch, fixture):
    _install, _root, process, _row = fixture
    for tid in range(44, 144):
        thread = process / "task" / str(tid)
        thread.mkdir()
        write_stat(thread / "stat", tid, 1, name="private-worker")
        (thread / "wchan").write_text("private_wait_path")
    result, _waits = collect(monkeypatch, fixture)
    assert result["threads"]["sampled"] <= 64
    assert result["threads"]["limit_reached"] is True
    assert len(json.dumps(result)) < 1500 and "private" not in json.dumps(result)


def test_native_observation_is_only_opted_into_after_the_failed_gate():
    script = (REPO_ROOT / "tests/smoke_tests/run_frozenflameserver.sh").read_text()
    failure, remainder = script.split('if ! wait_for_ready "$LOG_PATH" "$START_TIMEOUT_SECONDS"; then', 1)[1].split("\nfi", 1)
    assert "--native-profile" in failure and "exit 1" in failure
    assert "--native-profile" not in remainder
