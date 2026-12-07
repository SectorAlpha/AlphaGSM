"""Prepare Blackwake's native configuration before Docker publishes its game ports."""

import os
from pathlib import Path
import subprocess
import tempfile
import uuid

from server import ServerError, runtime
from utils.simple_kv_config import rewrite_equals_config
from utils.state_io import state_lock


COMPANIONS = ("Admin.txt", "Mod.txt", "ServerMessage.txt", "ServerAnnouncements.txt")
CONFIG = "Server.cfg"
GENERATION_TIMEOUT = 180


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
    exe = Path(server.data["exe_name"]).name
    # Mount only shipped inputs. The Wine prefix, saves, operator configuration
    # and generated files stay outside this container's view of the install.
    inputs = [exe, "BlackwakeServer_Data", "steam_appid.txt", "cc.set"]
    inputs.extend(p.name for p in sorted(install.glob("*.dll")) if not p.is_symlink())
    name = "alphagsm-blackwake-init-" + uuid.uuid4().hex
    args = ["create", "--name", name, "--network", "none", "--workdir", cwd]
    for entry in inputs:
        path = install / entry
        if path.is_symlink():
            raise ServerError(f"Blackwake bootstrap input must be a regular installation entry: {entry}")
        if path.exists():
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
        if settings.is_file() and not settings.is_symlink():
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


def ensure_native_config(server, values):
    """Publish generated files once, after validating the complete native set."""
    directory = server.data.get("dir")
    if not directory:
        return
    install = Path(directory)
    if not install.is_dir():
        return
    config = install / CONFIG
    if not config.is_file() and not (install / (server.data.get("exe_name") or "BlackwakeServer.exe")).is_file():
        return
    with state_lock(config, timeout=GENERATION_TIMEOUT + 30):
        if config.is_file():
            rewrite_equals_config(config, values)
            return
        if os.path.lexists(config):
            raise ServerError("Blackwake Server.cfg must be a regular file")
        if runtime.resolve_runtime_metadata(server).get("runtime") != "docker":
            raise ServerError("Blackwake requires an initialized Server.cfg and native companion files. "
                              "Initialize this installation with the upstream server in an isolated environment, "
                              "or select the Docker runtime for automatic private setup.")
        with tempfile.TemporaryDirectory(dir=install, prefix=".alphagsm-bw-init-") as temp:
            stage = Path(temp)
            generate_docker_files(server, install, stage)
            for name in (*COMPANIONS, CONFIG):
                path = stage / name
                if path.is_symlink() or not path.is_file() or path.stat().st_size > 65536:
                    raise ServerError(f"Blackwake did not generate a valid {name}")
            generated = stage / CONFIG
            keys = {line.partition("=")[0].strip() for line in generated.read_text(encoding="utf-8-sig").splitlines()}
            if not {"serverName", "port", "sport", "password"}.issubset(keys):
                raise ServerError("Blackwake generated an incomplete Server.cfg")
            generated.chmod(0o600)
            rewrite_equals_config(generated, values)
            # Same-filesystem hard links publish each completed file without
            # clobbering operator changes. The config is the completion marker.
            for name in (*COMPANIONS, CONFIG):
                path = stage / name
                path.chmod(0o600)
                try:
                    os.link(path, install / name)
                except FileExistsError:
                    pass
