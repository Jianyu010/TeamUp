"""Read-only lookups at what the stores recorded for a join."""

from contextlib import closing
from sqlite3 import connect


def rows(database, statement, *parameters):
    with closing(connect(f"{database.as_uri()}?mode=ro", uri=True)) as db:
        return db.execute(statement, parameters).fetchall()


def memberships(database, room_id):
    return rows(database, "SELECT COUNT(*) FROM room_members WHERE room_id = ?", room_id)[0][0]


def joins(database, room_id, member_id):
    """How often the Server recorded that ``member_id`` joined ``room_id``: the
    member_joined rows of ``room_activity`` and ``room_log`` that name the
    member, and the member's revision in ``room_membership_revisions``.

    ``room_members`` cannot tell: its key is (room_id, member_id). A second
    ``join_room`` for a member who is in the room is ignored there and logs
    nothing, so this does not count calls. It changes when the join is recorded
    again for a present member, or when the membership is removed and inserted
    again: after a leave and a second join it reads (2, 2, 3). A member with no
    recorded join reads (0, 0, 0).
    """
    with closing(connect(f"{database.as_uri()}?mode=ro", uri=True)) as db:
        revision = db.execute(
            "SELECT revision FROM room_membership_revisions WHERE room_id = ? AND member_id = ?",
            (room_id, member_id),
        ).fetchone()
        return (
            db.execute(
                "SELECT COUNT(*) FROM room_activity WHERE room_id = ? AND kind = 'member_joined' "
                "AND actor_member_id = ?", (room_id, member_id),
            ).fetchone()[0],
            db.execute(
                "SELECT COUNT(*) FROM room_log WHERE room_id = ? AND kind = 'member_joined' "
                "AND subject_member_id = ?", (room_id, member_id),
            ).fetchone()[0],
            revision[0] if revision else 0,
        )
