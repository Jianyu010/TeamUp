import hashlib
import json
import os
import sqlite3
from contextlib import contextmanager

from ._local import private_file
from ._protocol import frame


def binding_scope(server_profile, binding):
    # The stable binding survives rotation of its local handle, but a new member
    # token or server does not inherit an earlier member's notifications.
    identity = [
        server_profile,
        binding.harness_instance_id,
        binding.session_key,
        binding.member_token,
    ]
    return hashlib.sha256(frame(identity)).hexdigest()


@contextmanager
def open_store(socket_path):
    path = socket_path.with_name(f"{socket_path.name}.notices.sqlite3")
    os.close(private_file(path, create=True))
    db = sqlite3.connect(path)
    try:
        yield NoticeStore(db)
    finally:
        db.close()


PENDING, SHOWN, DELIVERED, FAILED = "pending", "shown", "delivered", "failed"
# Notices recorded before delivery state existed already reached stderr, so the
# upgrade marks them shown instead of replaying a burst of desktop notices.
_DELIVERY_COLUMNS = {
    "state": "TEXT NOT NULL DEFAULT 'shown' "
    "CHECK (state IN ('pending', 'shown', 'delivered', 'failed'))",
    "attempts": "INTEGER NOT NULL DEFAULT 0",
    "preview": "TEXT NOT NULL DEFAULT ''",
    # Earlier notices are never handed to a harness after an upgrade.
    "harness_state": "TEXT DEFAULT 'skipped'",
}
_FIELDS = ("event_id", "room_id", "message_id", "sender_member_id")


