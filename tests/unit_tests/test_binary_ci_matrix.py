"""Every release target must run native artifact and real lifecycle acceptance."""
from pathlib import Path

import yaml


def test_binary_matrix_preserves_existing_targets_and_adds_native_windows_arm():
    workflow = yaml.safe_load(Path(".github/workflows/binary.yml").read_text())
    job = workflow["jobs"]["binary"]
    matrix = job["strategy"]["matrix"]["include"]
    assert {(row["platform"], row["arch"]) for row in matrix} == {
        ("linux", "X64"), ("linux", "ARM64"), ("windows", "X64"),
        ("windows", "ARM64"), ("macos", "ARM64"), ("macos", "X64"),
    }
    arm = next(row for row in matrix if row["platform"] == "windows" and row["arch"] == "ARM64")
    assert arm["os"] == "windows-11-arm"
    assert arm["python_arch"] == "arm64"
    assert arm["java_arch"] == "aarch64"
    assert arm["java_distribution"] == "microsoft"
    assert arm["suffix"] == ".exe"
    steps = job["steps"]
    python = next(step for step in steps if step.get("uses", "").startswith("actions/setup-python@"))
    java = next(step for step in steps if step.get("uses", "").startswith("actions/setup-java@"))
    assert python["with"]["architecture"] == "${{ matrix.python_arch }}"
    assert java["with"]["architecture"] == "${{ matrix.java_arch }}"
    assert java["with"]["distribution"] == "${{ matrix.java_distribution }}"
    verify = next(step for step in steps if step.get("name") == "Test isolated executable and full process lifecycle")
    assert "if" not in verify and not verify.get("continue-on-error", False)
    assert '--expected-platform "${{ matrix.platform }}"' in verify["run"]
    assert '--expected-architecture "${{ matrix.arch }}"' in verify["run"]
    assert "--resources-only" not in verify["run"]


def test_native_verifier_builds_use_the_platform_shell_and_short_windows_paths():
    workflow = yaml.safe_load(Path(".github/workflows/binary.yml").read_text())
    steps = workflow["jobs"]["binary"]["steps"]
    install = next(step for step in steps if "requirements-release-trust.lock" in step.get("run", ""))
    prepare = next(step for step in steps if "CARGO_TARGET_DIR" in step.get("run", ""))
    assert steps.index(prepare) < steps.index(install)
    assert "GITHUB_ENV" in prepare["run"]
    # Git Bash would select its minimal MSYS Perl instead of the Windows toolchain.
    assert "shell" not in install
    assert "--require-hashes" in install["run"]
    assert "rfc3161-client" in install["run"]
    assert "cryptography" in install["run"]
    assert install["env"]["OPENSSL_STATIC"] == "1"
    assert "--no-cache-dir" in install["run"]


def test_reusable_workflows_stay_within_caller_token_permissions():
    root = Path(".github/workflows")
    release = yaml.safe_load((root / "release.yml").read_text())
    validation = yaml.safe_load((root / "unittest.yaml").read_text())
    binary = yaml.safe_load((root / "binary.yml").read_text())
    levels = {"none": 0, "read": 1, "write": 2}
    for caller, job, called in [
        (validation, "binary-build-smoke", binary),
        (release, "build", binary),
        (release, "validate", validation),
    ]:
        granted = caller["jobs"][job].get("permissions", caller["permissions"])
        for name, spec in called["jobs"].items():
            for scope, level in spec.get("permissions", called["permissions"]).items():
                assert levels[level] <= levels[granted.get(scope, "none")], (job, name, scope)
