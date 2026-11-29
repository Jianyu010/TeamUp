"""Bounded copies of the views previously displayed by the macOS Console."""

import json
import os
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from hashlib import sha256

from ._local import private_directory, private_file

GRANT_SECONDS = 72 * 60 * 60
MAX_PAGES = 32
MAX_PAGE_BYTES = 512 * 1024
OFFLINE_VIEWS = frozenset(("/api/workspace", "/api/room", "/api/tasks", "/api/task-events"))


def _digest(grant):
    if not isinstance(grant, str) or len(grant) != 43 or not grant.isascii():
        return None
    return sha256(grant.encode()).hexdigest()


@contextmanager
def open_console_cache(socket_path, *, clock=time.time):
    private_directory(socket_path.parent)
    path = socket_path.with_name(f"{socket_path.name}.console.sqlite3")
    os.close(private_file(path, create=True))
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            PRAGMA secure_delete = ON;
            CREATE TABLE IF NOT EXISTS admission (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                digest TEXT NOT NULL, scope TEXT NOT NULL, owner TEXT NOT NULL,
                issued INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS profile (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                fingerprint TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sign_out (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                scope TEXT NOT NULL, reason TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS views (
                path TEXT NOT NULL, query TEXT NOT NULL, content TEXT NOT NULL,
                viewed INTEGER NOT NULL, UNIQUE (path, query)
            );
        """)
        yield ConsoleCache(db, clock)


class ConsoleCache:
    def __init__(self, db, clock):
        self._db = db
        self._clock = clock

    def _matching_grant(self, grant, scope):
        return self._db.execute(
            "SELECT owner, issued FROM admission WHERE digest = ? AND scope = ?",
            (_digest(grant), scope),
        ).fetchone()

    def expired(self, grant, scope):
        row = self._matching_grant(grant, scope)
        return row is not None and self._clock() >= row[1] + GRANT_SECONDS

    def admission(self, grant, scope):
        row = self._matching_grant(grant, scope)
        if row is not None:
            owner, issued = row
            if issued <= self._clock() < issued + GRANT_SECONDS:
                return owner, issued + GRANT_SECONDS
        return None

    def issue(self, scope, owner, previous=None, *, profile_credential=None):
        current = self.admission(previous, scope)
        reuse = current is not None and current[0] == owner
        grant = previous if reuse else secrets.token_urlsafe(32)
        with self._db:
            if not reuse:
                self._db.execute("DELETE FROM views")
                self._db.execute(
                    "INSERT OR REPLACE INTO admission VALUES (1, ?, ?, ?, ?)",
                    (_digest(grant), scope, owner, int(self._clock())),
                )
            if profile_credential is not None:
                self._set_profile(profile_credential)
        return grant

    def _set_profile(self, credential):
        fingerprint = sha256((credential or "").encode()).hexdigest()
        self._db.execute("INSERT OR REPLACE INTO profile VALUES (1, ?)", (fingerprint,))

    def bind_profile(self, credential):
        fingerprint = sha256((credential or "").encode()).hexdigest()
        with self._db:
            current = self._db.execute("SELECT fingerprint FROM profile").fetchone()
            if current != (fingerprint,):
                self._db.execute("DELETE FROM admission")
                self._db.execute("DELETE FROM views")
            self._set_profile(credential)

    def commit_workspace(self, value, *, reset, owner, scope):
        now = int(self._clock())
        with self._db:
            if reset:
                self._db.execute("DELETE FROM views")
            self._db.execute(
                "UPDATE admission SET issued = ? WHERE owner = ? AND scope = ? AND issued <= ?",
                (now, owner, scope, now),
            )
            self._save("/api/workspace", "", value)

    def record_sign_out(self, scope, reason):
        with self._db:
            self._db.execute("DELETE FROM admission")
            self._db.execute("DELETE FROM views")
            self._db.execute("INSERT OR REPLACE INTO sign_out VALUES (1, ?, ?)", (scope, reason))

    def sign_out_reason(self, scope):
        row = self._db.execute("SELECT reason FROM sign_out WHERE scope = ?", (scope,)).fetchone()
        return row[0] if row else None

    def clear_sign_out(self):
        with self._db:
            self._db.execute("DELETE FROM sign_out")

    def forget(self, grant=None):
        with self._db:
            removed = (
                self._db.execute("DELETE FROM admission") if grant is None else
                self._db.execute("DELETE FROM admission WHERE digest = ?", (_digest(grant),))
            )
            if removed.rowcount:
                self._db.execute("DELETE FROM views")
            return bool(removed.rowcount)

    def cutover(self):
        with self._db:
            self._db.execute("DELETE FROM views")

    def discard(self, path, query, *, room=None):
        with self._db:
            if room is not None:
                self._db.execute(
                    "DELETE FROM views WHERE instr('&' || query || '&', ?) > 0",
                    (f"&room={room}&",),
                )
            else:
                self._db.execute("DELETE FROM views WHERE path = ? AND query = ?", (path, query))

    def save(self, path, query, value):
        with self._db:
            self._save(path, query, value)

    def _save(self, path, query, value):
        if path not in OFFLINE_VIEWS:
            return
        row = self._db.execute("SELECT issued FROM admission").fetchone()
        if row is None or not row[0] <= self._clock() < row[0] + GRANT_SECONDS:
            return
        encoded = json.dumps(value, separators=(",", ":"))
        if len(encoded) > MAX_PAGE_BYTES:
            self._db.execute("DELETE FROM views WHERE path = ? AND query = ?", (path, query))
            return
        self._db.execute(
            "INSERT OR REPLACE INTO views VALUES (?, ?, ?, ?)",
            (path, query, encoded, int(self._clock())),
        )
        self._db.execute(
            """DELETE FROM views WHERE rowid IN (
                SELECT rowid FROM views WHERE path != '/api/workspace'
                ORDER BY rowid DESC LIMIT -1 OFFSET ?
            )""",
            (MAX_PAGES,),
        )

    def view(self, grant, scope, path, query):
        if path not in OFFLINE_VIEWS or self.admission(grant, scope) is None:
            return None
        row = self._db.execute(
            "SELECT content FROM views WHERE path = ? AND query = ?", (path, query)
        ).fetchone()
        return json.loads(row[0]) if row is not None else None

    def last_synced_at(self):
        row = self._db.execute(
            "SELECT viewed FROM views WHERE path = '/api/workspace' AND query = ''"
        ).fetchone()
        return row[0] if row is not None else None
