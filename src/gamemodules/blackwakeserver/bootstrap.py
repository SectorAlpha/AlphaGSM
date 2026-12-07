"""Prepare Blackwake's native configuration before Docker publishes its game ports."""

import os
from pathlib import Path
import subprocess
import stat
import tempfile
import uuid

from server import ServerError, runtime
from utils.simple_kv_config import rewrite_equals_config
from utils.state_io import state_lock


COMPANIONS = ("Admin.txt", "Mod.txt", "ServerMessage.txt", "ServerAnnouncements.txt")
CONFIG = "Server.cfg"
GENERATION_TIMEOUT = 180
# Native runtime inputs shipped beside the executable by Steam app 423410.
GAME_INPUTS = ("BlackwakeServer_Data", "steam_appid.txt", "cc.set", "steam_api.dll",
               "steam_api64.dll", "steamclient.dll", "steamclient64.dll", "steamwebrtc.dll",
               "steamwebrtc64.dll", "tier0_s.dll", "tier0_s64.dll", "vstdlib_s.dll", "vstdlib_s64.dll")


def _docker(args, *, timeout=30):
    try:
        result = subprocess.run(["docker", *args], check=True, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ServerError(f"Blackwake private initialization could not complete Docker {args[0]} ({type(exc).__name__})") from exc
    return result.stdout.strip()


def generate_docker_files(server, install, stage):
    """Let the vendor executable generate its files in an isolated container."""
    spec = runtime.ContainerRuntime().prepare_setup_spec(server)
    cwd = spec["working_dir"]
    roots = [mount["source"] for mount in spec["mounts"] if mount["target"] == cwd]
    if len(roots) != 1:
        raise ServerError("Blackwake requires an identifiable install mount for private setup")
    source = Path(roots[0])
    exe = server.data.get("exe_name") or "BlackwakeServer.exe"
    if Path(exe).name != exe:
        raise ServerError("Blackwake private setup requires an executable in the install directory")
    # Mount only shipped inputs. The Wine prefix, saves, operator configuration
    # and generated files stay outside this container's view of the install.
    name = "alphagsm-blackwake-init-" + uuid.uuid4().hex
    args = ["create", "--name", name, "--network", "none", "--workdir", cwd]
    for entry in (exe, *GAME_INPUTS):
        path = install / entry
        if path.is_symlink():
            raise ServerError(f"Blackwake bootstrap input must be a regular installation entry: {entry}")
        if path.exists():
            expected_kind = path.is_dir() if entry == "BlackwakeServer_Data" else path.is_file()
            if not expected_kind:
                raise ServerError(f"Unexpected Blackwake bootstrap input type: {entry}")
            args.extend(["--volume", f"{source / entry}:{cwd}/{entry}:ro"])
    if spec.get("user"):
        args.extend(["--user", spec["user"]])
    for key, value in spec.get("env", {}).items():
        args.extend(["--env", f"{key}={value}"])
    # Unity's normal output_log.txt location is inside read-only game data.
    args.extend([spec["image"], *spec["command"], "-logFile", r"Z:\tmp\blackwake-bootstrap.log"])
    try:
        _docker(args, timeout=300)
        settings = install / "Blackwake.cfg"
        if _regular_or_missing(settings):
            _docker(["cp", str(settings), f"{name}:{cwd}/Blackwake.cfg"])
        _docker(["start", name])
        code = _docker(["wait", name], timeout=GENERATION_TIMEOUT)
        if code != "0":
            raise ServerError(f"Blackwake private initialization exited with code {code}")
        for filename in (*COMPANIONS, CONFIG):
            _docker(["cp", f"{name}:{cwd}/{filename}", str(stage / filename)])
    finally:
        subprocess.run(["docker", "rm", "--force", "--volumes", name], check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)


def _regular_or_missing(path):
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(mode):
        raise ServerError(f"Blackwake {path.name} must be a regular file")
    return True


def _publish_generated_files(server, install, values):
    with tempfile.TemporaryDirectory(dir=install, prefix=".alphagsm-bw-init-") as temp:
        stage = Path(temp)
        generate_docker_files(server, install, stage)
        for name in (*COMPANIONS, CONFIG):
            path = stage / name
            if not _regular_or_missing(path) or path.stat().st_size > 65536:
                raise ServerError(f"Blackwake did not generate a valid {name}")
        generated = stage / CONFIG
        keys = {line.partition("=")[0].strip() for line in generated.read_text(encoding="utf-8-sig").splitlines()}
        if not {"serverName", "port", "sport", "password"}.issubset(keys):
            raise ServerError("Blackwake generated an incomplete Server.cfg")
        generated.chmod(0o600)
        rewrite_equals_config(generated, values)
        # Publishing the config last keeps interrupted initialization retryable.
        # Hard links install finished bytes without replacing a concurrently
        # created operator file. Recheck the kind of every existing entry.
        for name in (*COMPANIONS, CONFIG):
            path = stage / name
            path.chmod(0o600)
            try:
                os.link(path, install / name)
            except FileExistsError:
                if not _regular_or_missing(install / name):
                    raise ServerError(f"Blackwake {name} changed during setup. Retry setup.")
                if name == CONFIG:
                    rewrite_equals_config(install / CONFIG, values)


def ensure_native_config(server, values, *, existing_only=False):
    """Repair missing native files once and preserve existing operator entries."""
    directory = server.data.get("dir")
    if not directory:
        return
    install = Path(directory)
    if not install.is_dir():
        return
    config = install / CONFIG
    # The shared lock resolves the config path; reject unusual entries before
    # opening its persistent sidecar and verify again under the lock.
    config_present = _regular_or_missing(config)
    _regular_or_missing(install / (CONFIG + ".lock"))
    executable = install / (server.data.get("exe_name") or "BlackwakeServer.exe")
    if not config_present and (existing_only or not executable.is_file()):
        return
    with state_lock(config, timeout=GENERATION_TIMEOUT + 30):
        _regular_or_missing(install / "Blackwake.cfg")
        _regular_or_missing(install / (CONFIG + ".lock"))
        current = {name for name in (*COMPANIONS, CONFIG) if _regular_or_missing(install / name)}
        if CONFIG in current and (existing_only or not executable.is_file() or all(name in current for name in COMPANIONS)):
            rewrite_equals_config(config, values)
            return
        if runtime.resolve_runtime_metadata(server).get("runtime") != "docker":
            if CONFIG in current:
                rewrite_equals_config(config, values)
                return
            raise ServerError("Blackwake requires an initialized Server.cfg and native companion files. "
                              "Initialize this installation with the upstream server in an isolated environment, "
                              "or select the Docker runtime for automatic private setup.")
        _publish_generated_files(server, install, values)
