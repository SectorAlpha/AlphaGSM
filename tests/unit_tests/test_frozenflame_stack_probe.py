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


def synthetic_save_header(class_name="/Script/FrozenFlame.FSaveGameWorld", *, version=3, wide=False, count=1):
    import struct
    def string(value, utf16=False):
        raw = value.encode("utf-16-le" if utf16 else "ascii")
        units = len(raw) // 2 if utf16 else len(raw)
        return struct.pack("<i", -(units + 1) if utf16 else units + 1) + raw + (b"\0\0" if utf16 else b"\0")
    package = struct.pack("<I", 522) + (struct.pack("<I", 1008) if version == 3 else b"")
    return (b"GVAS" + struct.pack("<I", version) + package + struct.pack("<HHHI", 5, 4, 0, 0)
            + string("++UE5+Release-5.4") + struct.pack("<II", 3, count)
            + b"\0" * (20 * min(count, 256)) + string(class_name, wide))


@pytest.mark.parametrize("version,wide", [(2, False), (3, False), (3, True)])
def test_only_compiled_frozen_save_class_is_read_without_property_payload(version, wide):
    import io
    probe = load_probe()
    header = synthetic_save_header(version=version, wide=wide)
    stream = io.BytesIO(header + b"PRIVATE-WORLD-PROPERTY-CONTENTS")
    assert probe.read_save_class(stream) == "FSaveGameWorld"
    assert stream.tell() == len(header), "Property payload must not be read"


@pytest.mark.parametrize("data", [b"", b"GVAS", b"not a save", synthetic_save_header(version=9),
    synthetic_save_header(count=257), synthetic_save_header(class_name="/Script/Private.UserName"),
    synthetic_save_header(class_name="/Script/FrozenFlame." + "x" * 200), synthetic_save_header()[:-3],
    synthetic_save_header(class_name="/Game/FrozenFlame/../Private.UserName")])
def test_invalid_or_unrelated_save_header_has_no_class_output(data):
    import io
    assert load_probe().read_save_class(io.BytesIO(data)) is None


def test_save_class_inventory_is_header_only_and_has_no_filenames(tmp_path):
    probe = load_probe()
    root = tmp_path / "FrozenFlame/Saved/SaveGames"
    root.mkdir(parents=True)
    data = synthetic_save_header() + b"PRIVATE-WORLD-PROPERTY-CONTENTS"
    (root / "private-world.sav").write_bytes(data)
    result = probe.save_inventory(tmp_path, include_classes=True)
    assert result == {"files": 1, "bytes": len(data), "unreal_headers": 1, "classes": {"FSaveGameWorld": 1}}


def test_inventory_does_not_prefetch_save_properties_at_the_file_descriptor(tmp_path, monkeypatch):
    import io
    probe = load_probe()
    root = tmp_path / "FrozenFlame/Saved/SaveGames"
    root.mkdir(parents=True)
    header = synthetic_save_header()
    (root / "world.sav").write_bytes(header + b"PRIVATE-WORLD-PROPERTY-CONTENTS")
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

    monkeypatch.setattr(probe.os, "fdopen", recording_open)
    assert probe.save_inventory(tmp_path, include_classes=True)["classes"] == {"FSaveGameWorld": 1}
    assert physical_positions and max(physical_positions) == len(header)
