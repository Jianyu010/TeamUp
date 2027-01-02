"""A damaged saved room command must not keep the Client's database locked (#1144).

If one saved room command holds a text value that no reader can decode, the Client's check for it
fails as intended. While the caller still holds that exception, a write from a second connection
has to succeed at once: the read that failed must not keep its lock.

Both reads of ``RoomStore.message_groups`` are covered: the first read of the history, and the
read that follows the repair of a missing ``operation_ref``.
"""

import sqlite3
from contextlib import closing

import pytest
from teamup_client._room_store import open_room_store

DAMAGED = "CAST(x'fffe' AS TEXT)"  # text that no UTF-8 reader can decode
SAVED = """
    INSERT INTO room_commands (operation_id, actor, room_id, generation, kind, retry_key, intent,
                               request_fingerprint, created_at, operation_ref)
    VALUES ('op-1', 'actor-1', 'room-1', 'generation-1', 'send_message', 'retry-1', 'intent-1',
            'fingerprint-1', {created_at}, {operation_ref})
"""


def save_command(path, *, created_at, operation_ref, damaged_by_repair=False):
    """One saved room command, written through a connection of its own."""
    with closing(sqlite3.connect(path)) as db:
        db.execute(SAVED.format(created_at=created_at, operation_ref=operation_ref))
        if damaged_by_repair:
            db.execute(f"""
                CREATE TRIGGER damage_created_at AFTER UPDATE OF operation_ref ON room_commands
                BEGIN
                    UPDATE room_commands SET created_at = {DAMAGED} WHERE operation_id = NEW.operation_id;
                END
            """)
        db.commit()


@pytest.mark.parametrize("read", ["the first read", "the read after the repair"])
def test_a_damaged_saved_command_does_not_keep_the_database_locked(private_test_dir, read):
    socket_path = private_test_dir / "client.sock"
    path = socket_path.with_name(f"{socket_path.name}.rooms.sqlite3")
    with open_room_store(socket_path) as store:
        if read == "the first read":
            save_command(path, created_at=DAMAGED, operation_ref="lower(hex(randomblob(16)))")
        else:
            save_command(path, created_at="'2027-01-02T00:00:00Z'", operation_ref="NULL", damaged_by_repair=True)
        held = None
        try:
            list(store.message_groups())
        except sqlite3.Error as error:
            held = error
        assert held is not None and "UTF-8" in str(held), "the damaged value was not refused"
        assert held.__traceback__ is not None, "the caller no longer holds the exception"
        # The write of a second connection has to succeed at once, without any wait.
        with closing(sqlite3.connect(path, timeout=0)) as second:
            second.execute("UPDATE room_commands SET attempts = attempts + 1 WHERE operation_id = 'op-1'")
            second.commit()
