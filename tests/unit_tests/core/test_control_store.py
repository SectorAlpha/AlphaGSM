"""Durable delegated-control tests, run exclusively in GitHub Actions."""
import importlib.util
import json
import multiprocessing
import sqlite3
import stat
from concurrent.futures import ThreadPoolExecutor

import pytest

NOW = 1800000000
A, B, C = (letter * 64 for letter in "abc")


def api():
    assert importlib.util.find_spec("core.control") is not None, "durable control store is not implemented"
    from core.control import ControlError, OWNER, Store
    return Store, ControlError, OWNER


def prepared(tmp_path):
    Store, Error, owner = api()
    clock = [NOW]
    store = Store(tmp_path / "private" / "control.sqlite3", clock=lambda: clock[0])
    alice, bob = store.create_client("Alice"), store.create_client("Bob")
    resource = store.register_resource("Minecraft", "managed", A, profile={"env": {"PASSWORD": "profile-secret"}})
    other = store.register_resource("Other", "adopted", B)
    return store, Error, owner, alice, bob, resource, other, clock


def grant(store, actor, recipient, resources, **kwargs):
    options = dict(actions=["status", "logs", "start", "stop", "restart"], expires_at=NOW + 3600)
    options.update(kwargs)
    return store.issue_grant(actor, recipient, resources, **options)


def test_credentials_never_persist_or_reveal_owner(tmp_path):
    store, Error, owner, alice, _, _, _, _ = prepared(tmp_path)
    assert store.authenticate(alice["clientId"], alice["credential"]) == alice["clientId"]
    assert alice["clientId"] != owner
    for client, secret in [(alice["clientId"], "wrong-private-input"), (owner, alice["credential"])]:
        with pytest.raises(Error) as failure:
            store.authenticate(client, secret)
        assert secret not in str(failure.value)
    for path in (tmp_path / "private").iterdir():
        if path.is_file():
            assert alice["credential"].encode() not in path.read_bytes()
    assert alice["credential"] not in json.dumps(store.audit_entries())
    assert "wrong-private-input" not in json.dumps(store.audit_entries())


def test_state_permissions_and_symlinks(tmp_path):
    Store, Error, _ = api()
    path = tmp_path / "private" / "control.sqlite3"
    Store(path)
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    alias = tmp_path / "alias"
    alias.symlink_to(path.parent, target_is_directory=True)
    with pytest.raises(Error):
        Store(alias / "control.sqlite3")
    linked = path.parent / "linked.sqlite3"
    linked.symlink_to(path)
    with pytest.raises(Error):
        Store(linked)


def test_admin_mutations_require_owner(tmp_path):
    store, Error, _, alice, _, _, _, _ = prepared(tmp_path)
    with pytest.raises(Error):
        store.create_client("Forged admin", actor=alice["clientId"])
    with pytest.raises(Error):
        store.register_resource("Forbidden", "adopted", C, actor=alice["clientId"])
    with pytest.raises(Error):
        store.audit_entries(actor=alice["clientId"])


def test_resource_full_unique_identity_and_managed_cas(tmp_path):
    store, Error, _, _, _, resource, other, _ = prepared(tmp_path)
    for container in ["a" * 12, "not-an-id", "G" * 64, True, A]:
        with pytest.raises(Error):
            store.register_resource("Invalid", "adopted", container)
    with pytest.raises(Error):
        store.replace_container(resource["id"], B, C)
    with pytest.raises(Error):
        store.replace_container(other["id"], B, C)
    replaced = store.replace_container(resource["id"], A, C)
    assert replaced["incarnation"] == 2
    assert replaced["containerId"] == C
    assert store.replace_container(resource["id"], C, None)["containerId"] is None


def test_actor_resource_and_action_scoping(tmp_path):
    store, Error, owner, alice, bob, resource, other, _ = prepared(tmp_path)
    own = grant(store, owner, alice["clientId"], [resource["id"]], actions=["status"])
    assert store.authorize(alice["clientId"], own["id"], resource["id"], "status")
    for actor, target, action in [(bob["clientId"], resource["id"], "status"),
                                  (alice["clientId"], other["id"], "status"),
                                  (alice["clientId"], resource["id"], "stop")]:
        with pytest.raises(Error):
            store.authorize(actor, own["id"], target, action)


