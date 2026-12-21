"""Fixed lifecycle adapters. No delegated Docker argv or configuration passthrough."""
import contextlib
import hashlib
import io
import json
import re
import os
import selectors
import time
import subprocess
import sys
import threading
from pathlib import Path

from .errors import ControlError

_CORE_LOCK = threading.RLock()
_CONTAINER_ID = re.compile(r"[a-f0-9]{64}\Z")


class _Sink(io.TextIOBase):
    def write(self, text):
        return len(text)


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _bounded_run(argv, timeout=30, **_kwargs):
    """Drain both pipes with a byte cap and reap on every exit path."""
    child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE)
    selector = selectors.DefaultSelector()
    chunks, total = [], 0
    deadline = time.monotonic() + timeout
    try:
        selector.register(child.stdout, selectors.EVENT_READ)
        selector.register(child.stderr, selectors.EVENT_READ)
        while selector.get_map():
            if time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(argv, timeout)
            for key, _mask in selector.select(timeout=min(1, max(0, deadline-time.monotonic()))):
                chunk = os.read(key.fd, 8192)
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                total += len(chunk)
                if total > 1048576:
                    raise ControlError("output_limit")
                if key.fileobj is child.stdout:
                    chunks.append(chunk)
        child.wait(timeout=max(0.1, deadline-time.monotonic()))
        return subprocess.CompletedProcess(argv, child.returncode,
                                           b"".join(chunks).decode("utf-8", errors="replace"), "")
    finally:
        if child.poll() is None:
            child.kill()
        child.wait()
        selector.close()
        child.stdout.close()
        child.stderr.close()


