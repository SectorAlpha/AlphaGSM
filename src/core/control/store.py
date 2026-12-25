"""Private SQLite policy with transactional, fail-closed authorization."""

# Keep all grant-edge constraints together for an auditable fail-closed predicate.
# pylint: disable=too-many-boolean-expressions
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager

from core.control.errors import ControlError
from utils.state_io import make_state_dirs

OWNER = "owner"
ACTIONS = frozenset({"status", "logs", "start", "stop", "restart"})
MAX_DEPTH = 4
MAX_RESOURCES = 64
MAX_ROOT_LIFETIME = 30 * 86400
_CONTAINER_ID = re.compile(r"[a-f0-9]{64}\Z")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS clients (
 id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_digest TEXT NOT NULL,
 revoked INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS resources (
 id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, kind TEXT NOT NULL,
 container_id TEXT UNIQUE, incarnation INTEGER NOT NULL DEFAULT 1, profile TEXT
);
CREATE TABLE IF NOT EXISTS grants (
 id TEXT PRIMARY KEY, issuer TEXT NOT NULL,
 recipient TEXT NOT NULL REFERENCES clients(id), parent_id TEXT REFERENCES grants(id),
 resources TEXT NOT NULL, actions TEXT NOT NULL, expires_at REAL NOT NULL,
 can_delegate INTEGER NOT NULL, depth INTEGER NOT NULL, revoked INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS jobs (
 id TEXT PRIMARY KEY, resource_id TEXT NOT NULL REFERENCES resources(id),
 actor TEXT NOT NULL, grant_id TEXT REFERENCES grants(id), action TEXT NOT NULL,
 status TEXT NOT NULL, created_at REAL NOT NULL, error TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_job_per_resource ON jobs(resource_id)
 WHERE status IN ('queued', 'running');
CREATE TABLE IF NOT EXISTS audit (
 id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp REAL NOT NULL, actor TEXT NOT NULL,
 event TEXT NOT NULL, target TEXT, outcome TEXT NOT NULL
);
"""


class Store:
    """Each operation has its own connection and a serialized transaction."""

    def __init__(self, path, clock=time.time):
        self.path = Path(os.path.abspath(os.fspath(path)))
        self.clock = clock
        self._prepare_path()
        try:
            connection = self._connect()
            try:
                connection.executescript(_SCHEMA)
            finally:
                connection.close()
        except sqlite3.Error as error:
            raise ControlError("unavailable") from error

    def _prepare_path(self):
        try:
            for component in [self.path, *self.path.parents]:
                if component.is_symlink():
                    raise ControlError("invalid")
            make_state_dirs(self.path.parent)
            if not self.path.parent.is_dir():
                raise ControlError("invalid")
            os.chmod(self.path.parent, 0o700)
            descriptor = os.open(self.path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
            try:
                os.fchmod(descriptor, 0o600)
            finally:
                os.close(descriptor)
            if not self.path.is_file():
                raise ControlError("invalid")
        except OSError as error:
            raise ControlError("unavailable") from error

    def _connect(self):
        if any(component.is_symlink() for component in [self.path, *self.path.parents]):
            raise ControlError("unavailable")
        connection = sqlite3.connect(str(self.path), timeout=1, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 1000")
        return connection

    @contextmanager
    def _transaction(self, actor=OWNER):
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except ControlError:
            connection.rollback()
            try:
                connection.execute("BEGIN IMMEDIATE")
                self._audit(connection, actor, "denied", None, "denied")
                connection.commit()
            except sqlite3.Error:
                connection.rollback()
            raise
        except sqlite3.IntegrityError as error:
            connection.rollback()
            raise ControlError("conflict") from error
        except (sqlite3.Error, ValueError, TypeError, KeyError, OverflowError) as error:
            connection.rollback()
            raise ControlError("unavailable") from error
        finally:
            connection.close()

    def _now(self):
        now = self.clock()
        if type(now) not in (int, float) or not math.isfinite(now):
            raise ControlError("unavailable")
        return now

    def _audit(self, connection, actor, event, target=None, outcome="allowed"):
        known = actor == OWNER or (isinstance(actor, str) and connection.execute(
            "SELECT 1 FROM clients WHERE id = ?", (actor,)).fetchone())
        connection.execute("INSERT INTO audit(timestamp, actor, event, target, outcome) VALUES (?, ?, ?, ?, ?)",
                           (self._now(), actor if known else "unknown", event, target, outcome))

    @staticmethod
    def _text(value, limit=256):
        if not isinstance(value, str) or not value.strip() or len(value) > limit or any(ord(c) < 32 for c in value):
            raise ControlError("invalid")
        return value

    @staticmethod
    def _owner(actor):
        if actor != OWNER:
            raise ControlError("denied")

    @staticmethod
    def _container(value, optional=False):
        if optional and value is None:
            return
        if not isinstance(value, str) or not _CONTAINER_ID.fullmatch(value):
            raise ControlError("invalid")

    @staticmethod
    def _set(value, limit):
        if not isinstance(value, (list, tuple, set, frozenset)) or not value or len(value) > limit:
            raise ControlError("invalid")
        if any(not isinstance(item, str) or not item or len(item) > 256 for item in value):
            raise ControlError("invalid")
        return sorted(set(value))

    @staticmethod
    def _active_client(connection, client):
        if not isinstance(client, str) or client == OWNER:
            raise ControlError("denied")
        row = connection.execute("SELECT revoked FROM clients WHERE id = ?", (client,)).fetchone()
        if row is None or row["revoked"] != 0:
            raise ControlError("denied")

    def create_client(self, name, actor=OWNER):
        with self._transaction(actor) as connection:
            self._owner(actor)
            self._text(name)
            client_id, credential = secrets.token_hex(16), secrets.token_urlsafe(32)
            digest = hashlib.sha256(credential.encode("utf-8")).hexdigest()
            connection.execute("INSERT INTO clients(id, name, credential_digest) VALUES (?, ?, ?)",
                               (client_id, name, digest))
            self._audit(connection, actor, "client-created", client_id)
            return {"clientId": client_id, "credential": credential}

    def authenticate(self, client_id, credential):
        with self._transaction(client_id) as connection:
            self._active_client(connection, client_id)
            if not isinstance(credential, str) or len(credential) > 4096:
                raise ControlError("denied")
            row = connection.execute("SELECT credential_digest FROM clients WHERE id = ?", (client_id,)).fetchone()
            digest = hashlib.sha256(credential.encode("utf-8")).hexdigest()
            if not hmac.compare_digest(row["credential_digest"], digest):
                raise ControlError("denied")
            return client_id

    def revoke_client(self, actor, client_id):
        with self._transaction(actor) as connection:
            self._owner(actor)
            self._active_client(connection, client_id)
            connection.execute("UPDATE clients SET revoked = 1 WHERE id = ?", (client_id,))
            self._audit(connection, actor, "client-revoked", client_id)

    @staticmethod
    def _resource(row, include_profile=True):
        result = {"id": row["id"], "name": row["name"], "kind": row["kind"],
                  "containerId": row["container_id"], "incarnation": row["incarnation"]}
        if include_profile:
            result["profile"] = json.loads(row["profile"]) if row["profile"] is not None else None
        return result

    def register_resource(self, name, kind, container_id, profile=None, actor=OWNER):
        with self._transaction(actor) as connection:
            self._owner(actor)
            self._text(name)
            if kind not in ("managed", "adopted"):
                raise ControlError("invalid")
            if container_id is None and (kind != "managed" or not isinstance(profile, dict) or not profile):
                raise ControlError("invalid")
            self._container(container_id, optional=kind == "managed")
            if profile is not None and not isinstance(profile, dict):
                raise ControlError("invalid")
            try:
                encoded_profile = json.dumps(profile, allow_nan=False) if profile is not None else None
            except (TypeError, ValueError) as error:
                raise ControlError("invalid") from error
            resource_id = secrets.token_hex(16)
            connection.execute("INSERT INTO resources(id, name, kind, container_id, profile) VALUES (?, ?, ?, ?, ?)",
                               (resource_id, name, kind, container_id, encoded_profile))
            self._audit(connection, actor, "resource-registered", resource_id)
            return self._resource(self._resource_row(connection, resource_id))

    @staticmethod
    def _resource_row(connection, resource_id):
        if not isinstance(resource_id, str):
            raise ControlError("denied")
        row = connection.execute("SELECT * FROM resources WHERE id = ?", (resource_id,)).fetchone()
        if row is None:
            raise ControlError("denied")
        return row

    def get_resource(self, resource_id):
        """Trusted internal lookup; includes managed runtime profile."""
        with self._transaction() as connection:
            return self._resource(self._resource_row(connection, resource_id))

    def list_resources(self):
        """Trusted internal lookup; service must authorize before exposing it."""
        with self._transaction() as connection:
            return [self._resource(row) for row in connection.execute("SELECT * FROM resources ORDER BY id")]

    def replace_container(self, resource_id, expected_id, new_id, fingerprint=None):
        """Trusted managed-runtime compare-and-swap, including removal."""
        with self._transaction() as connection:
            self._container(expected_id, optional=True)
            self._container(new_id, optional=True)
            row = self._resource_row(connection, resource_id)
            if row["kind"] != "managed":
                raise ControlError("denied")
            if row["container_id"] != expected_id:
                raise ControlError("conflict")
            if fingerprint is not None:
                profile = json.loads(row["profile"])
                profile["containerFingerprint"] = fingerprint
                connection.execute("UPDATE resources SET profile = ? WHERE id = ?",
                                   (json.dumps(profile), resource_id))
            if expected_id != new_id:
                connection.execute("UPDATE resources SET container_id = ?, incarnation = incarnation + 1 WHERE id = ?",
                                   (new_id, resource_id))
                self._audit(connection, OWNER, "container-replaced", resource_id)
            return self._resource(self._resource_row(connection, resource_id))

    @staticmethod
    def _grant(row):
        return {"id": row["id"], "issuer": row["issuer"], "recipient": row["recipient"],
                "parentId": row["parent_id"], "resources": json.loads(row["resources"]),
                "actions": json.loads(row["actions"]), "expiresAt": row["expires_at"],
                "canDelegate": bool(row["can_delegate"]), "depth": row["depth"],
                "revoked": bool(row["revoked"])}

    @staticmethod
    def _grant_row(connection, grant_id):
        if not isinstance(grant_id, str):
            raise ControlError("denied")
        row = connection.execute("SELECT * FROM grants WHERE id = ?", (grant_id,)).fetchone()
        if row is None:
            raise ControlError("denied")
        return row

    def get_grant(self, grant_id):
        """Trusted internal lookup; authorization always rechecks live state."""
        with self._transaction() as connection:
            return self._grant(self._grant_row(connection, grant_id))

    def _chain(self, connection, grant_id):
        """Validate each edge and principal, including corrupted persisted chains."""
        chain, seen = [], set()
        current = grant_id
        while current is not None:
            if current in seen or len(chain) >= MAX_DEPTH:
                raise ControlError("denied")
            seen.add(current)
            row = self._grant_row(connection, current)
            if row["revoked"] != 0 or row["expires_at"] <= self._now():
                raise ControlError("denied")
            self._active_client(connection, row["recipient"])
            if row["issuer"] != OWNER:
                self._active_client(connection, row["issuer"])
            item = self._grant(row)
            if ((not isinstance(item["depth"], int) or isinstance(item["depth"], bool)) or not 1 <= item["depth"] <= MAX_DEPTH
                    or row["can_delegate"] not in (0, 1)
                    or item["canDelegate"] and item["depth"] == 1
                    or type(item["expiresAt"]) not in (int, float) or not math.isfinite(item["expiresAt"])):
                raise ControlError("denied")
            try:
                if self._set(item["resources"], MAX_RESOURCES) != item["resources"]:
                    raise ControlError("denied")
                if self._set(item["actions"], len(ACTIONS)) != item["actions"] or not set(item["actions"]) <= ACTIONS:
                    raise ControlError("denied")
                for resource_id in item["resources"]:
                    self._resource_row(connection, resource_id)
            except (ControlError, TypeError, ValueError) as error:
                raise ControlError("denied") from error
            if chain:
                child = chain[-1]
                if (child["issuer"] != item["recipient"] or not item["canDelegate"]
                        or child["depth"] > item["depth"] - 1
                        or child["expiresAt"] > item["expiresAt"]
                        or not set(child["resources"]) <= set(item["resources"])
                        or not set(child["actions"]) <= set(item["actions"])):
                    raise ControlError("denied")
            chain.append(item)
            current = item["parentId"]
        if not chain or chain[-1]["issuer"] != OWNER:
            raise ControlError("denied")
        return chain

    def issue_grant(self, actor, recipient, resources, actions, expires_at, parent_id=None,
                    can_delegate=False, depth=1):
        with self._transaction(actor) as connection:
            resource_ids = self._set(resources, MAX_RESOURCES)
            action_ids = self._set(actions, len(ACTIONS))
            if (not set(action_ids) <= ACTIONS or not isinstance(can_delegate, bool)
                    or (not isinstance(depth, int) or isinstance(depth, bool)) or not 1 <= depth <= MAX_DEPTH
                    or can_delegate and depth == 1
                    or type(expires_at) not in (int, float) or not math.isfinite(expires_at)
                    or expires_at <= self._now()):
                raise ControlError("invalid")
            self._active_client(connection, recipient)
            for resource_id in resource_ids:
                self._resource_row(connection, resource_id)
            if actor == OWNER:
                if parent_id is not None or expires_at > self._now() + MAX_ROOT_LIFETIME:
                    raise ControlError("invalid")
            else:
                self._active_client(connection, actor)
                parent = self._chain(connection, parent_id)[0]
                if (parent["recipient"] != actor or not parent["canDelegate"]
                        or depth > parent["depth"] - 1 or expires_at > parent["expiresAt"]
                        or not set(resource_ids) <= set(parent["resources"])
                        or not set(action_ids) <= set(parent["actions"])):
                    raise ControlError("denied")
            active_received, active_issued, accessible = 0, 0, set(resource_ids)
            for row in connection.execute("SELECT * FROM grants WHERE revoked=0 AND expires_at>? AND (recipient=? OR issuer=?)",
                                          (self._now(), recipient, actor)):
                try:
                    existing = self._chain(connection, row["id"])[0]
                except ControlError:
                    continue
                if existing["recipient"] == recipient:
                    active_received += 1
                    accessible.update(existing["resources"])
                if actor != OWNER and existing["issuer"] == actor:
                    active_issued += 1
            if active_received >= 256 or active_issued >= 256 or len(accessible) > 256:
                raise ControlError("conflict")
            grant_id = secrets.token_hex(16)
            connection.execute("""INSERT INTO grants(id, issuer, recipient, parent_id, resources,
                actions, expires_at, can_delegate, depth) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                               (grant_id, actor, recipient, parent_id, json.dumps(resource_ids),
                                json.dumps(action_ids), expires_at, int(can_delegate), depth))
            # Bound the complete graph, including repeated resource/grant edges and
            # escaped Unicode, before committing authority that clients cannot list.
            for principal in {recipient, actor} - {OWNER}:
                view = self._effective_access(connection, principal)
                if len(json.dumps(view, separators=(",", ":"), allow_nan=False).encode("utf-8")) > 512 * 1024:
                    raise ControlError("conflict")
            self._audit(connection, actor, "grant-issued", grant_id)
            return self._grant(self._grant_row(connection, grant_id))

    def _authorize(self, connection, actor, grant_id, resource_id, action):
        if not isinstance(action, str) or action not in ACTIONS:
            raise ControlError("denied")
        self._resource_row(connection, resource_id)
        if actor == OWNER:
            return None
        self._active_client(connection, actor)
        grant = self._chain(connection, grant_id)[0]
        if grant["recipient"] != actor or resource_id not in grant["resources"] or action not in grant["actions"]:
            raise ControlError("denied")
        return grant

    def authorize(self, actor, grant_id, resource_id, action):
        with self._transaction(actor) as connection:
            return self._authorize(connection, actor, grant_id, resource_id, action)

    def revoke_grant(self, actor, grant_id):
        with self._transaction(actor) as connection:
            row = self._grant_row(connection, grant_id)
            if actor != OWNER:
                self._active_client(connection, actor)
                if row["issuer"] != actor:
                    raise ControlError("denied")
            connection.execute("UPDATE grants SET revoked = 1 WHERE id = ?", (grant_id,))
            self._audit(connection, actor, "grant-revoked", grant_id)

    def revoke_resource_access(self, actor, resource_id):
        """Owner preparation for offline ownership transfer; descendants fail closed."""
        with self._transaction(actor) as connection:
            self._owner(actor)
            self._resource_row(connection, resource_id)
            for row in connection.execute("SELECT id, resources FROM grants").fetchall():
                if resource_id in json.loads(row["resources"]):
                    connection.execute("UPDATE grants SET revoked = 1 WHERE id = ?", (row["id"],))
            self._audit(connection, actor, "resource-access-revoked", resource_id)

    def reconcile_resource(self, actor, resource_id, expected_id, item):
        """Explicit owner reapproval after failure; discard every previous grant."""
        with self._transaction(actor) as connection:
            self._owner(actor)
            row = self._resource_row(connection, resource_id)
            if row["kind"] != "managed" or row["container_id"] != expected_id:
                raise ControlError("conflict")
            if connection.execute("SELECT 1 FROM jobs WHERE resource_id = ? AND status IN ('queued','running')", (resource_id,)).fetchone():
                raise ControlError("conflict")
            self._container(item["containerId"], optional=True)
            for grant in connection.execute("SELECT id, resources FROM grants").fetchall():
                if resource_id in json.loads(grant["resources"]):
                    connection.execute("UPDATE grants SET revoked = 1 WHERE id = ?", (grant["id"],))
            connection.execute("UPDATE resources SET container_id=?, profile=?, incarnation=incarnation+1 WHERE id=?",
                               (item["containerId"], json.dumps(item["profile"]), resource_id))
            self._audit(connection, actor, "resource-reconciled", resource_id)
            return self._resource(self._resource_row(connection, resource_id), False)

    def effective_access(self, actor, offset=0, limit=64):
        with self._transaction(actor) as connection:
            return self._effective_access(connection, actor, offset, limit)

    def _effective_access(self, connection, actor, offset=0, limit=64):
        if (not isinstance(offset, int) or isinstance(offset, bool) or offset < 0
                or not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 64):
            raise ControlError("invalid")
        if actor != OWNER and (offset != 0 or limit != 64):
            raise ControlError("denied")
        if actor == OWNER:
            grants = [self._grant(row) for row in connection.execute("SELECT * FROM grants ORDER BY rowid LIMIT ? OFFSET ?", (limit, offset))]
            for grant in grants:
                try:
                    self._chain(connection, grant["id"])
                    grant["active"] = True
                except ControlError:
                    grant["active"] = False
            resources = [self._resource(row, False) for row in connection.execute("SELECT * FROM resources ORDER BY rowid LIMIT ? OFFSET ?", (limit, offset))]
            for resource in resources:
                resource.update(actions=sorted(ACTIONS), grants=[item["id"] for item in grants
                                                                if item["active"] and resource["id"] in item["resources"]])
            count = max(connection.execute("SELECT count(*) FROM resources").fetchone()[0],
                        connection.execute("SELECT count(*) FROM grants").fetchone()[0])
            return {"resources": resources, "grants": grants,
                    "page": {"offset": offset, "limit": limit,
                             "nextOffset": offset + limit if offset + limit < count else None}}
        self._active_client(connection, actor)
        grants = []
        for row in connection.execute("SELECT * FROM grants WHERE recipient = ? ORDER BY id", (actor,)):
            try:
                grants.append(self._chain(connection, row["id"])[0])
            except ControlError:
                continue
        by_resource = {}
        for grant in grants:
            for resource_id in grant["resources"]:
                resource = by_resource.setdefault(resource_id, self._resource(
                    self._resource_row(connection, resource_id), False))
                resource["actions"] = sorted(set(resource.get("actions", [])) | set(grant["actions"]))
                resource.setdefault("grants", []).append(grant["id"])
        issued = []
        for row in connection.execute("SELECT * FROM grants WHERE issuer = ? ORDER BY rowid", (actor,)):
            item = self._grant(row)
            try:
                self._chain(connection, item["id"])
                item["active"] = True
            except ControlError:
                item["active"] = False
            issued.append(item)
        active_issued = [item for item in issued if item["active"]]
        inactive_issued = [item for item in issued if not item["active"]]
        return {"resources": list(by_resource.values()), "grants": grants,
                "issuedGrants": active_issued + inactive_issued[-128:],
                "issuedHistoryTruncated": len(inactive_issued) > 128}


    @staticmethod
    def _job(row):
        return {"id": row["id"], "resourceId": row["resource_id"], "actor": row["actor"],
                "grantId": row["grant_id"], "action": row["action"], "status": row["status"],
                "createdAt": row["created_at"], "error": row["error"]}

    @staticmethod
    def _job_row(connection, job_id):
        if not isinstance(job_id, str):
            raise ControlError("denied")
        row = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise ControlError("denied")
        return row

    def accept_job(self, actor, grant_id, resource_id, action):
        with self._transaction(actor) as connection:
            self._authorize(connection, actor, grant_id, resource_id, action)
            active = connection.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('queued', 'running')").fetchone()[0]
            if active >= 32:
                raise ControlError("conflict")
            job_id = secrets.token_hex(16)
            connection.execute("""INSERT INTO jobs(id, resource_id, actor, grant_id, action, status, created_at)
                VALUES (?, ?, ?, ?, ?, 'queued', ?)""",
                               (job_id, resource_id, actor, None if actor == OWNER else grant_id, action, self._now()))
            self._audit(connection, actor, "job-accepted", job_id)
            return self._job(self._job_row(connection, job_id))

    def mark_job_running(self, job_id):
        """Start a queued job only if its actor is still authorized for it.

        A job can wait in the worker queue after acceptance, so the grant chain,
        client and expiry are checked again in the same transaction that starts it.
        Returns False (and fails the job) when access ended while it was queued.
        """
        with self._transaction() as connection:
            job = self._job_row(connection, job_id)
            if job["status"] != "queued":
                raise ControlError("conflict")
            try:
                self._authorize(connection, job["actor"], job["grant_id"], job["resource_id"], job["action"])
            except ControlError:
                connection.execute("UPDATE jobs SET status = 'failed', error = ? WHERE id = ?",
                                   ("Access ended before the job started.", job_id))
                self._audit(connection, OWNER, "job-denied", job_id, outcome="denied")
                return False
            connection.execute("UPDATE jobs SET status = 'running' WHERE id = ?", (job_id,))
            self._audit(connection, OWNER, "job-running", job_id)
            return True

    def finish_job(self, job_id, success, error=None):
        with self._transaction() as connection:
            job = self._job_row(connection, job_id)
            if not isinstance(success, bool):
                raise ControlError("invalid")
            if job["status"] not in ("queued", "running"):
                raise ControlError("conflict")
            connection.execute("UPDATE jobs SET status = ?, error = ? WHERE id = ?",
                               ("completed" if success else "failed", None if success else "Operation failed.", job_id))
            self._audit(connection, OWNER, "job-completed" if success else "job-failed", job_id)

    def recover_jobs(self):
        with self._transaction() as connection:
            jobs = list(connection.execute("SELECT id FROM jobs WHERE status IN ('queued', 'running')"))
            connection.execute("UPDATE jobs SET status = 'failed', error = 'Interrupted by broker restart.' "
                               "WHERE status IN ('queued', 'running')")
            for job in jobs:
                self._audit(connection, OWNER, "job-interrupted", job["id"])
            return len(jobs)

    def get_job(self, actor, job_id):
        with self._transaction(actor) as connection:
            job = self._job_row(connection, job_id)
            if actor != OWNER:
                if job["actor"] != actor:
                    raise ControlError("denied")
                self._authorize(connection, actor, job["grant_id"], job["resource_id"], job["action"])
            return self._job(job)

    def audit_entries(self, actor=OWNER):
        with self._transaction(actor) as connection:
            self._owner(actor)
            entries = [dict(row) for row in connection.execute("SELECT * FROM audit ORDER BY id DESC LIMIT 500")]
            for item in entries:
                if item["event"] in ("grant-issued", "grant-revoked"):
                    grant = connection.execute("SELECT issuer, recipient, parent_id FROM grants WHERE id=?", (item["target"],)).fetchone()
                    if grant:
                        item.update(issuer=grant["issuer"], recipient=grant["recipient"], parentId=grant["parent_id"])
            return list(reversed(entries))
