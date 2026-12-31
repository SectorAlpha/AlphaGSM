"""Immutable container identity tests for the delegated runtime adapter."""
import importlib
import importlib.util
import json
import subprocess
import pytest


def executor():
    assert importlib.util.find_spec("core.control") is not None, "Delegated control is not implemented"
    return importlib.import_module("core.control.runtime").DockerExecutor


def test_adopted_lifecycle_uses_exact_ids_and_never_removes():
    calls = []
    data = {"Id": "a" * 64, "Image": "sha256:approved", "Config": {"Image": "approved"}, "HostConfig": {"AutoRemove": False}, "State": {"Running": False}}
    def run(command, **_kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, json.dumps([data]) if command[1] == "inspect" else "", "")
    engine = executor()(run=run)
    resource = {"id": "resource", "name": "A", "kind": "adopted", "containerId": "a" * 64, "profile": engine.adopt("a" * 64)}
    for action in ("start", "stop", "restart"):
        engine.perform(resource, action)
    assert [c for c in calls if c[1] in ("start", "stop", "restart")] == [["docker", action, "a" * 64] for action in ("start", "stop", "restart")]
    assert not any("rm" in c or "run" in c for c in calls)


def test_replacement_or_config_drift_fails_before_mutation():
    calls = []
    data = {"Id": "a" * 64, "Image": "approved", "Config": {}, "HostConfig": {}, "State": {"Running": False}}
    def run(command, **_kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, json.dumps([data]), "")
    engine = executor()(run=run)
    resource = {"id": "resource", "kind": "adopted", "containerId": "a" * 64, "profile": engine.adopt("a" * 64)}
    data["Config"] = {"Cmd": ["different"]}
    calls.clear()
    with pytest.raises(Exception):
        engine.perform(resource, "start")
    assert all(c[1] == "inspect" for c in calls)


def test_auto_remove_container_cannot_be_adopted():
    def run(command, **_kwargs):
        return subprocess.CompletedProcess(command, 0, json.dumps([{"Id": "a" * 64, "Config": {}, "HostConfig": {"AutoRemove": True}, "State": {"Running": False}}]), "")
    with pytest.raises(Exception):
        executor()(run=run).adopt("a" * 64)


def test_managed_stop_binds_mutation_to_registered_id():
    from core.control.runtime import pinned_runtime
    calls = []
    class Engine:
        def docker(self, args, timeout=30):
            calls.append(args)
            return ''
    runtime = pinned_runtime(Engine(), 'server', 'approved-name', 'a' * 64)
    runtime._run_check_output(['docker', 'stop', '--time', '10', 'approved-name'], text=True)
    runtime._run_check_output(['docker', 'rm', '-f', 'approved-name'], text=True)
    assert calls == [['stop', '--time', '10', 'a' * 64], ['rm', '-f', 'a' * 64]]
    assert runtime.container_id is None


@pytest.mark.parametrize('helper,args', [('_current_container_bind_mounts',()), ('_inspect_container_network_value',('container','IPAddress'))])
def test_manager_identity_inspection_has_a_deadline(monkeypatch, helper, args):
    import server.runtime as runtime
    seen = []
    def check(*_args, **kwargs):
        seen.append(kwargs.get('timeout'))
        raise subprocess.TimeoutExpired('docker', kwargs.get('timeout'))
    monkeypatch.setattr(runtime, '_running_inside_container', lambda: True)
    monkeypatch.setattr(runtime.sp, 'check_output', check)
    getattr(runtime, helper)(*args)
    assert seen == [15]


def _regex_filtering_docker(containers, calls):
    """Emulate `docker ps --filter name=...`, which Docker matches as a regular expression."""
    import re as regex

    def run(command, **_kwargs):
        calls.append(command)
        if command[1] == "ps":
            pattern = next(arg for arg in command if arg.startswith("name="))[len("name="):]
            fmt = command[command.index("--format") + 1]
            rows = [(cid, name) for name, cid in containers.items() if regex.search(pattern, "/" + name)]
            text = "\n".join(cid if fmt == "{{.ID}}" else cid + "\t" + name for cid, name in rows)
            return subprocess.CompletedProcess(command, 0, text, "")
        state = {"Id": command[-1], "Image": "approved", "Config": {}, "HostConfig": {}, "State": {"Running": True}}
        return subprocess.CompletedProcess(command, 0, json.dumps([state]), "")
    return run


def _managed_engine(monkeypatch, containers, container_name, calls):
    import contextlib
    engine = executor()(run=_regex_filtering_docker(containers, calls))
    server = type("Server", (), {"name": "mc.a", "data": {"module": "mumbleserver"}})()

    @contextlib.contextmanager
    def managed(_server_name):
        yield server, {"container_name": container_name}
    monkeypatch.setattr(engine, "_managed", managed)
    return engine


