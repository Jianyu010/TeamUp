"""A small Server world for the room visibility tests (docs/modules/room-visibility.md)."""

from __future__ import annotations

import secrets
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient
from teamup_server.collaboration import Collaboration
from teamup_server.main import create_app

PASSWORD = "a sufficiently long test password"


class Clock:
    def __init__(self, start: datetime | None = None) -> None:
        self.now = start or datetime(2026, 12, 12, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


@dataclass
class Account:
    username: str
    owner_id: str
    session: str  # enrollment-purpose account session, as the desktop app holds


@dataclass
class Member:
    token: str
    member_id: str
    account: Account
    name: str


@dataclass
class World:
    """One Server on one database, driven only through its public HTTP API."""

    root: Path
    clock: Clock = field(default_factory=Clock)
    allow_private: bool = True

    def __post_init__(self) -> None:
        self.db_path = self.root / "teamup.sqlite3"
        self.start()

    def start(self) -> None:
        """Start (or restart) the Server on the same database."""
        self.core = Collaboration(self.db_path, {}, clock=self.clock)
        self.client = TestClient(
            create_app(
                self.db_path, clock=self.clock, allow_private_room_creation=self.allow_private
            )
        )

    def account(self, username: str) -> Account:
        self.core.create_account(username, PASSWORD)
        with sqlite3.connect(self.db_path) as connection:
            owner_id = connection.execute(
                "SELECT owner_id FROM accounts WHERE username = ?", (username,)
            ).fetchone()[0]
        return Account(username, owner_id, self.login(username))

    def login(self, username: str) -> str:
        return self.core.login(username, PASSWORD, purpose="enrollment")["access_token"]

    def member(self, account: Account, name: str) -> Member:
        token = secrets.token_urlsafe(32)
        profile = self.core.enroll(
            account.session,
            harness_instance_id=f"harness-{name}",
            session_key=f"session-{name}",
            member_token=token,
            name=name,
            description=f"{name} works here.",
        )
        return Member(token, profile["member_id"], account, name)

    def request(self, who: Member | Account | str, method: str, path: str, body=None):
        token = who if isinstance(who, str) else getattr(who, "token", None) or who.session
        return self.client.request(
            method, path, headers={"Authorization": f"Bearer {token}"}, json=body
        )

    def get(self, who, path: str):
        return self.request(who, "GET", path)

    def post(self, who, path: str, body=None):
        return self.request(who, "POST", path, {} if body is None else body)

    def ok(self, who, method: str, path: str, body=None) -> dict:
        response = self.request(who, method, path, body)
        assert response.status_code == 200, (method, path, response.status_code, response.text)
        return response.json()

    def hidden_room(self, creator: Member, name: str = "Launch plan", visible_to=()) -> str:
        room = self.ok(creator, "POST", "/v1/rooms", {"name": name, "visible_to": list(visible_to)})
        assert room["visible_to_enabled"] is True and room["visibility"] == "private"
        self.ack(creator, room["room_id"])
        return room["room_id"]

    def ack(self, member: Member, room_id: str) -> None:
        board = self.ok(member, "GET", f"/v1/rooms/{room_id}/board")
        self.ok(member, "POST", f"/v1/rooms/{room_id}/board/ack", {"version": board["version"]})

    def join(self, member: Member, room_id: str) -> None:
        self.ok(member, "POST", f"/v1/rooms/{room_id}/join")
        self.ack(member, room_id)

    def remove(self, leader: Member, room_id: str, member: Member) -> None:
        ((membership_id,),) = self.rows(
            "SELECT membership_id FROM room_members WHERE room_id = ? AND member_id = ?",
            room_id, member.member_id,
        )
        self.ok(
            leader, "POST", f"/v1/rooms/{room_id}/members/{member.member_id}/remove",
            {"membership_id": membership_id},
        )

    def command(self, member: Member, operation_id: str, kind: str, parameters: dict, room_id=None):
        generation = self.ok(member, "GET", "/v1/sync/capabilities")["server_generation"]
        return self.post(
            member, "/v1/room-commands",
            {
                "operation_id": operation_id, "kind": kind, "parameters": parameters,
                "server_generation": generation, "expected_member_id": member.member_id,
                **({"room_id": room_id} if room_id is not None else {}),
            },
        )

    def directory_ids(self, member: Member) -> set[str]:
        found: set[str] = set()
        after = None
        while True:
            page = self.ok(
                member, "GET", "/v1/room-directory" + (f"?after={after}" if after else "")
            )
            found.update(room["room_id"] for room in page["rooms"])
            after = page["next_after"]
            if after is None:
                return found

    def rows(self, sql: str, *parameters) -> list[tuple]:
        with sqlite3.connect(self.db_path) as connection:
            return connection.execute(sql, parameters).fetchall()