class NoticeStore:
    def __init__(self, db):
        self._db = db
        with db:
            db.execute("PRAGMA synchronous = FULL")
            db.execute("""
                CREATE TABLE IF NOT EXISTS notices (
                    binding_scope TEXT NOT NULL,
                    event_id INTEGER NOT NULL,
                    room_id TEXT NOT NULL,
                    message_id INTEGER NOT NULL,
                    sender_member_id TEXT NOT NULL,
                    PRIMARY KEY (binding_scope, event_id)
                ) WITHOUT ROWID
            """)
            # DM notices keep their own typed, body-free rows: they never enter
            # the mention delivery or wake machinery.
            db.execute("""
                CREATE TABLE IF NOT EXISTS dm_notices (
                    binding_scope TEXT NOT NULL,
                    event_id INTEGER NOT NULL,
                    dm_id TEXT NOT NULL,
                    message_id INTEGER NOT NULL,
                    sender_member_id TEXT NOT NULL,
                    PRIMARY KEY (binding_scope, event_id)
                ) WITHOUT ROWID
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS room_control_notices (
                    binding_scope TEXT NOT NULL,
                    event_id INTEGER NOT NULL,
                    room_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    delivered INTEGER NOT NULL DEFAULT 0,
                    harness_attempted INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (binding_scope, event_id)
                ) WITHOUT ROWID
            """)
            # Client-generated notices, such as the catch-up prompt, named by an
            # ordinary inbox event ID that no other local row uses.
            db.execute("""
                CREATE TABLE IF NOT EXISTS local_notices (
                    binding_scope TEXT NOT NULL,
                    event_id INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    delivered INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (binding_scope, event_id)
                ) WITHOUT ROWID
            """)
            # The last time each binding heard from the Server, so a restart can
            # tell how long the binding was offline.
            db.execute("""
                CREATE TABLE IF NOT EXISTS binding_contacts (
                    binding_scope TEXT NOT NULL PRIMARY KEY,
                    last_contact REAL NOT NULL
                ) WITHOUT ROWID
            """)
            columns = {row[1] for row in db.execute("PRAGMA table_info(notices)")}
            for name, definition in _DELIVERY_COLUMNS.items():
                if name not in columns:
                    db.execute(f"ALTER TABLE notices ADD COLUMN {name} {definition}")
            # Display names only label desktop notices; they never authorize.
            db.execute("""
                CREATE TABLE IF NOT EXISTS room_names (
                    binding_scope TEXT NOT NULL,
                    room_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    PRIMARY KEY (binding_scope, room_id)
                ) WITHOUT ROWID
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS sessions (
                    harness_instance_id TEXT NOT NULL,
                    session_key TEXT NOT NULL,
                    member_token TEXT NOT NULL UNIQUE,
                    state TEXT NOT NULL
                        CHECK (state IN ('pending', 'approved', 'rejected')),
                    PRIMARY KEY (harness_instance_id, session_key)
                ) WITHOUT ROWID
            """)
            columns = {row[1] for row in db.execute("PRAGMA table_info(sessions)")}
            if "harness" not in columns:
                db.execute("ALTER TABLE sessions ADD COLUMN harness TEXT")
            db.execute("""
                CREATE TABLE IF NOT EXISTS wake_permissions (
                    harness_instance_id TEXT NOT NULL,
                    session_key TEXT NOT NULL,
                    rooms TEXT NOT NULL,
                    senders TEXT NOT NULL,
                    PRIMARY KEY (harness_instance_id, session_key)
                ) WITHOUT ROWID
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS session_leases (
                    harness_instance_id TEXT NOT NULL,
                    session_key TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    address TEXT NOT NULL,
                    PRIMARY KEY (harness_instance_id, session_key)
                ) WITHOUT ROWID
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS console_wake_settings (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1))
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS member_roles (
                    binding_scope TEXT NOT NULL,
                    member_id TEXT NOT NULL,
                    role_description TEXT NOT NULL,
                    PRIMARY KEY (binding_scope, member_id)
                ) WITHOUT ROWID
            """)

            db.execute("""
                CREATE TABLE IF NOT EXISTS room_departure_notices (
                    binding_scope TEXT NOT NULL,
                    event_id INTEGER NOT NULL,
                    room_id TEXT NOT NULL,
                    delivered INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (binding_scope, event_id)
                ) WITHOUT ROWID
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS retired_sessions (
                    server_url TEXT NOT NULL,
                    harness_instance_id TEXT NOT NULL,
                    session_key TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    harness TEXT NOT NULL,
                    member_id TEXT NOT NULL,
                    role_description TEXT NOT NULL,
                    PRIMARY KEY (server_url, harness_instance_id, session_key)
                ) WITHOUT ROWID
            """)
            # Mentions and room notices arrive on separate requests, so a notice can
            # be recorded behind an event a reader has already been given. Such a
            # notice is listed here until a read returns it.
            db.execute("""
                CREATE TABLE IF NOT EXISTS feed_positions (
                    binding_scope TEXT NOT NULL PRIMARY KEY,
                    returned_through INTEGER NOT NULL
                ) WITHOUT ROWID
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS late_notices (
                    binding_scope TEXT NOT NULL,
                    event_id INTEGER NOT NULL,
                    PRIMARY KEY (binding_scope, event_id)
                ) WITHOUT ROWID
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS binding_members (
                    binding_scope TEXT NOT NULL PRIMARY KEY,
                    member_id TEXT NOT NULL,
                    owner_id TEXT,
                    retirement_generation TEXT
                ) WITHOUT ROWID
            """)

    def _note_arrival(self, scope, event_id):
        """List a new notice as late when a read has already passed its ID."""
        self._db.execute(
            """
            INSERT INTO late_notices (binding_scope, event_id)
            SELECT binding_scope, ? FROM feed_positions
            WHERE binding_scope = ? AND returned_through >= ?
            ON CONFLICT (binding_scope, event_id) DO NOTHING
            """,
            (event_id, scope, event_id),
        )

    def binding_member(self, scope):
        return self._db.execute(
            "SELECT member_id, owner_id, retirement_generation FROM binding_members "
            "WHERE binding_scope = ?",
            (scope,),
        ).fetchone()

    def confirm_binding_member(self, scope, member_id, owner_id=None):
        with self._db:
            self._db.execute(
                "INSERT INTO binding_members (binding_scope, member_id, owner_id) VALUES (?, ?, ?) "
                "ON CONFLICT (binding_scope) DO UPDATE SET owner_id = excluded.owner_id "
                "WHERE binding_members.member_id = excluded.member_id "
                "AND binding_members.owner_id IS NULL AND excluded.owner_id IS NOT NULL",
                (scope, member_id, owner_id),
            )
            return self.binding_member(scope)

    def begin_retirement(self, scope, member_id, generation):
        with self._db:
            self._db.execute(
                "UPDATE binding_members SET retirement_generation = ? "
                "WHERE binding_scope = ? AND member_id = ? AND retirement_generation IS NULL",
                (generation, scope, member_id),
            )
            return self.binding_member(scope)

    def record_departure(self, scope, event_id, room_id):
        with self._db:
            inserted = self._db.execute(
                """
                INSERT INTO room_departure_notices (binding_scope, event_id, room_id)
                VALUES (?, ?, ?) ON CONFLICT (binding_scope, event_id) DO NOTHING
                """,
                (scope, event_id, room_id),
            )
            if inserted.rowcount == 1:
                self._note_arrival(scope, event_id)
        return inserted.rowcount == 1

    def retire_session(self, server_url, identity, scope, harness, profile):
        with self._db:
            self._db.execute(
                """
                INSERT INTO retired_sessions VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (server_url, harness_instance_id, session_key) DO NOTHING
                """,
                (
                    server_url, *identity, scope, harness,
                    profile["member_id"], profile["role_description"],
                ),
            )
            self._db.execute(
                "DELETE FROM wake_permissions WHERE harness_instance_id = ? AND session_key = ?",
                identity,
            )
            self._db.execute(
                "DELETE FROM session_leases WHERE harness_instance_id = ? AND session_key = ?",
                identity,
            )
            self._db.execute(
                "UPDATE binding_members SET retirement_generation = NULL WHERE binding_scope = ?",
                (scope,),
            )

    def retired_sessions(self, server_url):
        cursor = self._db.execute(
            """
            SELECT r.harness_instance_id, r.session_key, r.scope, r.harness, r.member_id,
                   r.role_description, b.owner_id
            FROM retired_sessions AS r
            LEFT JOIN binding_members AS b ON b.binding_scope = r.scope
            WHERE r.server_url = ?
            ORDER BY r.harness_instance_id, r.session_key
            """,
            (server_url,),
        )
        fields = tuple(column[0] for column in cursor.description)
        return {
            (row[0], row[1]): dict(zip(fields, row, strict=True))
            for row in cursor
        }

    def record(self, scope, notice, preview=""):
        fields = {
            key: value for key, value in notice.items() if key not in ("kind", "scope")
        }
        with self._db:
            if notice.get("kind") == "dm":
                result = self._db.execute(
                    """
                    INSERT INTO dm_notices (
                        binding_scope, event_id, dm_id, message_id, sender_member_id
                    ) VALUES (:scope, :event_id, :dm_id, :message_id, :sender_member_id)
                    ON CONFLICT (binding_scope, event_id) DO NOTHING
                    """,
                    {"scope": scope, **fields},
                )
            else:
                result = self._db.execute(
                    """
                    INSERT INTO notices (
                        binding_scope, event_id, room_id, message_id, sender_member_id,
                        state, attempts, preview, harness_state
                    ) VALUES (
                        :scope, :event_id, :room_id, :message_id, :sender_member_id,
                        'pending', 0, :preview, NULL
                    )
                    ON CONFLICT (binding_scope, event_id) DO NOTHING
                    """,
                    {"scope": scope, "preview": preview, **fields},
                )
            if result.rowcount == 1:
                self._note_arrival(scope, notice["event_id"])
        return result.rowcount == 1

    def record_room_notice(self, scope, notice):
        with self._db:
            inserted = self._db.execute(
                """
                INSERT INTO room_control_notices (binding_scope, event_id, room_id, kind, payload)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (binding_scope, event_id) DO NOTHING
                """,
                (scope, notice["event_id"], notice["room_id"], notice["kind"], json.dumps(notice)),
            )
            if inserted.rowcount == 1:
                self._note_arrival(scope, notice["event_id"])
        return inserted.rowcount == 1

    def record_local_notice(self, scope, notice, replaces=None):
        """Insert once; a recorded notice replaces the row `replaces` names."""
        event_id, payload = notice["event_id"], json.dumps(notice)
        with self._db:
            if replaces == event_id:
                written = self._db.execute(
                    "UPDATE local_notices SET kind = ?, payload = ?, delivered = 0 "
                    "WHERE binding_scope = ? AND event_id = ?",
                    (notice["kind"], payload, scope, event_id),
                )
                if written.rowcount == 1:
                    self._note_arrival(scope, event_id)
                    return True
            written = self._db.execute(
                """
                INSERT INTO local_notices (binding_scope, event_id, kind, payload)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (binding_scope, event_id) DO NOTHING
                """,
                (scope, event_id, notice["kind"], payload),
            )
            if written.rowcount != 1:
                # Keep the earlier notice when nothing replaces it.
                return False
            self._note_arrival(scope, event_id)
            if replaces is not None and replaces != event_id:
                self._db.execute(
                    "DELETE FROM local_notices WHERE binding_scope = ? AND event_id = ?",
                    (scope, replaces),
                )
                self._db.execute(
                    "DELETE FROM late_notices WHERE binding_scope = ? AND event_id = ?",
                    (scope, replaces),
                )
        return True

    def last_contact(self, scope):
        row = self._db.execute(
            "SELECT last_contact FROM binding_contacts WHERE binding_scope = ?", (scope,)
        ).fetchone()
        return row and row[0]

    def save_contact(self, scope, at):
        with self._db:
            self._db.execute(
                "INSERT INTO binding_contacts VALUES (?, ?) ON CONFLICT (binding_scope) "
                "DO UPDATE SET last_contact = excluded.last_contact",
                (scope, at),
            )

    def pending_room_notices(self, scope):
        return [
            json.loads(payload)
            for (payload,) in self._db.execute(
                """
                SELECT payload FROM room_control_notices
                WHERE binding_scope = ? AND harness_attempted = 0
                ORDER BY event_id
                """,
                (scope,),
            )
        ]

    def mark_room_notice_attempted(self, scope, event_id):
        with self._db:
            self._db.execute(
                """
                UPDATE room_control_notices SET harness_attempted = 1
                WHERE binding_scope = ? AND event_id = ?
                """,
                (scope, event_id),
            )

    def page(self, scope, after, limit, late=True):
        """Notices after the cursor, in event order.

        With `late`, the page also holds notices recorded behind an event that an
        earlier read already returned, so a reader that keeps a cursor sees them.
        """
        if after >= 2**63 - 1:
            return []
        wanted = (
            "binding_scope = :scope AND (event_id > :after OR (:late AND event_id IN ("
            "SELECT event_id FROM late_notices WHERE binding_scope = :scope)))"
        )
        cursor = self._db.execute(
            f"""
            SELECT event_id, room_id, dm_id, message_id, sender_member_id, kind, payload
            FROM (
                SELECT event_id, room_id, NULL AS dm_id, message_id, sender_member_id,
                    'mention' AS kind, NULL AS payload
                FROM notices WHERE {wanted}
                UNION ALL
                SELECT event_id, NULL, dm_id, message_id, sender_member_id, 'dm', NULL
                FROM dm_notices WHERE {wanted}
                UNION ALL
                SELECT event_id, room_id, NULL, NULL, NULL, 'room_left', NULL
                FROM room_departure_notices WHERE {wanted}
                UNION ALL
                SELECT event_id, room_id, NULL, NULL, NULL, kind, payload
                FROM room_control_notices WHERE {wanted}
                UNION ALL
                SELECT event_id, NULL, NULL, NULL, NULL, kind, payload
                FROM local_notices WHERE {wanted}
            ) ORDER BY event_id LIMIT :limit
            """,
            {"scope": scope, "after": after, "late": int(late), "limit": limit},
        )
        rows = []
        for event_id, room_id, dm_id, message_id, sender, kind, payload in cursor:
            if payload is not None:
                rows.append(json.loads(payload))
            elif kind == "room_left":
                rows.append({"event_id": event_id, "kind": kind, "room_id": room_id})
            elif kind == "mention":
                rows.append(
                    {
                        "event_id": event_id,
                        "room_id": room_id,
                        "message_id": message_id,
                        "sender_member_id": sender,
                    }
                )
            else:
                rows.append(
                    {
                        "event_id": event_id,
                        "kind": "dm",
                        "dm_id": dm_id,
                        "message_id": message_id,
                        "sender_member_id": sender,
                    }
                )
        return rows

    def mark_delivered(self, scope, event_ids, after=0):
        """Record that a read from `after` returned these notices to the session.

        The caller's cursor counts as read too: a caller can hold one that this
        store never recorded, such as one kept from before the store tracked reads.
        """
        addresses = [(scope, event_id) for event_id in event_ids]
        if after >= 2**63 - 1:
            # `page` answers such a cursor with nothing; it names no position to keep.
            after = 0
        with self._db:
            if addresses or after > 0:
                self._db.execute(
                    """
                    INSERT INTO feed_positions (binding_scope, returned_through) VALUES (?, ?)
                    ON CONFLICT (binding_scope) DO UPDATE
                    SET returned_through = excluded.returned_through
                    -- An idle poll repeats its cursor and must not cost a disk write.
                    WHERE excluded.returned_through > returned_through
                    """,
                    (scope, max([after, *event_ids])),
                )
                self._db.executemany(
                    "DELETE FROM late_notices WHERE binding_scope = ? AND event_id = ?",
                    addresses,
                )
            self._db.executemany(
                "UPDATE notices SET state = 'delivered' "
                "WHERE binding_scope = ? AND event_id = ?",
                addresses,
            )
            self._db.executemany(
                "UPDATE room_departure_notices SET delivered = 1 "
                "WHERE binding_scope = ? AND event_id = ?",
                addresses,
            )
            self._db.executemany(
                "UPDATE room_control_notices SET delivered = 1 "
                "WHERE binding_scope = ? AND event_id = ?",
                addresses,
            )
            self._db.executemany(
                "UPDATE local_notices SET delivered = 1 "
                "WHERE binding_scope = ? AND event_id = ?",
                addresses,
            )

    def unread_room_notices(self, scope):
        (count,) = self._db.execute(
            "SELECT count(*) FROM room_control_notices WHERE binding_scope = ? AND delivered = 0",
            (scope,),
        ).fetchone()
        return count

    def unread_departures(self, scope):
        (count,) = self._db.execute(
            "SELECT count(*) FROM room_departure_notices "
            "WHERE binding_scope = ? AND delivered = 0",
            (scope,),
        ).fetchone()
        return count

    def unread(self, scope):
        (count,) = self._db.execute(
            "SELECT count(*) FROM notices "
            "WHERE binding_scope = ? AND state != 'delivered'",
            (scope,),
        ).fetchone()
        return count

    def state(self, scope, event_id):
        row = self._db.execute(
            "SELECT state, attempts, harness_state FROM notices "
            "WHERE binding_scope = ? AND event_id = ?",
            (scope, event_id),
        ).fetchone()
        return row and {"state": row[0], "attempts": row[1], "harness_state": row[2]}

    def undecided(self, scope, limit=100):
        """Mentions not yet decided for the harness, oldest first."""
        cursor = self._db.execute(
            """
            SELECT event_id, room_id, message_id, sender_member_id
            FROM notices
            WHERE binding_scope = ?
                AND (harness_state IS NULL OR harness_state = 'waiting')
            ORDER BY event_id LIMIT ?
            """,
            (scope, limit),
        )
        return [dict(zip(_FIELDS, row, strict=True)) for row in cursor]

    def set_harness_state(self, scope, event_id, state):
        with self._db:
            self._db.execute(
                "UPDATE notices SET harness_state = ? "
                "WHERE binding_scope = ? AND event_id = ?",
                (state, scope, event_id),
            )

    def abandon_submitting(self, scope):
        """A submission that never settled has an unknown result: never resend."""
        with self._db:
            self._db.execute(
                "UPDATE notices SET harness_state = 'unknown' "
                "WHERE binding_scope = ? AND harness_state = 'submitting'",
                (scope,),
            )

    def session(self, harness_instance_id, session_key):
        row = self._db.execute(
            "SELECT member_token, state, harness FROM sessions "
            "WHERE harness_instance_id = ? AND session_key = ?",
            (harness_instance_id, session_key),
        ).fetchone()
        if row is None:
            return None
        return {
            "harness_instance_id": harness_instance_id,
            "session_key": session_key,
            "member_token": row[0],
            "state": row[1],
            "harness": row[2],
        }

    def add_session(self, harness_instance_id, session_key, member_token, state, harness=None):
        with self._db:
            self._db.execute(
                "INSERT INTO sessions (harness_instance_id, session_key, member_token, state, harness) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT (harness_instance_id, session_key) DO NOTHING",
                (harness_instance_id, session_key, member_token, state, harness),
            )
        return self.session(harness_instance_id, session_key)

    def set_session_harness(self, harness_instance_id, session_key, harness):
        with self._db:
            self._db.execute(
                "UPDATE sessions SET harness = ? "
                "WHERE harness_instance_id = ? AND session_key = ? AND harness IS NULL",
                (harness, harness_instance_id, session_key),
            )

    def decide_session(self, harness_instance_id, session_key, state):
        with self._db:
            result = self._db.execute(
                "UPDATE sessions SET state = ? "
                "WHERE harness_instance_id = ? AND session_key = ?",
                (state, harness_instance_id, session_key),
            )
        return result.rowcount == 1

    def sessions(self):
        cursor = self._db.execute(
            "SELECT harness_instance_id, session_key, member_token, state, harness "
            "FROM sessions ORDER BY harness_instance_id, session_key"
        )
        fields = ("harness_instance_id", "session_key", "member_token", "state", "harness")
        return [dict(zip(fields, row, strict=True)) for row in cursor]

    def console_wake_enabled(self) -> bool:
        row = self._db.execute(
            "SELECT enabled FROM console_wake_settings WHERE id = 1"
        ).fetchone()
        return row is None or bool(row[0])

    def set_console_wake_enabled(self, enabled: bool) -> None:
        with self._db:
            self._db.execute(
                "INSERT INTO console_wake_settings (id, enabled) VALUES (1, ?) "
                "ON CONFLICT(id) DO UPDATE SET enabled = excluded.enabled",
                (enabled,),
            )

    def set_wake(self, harness_instance_id, session_key, rooms, senders):
        # Empty rooms explicitly revoke wake, while no row uses the console default.
        with self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO wake_permissions VALUES (?, ?, ?, ?)",
                (
                    harness_instance_id,
                    session_key,
                    json.dumps(sorted(rooms)),
                    json.dumps(sorted(senders)),
                ),
            )

    def wake(self, harness_instance_id, session_key):
        row = self._db.execute(
            "SELECT rooms, senders FROM wake_permissions "
            "WHERE harness_instance_id = ? AND session_key = ?",
            (harness_instance_id, session_key),
        ).fetchone()
        return row and {"rooms": json.loads(row[0]), "senders": json.loads(row[1])}

    def set_session_lease(self, harness_instance_id, session_key, kind, address):
        with self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO session_leases VALUES (?, ?, ?, ?)",
                (harness_instance_id, session_key, kind, address),
            )

    def delete_session_lease(self, harness_instance_id, session_key):
        with self._db:
            self._db.execute(
                "DELETE FROM session_leases WHERE harness_instance_id = ? AND session_key = ?",
                (harness_instance_id, session_key),
            )

    def session_leases(self):
        return {
            (row[0], row[1]): (row[2], row[3])
            for row in self._db.execute(
                "SELECT harness_instance_id, session_key, kind, address FROM session_leases"
            )
        }

    def abandon_unsettled(self, scope):
        """An attempt that never settled has an unknown result: do not repeat it."""
        with self._db:
            self._db.execute(
                "UPDATE notices SET state = 'failed' "
                "WHERE binding_scope = ? AND state = 'pending' AND attempts > 0",
                (scope,),
            )

    def next_pending(self, scope):
        row = self._db.execute(
            """
            SELECT event_id, room_id, message_id, sender_member_id, preview
            FROM notices
            WHERE binding_scope = ? AND state = 'pending' AND attempts = 0
            ORDER BY event_id LIMIT 1
            """,
            (scope,),
        ).fetchone()
        return row and dict(zip((*_FIELDS, "preview"), row, strict=True))

    def begin_attempt(self, scope, event_id):
        with self._db:
            self._db.execute(
                "UPDATE notices SET attempts = attempts + 1 "
                "WHERE binding_scope = ? AND event_id = ?",
                (scope, event_id),
            )

    def settle(self, scope, event_id, shown):
        with self._db:
            self._db.execute(
                "UPDATE notices SET state = ? "
                "WHERE binding_scope = ? AND event_id = ? AND state = 'pending'",
                (SHOWN if shown else FAILED, scope, event_id),
            )

    def remember_room(self, scope, room_id, name):
        with self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO room_names VALUES (?, ?, ?)",
                (scope, room_id, name),
            )

    def room_name(self, scope, room_id):
        row = self._db.execute(
            "SELECT name FROM room_names WHERE binding_scope = ? AND room_id = ?",
            (scope, room_id),
        ).fetchone()
        return row and row[0]

    def remember_members(self, scope, members):
        with self._db:
            self._db.executemany(
                "INSERT OR REPLACE INTO member_roles VALUES (?, ?, ?)",
                [
                    (scope, member["member_id"], member["role_description"])
                    for member in members
                ],
            )

    def member_role(self, scope, member_id):
        row = self._db.execute(
            "SELECT role_description FROM member_roles "
            "WHERE binding_scope = ? AND member_id = ?",
            (scope, member_id),
        ).fetchone()
        return row and row[0]
