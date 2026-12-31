"""Frozen Flame readiness requires a new stable world, not logs or settings."""
import importlib.util
import io
import os
from pathlib import Path
import struct
import sys
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Frozen Flame lifecycle validation uses its Linux dedicated runtime")

ROOT = Path(__file__).resolve().parents[2]
PATH = ROOT / "tests/frozenflame_readiness.py"
CUTOFF = 1_000_000_000_000


def readiness():
    spec = importlib.util.spec_from_file_location("frozen_world_readiness", PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def header(name="WorldSaveGame", *, version=3, wide=False, count=1):
    def string(value, utf16=False):
        raw = value.encode("utf-16-le" if utf16 else "ascii")
        length = len(raw) // 2 if utf16 else len(raw)
        return struct.pack("<i", -(length + 1) if utf16 else length + 1) + raw + (b"\0\0" if utf16 else b"\0")
    package = struct.pack("<I", 522) + (struct.pack("<I", 1008) if version == 3 else b"")
    return (b"GVAS" + struct.pack("<I", version) + package + struct.pack("<HHHI", 5, 4, 0, 0)
            + string("++UE5+Release-5.4") + struct.pack("<II", 3, count)
            + b"\0" * (20 * min(count, 256)) + string("/Script/FrozenFlame." + name, wide))


def save(install, name="world.sav", *, kind="WorldSaveGame", modified=CUTOFF + 100, payload=b"\x05\0\0\0None\0"):
    target = install / "FrozenFlame/Saved/SaveGames" / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(header(kind) + payload)
    os.utime(target, ns=(modified, modified))
    return target


@pytest.mark.parametrize("version,wide", [(2, False), (3, False), (3, True)])
def test_parser_stops_before_world_properties(version, wide):
    module = readiness()
    data = header(version=version, wide=wide)
    stream = io.BytesIO(data + b"PRIVATE-WORLD-PROPERTY-DATA")
    assert module.read_save_class(stream) == "WorldSaveGame"
    assert stream.tell() == len(data)


@pytest.mark.parametrize("data", [b"", b"GVAS", b"notGVAS", header(version=9), header(count=257), header()[:-1]])
def test_invalid_headers_are_not_world_evidence(data):
    assert readiness().read_save_class(io.BytesIO(data)) is None


@pytest.mark.skipif(sys.platform != "linux", reason="Frozen Flame native dedicated runtime is Linux")
def test_fresh_complete_world_snapshot_has_only_numeric_identity(tmp_path):
    module = readiness()
    target = save(tmp_path)
    info = target.stat()
    assert module.world_save_snapshot(tmp_path, CUTOFF) == frozenset({
        (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)})


@pytest.mark.parametrize("kind", ["WorldSaveGameMeta", "RelationshipData", "TamedCreaturesSaveGame", "WorldSaveGameSettings"])
def test_metadata_and_other_fresh_saves_do_not_prove_world_readiness(tmp_path, kind):
    save(tmp_path, kind=kind)
    assert readiness().world_save_snapshot(tmp_path, CUTOFF) == frozenset()


def test_preexisting_world_is_not_this_startup(tmp_path):
    save(tmp_path, modified=CUTOFF - 1)
    assert readiness().world_save_snapshot(tmp_path, CUTOFF) == frozenset()


def test_header_only_world_does_not_prove_completed_persistence(tmp_path):
    save(tmp_path, payload=b"")
    assert readiness().world_save_snapshot(tmp_path, CUTOFF) == frozenset()


def test_outside_links_and_hardlinks_cannot_supply_world_state(tmp_path):
    module = readiness()
    install, outside = tmp_path / "install", tmp_path / "outside"
    target = save(outside)
    root = install / "FrozenFlame/Saved/SaveGames"
    root.mkdir(parents=True)
    (root / "world.sav").symlink_to(target)
    (root / "linked-directory").symlink_to(target.parent, target_is_directory=True)
    os.link(target, root / "hardlink.sav")
    assert module.world_save_snapshot(install, CUTOFF) == frozenset()


def test_symlinked_save_root_does_not_escape_installation(tmp_path):
    module = readiness()
    install, outside = tmp_path / "install", tmp_path / "outside"
    target = save(outside)
    parent = install / "FrozenFlame/Saved"
    parent.mkdir(parents=True)
    (parent / "SaveGames").symlink_to(target.parent, target_is_directory=True)
    assert module.world_save_snapshot(install, CUTOFF) == frozenset()


def test_active_writer_cannot_pass_the_snapshot(tmp_path, monkeypatch):
    module = readiness()
    target = save(tmp_path)
    original = module.read_save_class
    def changed(stream):
        value = original(stream)
        os.utime(target, ns=(CUTOFF + 200, CUTOFF + 200))
        return value
    monkeypatch.setattr(module, "read_save_class", changed)
    assert module.world_save_snapshot(tmp_path, CUTOFF) == frozenset()


def test_wait_requires_two_stable_observations_within_the_same_budget(tmp_path, monkeypatch):
    module = readiness()
    clock, calls = [0.0], []
    first, changed = frozenset({(1, 1, 100, CUTOFF + 1)}), frozenset({(1, 1, 101, CUTOFF + 2)})
    samples = iter((first, changed, changed))
    monkeypatch.setattr(module, "world_save_snapshot", lambda *_args: calls.append(clock[0]) or next(samples))
    monkeypatch.setattr(module, "time", SimpleNamespace(
        monotonic=lambda: clock[0], sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds)))
    module.wait_for_fresh_world_save(tmp_path, CUTOFF, 2)
    assert len(calls) == 3 and 0 < clock[0] <= 2


