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
