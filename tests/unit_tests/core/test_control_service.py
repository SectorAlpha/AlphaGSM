"""Boundary behavior for the node-local control API."""
import importlib
import importlib.util
import pytest


def api(tmp_path):
    assert importlib.util.find_spec("core.control") is not None, "Delegated control is not implemented"
    store = importlib.import_module("core.control.store").Store(tmp_path / "private" / "registry.sqlite3")
    calls = []
    class Runtime:
        def inspect(self, container_id):
            calls.append(("inspect", container_id))
            return {"containerId": container_id, "running": False, "fingerprint": "approved"}
        def adopt(self, container_id):
            return {"fingerprint": "approved"}
        def perform(self, resource, action):
            calls.append((action, resource["containerId"]))
            return {"running": action not in {"stop", "status"}, "containerId": resource["containerId"]}
    broker = importlib.import_module("core.control.service").Broker(store, Runtime())
    return store, broker, calls


def test_untrusted_request_cannot_claim_owner_authority(tmp_path):
    _, broker, calls = api(tmp_path)
    with pytest.raises(Exception):
        broker.dispatch({"operation": "client.create", "params": {"name": "attacker"}, "owner": True})
    assert not calls


def test_unauthenticated_status_does_not_inspect_docker(tmp_path):
    _, broker, calls = api(tmp_path)
    with pytest.raises(Exception):
        broker.dispatch({"operation": "server.status", "params": {"resourceId": "unknown", "grantId": "unknown"}})
    assert not calls


def test_forbidden_exec_never_reaches_runtime(tmp_path):
    _, broker, calls = api(tmp_path)
    with pytest.raises(Exception):
        broker.dispatch({"operation": "server.exec", "params": {"command": ["sh"]}})
    assert not calls


def test_owner_adoption_retains_exact_container_id(tmp_path):
    _, broker, _ = api(tmp_path)
    item = broker.dispatch({"operation": "resource.adopt", "params": {"name": "Test server", "containerId": "a" * 64}}, owner=True)
    assert item["containerId"] == "a" * 64
    assert item["kind"] == "adopted"


def test_delegated_a_cannot_read_b_or_override_config(tmp_path):
    store, broker, calls = api(tmp_path)
    import time
    client = store.create_client("Developer")
    a = store.register_resource("A", "adopted", "a" * 64, {"fingerprint": "approved"})
    b = store.register_resource("B", "adopted", "b" * 64, {"fingerprint": "approved"})
    grant = store.issue_grant("owner", client["clientId"], [a["id"]], ["status"], time.time() + 600)
    request = {"operation": "server.status", "clientId": client["clientId"], "credential": client["credential"], "params": {"resourceId": a["id"], "grantId": grant["id"]}}
    result = broker.dispatch(request)
    assert result["running"] is False
    calls.clear()
    request["params"]["resourceId"] = b["id"]
    with pytest.raises(Exception):
        broker.dispatch(request)
    assert not calls
    request["params"]["resourceId"] = a["id"]
    request["params"]["mounts"] = ["/:/host"]
    with pytest.raises(Exception):
        broker.dispatch(request)
    assert not calls


def test_unknown_fields_and_wrong_types_are_rejected(tmp_path):
    _, broker, calls = api(tmp_path)
    for payload in ({"operation": "capabilities", "credential": 8}, {"operation": "capabilities", "params": []}, {"operation": "capabilities", "params": {}, "role": "owner"}):
        with pytest.raises(Exception):
            broker.dispatch(payload)
    assert not calls