def test_delegation_only_narrows_parent(tmp_path):
    store, Error, owner, alice, bob, resource, other, _ = prepared(tmp_path)
    parent = grant(store, owner, alice["clientId"], [resource["id"]],
                   actions=["status", "logs"], can_delegate=True, depth=3)
    child = store.issue_grant(alice["clientId"], bob["clientId"], [resource["id"]], ["status"], NOW + 300,
                              parent_id=parent["id"])
    assert store.authorize(bob["clientId"], child["id"], resource["id"], "status")
    for override in [{"resources": [other["id"]]}, {"actions": ["restart"]},
                     {"expires_at": NOW + 4000}, {"depth": 3}]:
        options = dict(resources=[resource["id"]], actions=["status"], expires_at=NOW + 300,
                       parent_id=parent["id"])
        options.update(override)
        with pytest.raises(Error):
            store.issue_grant(alice["clientId"], bob["clientId"], **options)
    for parent_id in [None, parent["id"], "unknown"]:
        with pytest.raises(Error):
            store.issue_grant(bob["clientId"], alice["clientId"], [resource["id"]], ["status"], NOW + 100,
                              parent_id=parent_id)


def test_delegation_explicit_permission_and_link_cap(tmp_path):
    store, Error, owner, alice, bob, resource, _, _ = prepared(tmp_path)
    leaf = grant(store, owner, alice["clientId"], [resource["id"]], depth=4)
    with pytest.raises(Error):
        store.issue_grant(alice["clientId"], bob["clientId"], [resource["id"]], ["status"], NOW + 100,
                          parent_id=leaf["id"])
    actors = [alice, bob, store.create_client("Carol"), store.create_client("Dan")]
    parent = grant(store, owner, alice["clientId"], [resource["id"]], can_delegate=True, depth=4)
    for index in range(1, 4):
        parent = store.issue_grant(actors[index-1]["clientId"], actors[index]["clientId"], [resource["id"]],
                                  ["status"], NOW + 100, parent_id=parent["id"],
                                  can_delegate=index < 3, depth=4-index)
    assert store.authorize(actors[3]["clientId"], parent["id"], resource["id"], "status")
    for options in [dict(depth=5), dict(depth=1, can_delegate=True)]:
        with pytest.raises(Error):
            grant(store, owner, alice["clientId"], [resource["id"]], **options)


@pytest.mark.parametrize("change", [
    {"resources": []}, {"resources": "resource"}, {"resources": [True]}, {"resources": ["missing"]},
    {"resources": [str(i) for i in range(65)]}, {"actions": []}, {"actions": "status"},
    {"actions": ["exec"]}, {"actions": [True]}, {"expires_at": True}, {"expires_at": float("inf")},
    {"expires_at": float("nan")}, {"expires_at": NOW}, {"expires_at": NOW + 30*86400 + 1},
    {"depth": True}, {"depth": 0}, {"depth": 1.5}, {"can_delegate": "true"}, {"recipient": "unknown"},
])
def test_grant_schema_fails_closed(tmp_path, change):
    store, Error, owner, alice, _, resource, _, _ = prepared(tmp_path)
    options = dict(recipient=alice["clientId"], resources=[resource["id"]], actions=["status"], expires_at=NOW+300)
    options.update(change)
    with pytest.raises(Error):
        store.issue_grant(owner, **options)


