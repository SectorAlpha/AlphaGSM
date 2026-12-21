"""Verify executable headers rather than trusting artifact names or emulation."""
import struct
import hashlib
import json

import pytest

from scripts import verify_binary


def image(platform, architecture):
    """Minimal native headers with the same architecture fields as release files."""
    if platform == "windows":
        result = bytearray(134)
        result[:2] = b"MZ"
        struct.pack_into("<I", result, 60, 128)
        result[128:132] = b"PE\0\0"
        struct.pack_into("<H", result, 132, {"X64": 0x8664, "ARM64": 0xAA64}[architecture])
    elif platform == "linux":
        result = bytearray(64)
        result[:6] = b"\x7fELF\x02\x01"
        struct.pack_into("<H", result, 18, {"X64": 62, "ARM64": 183}[architecture])
    else:
        result = bytearray(32)
        result[:4] = b"\xcf\xfa\xed\xfe"
        struct.pack_into("<I", result, 4, {"X64": 0x01000007, "ARM64": 0x0100000C}[architecture])
    return bytes(result)


@pytest.mark.parametrize("platform", ["linux", "windows", "macos"])
@pytest.mark.parametrize("architecture", ["X64", "ARM64"])
def test_reports_actual_native_image_identity(tmp_path, platform, architecture):
    binary = tmp_path / "misleading-artifact-name"
    binary.write_bytes(image(platform, architecture))
    assert verify_binary.verify_binary_identity(binary, platform, architecture) == {
        "platform": platform, "architecture": architecture,
    }


def test_windows_arm_target_rejects_an_x64_binary_even_if_it_can_be_emulated(tmp_path):
    binary = tmp_path / "alphagsm-windows-ARM64.exe"
    binary.write_bytes(image("windows", "X64"))
    with pytest.raises(ValueError, match="ARM64.*X64"):
        verify_binary.verify_binary_identity(binary, "windows", "ARM64")


def test_expected_platform_is_verified_as_well_as_cpu(tmp_path):
    binary = tmp_path / "alphagsm"
    binary.write_bytes(image("linux", "ARM64"))
    with pytest.raises(ValueError, match="windows.*linux"):
        verify_binary.verify_binary_identity(binary, "windows", "ARM64")


@pytest.mark.parametrize("header", [b"", b"MZ", b"\x7fELF", b"#!/usr/bin/python\n", b"\xcf\xfa\xed\xfe"])
def test_rejects_truncated_and_non_native_artifacts(tmp_path, header):
    binary = tmp_path / "alphagsm"
    binary.write_bytes(header)
    with pytest.raises(ValueError):
        verify_binary.verify_binary_identity(binary, "windows", "ARM64")


def test_main_records_verified_artifact_identity_without_claiming_a_game_lifecycle(tmp_path, monkeypatch, desktop_cli_responses):
    binary = tmp_path / "alphagsm.exe"
    binary.write_bytes(image("windows", "ARM64"))
    work = tmp_path / "evidence-work"
    monkeypatch.setattr(verify_binary.sys, "argv", ["verify_binary.py", str(binary), "--resources-only",
                        "--expected-platform", "windows", "--expected-architecture", "ARM64", "--work-dir", str(work)])
    monkeypatch.setattr(verify_binary.BinaryRunner, "run", lambda _runner, *args, **kwargs: desktop_cli_responses(*args, **kwargs))
    monkeypatch.setattr(verify_binary, "verify_resources", lambda runner: None)
    monkeypatch.setattr(verify_binary, "verify_windows_updater", lambda runner: None)
    monkeypatch.setattr(verify_binary, "verify_release_proof_runtime", lambda *_args:
                        {"authenticatedReplacement": "requires-official-release-proof"})
    monkeypatch.setattr(verify_binary, "verify_installation_folder", lambda runner: None)
    verify_binary.main()
    report = json.loads((work / "evidence/acceptance.json").read_text())
    assert report["result"] == "passed"
    assert report["binary"] == {"platform": "windows", "architecture": "ARM64",
                                "sha256": hashlib.sha256(binary.read_bytes()).hexdigest()}
    assert report["lifecycle"] is None
    assert report["mode"] == "resources-only"
    assert report["desktopProtocolVersion"] == 1
    assert report["selfUpdate"]["authenticatedReplacement"] == "requires-official-release-proof"


def test_main_rejects_wrong_cpu_before_executing_and_records_failed_stage(tmp_path, monkeypatch):
    binary = tmp_path / "alphagsm-windows-ARM64.exe"
    binary.write_bytes(image("windows", "X64"))
    work = tmp_path / "evidence-work"
    monkeypatch.setattr(verify_binary.sys, "argv", ["verify_binary.py", str(binary), "--resources-only",
                        "--expected-platform", "windows", "--expected-architecture", "ARM64", "--work-dir", str(work)])
    calls = []
    monkeypatch.setattr(verify_binary.BinaryRunner, "run", lambda *args, **kwargs: calls.append(args))
    with pytest.raises(ValueError, match="ARM64.*X64"):
        verify_binary.main()
    assert not calls
    report = json.loads((work / "evidence/acceptance.json").read_text())
    assert report["result"] == "failed"
    assert report["stage"] == "binary-identity"
    assert report["lifecycle"] is None