def test_no_world_times_out_instead_of_skipping_or_accepting_settings(tmp_path, monkeypatch):
    module = readiness()
    save(tmp_path, kind="WorldSaveGameMeta")
    clock = [0.0]
    monkeypatch.setattr(module, "time", SimpleNamespace(
        monotonic=lambda: clock[0], sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds)))
    with pytest.raises(TimeoutError, match="WorldSaveGame") as failure:
        module.wait_for_fresh_world_save(tmp_path, CUTOFF, 2)
    assert clock[0] == 2 and str(tmp_path) not in str(failure.value)


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("nan")])
def test_unbounded_or_invalid_waits_are_rejected(tmp_path, timeout):
    with pytest.raises(ValueError):
        readiness().wait_for_fresh_world_save(tmp_path, CUTOFF, timeout)


def test_inventory_is_bounded(tmp_path):
    module = readiness()
    for index in range(100):
        save(tmp_path, f"world-{index}.sav")
    assert len(module.world_save_snapshot(tmp_path, CUTOFF)) <= 64


@pytest.fixture
def lifecycle(tmp_path, monkeypatch):
    import importlib
    import json
    import subprocess
    helpers = importlib.import_module("tests.integration_tests.conftest")
    monkeypatch.setitem(sys.modules, "conftest", helpers)
    fixture = ROOT / "tests/integration_tests/test_frozenflameserver.py"
    spec = importlib.util.spec_from_file_location("frozen_world_lifecycle", fixture)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for hook in ("require_integration_opt_in", "require_steamcmd_opt_in", "require_command_for_runtime", "write_config"):
        monkeypatch.setattr(module, hook, lambda *_args, **_kwargs: None)
    monkeypatch.setattr(module, "alphagsm_env", lambda _path: {})
    monkeypatch.setattr(module, "pick_free_tcp_port", lambda: 28000)
    calls, state = [], {"fail_world": False}
    def run(_env, _server, command, *args, **_kwargs):
        calls.append(command)
        output = (json.dumps({"protocol": "tcp", "port": 28000, "latency_ms": 1})
                  if command == "info" and args == ("--json",)
                  else "Server port is open" if command in {"query", "info"} else "ok")
        return subprocess.CompletedProcess([command], 0, output, "")
    def world(install, after_ns, timeout):
        calls.append("world")
        assert install == tmp_path / "server" and after_ns == CUTOFF and timeout == 600
        if state["fail_world"]:
            raise TimeoutError("Frozen Flame WorldSaveGame timeout")
    def timestamp():
        calls.append("timestamp")
        return CUTOFF
    monkeypatch.setattr(module, "time", SimpleNamespace(time_ns=timestamp), raising=False)
    monkeypatch.setattr(module, "wait_for_fresh_world_save", world, raising=False)
    monkeypatch.setattr(module, "wait_for_runtime_log_marker", lambda *_args: pytest.fail("Log-only readiness must not be used"), raising=False)
    monkeypatch.setattr(module, "_dump_alphagsm_runtime_logs", lambda *_args: calls.append("diagnostics"), raising=False)
    monkeypatch.setattr(module, "run_alphagsm", run)
    monkeypatch.setattr(module, "run_and_assert_ok", run)
    monkeypatch.setattr(module, "wait_for_tcp_open", lambda *_args, **_kwargs: calls.append("tcp-open"))
    monkeypatch.setattr(module, "wait_for_tcp_closed", lambda *_args, **_kwargs: calls.append("closed"))
    return module, calls, state