def test_ancestor_revocation_expiration_and_principal_revocation(tmp_path):
    store, Error, owner, alice, bob, resource, _, clock = prepared(tmp_path)
    parent = grant(store, owner, alice["clientId"], [resource["id"]], can_delegate=True, depth=2)
    child = store.issue_grant(alice["clientId"], bob["clientId"], [resource["id"]], ["status"], NOW + 300,
                              parent_id=parent["id"])
    with pytest.raises(Error):
        store.revoke_grant(bob["clientId"], parent["id"])
    store.revoke_grant(owner, parent["id"])
    with pytest.raises(Error):
        store.authorize(bob["clientId"], child["id"], resource["id"], "status")
    fresh = grant(store, owner, alice["clientId"], [resource["id"]])
    clock[0] += 3601
    with pytest.raises(Error):
        store.authorize(alice["clientId"], fresh["id"], resource["id"], "status")
    clock[0] = NOW
    store.revoke_client(owner, alice["clientId"])
    with pytest.raises(Error):
        store.authenticate(alice["clientId"], alice["credential"])
    with pytest.raises(Error):
        store.authorize(alice["clientId"], fresh["id"], resource["id"], "status")


def test_safe_effective_access_and_persistence(tmp_path):
    store, Error, owner, alice, bob, resource, _, _ = prepared(tmp_path)
    own = grant(store, owner, alice["clientId"], [resource["id"]], actions=["status"])
    hidden = grant(store, owner, bob["clientId"], [resource["id"]], actions=["stop"])
    access = store.effective_access(alice["clientId"])
    assert [item["id"] for item in access["grants"]] == [own["id"]]
    assert access["resources"][0]["actions"] == ["status"]
    assert hidden["id"] not in json.dumps(access)
    for view in [access, store.effective_access(owner)]:
        assert "profile" not in json.dumps(view)
        assert alice["credential"] not in json.dumps(view)
    Store, _, _ = api()
    reopened = Store(tmp_path / "private" / "control.sqlite3", clock=lambda: NOW)
    assert reopened.authenticate(alice["clientId"], alice["credential"]) == alice["clientId"]
    assert reopened.authorize(alice["clientId"], own["id"], resource["id"], "status")
    store.revoke_grant(owner, own["id"])
    with pytest.raises(Error):
        reopened.authorize(alice["clientId"], own["id"], resource["id"], "status")


def test_atomic_job_acceptance_visibility_and_sanitization(tmp_path):
    store, Error, owner, alice, bob, resource, _, _ = prepared(tmp_path)
    own = grant(store, owner, alice["clientId"], [resource["id"]])
    with pytest.raises(Error):
        store.accept_job(bob["clientId"], own["id"], resource["id"], "start")
    def accept(_):
        try:
            return store.accept_job(alice["clientId"], own["id"], resource["id"], "start")
        except Error as error:
            return error.code
    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(accept, range(8)))
    jobs = [item for item in results if isinstance(item, dict)]
    assert len(jobs) == 1
    assert results.count("conflict") == 7
    job = jobs[0]
    assert store.get_job(alice["clientId"], job["id"])["status"] == "queued"
    with pytest.raises(Error):
        store.get_job(bob["clientId"], job["id"])
    store.mark_job_running(job["id"])
    store.finish_job(job["id"], False, error="raw-profile-password")
    assert "raw-profile-password" not in json.dumps(store.get_job(owner, job["id"]))
    assert "raw-profile-password" not in json.dumps(store.audit_entries())
    store.revoke_grant(owner, own["id"])
    with pytest.raises(Error):
        store.get_job(alice["clientId"], job["id"])


def test_restart_fails_pending_jobs_without_replay(tmp_path):
    store, _, owner, alice, _, resource, other, _ = prepared(tmp_path)
    own = grant(store, owner, alice["clientId"], [resource["id"], other["id"]])
    queued = store.accept_job(alice["clientId"], own["id"], resource["id"], "start")
    running = store.accept_job(alice["clientId"], own["id"], other["id"], "stop")
    store.mark_job_running(running["id"])
    Store, _, _ = api()
    reopened = Store(tmp_path / "private" / "control.sqlite3", clock=lambda: NOW)
    reopened.recover_jobs()
    for job in [queued, running]:
        assert reopened.get_job(owner, job["id"])["status"] == "failed"
    assert reopened.accept_job(alice["clientId"], own["id"], resource["id"], "start")