def test_managed_lookup_treats_the_container_name_literally_not_as_a_pattern(monkeypatch):
    # `alphagsm-mc.a` must not match another server's `alphagsm-mc-a` through the regex dot.
    calls = []
    engine = _managed_engine(monkeypatch, {"alphagsm-mc-a": "b" * 64}, "alphagsm-mc.a", calls)
    profile = engine.managed_profile("mc.a")
    assert profile["containerId"] is None


def test_managed_lookup_still_binds_the_exact_named_container(monkeypatch):
    calls = []
    containers = {"alphagsm-mc.a": "a" * 64, "alphagsm-mc-a": "b" * 64, "x-alphagsm-mc.a": "c" * 64}
    engine = _managed_engine(monkeypatch, containers, "alphagsm-mc.a", calls)
    assert engine.managed_profile("mc.a")["containerId"] == "a" * 64


NEW_ID = "d" * 64


class _LifecycleDocker:
    """Just enough of Docker to replace a managed container."""

    def __init__(self):
        self.containers = {"a" * 64: False}
        self.calls = []

    def __call__(self, command, **_kwargs):
        self.calls.append(command)
        operation, text = command[1], ""
        if operation == "ps":
            text = "\n".join(cid + "\talphagsm-mc" for cid in self.containers)
        elif operation == "inspect":
            running = self.containers[command[-1]]
            text = json.dumps([{"Id": command[-1], "Image": "approved", "Config": {},
                                "HostConfig": {}, "State": {"Running": running}}])
        elif operation == "rm":
            del self.containers[command[-1]]
        elif operation == "run":
            self.containers[NEW_ID] = False  # exits straight away
            text = NEW_ID + "\n"
        elif operation == "logs":
            text = "Error: Invalid or corrupt jarfile\n"
        return subprocess.CompletedProcess(command, 0, text, "")


def _crashing_managed_resource(monkeypatch, tmp_path):
    """A registered managed server whose next container exits at once."""
    import contextlib
    import server.runtime as runtime_module
    from core.control.store import Store

    docker = _LifecycleDocker()
    engine = executor()(run=docker)

    class Game:
        name = "mc"
        data = {"module": "mumbleserver"}

        def start(self):
            runtime = runtime_module.get_runtime(self)
            runtime._run_check_output(["docker", "rm", "-f", "alphagsm-mc"], text=True)
            runtime._run_check_output(["docker", "run", "-d", "approved"], text=True)
            runtime_module.verify_server_stayed_up(self, runtime)

        restart = start

    game, spec = Game(), {"container_name": "alphagsm-mc"}

    @contextlib.contextmanager
    def managed(_server_name):
        yield game, spec
    monkeypatch.setattr(engine, "_managed", managed)
    user = type("User", (), {"getsection": lambda self, name: {"start_check_seconds": "1"}})()
    monkeypatch.setattr(runtime_module, "settings", type("Settings", (), {"user": user})())
    monkeypatch.setattr(runtime_module.sp, "run", lambda *a, **k: pytest.fail("ambient docker"))
    registered = engine.managed_profile("mc")
    store = Store(tmp_path / "private" / "control.sqlite3")
    resource = store.register_resource("mc", "managed", registered["containerId"], registered["profile"])
    return docker, engine, store, resource


@pytest.mark.parametrize("action", ["start", "restart"])
def test_failed_start_still_records_the_replacement_container(monkeypatch, tmp_path, action):
    import time
    from core.control.service import Broker
    from server import ServerError

    docker, engine, store, resource = _crashing_managed_resource(monkeypatch, tmp_path)
    client = store.create_client("Developer")
    grant = store.issue_grant("owner", client["clientId"], [resource["id"]], [action], time.time() + 600)
    job = store.accept_job(client["clientId"], grant["id"], resource["id"], action)
    errors = []
    perform = engine.perform

    def recording(*args):
        try:
            return perform(*args)
        except Exception as error:
            errors.append(error)
            raise
    monkeypatch.setattr(engine, "perform", recording)
    broker = Broker(store, engine)
    try:
        broker.run_job(job, store.get_resource(resource["id"]), action)
    finally:
        broker.workers.shutdown(wait=True)

    assert isinstance(errors[0].__cause__, ServerError)
    assert "Invalid or corrupt jarfile" in str(errors[0].__cause__)
    assert store.get_job("owner", job["id"])["status"] == "failed"
    current = store.get_resource(resource["id"])
    assert current["containerId"] == NEW_ID
    assert perform(current, "status")["running"] is False
    assert ["docker", "logs", "--tail", "50", NEW_ID] in docker.calls


def test_failure_before_any_replacement_is_passed_through(monkeypatch, tmp_path):
    from server import ServerError

    _docker, engine, store, resource = _crashing_managed_resource(monkeypatch, tmp_path)
    with engine._managed("mc") as (game, _spec):
        def refuse():
            raise ServerError("ports busy")
        monkeypatch.setattr(game, "start", refuse)

    with pytest.raises(ServerError, match="ports busy"):
        engine.perform(store.get_resource(resource["id"]), "start")
