"""Write the "database from before hidden rooms" fixture with the code of that release.

Run it against a checkout of the commit named in ``main_database.json`` (``built_from``),
never against the current tree, so the dump is what that release really stores:

    git archive <commit> client/shared/core/src server/src | tar -x -C /tmp/old
    PYTHONPATH=/tmp/old/client/shared/core/src:/tmp/old/server/src \\
        python tests/fixtures/room_visibility/make_main_database.py <commit> <output dir>

The credentials below exist only inside this fixture database.
"""

from __future__ import annotations

import base64
import json
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

from teamup_server.collaboration import Collaboration, CollaborationError

PASSWORD = "fixture password, not a secret"


def credential(label: str) -> str:
    """A 32-byte base64url value that plainly decodes to its own label."""
    return base64.urlsafe_b64encode(label.ljust(32, ".").encode()).decode().rstrip("=")


LEGACY_KEY = credential("fixture legacy enrollment key")
NOW = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)


class Clock:
    now = NOW

    def __call__(self) -> datetime:
        return self.now


def member_token(name: str) -> str:
    return credential(f"fixture member {name}")


def answers(svc: Collaboration, members: dict, rooms: dict) -> dict:
    """Everything a member can read about rooms, as plain JSON."""
    seen: dict = {}
    for name, member in members.items():
        token = member["token"]
        mine: dict = {
            "rooms": svc.list_rooms(token, include_membership=True),
            "directory": svc.room_directory(token, None, 100),
            "archived": svc.list_archived_rooms(token, None, 100),
            "invitations": svc.list_my_invitations(token),
        }
        for label, room_id in rooms.items():
            for kind, read in (
                ("detail", lambda t, r: svc.room_detail(t, r)),
                ("messages", lambda t, r: svc.history(t, r, 0, 50)),
                ("children", lambda t, r: svc.list_child_rooms(t, r, None, 50)),
            ):
                try:
                    mine[f"{label}:{kind}"] = read(token, room_id)
                except CollaborationError as error:
                    mine[f"{label}:{kind}"] = ["error", error.code, error.reason]
        seen[name] = mine
    return json.loads(json.dumps(seen))


def main(commit: str, out: Path) -> None:
    clock = Clock()
    db_path = out / "main.sqlite3"
    db_path.unlink(missing_ok=True)
    svc = Collaboration(db_path, {"legacy-owner": LEGACY_KEY}, clock=clock)
    users = ("alice", "bobby", "carol")
    for user in users:
        svc.create_account(user, PASSWORD)
    members: dict = {}
    for name in (*users, "legacy"):
        enroller = LEGACY_KEY if name == "legacy" else svc.login(name, PASSWORD, purpose="enrollment")["access_token"]
        profile = svc.enroll(
            enroller,
            harness_instance_id=f"h-{name}",
            session_key=f"s-{name}",
            member_token=member_token(name),
            name=name.title(),
            description=f"{name} role",
        )
        members[name] = {"member_id": profile["member_id"], "token": member_token(name)}
    alice, bobby, carol, legacy = (members[n] for n in (*users, "legacy"))

    def ack(member: dict, room_id: str) -> None:
        svc.confirm_board(member["token"], room_id, svc.read_board(member["token"], room_id)["version"])

    public = svc.create_room(alice["token"], "Town square", "R", "P", "retained")["room_id"]
    ack(alice, public)
    for member in (bobby, legacy):
        svc.join_room(member["token"], public)
        ack(member, public)
    svc.send_message(alice["token"], public, "pub-1", "Hello everyone")
    svc.send_message(legacy["token"], public, "pub-2", "Hello from a member without an account")

    private = svc.create_room(
        alice["token"], "Board room", "R", "P", visibility="private", retention_choice="ordinary_backups",
    )["room_id"]
    ack(alice, private)
    svc.invite_to_room(alice["token"], private, bobby["member_id"], "inv-bobby")
    svc.join_room(bobby["token"], private)
    ack(bobby, private)
    svc.send_message(alice["token"], private, "priv-1", "Quarterly numbers")
    svc.invite_to_room(alice["token"], private, carol["member_id"], "inv-carol")  # stays pending
    svc.create_task(alice["token"], private, "task-1", "Close the quarter", "Numbers first.", None)

    child = svc.create_linked_room(alice["token"], public, "Side table", "R", "P", "retained", "child-1")["room_id"]
    ack(alice, child)
    svc.send_message(alice["token"], child, "child-1", "Focused work")

    closed = svc.create_room(
        alice["token"], "Old deal", "R", "P", visibility="private", retention_choice="ordinary_backups",
    )["room_id"]
    ack(alice, closed)
    svc.send_message(alice["token"], closed, "closed-1", "Done")
    clock.now += timedelta(hours=1)
    svc.archive_room(alice["token"], closed)

    rooms = {"public": public, "private": private, "child": child, "closed": closed}
    recorded = answers(svc, members, rooms)
    svc.close()
    with closing(sqlite3.connect(db_path)) as connection:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        dump = "\n".join(connection.iterdump()) + "\n"
    (out / "main_database.sql").write_text(dump, encoding="utf-8")
    (out / "main_database.json").write_text(
        json.dumps(
            {
                "built_from": commit, "user_version": version, "clock": clock.now.isoformat(),
                # Credentials are not stored: tests derive them with ``member_token``.
                "members": {name: member["member_id"] for name, member in members.items()},
                "rooms": rooms, "answers": recorded,
            },
            indent=1, sort_keys=True,
        ) + "\n",
        encoding="utf-8",
    )
    db_path.unlink()
    for leftover in out.glob("main.sqlite3*"):
        leftover.unlink()


def load(db_path: Path) -> dict:
    """Recreate the fixture database at ``db_path``; return what was recorded with it."""
    here = Path(__file__).parent
    recorded = json.loads((here / "main_database.json").read_text(encoding="utf-8"))
    with closing(sqlite3.connect(db_path)) as connection:
        connection.executescript((here / "main_database.sql").read_text(encoding="utf-8"))
        connection.execute(f"PRAGMA user_version = {int(recorded['user_version'])}")
        connection.commit()
    return recorded


if __name__ == "__main__":
    main(sys.argv[1], Path(sys.argv[2]))