def test_tampered_grant_cycle_fails_closed(tmp_path):
    store, Error, owner, alice, _, resource, _, _ = prepared(tmp_path)
    own = grant(store, owner, alice["clientId"], [resource["id"]])
    with sqlite3.connect(tmp_path / "private" / "control.sqlite3") as connection:
        connection.execute("UPDATE grants SET parent_id = ? WHERE id = ?", (own["id"], own["id"]))
    with pytest.raises(Error):
        store.authorize(alice["clientId"], own["id"], resource["id"], "status")


def test_stopped_managed_resource_requires_approved_profile(tmp_path):
    Store, Error, _ = api()
    store = Store(tmp_path / "private" / "control.sqlite3")
    for kind, profile in [("adopted", {"fingerprint": "approved"}), ("managed", None), ("managed", {})]:
        with pytest.raises(Error):
            store.register_resource("Invalid", kind, None, profile)
    resource = store.register_resource("Stopped", "managed", None, {"serverName": "minecraft", "specDigest": "approved"})
    assert resource["containerId"] is None
    assert store.replace_container(resource["id"], None, A)["incarnation"] == 2


def test_global_job_budget_is_bounded(tmp_path):
    Store, Error, owner = api()
    store = Store(tmp_path / "private" / "control.sqlite3", clock=lambda: NOW)
    client = store.create_client("Developer")
    resources = [store.register_resource(str(index), "adopted", format(index, "064x")) for index in range(33)]
    own = grant(store, owner, client["clientId"], [item["id"] for item in resources])
    for resource in resources[:32]:
        store.accept_job(client["clientId"], own["id"], resource["id"], "start")
    with pytest.raises(Error) as failure:
        store.accept_job(client["clientId"], own["id"], resources[32]["id"], "start")
    assert failure.value.code == "conflict"


def test_revoked_issuer_disables_otherwise_active_descendant(tmp_path):
    store, Error, owner, alice, bob, resource, _, _ = prepared(tmp_path)
    parent = grant(store, owner, alice["clientId"], [resource["id"]], can_delegate=True, depth=2)
    child = store.issue_grant(alice["clientId"], bob["clientId"], [resource["id"]], ["status"], NOW + 100,
                              parent_id=parent["id"])
    store.revoke_client(owner, alice["clientId"])
    with pytest.raises(Error):
        store.authorize(bob["clientId"], child["id"], resource["id"], "status")
    assert store.effective_access(bob["clientId"])["resources"] == []


def _accept_from_process(path, actor, grant_id, resource_id, barrier, results):
    Store, Error, _ = api()
    store = Store(path, clock=lambda: NOW)
    barrier.wait(timeout=5)
    try:
        store.accept_job(actor, grant_id, resource_id, "start")
        results.put("accepted")
    except Error as error:
        results.put(error.code)


def test_active_job_limit_is_cross_process(tmp_path):
    store, _, owner, alice, _, resource, _, _ = prepared(tmp_path)
    own = grant(store, owner, alice["clientId"], [resource["id"]])
    context = multiprocessing.get_context("spawn")
    barrier, results = context.Barrier(2), context.Queue()
    workers = [context.Process(target=_accept_from_process, args=(
        str(tmp_path / "private" / "control.sqlite3"), alice["clientId"], own["id"], resource["id"],
        barrier, results)) for _ in range(2)]
    try:
        for worker in workers:
            worker.start()
        outcomes = [results.get(timeout=7) for _ in workers]
        assert sorted(outcomes) == ["accepted", "conflict"]
        for worker in workers:
            worker.join(timeout=2)
            assert worker.exitcode == 0
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.terminate()
                worker.join(timeout=2)
        results.close()


def test_owner_revokes_all_access_before_resource_transfer(tmp_path):
    import time
    Store, ControlError, OWNER = api()
    store = Store(tmp_path / 'private' / 'state.db')
    client = store.create_client('Recipient')
    resource = store.register_resource('Server', 'adopted', 'a' * 64)
    grant = store.issue_grant(OWNER, client['clientId'], [resource['id']], ['status'], time.time() + 300)
    with pytest.raises(ControlError):
        store.revoke_resource_access(client['clientId'], resource['id'])
    store.revoke_resource_access(OWNER, resource['id'])
    with pytest.raises(ControlError):
        store.authorize(client['clientId'], grant['id'], resource['id'], 'status')
    assert store.effective_access(OWNER)['grants'][0]['revoked'] is True


