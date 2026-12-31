"""Fixed lifecycle adapters. No delegated Docker argv or configuration passthrough."""
import contextlib

# The pinned adapter intentionally implements the legacy static seam with instance state.
# pylint: disable=arguments-renamed
import hashlib
import io
import json
import re
import os
import selectors
import time
import subprocess
import threading
from pathlib import Path

from .errors import ControlError

_CORE_LOCK = threading.RLock()
_CONTAINER_ID = re.compile(r"[a-f0-9]{64}\Z")


class LifecycleFailed(ControlError):
    """A lifecycle action failed after it had already changed the container.

    ``result`` describes the container that exists now, so it can be recorded.
    """

    def __init__(self, result):
        super().__init__("runtime_failed")
        self.result = result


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
                if key.fileobj is child.stdout or len(argv) > 1 and argv[1] == "logs":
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

    def docker(self, args, timeout=30):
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
            data = json.loads(self.docker(["inspect", target]))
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
                # Admit reviewed profiles until dependency-container contracts exist.
                if server.data.get("module") != "mumbleserver":
                    raise ControlError("unsupported")
                runtime = get_runtime(server)
                if runtime.runtime_name != "docker":
                    raise ControlError("unsupported", "Delegated management currently requires Docker.")
                spec = get_container_spec(server)
                yield server, spec

    def _container_ids_named(self, name):
        """Return IDs of containers whose name is exactly ``name``.

        Docker's ``name`` filter is a regular expression, so the name is escaped
        and every row is then compared literally: a ``.`` in one server's
        container name must never select another server's container.
        """
        rows = self.docker(["ps", "-a", "--no-trunc", "--filter", "name=^/" + re.escape(name) + "$",
                            "--format", "{{.ID}}\t{{.Names}}"]).splitlines()
        ids = []
        for row in rows:
            container_id, _, names = row.partition("\t")
            if name in names.split(","):
                ids.append(container_id)
        return ids

    def managed_profile(self, server_name):
        with self._managed(server_name) as (server, spec):
            name = spec["container_name"]
            # Missing containers are valid for installed managed servers only.
            ids = self._container_ids_named(name)
            container_id = ids[0] if len(ids) == 1 else None
            if ids and (len(ids) != 1 or not _CONTAINER_ID.fullmatch(container_id)):
                raise ControlError("identity_mismatch", "The managed container could not be identified.")
            return {"name": server.name, "containerId": container_id,
                    "profile": {"serverName": server.name, "containerName": name, "specDigest": _digest(spec), "dataDigest": _digest(dict(server.data)),
                                "containerFingerprint": self.inspect(container_id)["fingerprint"] if container_id else None}}

    def _validate(self, resource):
        container_id = resource["containerId"]
        if resource["kind"] == "adopted":
            state = self.inspect(container_id)
            if state["fingerprint"] != resource["profile"].get("fingerprint"):
                raise ControlError("identity_mismatch", "Container configuration changed; ask the owner to review it.")
            return state
        profile = resource["profile"]
        with self._managed(profile["serverName"]) as (server, spec):
            if _digest(spec) != profile["specDigest"] or _digest(dict(server.data)) != profile["dataDigest"]:
                raise ControlError("identity_mismatch", "The approved server configuration changed.")
            ids = self._container_ids_named(spec["container_name"])
            if ids != ([container_id] if container_id else []):
                raise ControlError("identity_mismatch", "Container identity changed; ask the owner to review it.")
            if not container_id:
                return {"containerId": None, "running": False}
            state = self.inspect(container_id)
            if state["fingerprint"] != profile.get("containerFingerprint"):
                raise ControlError("identity_mismatch")
            return state

    def perform(self, resource, action):
        if action not in {"status", "start", "stop", "restart"}:
            raise ControlError("forbidden", "This runtime action is unavailable.")
        state = self._validate(resource)
        if action != "status":
            if resource["kind"] == "adopted":
                self.docker([action, resource["containerId"]], timeout=120)
            else:
                from server import runtime as runtime_module
                profile = resource["profile"]
                with self._managed(profile["serverName"]) as (server, spec):
                    self._validate(resource)
                    runtime = pinned_runtime(self, server.name, spec["container_name"], resource["containerId"])
                    try:
                        with runtime_module.delegated_runtime(runtime):
                            getattr(server, action)()
                    except Exception as error:
                        if runtime.container_id == resource["containerId"]:
                            raise
                        raise LifecycleFailed(self._current_state(runtime.container_id)) from error
                    state = self._current_state(runtime.container_id)
            if resource["kind"] == "adopted":
                state = self._validate(resource)
        return {"containerId": state["containerId"], "running": state["running"],
                "fingerprint": state.get("fingerprint")}

    def _current_state(self, container_id):
        if not container_id:
            return {"containerId": None, "running": False}
        return self.inspect(container_id)

    def logs(self, resource, lines):
        self._validate(resource)
        if not resource["containerId"]:
            return ""
        return self.docker(["logs", "--tail", str(lines), resource["containerId"]])[-65536:]

    def follow(self, resource, lines):
        self._validate(resource)
        if not resource["containerId"]:
            raise ControlError("runtime_unavailable", "Start the server before reading live logs.")
        return subprocess.Popen(["docker", "logs", "--follow", "--tail", str(lines), resource["containerId"]],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)


def pinned_runtime(engine, server_name, container_name, container_id):
    """Reuse core lifecycle validation while binding every mutation to full IDs."""
    from server.runtime import ContainerRuntime
    from server.runtime import RuntimeError as CoreRuntimeError

    class PinnedRuntime(ContainerRuntime):
        def __init__(self):
            self.server_name = server_name
            self.container_id = container_id

        def _container_running_state(self, name):
            if name != container_name:
                raise ControlError("identity_mismatch")
            if self.container_id is None:
                return None
            return engine.inspect(self.container_id)["running"]

        def _ensure_runtime_image_available(self, spec):
            # An owner must install images; delegated lifecycle never builds/pulls.
            if not self._image_exists(spec["image"]):
                raise ControlError("runtime_unavailable")

        def read_logs(self, server, lines=50):
            # The base method runs ambient docker by name; stay on the pinned ID.
            if self.container_id is None:
                raise CoreRuntimeError("No managed container to read logs from")
            try:
                return engine.docker(["logs", "--tail", str(lines), self.container_id])
            except ControlError as error:
                raise CoreRuntimeError("Failed to read the managed container logs") from error

        def _run_check_output(self, command, text=False):
            return self.execute_docker(command, text=text)

        def execute_docker(self, command, text=False):
            if command[:1] != ["docker"] or len(command) < 2:
                raise ControlError("forbidden")
            args = list(command[1:])
            operation = args[0]
            if operation == "run":
                if self.container_id is not None:
                    raise ControlError("identity_mismatch")
                result = engine.docker(args, timeout=180)
                identity = result.strip()
                if not _CONTAINER_ID.fullmatch(identity):
                    raise ControlError("identity_mismatch")
                self.container_id = identity
            else:
                if operation not in {"inspect", "image", "info", "stop", "rm", "exec"}:
                    raise ControlError("forbidden")
                if container_name in args:
                    if self.container_id is None:
                        raise ControlError("identity_mismatch")
                    args = [self.container_id if arg == container_name else arg for arg in args]
                result = engine.docker(args, timeout=180)
                if operation == "rm":
                    self.container_id = None
            return result if text else result.encode()

    return PinnedRuntime()
