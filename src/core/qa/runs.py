"""Private transactional ownership records; IDs cannot be replaced after attachment."""
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time
import uuid


class Registry:
    def __init__(self, directory):
        self.directory = Path(directory).absolute()
        if any(part.is_symlink() for part in [self.directory, *self.directory.parents]):
            raise ValueError('symlink-state-denied')
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = self.directory.stat()
        if info.st_mode & 0o077 or (hasattr(os, 'getuid') and info.st_uid != os.getuid()):
            raise ValueError('private-state-required')
        path = self.directory / 'runs.sqlite3'
        descriptor = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        try:
            if os.fstat(descriptor).st_mode & 0o077:
                raise ValueError('private-state-required')
        finally:
            os.close(descriptor)
        with self.connect() as connection:
            connection.execute('CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, record TEXT NOT NULL)')

    def connect(self):
        return sqlite3.connect(self.directory / 'runs.sqlite3', timeout=10)

    def reserve(self, run_id, provider, lease, now=None):
        if not re.fullmatch(r'qa-[a-z0-9-]{1,48}', run_id) or provider not in {'container', 'libvirt', 'multipass', 'windows-sandbox'}:
            raise ValueError('unsupported-run-identity')
        if not isinstance(lease, int) or isinstance(lease, bool) or not 30 <= lease <= 3600:
            raise ValueError('invalid-lease')
        record = {'runId': run_id, 'provider': provider, 'providerId': None, 'ownershipToken': secrets.token_hex(32), 'expiresAt': (time.time() if now is None else now) + lease, 'status': 'reserved'}
        try:
            with self.connect() as connection:
                connection.execute('BEGIN IMMEDIATE')
                if provider == 'libvirt' and connection.execute("SELECT count(*) FROM runs WHERE json_extract(record, '$.provider')='libvirt' AND json_extract(record, '$.status') IN ('active','reserved')").fetchone()[0]:
                    raise ValueError('vm-run-already-active')
                connection.execute('INSERT INTO runs VALUES (?, ?)', (run_id, json.dumps(record)))
        except sqlite3.IntegrityError as error:
            raise ValueError('run-already-exists') from error
        return record

    def attach(self, run_id, provider_id):
        with self.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            row = connection.execute('SELECT record FROM runs WHERE id=?', (run_id,)).fetchone()
            if not row:
                raise ValueError('run-unavailable')
            record = json.loads(row[0])
            if record['provider'] == 'libvirt':
                if str(uuid.UUID(provider_id)) != provider_id:
                    raise ValueError('immutable-provider-id-required')
            elif not re.fullmatch(r'[0-9a-f]{64}', provider_id):
                raise ValueError('immutable-provider-id-required')
            if record['providerId'] is not None:
                raise ValueError('provider-id-already-attached')
            record.update(providerId=provider_id, status='active')
            connection.execute('UPDATE runs SET record=? WHERE id=?', (json.dumps(record), run_id))
        return record

    def set_provider_state(self, run_id, state):
        with self.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            row = connection.execute('SELECT record FROM runs WHERE id=?', (run_id,)).fetchone()
            if not row:
                raise ValueError('run-unavailable')
            record = json.loads(row[0])
            if record['provider'] != 'libvirt' or state.get('domainUUID') != record['providerId']:
                raise ValueError('provider-state-denied')
            previous = record.get('providerState', {})
            for key, value in previous.items():
                if key == 'domainDefined' and value is False and state.get(key) is True:
                    continue
                if value is not None and state.get(key) != value:
                    raise ValueError('provider-identity-drift')
            record['providerState'] = state
            connection.execute('UPDATE runs SET record=? WHERE id=?', (json.dumps(record), run_id))

    def get(self, run_id):
        if not re.fullmatch(r'qa-[a-z0-9-]{1,48}', run_id):
            raise ValueError('invalid-run-id')
        with self.connect() as connection:
            row = connection.execute('SELECT record FROM runs WHERE id=?', (run_id,)).fetchone()
        if not row:
            raise ValueError('run-unavailable')
        return json.loads(row[0])

    def records(self):
        with self.connect() as connection:
            rows = connection.execute("SELECT record FROM runs ORDER BY "
                                      "CASE WHEN json_extract(record, '$.status')='cleaned' THEN 1 ELSE 0 END, "
                                      "json_extract(record, '$.finishedAt') DESC, id LIMIT 1000")
            return [json.loads(row[0]) for row in rows]

    def iter_expired(self, now=None, page_size=256):
        if not isinstance(page_size, int) or isinstance(page_size, bool) or not 1 <= page_size <= 1000:
            raise ValueError('invalid-page-size')
        current = time.time() if now is None else now
        after = ''
        while True:
            with self.connect() as connection:
                rows = connection.execute("SELECT id,record FROM runs WHERE id>? AND "
                                          "json_extract(record, '$.status') IN ('active','reserved') AND "
                                          "json_extract(record, '$.expiresAt')<=? ORDER BY id LIMIT ?",
                                          (after, current, page_size)).fetchall()
            if not rows:
                return
            for run_id, record in rows:
                after = run_id
                yield json.loads(record)

    def expired(self, now=None):
        # Compatibility snapshot; the reaper consumes iter_expired without an aggregate history cap.
        return list(self.iter_expired(now=now))

    def finish(self, run_id):
        with self.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            row = connection.execute('SELECT record FROM runs WHERE id=?', (run_id,)).fetchone()
            if not row:
                raise ValueError('run-unavailable')
            record = json.loads(row[0])
            record['status'] = 'cleaned'
            record['finishedAt'] = time.time()
            connection.execute('UPDATE runs SET record=? WHERE id=?', (json.dumps(record), run_id))
            stale = connection.execute("SELECT id FROM runs WHERE json_extract(record, '$.status')='cleaned' "
                                       "ORDER BY json_extract(record, '$.finishedAt') DESC, id DESC LIMIT -1 OFFSET 1000").fetchall()
            connection.executemany('DELETE FROM runs WHERE id=?', stale)
        for (retired_id,) in stale:
            report = self.directory / (retired_id + '.jsonl')
            if report.exists() or report.is_symlink():
                report.unlink()