def test_issued_grant_history_is_bounded_without_hiding_active_children(tmp_path):
    store, _, owner, alice, bob, resource, _, _ = prepared(tmp_path)
    parent = grant(store, owner, alice['clientId'], [resource['id']], can_delegate=True, depth=3)
    for _ in range(135):
        child = grant(store, alice['clientId'], bob['clientId'], [resource['id']], parent_id=parent['id'])
        store.revoke_grant(alice['clientId'], child['id'])
    live = grant(store, alice['clientId'], bob['clientId'], [resource['id']], parent_id=parent['id'])
    listing = store.effective_access(alice['clientId'])
    assert len(listing['issuedGrants']) == 129
    assert any(item['id'] == live['id'] and item['active'] for item in listing['issuedGrants'])
    assert listing['issuedHistoryTruncated'] is True


def test_child_grant_audit_identifies_issuer_recipient_and_parent(tmp_path):
    store, _, owner, alice, bob, resource, _, _ = prepared(tmp_path)
    parent = grant(store, owner, alice['clientId'], [resource['id']], can_delegate=True, depth=3)
    child = grant(store, alice['clientId'], bob['clientId'], [resource['id']], parent_id=parent['id'])
    row = next(item for item in store.audit_entries() if item['event'] == 'grant-issued' and item['target'] == child['id'])
    assert row['issuer'] == alice['clientId'] and row['recipient'] == bob['clientId']
    assert row['parentId'] == parent['id']


def test_valid_grant_graph_cannot_lock_clients_out_by_exceeding_response_size(tmp_path):
    store, Error, owner, alice, _, _, _, _ = prepared(tmp_path)
    resources = [store.register_resource(('😀' * 248)+str(index), 'adopted', format(index+1000,'064x'))['id'] for index in range(192)]
    grant(store, owner, alice['clientId'], resources[:64])
    grant(store, owner, alice['clientId'], resources[64:128])
    with pytest.raises(Error):
        grant(store, owner, alice['clientId'], resources[128:])
    encoded = json.dumps(store.effective_access(alice['clientId']), separators=(',',':')).encode()
    assert len(encoded) <= 512 * 1024
    assert len(store.effective_access(alice['clientId'])['resources']) == 128


def test_owner_inventory_is_explicitly_paginated(tmp_path):
    store, _, owner, _, _, _, _, _ = prepared(tmp_path)
    for index in range(70):
        store.register_resource('Inventory '+str(index),'adopted',format(index+1000,'064x'))
    first = store.effective_access(owner, limit=32)
    second = store.effective_access(owner, offset=first['page']['nextOffset'], limit=32)
    assert len(first['resources']) == len(second['resources']) == 32
    assert not {row['id'] for row in first['resources']} & {row['id'] for row in second['resources']}


@pytest.mark.parametrize("end_access", ["revoke-grant", "revoke-client", "expire"])
def test_queued_job_is_authorized_again_when_it_starts(tmp_path, end_access):
    from core.control.service import Broker
    store, _, owner, alice, _, resource, _, clock = prepared(tmp_path)
    own = grant(store, owner, alice["clientId"], [resource["id"]])
    job = store.accept_job(alice["clientId"], own["id"], resource["id"], "stop")
    if end_access == "revoke-grant":
        store.revoke_grant(owner, own["id"])
    elif end_access == "revoke-client":
        store.revoke_client(owner, alice["clientId"])
    else:
        clock[0] = NOW + 3601
    performed = []
    class Runtime:
        def perform(self, resource_row, action):
            performed.append(action)
            return {"containerId": resource_row["containerId"], "running": False}
    broker = Broker(store, Runtime())
    try:
        broker.run_job(job, store.get_resource(resource["id"]), "stop")
    finally:
        broker.workers.shutdown(wait=True)
    assert performed == []
    assert store.get_job(owner, job["id"])["status"] == "failed"
