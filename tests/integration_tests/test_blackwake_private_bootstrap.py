"""Isolated CI experiment comparing sparse vs. native-generated Blackwake files."""

import json
import os
from pathlib import Path
import re
import time

import pytest

import test_blackwakeserver as fixture
from test_blackwake_cpu_pair import docker, make_treatment, report


pytestmark = pytest.mark.integration


def install_files(path):
    return {p.name: p.stat().st_size for p in sorted(path.iterdir())
            if not p.is_symlink() and p.is_file()}


def native_errors(path, label):
    log = path / "BlackwakeServer_Data" / "output_log.txt"
    if log.is_symlink() or log.parent.is_symlink() or not log.is_file():
        return
    with log.open("rb") as handle:
        head = handle.read(2 * 1024 * 1024)
        size = handle.seek(0, 2)
        handle.seek(max(0, size - 2 * 1024 * 1024))
        tail = handle.read(2 * 1024 * 1024)
    classes = set()
    missing = set()
    for line in (head + b"\n" + tail).decode(errors="replace").splitlines():
        err = re.match(r"([A-Za-z][A-Za-z0-9.]*Exception):", line)
        if err:
            classes.add(err.group(1)[:64])
        if re.search(r"not find|not found|does not exist|FileNotFoundException", line, re.I):
            for filename in re.findall(r"(?:^|[\\/\"' ])([A-Za-z0-9 _.-]{1,85}\.(?:txt|cfg|ini|json|xml|dll))\b", line, re.I):
                missing.add(filename.strip())
    report(label + "-native-errors", {"classes": sorted(classes)[:32], "missing": sorted(missing)[:32]})


def bootstrap_only(env, name, install):
    from server import runtime as runtime_module

    result = fixture.run_alphagsm(env, name, "doctor", "--json", timeout=10, capture_diagnostics=False)
    result.check_returncode()
    runtime = json.loads(result.stdout)["runtime"]
    assert runtime["resolved_runtime"] == "docker"
    mounts = runtime_module._resolve_host_visible_mounts(runtime["mounts"])
    assert len(mounts) == 1 and mounts[0]["target"] == "/srv/server"
    assert runtime["command"][0].endswith("BlackwakeServer.exe")
    # This disposable fixture removes only the six-key config the preceding
    # managed setup just created. Keep all native files generated from now on.
    cfg = install / "Server.cfg"
    assert not cfg.is_symlink() and cfg.is_file() and cfg.stat().st_size < 512
    cfg.rename(install.parent / "managed-sparse-before-bootstrap.cfg")
    before = install_files(install)
    report("vendor-clean-install", before)
    cid = docker("create", "--network", "none", "--workdir", runtime["working_dir"],
                 "--volume", mounts[0]["source"] + ":/srv/server:rw", "-e", "ALPHAGSM_XVFB=1",
                 "-e", "SDL_VIDEODRIVER=x11", "-e", "SDL_AUDIODRIVER=dummy", "-e", "WINEDLLOVERRIDES=",
                 runtime["image"], *runtime["command"])
    try:
        conf = json.loads(docker("inspect", cid))[0]
        assert conf["HostConfig"]["NetworkMode"] == "none" and not conf["HostConfig"].get("PortBindings")
        assert "OPENSSL_ia32cap=:~0x20000000" in conf["Config"]["Env"]
        docker("start", cid)
        began = time.monotonic()
        previous = before
        while time.monotonic() - began < 145:
            state = json.loads(docker("inspect", "--format", "{{json .State}}", cid))
            current = install_files(install)
            if current != previous:
                delta = {k: v for k, v in current.items() if previous.get(k) != v}
                report("native-file-changes", {"age": round(time.monotonic() - began, 1), "files": delta})
                previous = current
            if not state["Running"]:
                report("private-generation-ended", {"age": round(time.monotonic() - began, 1),
                                                     "exit": state["ExitCode"], "oom": state["OOMKilled"]})
                break
            time.sleep(2)
        else:
            report("private-generation-timeout", {"age": round(time.monotonic() - began, 1)})
        native_errors(install, "generation")
        fixture.dump_blackwake_native_logs(install)
        assert cfg.is_file() and 0 < cfg.stat().st_size <= 65536
        keys = re.findall(r"^\s*([A-Za-z][A-Za-z0-9_]*)\s*=", cfg.read_text(errors="replace"), re.M)
        report("vendor-generated-config-keys", keys)
        report("vendor-generated-files", {k: v for k, v in install_files(install).items() if k not in before})
    finally:
        docker("rm", "-f", cid)


@pytest.mark.parametrize("mode", ["sparse", "generated"])
def test_first_managed_start_after_preparation(tmp_path, monkeypatch, mode):
    # The native fixture derives the container ID from the last 11 characters.
    # Give it a clean unique basename independent of pytest parametrization.
    tmp_path = tmp_path / os.urandom(8).hex()
    tmp_path.mkdir()
    base = os.environ["ALPHAGSM_BACKEND_DOCKER_IMAGE_WINE_PROTON"]
    docker("pull", base)
    treatment = make_treatment(base)
    monkeypatch.setenv("ALPHAGSM_BACKEND_DOCKER_IMAGE_WINE_PROTON", treatment)
    setup = fixture.run_setup_with_port_retry
    capture_stop = fixture.capture_alphagsm_stop

    def prepare(env, name, port, install):
        result = setup(env, name, port, install)
        if mode == "generated":
            monkeypatch.setenv("ALPHAGSM_CONFIG_LOCATION", env["ALPHAGSM_CONFIG_LOCATION"])
            bootstrap_only(env, name, Path(install))
        else:
            report("sparse-before-first-start", install_files(Path(install)))
        return result

    def observe_before_stop(env, name, failure, *, timeout):
        install = tmp_path / "server"
        report(mode + "-final-file-state", install_files(install))
        native_errors(install, mode)
        return capture_stop(env, name, failure, timeout=timeout)

    monkeypatch.setattr(fixture, "run_setup_with_port_retry", prepare)
    monkeypatch.setattr(fixture, "capture_alphagsm_stop", observe_before_stop)
    if mode == "sparse":
        monkeypatch.setattr(fixture, "START_TIMEOUT", 135)
    fixture.test_blackwakeserver_lifecycle(tmp_path)
