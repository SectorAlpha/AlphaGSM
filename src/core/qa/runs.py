"""Private transactional ownership records; IDs cannot be replaced after attachment."""
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time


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
        if not re.fullmatch(r'qa-[a-z0-9-]{1,48}', run_id) or provider not in {'container', 'multipass', 'windows-sandbox'}:
            raise ValueError('unsupported-run-identity')
        if not isinstance(lease, int) or isinstance(lease, bool) or not 30 <= lease <= 3600:
            raise ValueError('invalid-lease')
        record = dict(runId=run_id, provider=provider, providerId=None, ownershipToken=secrets.token_hex(32),
                      expiresAt=(time.time() if now is None else now) + lease, status='reserved')
        try:
            with self.connect() as connection:
                connection.execute('INSERT INTO runs VALUES (?, ?)', (run_id, json.dumps(record)))
        except sqlite3.IntegrityError as error:
            raise ValueError('run-already-exists') from error
        return record

    def attach(self, run_id, provider_id):
        if not re.fullmatch(r'[0-9a-f]{64}', provider_id):
            raise ValueError('immutable-provider-id-required')
        with self.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            row = connection.execute('SELECT record FROM runs WHERE id=?', (run_id,)).fetchone()
            if not row:
                raise ValueError('run-unavailable')
            record = json.loads(row[0])
            if record['providerId'] is not None:
                raise ValueError('provider-id-already-attached')
            record.update(providerId=provider_id, status='active')
            connection.execute('UPDATE runs SET record=? WHERE id=?', (json.dumps(record), run_id))
        return record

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
            return [json.loads(row[0]) for row in connection.execute('SELECT record FROM runs ORDER BY id LIMIT 1000')]

    def expired(self, now=None):
        current = time.time() if now is None else now
        return [record for record in self.records() if record['status'] in {'active', 'reserved'}
                and record['expiresAt'] <= current]

    def finish(self, run_id):
        with self.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            row = connection.execute('SELECT record FROM runs WHERE id=?', (run_id,)).fetchone()
            if not row:
                raise ValueError('run-unavailable')
            record = json.loads(row[0])
            record['status'] = 'cleaned'
            connection.execute('UPDATE runs SET record=? WHERE id=?', (json.dumps(record), run_id))
