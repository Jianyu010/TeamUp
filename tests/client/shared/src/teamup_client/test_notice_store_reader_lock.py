"""A damaged value in the notice store must not keep the Client's database locked (#1145).

Same mechanism as #1144, in the notice store. Six reads keep their cursor in a local variable:
``sessions``, ``retired_sessions``, ``page``, ``undecided``, ``sessions_owing_release`` and
``resolve_upgraded_releases``. If a saved value can't be decoded, the cursor holds the read lock
for as long as anything keeps the exception alive. While the caller still holds that exception, a
write from a second connection has to succeed at once.
"""

import sqlite3
from contextlib import closing

import pytest
from teamup_client._notices import open_store

DAMAGED = "CAST(x'fffe' AS TEXT)"  # text that no UTF-8 reader can decode
SERVER = "http://server"
SCOPE = "http://server|generation|account|member"
PROBE = "INSERT INTO sessions VALUES ('probe', 'probe', 'probe-token', 'approved', 'dsh', NULL)"


def save(path, *statements):
    """Rows written through a connection of their own, beside the store's."""
    with closing(sqlite3.connect(path)) as db:
        for statement in statements:
            db.execute(statement)
        db.commit()


def damaged_session(identity, state, release):
    return (
        "INSERT INTO sessions VALUES "
        f"('{identity}', 'chat', '{identity}-token', '{state}', {DAMAGED}, {release})"
    )


def damaged_notice(harness_state):
    return (
        "INSERT INTO notices (binding_scope, event_id, room_id, message_id, sender_member_id, harness_state) "
        f"VALUES ('{SCOPE}', 1, 'room', 1, {DAMAGED}, {harness_state})"
    )


READS = {
    "sessions": (
        [damaged_session("sessions", "approved", "NULL")],
        lambda store: store.sessions(),
    ),
    "retired_sessions": (
        [(f"INSERT INTO retired_sessions VALUES "
          f"('{SERVER}', 'retired', 'chat', '{SCOPE}', {DAMAGED}, 'member', 'A role')")],
        lambda store: store.retired_sessions(SERVER),
    ),
    "page": (
        [damaged_notice("NULL")],
        lambda store: store.page(SCOPE, 0, 50),
    ),
    "undecided": (
        [damaged_notice("'waiting'")],
        lambda store: store.undecided(SCOPE),
    ),
    "sessions_owing_release": (
        [damaged_session("owing", "rejected", "'pending'")],
        lambda store: store.sessions_owing_release(),
    ),
    "resolve_upgraded_releases": (
        [damaged_session("upgrade", "approved", "'upgrade'")],
        lambda store: store.resolve_upgraded_releases(lambda *keys: True),
    ),
}


@pytest.mark.parametrize("read", sorted(READS))
def test_a_damaged_value_does_not_keep_the_notice_database_locked(private_test_dir, read):
    statements, take = READS[read]
    socket_path = private_test_dir / "client.sock"
    path = socket_path.with_name(f"{socket_path.name}.notices.sqlite3")
    with open_store(socket_path) as store:
        save(path, PROBE, *statements)
        held = None
        try:
            take(store)
        except sqlite3.Error as error:
            held = error
        assert held is not None and "UTF-8" in str(held), "the damaged value was not refused"
        assert held.__traceback__ is not None, "the caller no longer holds the exception"
        # The write of a second connection has to succeed at once, without any wait.
        with closing(sqlite3.connect(path, timeout=0)) as second:
            second.execute("UPDATE sessions SET state = state WHERE harness_instance_id = 'probe'")
            second.commit()
