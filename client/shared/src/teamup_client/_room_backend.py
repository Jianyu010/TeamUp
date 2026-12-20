"""Provider-backed rooms shared by the Console and ordinary Client IPC."""

import asyncio
import hashlib
import hmac
import json
import sqlite3
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from ._console_data import installed_client_version, transcript_page
from ._external import Mailbox
from ._fold_writes import PublicDirectory, PublicRoom
from ._ipc_operations import BOARD_TEXT, OPERATIONS, valid_params
from ._protocol import is_integer
from ._room_commands import KINDS
from .communication import ProviderError
from .fold import Fold, provider_member_id
from .ipc import ClientError


def _unsupported():
    return ClientError(
        "unsupported_capability", "This connection does not provide that operation."
    )


class RoomBackend:
    def __init__(
        self, mailbox: Mailbox, key: str, directory: Path, name: str, namespace: str
    ):
        self.mail = mailbox
        self.directory = directory
        self.public: PublicRoom | None = None
        self.multi = (
            PublicDirectory(mailbox.provider, directory)
            if getattr(mailbox.provider, "additional", ())
            else None
        )
        self.key = key
        self.name = name
        self.room_id = str(uuid5(NAMESPACE_URL, namespace))
        self.pending: asyncio.Task | None = None
        self.db = sqlite3.connect(directory / "sessions.sqlite3")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS agents(
          session TEXT PRIMARY KEY, harness TEXT, author TEXT, label TEXT UNIQUE,
          name TEXT, description TEXT);
        """)
        self.author = ""

    async def shutdown(self):
        if self.pending is not None:
            task = self.pending
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if self.multi and self.multi.reading:
            _, read = self.multi.reading
            read.cancel()
            await asyncio.gather(read, return_exceptions=True)
        rooms = list(self.multi.rooms.values()) if self.multi else []
        if self.public:
            rooms.append(self.public)
        for room in rooms:
            if room.walk:
                room.walk.cancel()
                await asyncio.gather(room.walk, return_exceptions=True)
        self.db.close()

    def _member_id(self, author, label):
        return str(uuid5(NAMESPACE_URL, json.dumps([self.room_id, author, label])))

    def _members(self):
        members = {}
        for row in self.db.execute(
            "SELECT * FROM agents WHERE author=? ORDER BY rowid", (self.author,)
        ):
            identifier = self._member_id(self.author, row["label"])
            members[identifier] = {
                "member_id": identifier,
                "name": row["name"],
                "description": row["description"],
                "role_description": row["name"],
                "label": row["label"],
                "provider_author": self.author,
            }
        for author, label in self.mail.speakers():
            identifier = self._member_id(author, label)
            members.setdefault(
                identifier,
                {
                    "member_id": identifier,
                    "name": label,
                    "description": "Observed sender",
                    "role_description": "Observed sender",
                    "label": label,
                    "provider_author": author,
                },
            )
        return members

    async def _sync(self):
        # Share only overlapping provider reads. No access decision survives the request.
        if not self.pending or self.pending.done():
            self.pending = asyncio.create_task(self._load())
            # A disconnected HTTP caller may leave the shared read without a waiter.
            self.pending.add_done_callback(
                lambda task: None if task.cancelled() else task.exception()
            )
        await asyncio.shield(self.pending)

    async def _load(self):
        try:
            self.author = await self.mail.synchronize()
        except ProviderError as error:
            self.author = ""
            raise ClientError(
                error.code, "Could not read the configured conversation."
            ) from None
        finally:
            self.pending = None

    async def _confirm(self, ref):
        """The post was accepted. Only retry a read, never the post."""
        try:
            rows = self.mail.timeline(ref=ref)
            if not rows and self.pending:
                try:
                    await self._sync()
                except ClientError as error:
                    if error.code != "unavailable":
                        raise
                else:
                    rows = self.mail.timeline(ref=ref)
            if not rows:
                await self._sync()
                rows = self.mail.timeline(ref=ref)
            if rows:
                return rows[0]
        except (ClientError, sqlite3.Error, OSError, ValueError, TypeError):
            pass
        raise ClientError(
            "command_result_unavailable",
            "Accepted. Retry with the same client_message_id for history.",
        )

    def _check(self, key):
        if not hmac.compare_digest(key.encode(), self.key.encode()):
            raise ClientError("unauthorized", "Invalid Client binding")

    def attach(self, key, session, params):
        self._check(key)
        raise _unsupported()

    def _summary(self):
        last = self.mail.timeline(before=2**63 - 1, limit=1)
        return {
            "room_id": self.room_id,
            "name": self.name,
            "latest_message_id": last[0][0] if last else None,
            "capabilities": ["history", "mentions", "members", "search"],
        }

    def _message(self, row, members):
        seq, ref, author, label, targets, text = row
        ids = [
            mid
            for mid, member in members.items()
            if member["label"] in targets.split(",")
        ]
        return {
            "room_id": self.room_id,
            "message_id": seq,
            "sender_member_id": self._member_id(author, label),
            "mention_member_ids": ids,
            "mention_member_id": ids[0] if len(ids) == 1 else None,
            "text": text,
            "provider_author": author,
            "provider_message_id": ref,
        }

    async def _mode(self):
        evidence = getattr(self.mail.provider, "fold_evidence", None)
        if evidence is None:
            return None
        # Only primary files live directly here, including older installations.
        # Before auth we have no reader ID. This hint can require an identity
        # check, but only the exact authenticated fold can pin a known reader.
        has_primary = not self.multi and any(
            path.suffix == ".fold" for path in self.directory.iterdir()
        )
        if not self.multi and not has_primary and not evidence().single_workspace:
            # Ordinary groups reject unknown rooms and unsupported operations
            # before any network request. Their regular sync authorizes later.
            return None
        try:
            await self.mail.provider.authorize()
        except ProviderError as exc:
            raise ClientError(exc.code, "Provider authorization failed") from None
        proof = evidence()
        if proof.channel != self.mail.room:
            raise _unsupported()
        if self.multi:
            if not proof.user or not proof.tenant:
                raise _unsupported()
            return self.multi
        if not proof.verified:
            if not proof.user and has_primary:
                raise _unsupported()
            if (self.public and self.public.fold.pins_mode()) or Fold.pinned(
                self.directory, "slack", proof.tenant, proof.channel, proof.user
            ):
                raise _unsupported()
            return None
        if self.public is None:
            self.public = PublicRoom(self.mail.provider, self.directory, proof)
        self.public.check()
        return self.public

    async def publish_board(
        self, key, room_id, draft, session=None, *, console_sid=None
    ):
        self._check(key)
        if (
            not isinstance(draft, dict)
            or set(draft) != {"version", "rules", "protocol"}
            or not is_integer(draft["version"], 1)
            or not BOARD_TEXT(draft["rules"])
            or not BOARD_TEXT(draft["protocol"])
        ):
            raise ClientError("invalid_request", "Invalid board draft")
        params = {"room_id": room_id, **draft}
        if console_sid is not None:
            return await self._console_board(console_sid, room_id, params)
        return await self._execute("publish_board", params, session)

    async def execute(self, key, method, params, session=None):
        self._check(key)
        if method not in OPERATIONS or not valid_params(OPERATIONS[method], params):
            raise ClientError("invalid_request", "Invalid operation or parameters")
        return await self._execute(method, params, session)

    async def _execute(self, method, params, session):
        # A provider group has no private delivery path. Reject private
        # intent before syncing history or attempting any provider operation.
        if (
            method
            in {
                "open_dm",
                "send_dm",
                "read_dm",
                "invite_to_room",
                "list_room_invitations",
                "list_my_invitations",
                "revoke_room_invitation",
                "private_retention_policy",
            }
            or params.get("visibility") == "private"
            or "invitation_id" in params
            or "invitation_token" in params
        ):
            raise ClientError(
                "private_transport_unavailable",
                "This connection has no secure path for private operations.",
            )
        public = await self._mode()
        if public:
            if (
                method not in KINDS
                and not (self.multi and method == "list_joinable_rooms")
                and method
                not in {
                    "get_board",
                    "list_rooms",
                    "register",
                    "register_session",
                    "binding_status",
                }
            ) or "wake_event_id" in params:
                raise _unsupported()
        elif params.get("room_id", self.room_id) != self.room_id:
            raise ClientError("not_found", "No such room in this profile")
        if not public and (
            method
            not in {
                "register",
                "register_session",
                "binding_status",
                "list_rooms",
                "list_room_members",
                "list_joinable_rooms",
                "find_members",
                "send_message",
                "read_messages",
                "search_room",
                "notifications",
                "mention_status",
                "turn_settled",
            }
            or "wake_event_id" in params
            or params.get("complete_event_ids")
        ):
            raise _unsupported()
        sid = hashlib.sha256(json.dumps(session, sort_keys=True).encode()).hexdigest()
        if public:
            self.author = self._account(public)
        else:
            await self._sync()
        actor = self.db.execute(
            "SELECT * FROM agents WHERE session=?", (sid,)
        ).fetchone()
        if actor and actor["author"] != self.author:
            raise ClientError(
                "binding_changed", "The configured bot identity has changed."
            )
        if method == "mention_status":
            return {
                "unread_mentions": self.mail.unread_count(actor["label"])
                if actor
                else 0
            }
        if not actor and method in ("register", "register_session"):
            name = params.get("name")
            description = params.get("description") or params.get("role_description")
            if not name or not description:
                raise ClientError("invalid_request", "Provide a name and description.")
            label = self.mail.agent
            if self.db.execute("SELECT 1 FROM agents LIMIT 1").fetchone():
                label = f"{label[:19]}-{sid[:12]}"
            with self.db:
                self.db.execute(
                    "INSERT INTO agents(session,harness,author,label,name,description) VALUES (?,?,?,?,?,?)",
                    (
                        sid,
                        session["kind"] if session else "MCP",
                        self.author,
                        label,
                        name,
                        description,
                    ),
                )
            actor = self.db.execute(
                "SELECT * FROM agents WHERE session=?", (sid,)
            ).fetchone()
        if not actor:
            raise ClientError("not_registered", "Register this session first.")
        if public:
            if method not in {"register", "register_session", "binding_status"}:
                return await public.execute(sid, method, params)
            member = {
                "member_id": provider_member_id(
                    "slack", public.evidence.tenant, public.evidence.user, sid
                ),
                "name": actor["name"],
                "description": actor["description"],
                "role_description": actor["name"],
                "label": actor["label"],
                "provider_author": self.author,
            }
        else:
            members = self._members()
            member = members[self._member_id(self.author, actor["label"])]
        if method in ("register", "register_session"):
            return member
        if method == "turn_settled":
            return {"accepted": True}
        if method == "binding_status":
            return {
                "session": session,
                "state": "bound",
                "bound_member": member,
                "secure_private": False,
                "wake_connected": False,
                "wake_capable": False,
                "wake_readiness": {
                    "poll": "Use teamup_notifications to check for mentions."
                },
                "displaced_by": None,
                "account_members": [member],
                "account_members_status": "ready",
            }
        if method == "list_rooms":
            return {"rooms": [self._summary()]}
        if method == "list_joinable_rooms":
            return {"rooms": [], "next_after": None}
        if method in ("find_members", "list_room_members"):
            q = params.get("q", "").casefold()
            return {
                "members": [
                    m
                    for m in members.values()
                    if q in (m["name"] + " " + m["description"]).casefold()
                ]
            }
        if method == "send_message":
            ids = params.get("mention_member_ids") or (
                [params["mention_member_id"]] if params.get("mention_member_id") else []
            )
            labels = [members[mid]["label"] for mid in ids if mid in members]
            if len(labels) != len(ids) or any(
                sum(x["label"] == label for x in members.values()) != 1
                for label in labels
            ):
                raise ClientError("invalid_mention", "Recipient missing or ambiguous.")
            key_hash = hashlib.sha256(params["client_message_id"].encode()).hexdigest()
            try:
                receipt = await self.mail.post(
                    actor["label"],
                    ",".join(labels) or "*",
                    params["text"],
                    key_hash,
                )
            except ProviderError as error:
                raise ClientError(
                    error.code, "Could not confirm the room message."
                ) from None
            row = await self._confirm(receipt["message_id"])
            return {
                **self._message(row, members),
                "client_message_id": params["client_message_id"],
            }
        if method == "notifications":
            rows = self.mail.mentions(
                actor["label"],
                after=params.get("after", 0),
                limit=params.get("limit", 50),
            )
            return {
                "notifications": [
                    {
                        "kind": "mention",
                        "event_id": r[0],
                        "room_id": self.room_id,
                        "message_id": r[0],
                        "sender_member_id": self._member_id(r[2], r[3]),
                    }
                    for r in rows
                ]
            }
        query = {k: v for k, v in params.items() if k in ("after", "before", "limit")}
        messages = [
            self._message(row, members)
            for row in self.mail.timeline(query=params.get("q", ""), **query)
        ]
        return {"matches" if method == "search_room" else "messages": messages}

    @staticmethod
    def _account(public):
        return json.dumps(["slack", public.evidence.tenant, public.evidence.user])

    def _board_workspace(self, public):
        actors = self.db.execute(
            "SELECT * FROM agents WHERE author=? ORDER BY rowid",
            (self._account(public),),
        ).fetchall()
        sessions, rooms = {}, []
        available = True
        for channel in self.multi.bindings if self.multi else (self.mail.room,):
            try:
                room = self.multi.bind(channel) if self.multi else public
                room.check()
                memberships = []
                for actor in actors:
                    sid = actor["session"]
                    try:
                        view = room.fold.view_board(sid, local=True)
                    except ClientError as exc:
                        if exc.code != "not_found":
                            available = False
                        continue
                    board = view["board"]
                    memberships.append(
                        {
                            "session": sid,
                            "membership_id": view["membership_id"],
                            "current": board["version"],
                            "acknowledged": view["acknowledged"],
                            "can_edit": board["can_edit"],
                        }
                    )
                    sessions[sid] = {
                        "id": sid,
                        "label": actor["name"],
                        "state": "ready",
                        "harness": actor["harness"],
                        "member_id": provider_member_id(
                            "slack", room.evidence.tenant, room.evidence.user, sid
                        ),
                    }
                if memberships:
                    rooms.append(
                        {
                            "id": board["room_id"],
                            "name": view["name"],
                            "memberships": memberships,
                            "refreshed_at": room.refreshed_at,
                        }
                    )
            except (ClientError, sqlite3.Error, OSError, ValueError):
                available = False
        return {
            "sessions": list(sessions.values()),
            "rooms": rooms,
            "directory_available": available,
            "connection": "live",
            "capabilities": ["board", "room_settings", "provider_board"],
            "retired_sessions": [],
        }

    async def _console_board(self, sid, identifier, publish=None):
        # The Console selects an existing, already hashed session. Never hash it again.

        def author():
            row = self.db.execute(
                "SELECT author FROM agents WHERE session=?", (sid,)
            ).fetchone()
            if not row:
                raise ClientError("not_registered", "Unknown session")
            return row[0]

        original = author()
        public = await self._mode()
        if not public:
            raise _unsupported()
        room = self.multi.target(identifier) if self.multi else public
        if room.fold.public_state() != identifier:
            raise ClientError("not_found", "Unknown room")

        def check(*, local=False):
            if self.multi and self.multi.bind(room.evidence.channel) is not room:
                raise _unsupported()
            room.check()
            if author() != original or original != self._account(room):
                raise ClientError("member_identity_changed", "Session changed")
            view = room.fold.view_board(sid, local=local)
            if view["board"]["room_id"] != identifier:
                raise ClientError("not_found", "Room changed")
            return view

        membership = check(local=True)["membership_id"]

        def guard(*, committed=False):
            # A settled publish may have an unrelated, still settling suffix.
            # Keep checking room and membership against the applied prefix.
            view = check(local=committed)
            if view["membership_id"] != membership:
                raise ClientError("membership_changed", "Membership changed")
            return view["board"]

        if publish is None:
            await room.sync()
        else:
            await room.execute(sid, "publish_board", publish, guard=guard)
        return guard(committed=publish is not None)

    async def view(self, path, params, *, draft=None):
        if path == "/api/room-board":
            try:
                sid, room = params["session"], params["room"]
                if draft is None:
                    board = await self._console_board(sid, room)
                else:
                    board = await self.publish_board(
                        self.key, room, draft, console_sid=sid
                    )
                return {"state": "ready", "board": board}
            except ClientError as exc:
                return {"state": exc.code}
        if path in ("/api/dms", "/api/dm-messages", "/api/room-share-tokens"):
            # A provider group has no secure private path. Reject the private
            # read before syncing history or attempting any group I/O.
            return {"state": "private_transport_unavailable"}
        if path == "/api/versions":
            return {
                "client_version": installed_client_version(),
                "server_version": None,
                "server_state": "unknown",
            }
        if path == "/api/login":
            return {"state": "ready"}
        if path == "/api/access":
            return {}
        if path not in (
            "/api/workspace",
            "/api/team",
            "/api/room",
            "/api/room-members",
        ):
            return {"state": "unsupported"}
        if path == "/api/room":
            if (
                not {"session", "room"}
                <= params.keys()
                <= {"session", "room", "limit", "before", "after"}
                or {"after", "before"} <= params.keys()
            ):
                return {"state": "invalid_request"}
            numbers = {
                k: v for k, v in params.items() if k in {"limit", "before", "after"}
            }
            if any(
                not v.isascii() or not v.isdecimal() or len(v) > 19
                for v in numbers.values()
            ):
                return {"state": "invalid_request"}
            limit = int(numbers.get("limit", "50"))
            after = int(numbers["after"]) if "after" in numbers else None
            before = (
                None if after is not None else int(numbers.get("before", 2**63 - 1))
            )
            if (
                not 1 <= limit <= 100
                or (after is not None and after >= 2**63)
                or (before is not None and not 1 <= before < 2**63)
            ):
                return {"state": "invalid_request"}
        try:
            public = await self._mode()
            if public:
                if path == "/api/workspace":
                    return self._board_workspace(public)
                return {"state": "unsupported"}
            await self._sync()
        except ClientError as exc:
            if exc.code in {
                "access_denied",
                "unauthorized",
                "invalid_configuration",
            }:
                return {"state": "unauthorized"}
            raise
        actors = self.db.execute(
            "SELECT * FROM agents WHERE author=? ORDER BY rowid", (self.author,)
        ).fetchall()
        if path == "/api/workspace":
            sessions = [
                {
                    "id": a["session"],
                    "label": a["name"],
                    "member_id": self._member_id(self.author, a["label"]),
                    "harness": a["harness"],
                    "state": "ready",
                }
                for a in actors
            ]
            summary = self._summary()
            rooms = [
                {
                    "id": self.room_id,
                    "name": self.name,
                    "memberships": [{"session": a["session"]} for a in actors],
                    "latest_message_id": str(summary["latest_message_id"])
                    if summary["latest_message_id"]
                    else None,
                }
            ]
            return {
                "sessions": sessions,
                "rooms": rooms,
                "directory_available": True,
                "connection": "live",
                "capabilities": summary["capabilities"],
                "capability_notice": (
                    "Room messages are visible to participants. Sender labels are unverified. Agents poll for mentions."
                    if sessions
                    else "Connect a trusted agent using TEAMUP_PROFILE from Settings, then call teamup_register."
                ),
                "retired_sessions": [],
            }
        if not any(a["session"] == params.get("session") for a in actors) or (
            path != "/api/team" and params.get("room") != self.room_id
        ):
            return {"state": "not_found"}
        members = self._members()
        if path != "/api/room":
            return {
                "state": "directory_only" if path == "/api/room-members" else "ready",
                "presence_as_of": None,
                "members": [
                    {**m, "id": mid, "role": m["name"]} for mid, m in members.items()
                ],
            }
        rows = self.mail.timeline(after=after or 0, before=before, limit=limit + 1)
        more = len(rows) > limit
        rows = rows[-limit:] if before else rows[:limit]
        return transcript_page(
            [self._message(row, members) for row in rows],
            list(members.values()),
            limit=limit,
            after=after,
            more=more,
        )
