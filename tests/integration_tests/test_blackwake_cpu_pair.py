"""Auxiliary same-runner observation for Blackwake's early native exit."""

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time

import pytest
import test_blackwakeserver as fixture


MASK = ":~0x20000000"
pytestmark = pytest.mark.integration


def docker(*args, source=None):
    return subprocess.run(["docker", *args], input=source, text=True, capture_output=True,
                          check=True, timeout=120).stdout.strip()


def report(label, data):
    print("[cpu-pair] " + label + " " + json.dumps(data, sort_keys=True), flush=True)


def inspect_runtime(label, env, name, install):
    result = fixture.run_alphagsm(env, name, "doctor", "--json", timeout=8, capture_diagnostics=False)
    result.check_returncode()
    runtime = json.loads(result.stdout)["runtime"]
    container = runtime["container_name"]
    value = json.loads(docker("inspect", container))[0]
    details = {key: value["State"][key] for key in ("Status", "ExitCode", "OOMKilled", "StartedAt", "FinishedAt")}
    cfg = install / "Server.cfg"
    details["cfg_sha256"] = hashlib.sha256(cfg.read_bytes()).hexdigest()
    details["image"] = value["Config"]["Image"]
    details["mask"] = [setting for setting in value["Config"].get("Env", []) if setting.startswith("OPENSSL_ia32cap=")]
    details["command"] = runtime.get("command")
    report(label, details)
    return details


def report_binaries(install):
    versions = {}
    # Include Unity's native plugins plus the binaries previously known to
    # contain SSL version markers. Keep bounded bytes and matched strings only.
    folders = (install, install / "BlackwakeServer_Data" / "Plugins",
               install / "BlackwakeServer_Data" / "Plugins" / "x86_64")
    for folder in folders:
        if not folder.is_dir() or any(p.is_symlink() for p in [folder, *folder.parents] if p == install or install in p.parents):
            continue
        for path in sorted(folder.iterdir()):
            if path.is_symlink() or not path.is_file() or path.suffix.lower() not in {".dll", ".exe"}:
                continue
            if len(versions) >= 32:
                break
            with path.open("rb") as handle:
                data = handle.read(48 * 1024 * 1024)
            found = re.findall(rb"OpenSSL [0-9]+\.[0-9]+\.[0-9]+[a-z]{0,2}(?:-(?:pre\d+|alpha\d*|beta\d*|dev)){0,3}(?: +\d{1,2} [A-Za-z]{3} \d{4})?", data)
            versions[str(path.relative_to(install))] = sorted({marker.decode("ascii") for marker in found})[:6]
    report("bundled-version-markers", versions)


def make_treatment(base):
    tag = "alphagsm-blackwake-capability-probe:local"
    docker("build", "--pull=false", "--network=none", "-t", tag, "-",
           source=f"FROM {base}\nENV OPENSSL_ia32cap={MASK}\n")
    a, b = json.loads(docker("image", "inspect", base, tag))
    assert a["RootFS"]["Layers"] == b["RootFS"]["Layers"]
    env_a, env_b = set(a["Config"]["Env"]), set(b["Config"]["Env"])
    assert not (env_a - env_b) and env_b - env_a == {"OPENSSL_ia32cap=" + MASK}
    report("treatment-difference", {"same_filesystem_layers": True, "added_environment": sorted(env_b - env_a)})
    return tag


def launch(label, env, name, install, deadline):
    """Observe a fresh container on the same install, keeping the original one-start oracle intact."""
    assert time.monotonic() < deadline
    fixture.run_and_assert_ok(env, name, "start")
    ready = False
    try:
        fixture._wait_for_blackwake_running(env, name, "docker", min(deadline, time.monotonic() + 150))
        fixture.run_and_assert_ok(env, name, "status")
        result = fixture.run_and_assert_ok(env, name, "info", "--json")
        assert json.loads(result.stdout)["protocol"] == "tcp"
        assert "TCP ping on port" in fixture.run_and_assert_ok(env, name, "query").stdout
    except (AssertionError, pytest.fail.Exception) as exc:
        report(label + "-readiness", {"outcome": "failed", "error_type": type(exc).__name__})
    else:
        ready = True
        report(label + "-readiness", {"outcome": "sustained managed A2S"})
    state = inspect_runtime(label, env, name, install)
    state["ready"] = ready
    fixture.dump_blackwake_native_logs(install)
    if state["Status"] == "running":
        fixture.run_and_assert_ok(env, name, "stop")
    return state


def test_blackwake_cpu_pair(tmp_path, monkeypatch):
    original = fixture.capture_alphagsm_stop

    def compare(env, name, failure):
        install = tmp_path / "server"
        first = inspect_runtime("A1-normal", env, name, install)
        report_binaries(install)
        if failure is None or first["Status"] != "exited" or first["ExitCode"] != 5:
            report("comparison", {"outcome": "no failing native exit 5 to compare"})
            return
        with Path("/proc/cpuinfo").open(encoding="ascii", errors="replace") as handle:
            flags = handle.read(8192).split("\n\n", 1)[0].split()
        if "sha_ni" not in flags:
            report("comparison", {"outcome": "runner lacks SHA extensions"})
            return
        assert not first["mask"]
        base = os.environ["ALPHAGSM_BACKEND_DOCKER_IMAGE_WINE_PROTON"]
        assert first["image"] == base
        deadline = time.monotonic() + 520
        control = launch("A2-same-image", env, name, install, deadline)
        assert control["cfg_sha256"] == first["cfg_sha256"] and control["command"] == first["command"]
        assert not control["mask"]
        if control["Status"] != "exited" or control["ExitCode"] != 5:
            report("comparison", {"outcome": "normal control did not reproduce exit 5"})
            return
        image = make_treatment(base)
        fixture.run_and_assert_ok(env, name, "set", "image", image)
        treatment = launch("B-capability-mask", env, name, install, deadline)
        assert treatment["cfg_sha256"] == first["cfg_sha256"] and treatment["command"] == first["command"]
        assert treatment["mask"] == ["OPENSSL_ia32cap=" + MASK]
        fixture.run_and_assert_ok(env, name, "set", "image", base)
        if treatment["ready"]:
            reverted = launch("A3-restored", env, name, install, deadline)
            assert reverted["cfg_sha256"] == first["cfg_sha256"] and reverted["command"] == first["command"]
            assert not reverted["mask"]

    def after_first(env, name, failure, *, timeout):
        fixture._run_readiness_diagnostic("Blackwake CPU comparison", lambda: compare(env, name, failure))
        return original(env, name, failure, timeout=timeout)

    monkeypatch.setattr(fixture, "capture_alphagsm_stop", after_first)
    fixture.test_blackwakeserver_lifecycle(tmp_path)