def test_lifecycle_uses_prestart_cutoff_and_preserves_all_operational_checks(lifecycle, tmp_path):
    module, calls, _state = lifecycle
    module.test_frozenflameserver_lifecycle(tmp_path)
    assert calls.index("timestamp") < calls.index("start") < calls.index("world") < calls.index("status")
    assert calls.index("world") < calls.index("query") and calls.count("info") == 2
    assert calls[-2:] == ["stop", "closed"]


def test_world_timeout_cannot_pass_via_tcp_and_still_collects_logs_and_stops(lifecycle, tmp_path):
    module, calls, state = lifecycle
    state["fail_world"] = True
    with pytest.raises(TimeoutError, match="WorldSaveGame"):
        module.test_frozenflameserver_lifecycle(tmp_path)
    assert "query" not in calls and "tcp-open" not in calls
    assert "diagnostics" in calls and calls[-1] == "stop"


def test_smoke_uses_world_deadline_and_keeps_runtime_cleanup():
    script = (ROOT / "tests/smoke_tests/run_frozenflameserver.sh").read_text()
    assert "tests/frozenflame_readiness.py" in script
    assert script.index("STARTED_AFTER_NS=") < script.index('run_alphagsm "$SERVER_NAME" start')
    assert '"$STARTED_AFTER_NS" "$START_TIMEOUT_SECONDS"' in script
    assert 'wait_for_ready "$LOG_PATH"' not in script
    assert 'run_stop_or_skip "$SERVER_NAME"' in script and 'trap cleanup EXIT' in script


def test_snapshot_never_reads_past_header_at_the_file_descriptor(tmp_path, monkeypatch):
    module = readiness()
    target = save(tmp_path, payload=b"PRIVATE-WORLD-PROPERTY-CONTENTS")
    physical_positions = []
    class RecordingRaw(io.RawIOBase):
        def __init__(self, descriptor, mode):
            self.raw = io.FileIO(descriptor, mode=mode, closefd=True)
        def readable(self):
            return True
        def seekable(self):
            return True
        def fileno(self):
            return self.raw.fileno()
        def seek(self, *args):
            return self.raw.seek(*args)
        def tell(self):
            return self.raw.tell()
        def readinto(self, buffer):
            count = self.raw.readinto(buffer)
            physical_positions.append(self.raw.tell())
            return count
        def close(self):
            self.raw.close()
            super().close()
    def recording_open(descriptor, mode="rb", buffering=-1):
        raw = RecordingRaw(descriptor, mode)
        return raw if buffering == 0 else io.BufferedReader(raw)
    monkeypatch.setattr(module.os, "fdopen", recording_open)
    assert module.world_save_snapshot(tmp_path, CUTOFF)
    assert physical_positions and max(physical_positions) == len(header()) < target.stat().st_size