class DockerExecutor:
    """Keep adopted IDs immutable and managed profiles owner approved."""

    def __init__(self, run=None):
        self.run = run

    def _docker(self, args, timeout=30):
        try:
            result = (self.run or _bounded_run)(["docker", *args], capture_output=True, text=True,
                              check=False, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise ControlError("runtime_unavailable", "The Docker operation could not be completed.") from error
        if result.returncode:
            raise ControlError("runtime_unavailable", "The Docker operation could not be completed.")
        if len(result.stdout) > 1024 * 1024:
            raise ControlError("output_limit", "The runtime response exceeded its limit.")
        return result.stdout

    def _inspect(self, target):
        try:
            data = json.loads(self._docker(["inspect", target]))
            if not isinstance(data, list) or len(data) != 1:
                raise ValueError()
            item = data[0]
            if not isinstance(item, dict) or not _CONTAINER_ID.fullmatch(item.get("Id", "")):
                raise ValueError()
            return item
        except (ValueError, TypeError, KeyError) as error:
            raise ControlError("runtime_unavailable", "Container identity could not be verified.") from error

    @staticmethod
    def _fingerprint(item):
        return _digest({key: item.get(key) for key in ("Id", "Image", "Config", "HostConfig", "Mounts")})

    def inspect(self, container_id):
        if not isinstance(container_id, str) or not _CONTAINER_ID.fullmatch(container_id):
            raise ControlError("identity_mismatch", "Container identity could not be verified.")
        item = self._inspect(container_id)
        if item["Id"] != container_id:
            raise ControlError("identity_mismatch", "Container identity changed; ask the owner to review it.")
        return {"containerId": item["Id"], "running": item.get("State", {}).get("Running") is True,
                "fingerprint": self._fingerprint(item)}

    def adopt(self, container_id):
        item = self._inspect(container_id)
        if item["Id"] != container_id or item.get("HostConfig", {}).get("AutoRemove"):
            raise ControlError("unsupported", "Only an existing persistent container can be adopted.")
        return {"fingerprint": self._fingerprint(item)}

    @contextlib.contextmanager
    def _managed(self, server_name):
        from core.server_names import valid_local_name
        from server.server import DATAPATH, Server
        from server.runtime import get_runtime, get_container_spec
        from utils.state_io import state_lock
        if not isinstance(server_name, str) or not valid_local_name(server_name):
            raise ControlError("invalid_request", "Choose a registered local server.")
        with _CORE_LOCK, state_lock(Path(DATAPATH) / (server_name + ".json")):
            with contextlib.redirect_stdout(_Sink()), contextlib.redirect_stderr(_Sink()):
                server = Server(server_name)
                runtime = get_runtime(server)
                if runtime.runtime_name != "docker":
                    raise ControlError("unsupported", "Delegated management currently requires Docker.")
                spec = get_container_spec(server)
                yield server, spec

    def managed_profile(self, server_name):
        with self._managed(server_name) as (server, spec):
            name = spec["container_name"]
            # Missing containers are valid for installed managed servers only.
            result = self._docker(["ps", "-a", "--no-trunc", "--filter", "name=^/" + name + "$", "--format", "{{.ID}}"])
            ids = result.splitlines()
            container_id = ids[0] if len(ids) == 1 else None
            if ids and (len(ids) != 1 or not _CONTAINER_ID.fullmatch(container_id)):
                raise ControlError("identity_mismatch", "The managed container could not be identified.")
            return {"name": server.name, "containerId": container_id,
                    "profile": {"serverName": server.name, "containerName": name, "specDigest": _digest(spec)}}

    def _validate(self, resource):
        container_id = resource["containerId"]
        if resource["kind"] == "adopted":
            state = self.inspect(container_id)
            if state["fingerprint"] != resource["profile"].get("fingerprint"):
                raise ControlError("identity_mismatch", "Container configuration changed; ask the owner to review it.")
            return state
        profile = resource["profile"]
        with self._managed(profile["serverName"]) as (_server, spec):
            if _digest(spec) != profile["specDigest"]:
                raise ControlError("identity_mismatch", "The approved server configuration changed.")
            ids = self._docker(["ps", "-a", "--no-trunc", "--filter", "name=^/" + spec["container_name"] + "$", "--format", "{{.ID}}" ]).splitlines()
            if ids != ([container_id] if container_id else []):
                raise ControlError("identity_mismatch", "Container identity changed; ask the owner to review it.")
            return self.inspect(container_id) if container_id else {"containerId": None, "running": False}

    def perform(self, resource, action):
        if action not in {"status", "start", "stop", "restart"}:
            raise ControlError("forbidden", "This runtime action is unavailable.")
        state = self._validate(resource)
        if action != "status":
            if resource["kind"] == "adopted":
                self._docker([action, resource["containerId"]], timeout=120)
            else:
                from core.main import main
                from core import program
                profile = resource["profile"]
                with self._managed(profile["serverName"]) as (_server, spec):
                    self._validate(resource)
                    executable = sys.executable if getattr(sys, "frozen", False) else str(Path(__file__).resolve().parents[3] / "alphagsm")
                    program.PATH = executable
                    code = main(executable, [profile["serverName"], action])
                    if code:
                        raise ControlError("runtime_failed", "The server action failed. Ask the owner to inspect its runtime.")
                    ids = self._docker(["ps", "-a", "--no-trunc", "--filter", "name=^/" + spec["container_name"] + "$", "--format", "{{.ID}}"] ).splitlines()
                    if len(ids) > 1 or (ids and not _CONTAINER_ID.fullmatch(ids[0])):
                        raise ControlError("identity_mismatch", "The managed container could not be identified.")
                    state = self.inspect(ids[0]) if ids else {"containerId": None, "running": False}
            if resource["kind"] == "adopted":
                state = self._validate(resource)
        return {"containerId": state["containerId"], "running": state["running"]}

    def logs(self, resource, lines):
        self._validate(resource)
        if not resource["containerId"]:
            return ""
        return self._docker(["logs", "--tail", str(lines), resource["containerId"]])[-65536:]

    def follow(self, resource, lines):
        self._validate(resource)
        if not resource["containerId"]:
            raise ControlError("runtime_unavailable", "Start the server before reading live logs.")
        return subprocess.Popen(["docker", "logs", "--follow", "--tail", str(lines), resource["containerId"]],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
