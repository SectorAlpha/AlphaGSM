"""Authorization-first operations shared by all control clients."""
import concurrent.futures
import os
import selectors
import time
import threading
from .errors import ControlError
from .runtime import LifecycleFailed
from .store import OWNER

ACTIONS = {"status", "logs", "start", "stop", "restart"}


class Broker:
    def __init__(self, store, runtime):
        self.store, self.runtime = store, runtime
        self.closing = threading.Event()
        self.workers = concurrent.futures.ThreadPoolExecutor(max_workers=4)

    @staticmethod
    def params(value, required=(), optional=()):
        if not isinstance(value, dict) or set(value) - set(required) - set(optional) or set(required) - set(value):
            raise ControlError("invalid_request", "The request fields are invalid.")
        return value

    def request(self, request, owner):
        if not isinstance(request, dict) or set(request) - {"protocolVersion", "operation", "params", "clientId", "credential"}:
            raise ControlError("invalid_request", "The request fields are invalid.")
        if (not isinstance(request.get("protocolVersion", 1), int) or isinstance(request.get("protocolVersion", 1), bool)) or request.get("protocolVersion", 1) != 1 or not isinstance(request.get("operation"), str):
            raise ControlError("unsupported", "This control protocol is unavailable.")
        p = request.get("params", {})
        if not isinstance(p, dict) or any(k in request and not isinstance(request[k], str) for k in ("clientId", "credential")):
            raise ControlError("invalid_request", "The request fields are invalid.")
        if request["operation"] == "capabilities":
            self.params(p)
            return None, p
        if owner:
            if "clientId" in request or "credential" in request:
                raise ControlError("invalid_request", "Owner and delegated connections must remain separate.")
            return OWNER, p
        return self.store.authenticate(request.get("clientId"), request.get("credential")), p

    def dispatch(self, request, owner=False):
        actor, p = self.request(request, owner)
        operation = request["operation"]
        if operation == "capabilities":
            return {"protocolVersion": 1, "operations": sorted(ACTIONS), "delegation": True, "owner": owner, "managedModules": ["mumbleserver"]}
        if operation == "access.list":
            self.params(p, optional=("offset", "limit") if owner else ())
            return self.store.effective_access(actor, offset=p.get("offset", 0), limit=p.get("limit", 64))
        if operation == "client.create":
            self.owner(actor)
            self.params(p, ("name",))
            return self.store.create_client(p["name"])
        if operation == "client.revoke":
            self.owner(actor)
            self.params(p, ("clientId",))
            self.store.revoke_client(actor, p["clientId"])
            return {"revoked": True}
        if operation == "resource.adopt":
            self.owner(actor)
            self.params(p, ("name", "containerId"))
            profile = self.runtime.adopt(p["containerId"])
            return self.store.register_resource(p["name"], "adopted", p["containerId"], profile)
        if operation == "resource.register":
            self.owner(actor)
            self.params(p, ("serverName",))
            item = self.runtime.managed_profile(p["serverName"])
            return self.store.register_resource(item["name"], "managed", item["containerId"], item["profile"])
        if operation == "resource.revoke-access":
            self.owner(actor)
            self.params(p, ("resourceId",))
            self.store.revoke_resource_access(actor, p["resourceId"])
            return {"revoked": True}
        if operation == "resource.reconcile":
            self.owner(actor)
            self.params(p, ("resourceId",))
            resource = self.store.get_resource(p["resourceId"])
            if resource["kind"] != "managed":
                raise ControlError("unsupported")
            item = self.runtime.managed_profile(resource["profile"]["serverName"])
            return self.store.reconcile_resource(actor, resource["id"], resource["containerId"], item)
        if operation == "grant.issue":
            self.params(p, ("recipient", "resources", "actions", "expiresAt"), ("parentId", "canDelegate", "depth"))
            return self.store.issue_grant(actor, p["recipient"], p["resources"], p["actions"], p["expiresAt"], parent_id=p.get("parentId"), can_delegate=p.get("canDelegate", False), depth=p.get("depth", 1))
        if operation == "grant.revoke":
            self.params(p, ("grantId",))
            self.store.revoke_grant(actor, p["grantId"])
            return {"revoked": True}
        if operation == "audit.list":
            self.owner(actor)
            self.params(p)
            return self.store.audit_entries()
        if operation == "job.get":
            self.params(p, ("jobId",))
            return self.store.get_job(actor, p["jobId"])
        if operation.startswith("server.") and operation[7:] in ACTIONS:
            action = operation[7:]
            self.params(p, ("resourceId",) if owner else ("resourceId", "grantId"), ("grantId", "lines") if owner else ("lines",))
            self.store.authorize(actor, p.get("grantId"), p["resourceId"], action)
            resource = self.store.get_resource(p["resourceId"])
            if action == "status":
                state = self.runtime.perform(resource, action)
                return {"containerId": state["containerId"], "running": state["running"]}
            if action == "logs":
                return {"text": self.runtime.logs(resource, self.lines(p))}
            job = self.store.accept_job(actor, p.get("grantId"), p["resourceId"], action)
            self.workers.submit(self.run_job, job, resource, action)
            return job
        raise ControlError("forbidden", "This operation is not permitted.")

    def run_job(self, job, resource, action):
        try:
            if not self.store.mark_job_running(job["id"]):
                return
            try:
                result = self.runtime.perform(resource, action)
            except LifecycleFailed as error:
                # The new container exists even though the action failed.
                self._record_container(resource, error.result)
                raise
            self._record_container(resource, result)
            self.store.finish_job(job["id"], True)
        except Exception:
            self.store.finish_job(job["id"], False, "The server action failed. Ask the owner to review its runtime.")

    def _record_container(self, resource, result):
        if result["containerId"] != resource["containerId"]:
            self.store.replace_container(resource["id"], resource["containerId"], result["containerId"],
                                         fingerprint=result.get("fingerprint"))

    def follow(self, request, write, owner=False):
        actor, p = self.request(request, owner)
        if request["operation"] != "logs.follow":
            raise ControlError("forbidden", "This stream is unavailable.")
        self.params(p, ("resourceId",) if owner else ("resourceId", "grantId"), ("grantId", "lines") if owner else ("lines",))
        self.store.authorize(actor, p.get("grantId"), p["resourceId"], "logs")
        child = self.runtime.follow(self.store.get_resource(p["resourceId"]), self.lines(p))
        selector = selectors.DefaultSelector()
        deadline, total = time.monotonic() + 60, 0
        try:
            selector.register(child.stdout, selectors.EVENT_READ)
            write({"ok": True, "event": "connected"})
            while not self.closing.is_set() and time.monotonic() < deadline:
                self.store.authorize(actor, p.get("grantId"), p["resourceId"], "logs")
                if not selector.select(timeout=1):
                    write({"ok": True, "event": "heartbeat"})
                    continue
                data = os.read(child.stdout.fileno(), 8192)
                if not data:
                    break
                total += len(data)
                if total > 1024 * 1024:
                    raise ControlError("output_limit", "Reconnect to continue reading logs.")
                write({"ok": True, "event": "log", "text": data.decode("utf-8", errors="replace")})
            write({"ok": True, "event": "end"})
        finally:
            selector.close()
            child.kill()
            child.wait(timeout=3)
            child.stdout.close()

    @staticmethod
    def lines(p):
        value = p.get("lines", 100)
        if (not isinstance(value, int) or isinstance(value, bool)) or not 1 <= value <= 200:
            raise ControlError("invalid_request", "Choose between 1 and 200 log lines.")
        return value

    @staticmethod
    def owner(actor):
        if actor != OWNER:
            raise ControlError("forbidden", "Only the owner can perform this operation.")

    def close(self):
        self.closing.set()
        self.workers.shutdown(wait=True)
