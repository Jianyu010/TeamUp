"""``leadership_role`` on archived rosters (docs/modules/leadership.md)."""

import json
import sqlite3
from contextlib import closing
from datetime import timedelta

from test_room_deputies import Roles


def archived_team(path):
    roles = Roles(path)
    roles.beat("original")
    roles.add("deputy")
    roles.add("helper")
    roles.appoint("deputy")
    return roles


def archived_roles(roles, **kwargs):
    members = roles.db.room_members(roles.leader, roles.room, **kwargs)
    return {row["member_id"]: row["leadership_role"] for row in members}


def test_archived_roster_keeps_the_roles_held_at_archive_time(tmp_path):
    roles = archived_team(tmp_path / "team.sqlite3")
    expected = {
        roles.id(roles.tokens[name]): role
        for name, role in (("original", "leader"), ("deputy", "deputy"), ("helper", None))
    }
    roles.db.archive_room(roles.leader, roles.room)
    assert archived_roles(roles) == expected
    assert archived_roles(roles, include_membership=True) == expected
    # Frozen: an account disable or retirement afterwards does not rewrite the snapshot.
    roles.db.retire_self(roles.tokens["deputy"])
    roles.tick()
    roles.db.sweep_room_leadership()
    assert archived_roles(roles) == expected


def test_archived_roster_records_an_emergency_deputy_and_an_unavailable_leader(tmp_path):
    roles = archived_team(tmp_path / "team.sqlite3")
    roles.tick("helper")
    roles.settle("helper")
    leader, deputy, emergency = roles.role_ids()
    assert emergency == roles.id(roles.tokens["helper"])
    # An emergency deputy cannot archive the room (#289); the unavailable leader archives nominally.
    roles.db.archive_room(roles.leader, roles.room)
    assert archived_roles(roles) == {
        leader: "leader", deputy: "deputy", emergency: "emergency_deputy",
    }


def test_inactivity_archive_stores_roles(tmp_path):
    roles = archived_team(tmp_path / "team.sqlite3")
    leader = roles.id(roles.leader)
    roles.now += timedelta(hours=25)
    roles.db.archive_inactive_rooms()
    assert archived_roles(roles)[leader] == "leader"


def test_roster_archived_without_roles_reports_null(tmp_path):
    roles = archived_team(tmp_path / "team.sqlite3")
    roles.db.archive_room(roles.leader, roles.room)
    with closing(sqlite3.connect(roles.path)) as connection, connection:
        stored = json.loads(connection.execute(
            "SELECT archive_roster FROM rooms WHERE room_id = ?", (roles.room,)
        ).fetchone()[0])
        for row in stored:
            del row["leadership_role"]
        connection.execute(
            "UPDATE rooms SET archive_roster = ? WHERE room_id = ?",
            (json.dumps(stored), roles.room),
        )
    assert archived_roles(roles) == {row["member_id"]: None for row in stored}
    assert len(stored) == 3
