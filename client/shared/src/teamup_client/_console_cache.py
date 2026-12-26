"""Bounded copies of the views previously displayed by the macOS Console."""

import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from hashlib import sha256
from typing import NamedTuple

from ._local import private_directory, private_file

GRANT_SECONDS = 72 * 60 * 60
MAX_PAGES = 32
MAX_PAGE_BYTES = 512 * 1024
OFFLINE_VIEWS = frozenset(("/api/workspace", "/api/room", "/api/tasks", "/api/task-events"))


class ChatScope(NamedTuple):
    room: str
    session: str
    member_id: str
    membership_id: str
    current: int
    acknowledged: int
    history_policy: str | None

    def with_observed_policy(self, other):
        # A failed optional directory read omits policy, while the membership remains authoritative.
        if (self.history_policy is None and other is not None
                and self._replace(history_policy=other.history_policy) == other):
            return other
        return self


def _digest(grant):
    if not isinstance(grant, str) or len(grant) != 43 or not grant.isascii():
        return None
    return sha256(grant.encode()).hexdigest()


def _without_room(value, room):
    """A saved answer without the room's entry, the fields that refer to it, and its ID in texts."""
    def refers(item):
        return isinstance(item, str) and item.lower() == room.lower()

    if isinstance(value, dict):
        return {
            key: _without_room(item, room) for key, item in value.items()
            if not (key.endswith("_id") and refers(item))
        }
    if isinstance(value, list):
        return [
            _without_room(item, room) for item in value
            if not refers(item) and not (isinstance(item, dict) and refers(item.get("id")))
        ]
    return re.sub(re.escape(room), "…", value, flags=re.IGNORECASE) if isinstance(value, str) else value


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
            CREATE TABLE IF NOT EXISTS chat_scopes (
                path TEXT NOT NULL, query TEXT NOT NULL, chat_scope TEXT NOT NULL,
                PRIMARY KEY (path, query)
            );
            CREATE TRIGGER IF NOT EXISTS clear_replaced_chat_scope BEFORE INSERT ON views BEGIN
                DELETE FROM chat_scopes WHERE path = NEW.path AND query = NEW.query;
            END;
            CREATE TRIGGER IF NOT EXISTS clear_deleted_chat_scope AFTER DELETE ON views BEGIN
                DELETE FROM chat_scopes WHERE path = OLD.path AND query = OLD.query;
            END;
        """)
        yield ConsoleCache(db, clock)


def forget_saved_room(socket_path, room):
    """Delete a room from the views saved for this profile, whether or not a Console is open."""
    try:
        # Not exists(): from Python 3.14 it also says no when the file cannot be looked at.
        os.lstat(socket_path.with_name(f"{socket_path.name}.console.sqlite3"))
    except FileNotFoundError:
        return
    with open_console_cache(socket_path) as cache:
        cache.forget_room(room)


@contextmanager
def open_sign_outs(socket_path, profile):
    """Remember why the browser or Windows Console signed out, for one profile."""
    private_directory(socket_path.parent)
    path = socket_path.with_name(f"{socket_path.name}.console.sqlite3")
    os.close(private_file(path, create=True))
    with closing(sqlite3.connect(path)) as db:
        # The macOS Workspace keeps its own reason, bound to its offline grant.
        db.execute("""
            CREATE TABLE IF NOT EXISTS loopback_sign_out (
                profile TEXT PRIMARY KEY, reason TEXT NOT NULL
            )
        """)
        yield SignOuts(db, profile)


class SignOuts:
    def __init__(self, db, profile):
        self._db = db
        self.profile = profile

    def reason(self):
        row = self._db.execute(
            "SELECT reason FROM loopback_sign_out WHERE profile = ?", (self.profile,),
        ).fetchone()
        return row[0] if row else None

    def record(self, reason):
        with self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO loopback_sign_out VALUES (?, ?)", (self.profile, reason),
            )

    def clear(self):
        with self._db:
            self._db.execute("DELETE FROM loopback_sign_out WHERE profile = ?", (self.profile,))


class ConsoleCache:
    def __init__(self, db, clock):
        self._db = db
        self._clock = clock

    def _matching_grant(self, grant, scope):
        return self._db.execute(
            "SELECT owner, issued FROM admission WHERE digest = ? AND scope = ?",
            (_digest(grant), scope),
        ).fetchone()

    def holds(self, scope):
        """Whether an offline Workspace for this scope is kept, whoever presents its grant."""
        return self._db.execute("SELECT 1 FROM admission WHERE scope = ?", (scope,)).fetchone() is not None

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

    def saved_chat_scopes(self, scopes, *, owner, scope):
        now = int(self._clock())
        rows = self._db.execute(
            """SELECT DISTINCT chat_scope FROM chat_scopes, admission
               WHERE path = '/api/room'
               AND owner = ? AND scope = ? AND issued <= ? AND issued > ?""",
            (owner, scope, now, now - GRANT_SECONDS),
        )
        result = {}
        for (encoded,) in rows:
            fields, generation = json.loads(encoded)
            chat = ChatScope(*fields)
            current = scopes.get((chat.room, chat.session))
            if current is None:
                continue
            current = current.with_observed_policy(chat)
            if current == chat.with_observed_policy(current):
                result[encoded] = current, generation
        return result

    def commit_workspace(self, value, *, reset, owner, scope, retain=(), renew=True, recovering=False):
        confirmed_scopes = {}
        now = int(self._clock())
        with self._db:
            issued = self._db.execute(
                "SELECT issued FROM admission WHERE owner = ? AND scope = ?", (owner, scope),
            ).fetchone()
            if issued is None:
                return confirmed_scopes
            if now < issued[0]:
                self._db.execute("DELETE FROM views")
                return confirmed_scopes
            if now >= issued[0] + GRANT_SECONDS:
                if recovering:
                    return None
                self._db.execute("DELETE FROM views")
            elif reset:
                if retain:
                    slots = ",".join("?" for _ in retain)
                    self._db.execute(
                        f"""DELETE FROM views WHERE NOT EXISTS (
                            SELECT 1 FROM chat_scopes WHERE chat_scopes.path = views.path
                            AND chat_scopes.query = views.query AND chat_scope IN ({slots})
                        )""",
                        tuple(retain),
                    )
                    for previous, confirmed in retain.items():
                        encoded = json.dumps(confirmed)
                        confirmed_scopes[encoded] = confirmed
                        if previous != encoded:
                            self._db.execute(
                                "UPDATE chat_scopes SET chat_scope = ? WHERE chat_scope = ?", (encoded, previous),
                            )
                else:
                    self._db.execute("DELETE FROM views")
            if renew:
                self._db.execute(
                    "UPDATE admission SET issued = ? WHERE owner = ? AND scope = ?", (now, owner, scope),
                )
            self._save("/api/workspace", "", value)
        return confirmed_scopes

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

    def forget_room(self, room):
        """Delete the room's own pages, and every trace of it in the saved Workspace.

        Other rooms stay there, its child rooms too: each hidden child is forgotten for itself.
        """
        with self._db:
            self._db.execute("DELETE FROM views WHERE instr(lower(query), ?) > 0", (room.lower(),))
            for rowid, path, content in self._db.execute(
                "SELECT rowid, path, content FROM views WHERE instr(lower(content), ?) > 0", (room.lower(),)
            ).fetchall():
                kept = json.dumps(_without_room(json.loads(content), room), separators=(",", ":"))
                if path != "/api/workspace" or room.lower() in kept.lower():
                    self._db.execute("DELETE FROM views WHERE rowid = ?", (rowid,))
                else:
                    self._db.execute("UPDATE views SET content = ? WHERE rowid = ?", (kept, rowid))

    def save(self, path, query, value, *, chat_scope=None):
        with self._db:
            self._save(path, query, value, chat_scope)

    def _save(self, path, query, value, chat_scope=None):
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
            "INSERT OR REPLACE INTO views VALUES (?, ?, ?, ?)", (path, query, encoded, int(self._clock())),
        )
        if chat_scope is not None:
            self._db.execute(
                "INSERT INTO chat_scopes VALUES (?, ?, ?)", (path, query, json.dumps(chat_scope)),
            )
        # Task continuations have a leading after parameter in the canonical query.
        # Keep a usable prefix without letting a backlog evict other saved views.
        self._db.execute(
            """DELETE FROM views WHERE rowid IN (
                SELECT rowid FROM views WHERE path != '/api/workspace'
                ORDER BY CASE WHEN path = '/api/tasks' AND query GLOB 'after=*'
                    THEN CAST(substr(query, 7) AS INTEGER) ELSE 0 END,
                    rowid DESC LIMIT -1 OFFSET ?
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
