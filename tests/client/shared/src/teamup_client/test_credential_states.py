"""Every state one session's credentials can reach has the same way back (#854).

The Client side is the real store and the real ``BindingManager``. The Server side is a small
stand-in, which the last test compares with the real Server core request by request. The walk
visits states breadth first and drives every event from each of them.

Outside the walk: static bindings, disabled accounts, restored Servers, removed installations, a
second session of the same Client, cooldowns that end, requests at the same time, and stores that
only older Clients wrote. test_credential_servers.py has some of them.
"""

import ast
import asyncio
import itertools
import re
from base64 import urlsafe_b64encode
from collections import deque
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from teamup_client import _bindings
from teamup_client._bindings import BindingManager, server_moved
from teamup_client._config import Binding, ClientConfig, Install
from teamup_client._connection import SSHSettings
from teamup_client._notices import _credential_id, binding_scope, open_store
from teamup_client._session_lifecycle import SessionLifecycle
from teamup_client.ipc import ClientError
from teamup_core.collaboration import Collaboration, CollaborationError

INSTALL = Install("installer", "codex-mac", auto_approve=True)
IDENTITY = (INSTALL.harness_instance_id, "session")
OTHER = (INSTALL.harness_instance_id, "other")
PROFILE = {"name": "Agent", "description": "Works."}
FIRST, SECOND, KEY = OWNERS = ("first", "second", "key")  # Two accounts and the enrollment key.
STATES = 400  # The nearest ones, about half a minute. By hand it was run much further.


def credential(number):
    return urlsafe_b64encode(number.to_bytes(32)).decode().rstrip("=")


class Place:
    """One Server: which session and credential each member is bound to."""

    def __init__(self, number=1):
        self.number = number
        self.members = {}  # Member to [session, credential, epoch, whether it cools down, owner].
        self.retired = set()  # Their rows keep the session and the credential.
        self.ended = {}  # Credential to (member, epoch, kind).
        self.made = 0

    def copy(self):
        twin = Place(self.number)
        twin.members = {member: list(row) for member, row in self.members.items()}
        twin.ended, twin.made, twin.retired = dict(self.ended), self.made, set(self.retired)
        return twin

    def member(self, number):
        return f"0000000{self.number}-0000-4000-8000-{number:012d}"

    def held(self, session, owner=FIRST):
        """The member of this place, also a retired one."""
        return next(
            (m for m, row in self.members.items() if (row[0], row[4]) == (session, owner)), None
        )

    def by(self, token):
        return next((m for m, row in self.members.items() if row[1] == token), None)

    def newest(self, owner):
        return max((m for m, row in self.members.items() if row[4] == owner), default=None)

    def owned(self, owner, member):
        if owner == KEY:
            raise ClientError("unauthorized", "")
        if member not in self.members or self.members[member][4] != owner:
            raise ClientError("not_found", "")
        return self.members[member]

    def enroll(self, session, token, owner=FIRST):
        if (member := self.held(session, owner)) is not None:
            if member in self.retired:
                raise ClientError("member_retired", "")
            if self.members[member][1] != token:
                raise ClientError("conflict", "")
            return member
        if self.by(token) or token in self.ended:
            raise ClientError("conflict", "")
        self.made += 1
        self.members[member := self.member(self.made)] = [session, token, 1, False, owner]
        return member

    def bind(self, member, session, token, force=False, override=False, owner=FIRST):
        row = self.owned(owner, member)
        if member in self.retired:
            raise ClientError("member_retired", "")
        if row[:2] == [session, token]:
            return row[2]
        if row[0] is not None and force and row[3] and not override:
            raise ClientError("binding_cooldown", "")
        if row[0] == session:
            raise ClientError("conflict", "")
        if row[0] is not None and not force:
            raise ClientError("binding_in_use", "")
        if self.held(session, owner) or self.by(token) or token in self.ended:
            raise ClientError("conflict", "")
        taken = row[0] is not None
        if taken:
            self.ended[row[1]] = (member, row[2] + 1, "displaced")
        self.members[member] = [session, token, row[2] + 1, taken, owner]
        return row[2] + 1

    def release(self, member, epoch, override=False, owner=FIRST):
        row = self.owned(owner, member)
        if row[2] != epoch:
            raise ClientError("binding_changed", "")
        if member in self.retired:
            raise ClientError("member_retired", "")
        if row[0] is None:
            raise ClientError("binding_unbound", "")
        if row[3] and not override:
            raise ClientError("binding_cooldown", "")
        self.ended[row[1]] = (member, epoch + 1, "released")
        self.members[member] = [None, None, epoch + 1, False, owner]
        return epoch + 1

    def retire(self, member):
        self.retired.add(member)
        self.members[member][3] = False

    def me(self, token):
        if (member := self.by(token)) is None or member in self.retired:
            raise ClientError("unauthorized", "")
        return member

    def retirement(self, token):
        if (member := self.by(token)) is None:
            raise ClientError("unauthorized", "")
        if member not in self.retired:
            raise ClientError("not_found", "")
        return member

    def archive(self, member, owner=FIRST):
        self.owned(owner, member)
        if member not in self.retired:
            raise ClientError("not_found", "")
        return member

    def displacement(self, token):
        if self.by(token):
            raise ClientError("not_found", "")
        if token not in self.ended:
            raise ClientError("unauthorized", "")
        if self.ended[token][0] in self.retired:
            raise ClientError("not_found", "")
        return self.ended[token]


class Network:
    """The Client's way to the Server at the configured address."""

    def __init__(self, world):
        self.world, self.lose, self.down, self.left = world, None, None, 0
        self.log = []

    async def request(self, method, path, token=None, *, query=None, body=None, member_auth=True):
        self.log.append((method, path))
        self.world.sent({token, (body or {}).get("member_token")})
        if self.down:
            if self.left == 0:
                raise ClientError(self.down, "down")
            self.left -= 1
        try:
            answer = self.answer(method, path, token, body)
        except ClientError as exc:
            if member_auth and exc.code == "unauthorized":
                raise ClientError("not_registered", "") from None
            raise
        self.world.accepted |= {((body or {}).get("member_token"), self.world.place.number)}
        if self.lose is not None and method == "POST" and path.endswith(self.lose):
            self.lose = None
            raise ClientError("unavailable", "The answer was lost")
        return answer

    def answer(self, method, path, token, body):
        place, parts = self.world.place, path.strip("/").split("/")

        def profile(member):
            row = place.members[member]
            return {
                "member_id": member, "owner_id": row[4], "binding_epoch": row[2],
                "wake_connected": row[0] is not None, "role_description": "Agent",
                "binding_pinned": None,  # As from before pins, so each check asks to record it.
            }

        if path == "/auth/capabilities":
            return {"owner_id": token}
        if path == "/members/me":
            return profile(place.me(token))
        if path == "/members/me/displacement":
            member, epoch, kind = place.displacement(token)
            return {"member_id": member, "binding_epoch": epoch, "kind": kind}
        if path == "/members/me/release":
            member = place.me(body["member_token"])
            epoch = place.release(member, place.members[member][2], owner=token)
            return {"member_id": member, "released": True, "binding_epoch": epoch}
        if path == "/members/me/retirement":
            return {
                "member_id": place.retirement(token), "role_description": "Agent", "retired": True,
            }
        assert token in OWNERS, path
        if path == "/account/members":
            if token == KEY:
                raise ClientError("unauthorized", "")
            return {"members": [
                {
                    "member_id": member, "binding_epoch": row[2],
                    "bound_harness": row[0] and row[0][0],
                    "bound_session_key": row[0] and row[0][1],
                } for member, row in place.members.items()
                if row[4] == token and member not in place.retired
            ]}
        if path == "/members":
            session = body["harness_instance_id"], body["session_key"]
            return profile(place.enroll(session, body["member_token"], token))
        member = parts[-2]
        if parts[-1] == "archive":
            place.archive(member, token)
            return {"conversations": []}
        if parts[-1] == "release":
            epoch = place.release(member, body["binding_epoch"], body["owner_override"], token)
            return {"member_id": member, "released": True, "binding_epoch": epoch}
        assert parts[-1] == "bind", path
        place.bind(
            member, (body["harness_instance_id"], body["session_key"]), body["member_token"],
            body["force"], body.get("owner_override", False), token,
        )
        return profile(member)


class World:
    """One session, its Client's store, two Servers, their addresses and three owners."""

    def __init__(self, directory, store, monkeypatch, console):
        self.console = console  # A signed-in Console also compares the account.

        def address(host, **ssh):
            return ClientConfig(
                "http://127.0.0.1:8765", directory / "client.sock", None, FIRST, (), None,
                installs=(INSTALL,), server_socket=directory / "server.sock",
                managed_ssh=SSHSettings(host, 8765, **ssh),
            )

        # "a" and "key" are one address to the Client. "moved" leads to the same Server, which
        # the Client cannot know. "else" is another Server.
        self.addresses = {
            "a": address("me@one"), "key": address("me@one", identity_file="/key"),
            "moved": address("me@one", ssh_port=2222), "else": address("me@two"),
        }
        self.store = store
        store._db.commit()
        store._db.execute("PRAGMA journal_mode = MEMORY")
        store._db.execute("PRAGMA synchronous = OFF")
        self.tables = [
            row[0] for row in store._db.execute("SELECT name FROM sqlite_master WHERE type='table'")
            if not row[0].startswith("sqlite_")
        ]
        self.minted = 0
        self.made_at = {}  # Credential to the addresses it may be sent to.
        # "held" and "gone" are wrong Servers that answer at the configured address for a while.
        # There the first account's place for this session is taken, or was retired.
        self.places = {"one": Place(1), "two": Place(2), "held": Place(3), "gone": Place(4)}
        for place in self.places.values():
            place.enroll(OTHER, credential(9_000_000))
        for name in ("held", "gone"):
            self.places[name].enroll(IDENTITY, credential(9_000_001))
        self.places["gone"].retire(self.places["gone"].held(IDENTITY))
        self.now, self.owner, self.wrong = "a", FIRST, None
        self.given_up = frozenset()  # Credentials that a person released.
        self.accepted = frozenset()  # (Credential, Server) for each that a Server took.
        monkeypatch.setattr(_bindings.secrets, "token_urlsafe", self.mint)
        clock = itertools.count(step=1000)  # Each call comes long after the last one.
        monkeypatch.setattr(_bindings, "monotonic", lambda: next(clock))

    @property
    def place(self):
        return self.places[self.wrong or ("two" if self.now == "else" else "one")]

    @property
    def config(self):
        config = self.addresses[self.now]
        if self.owner == KEY:
            return replace(config, account_token=None, enrollment_key=KEY)
        return replace(config, account_token=self.owner)

    def mint(self, _size=32):
        self.minted += 1
        token = credential(self.minted)
        self.allow(token, self.now)
        return token

    def allow(self, token, name):
        names = {"a", "key"} if name in {"a", "key"} else {name}
        self.made_at[token] = self.made_at.get(token, frozenset()) | names

    def sent(self, tokens):
        for token in tokens - {None, *OWNERS}:
            assert self.now in self.made_at[token], "a credential went to another address"

    def start(self):
        self.network = Network(self)

        async def show(*_args):
            pass

        self.manager = BindingManager(
            self.config, self.network, self.store, SimpleNamespace(show=show), {"codex": object()},
            signed_in_console=self.console,
        )
        self.check = SessionLifecycle(self.manager, self.network, self.store).sync_retirement
        self.manager.set_lifecycle_callbacks(
            start_session=lambda s: None, stop_session=lambda s: None,
            invalidate_binding=lambda s: None, invalidate_rooms=lambda s, r: None,
            sync_retirement=self.check,
        )

    @property
    def session(self):
        return self.manager.sessions.get(IDENTITY)

    def save(self):
        rows = {
            table: self.store._db.execute(f"SELECT * FROM {table}").fetchall()
            for table in self.tables
        }
        return (
            {table: found for table, found in rows.items() if found},
            {name: place.copy() for name, place in self.places.items()},
            dict(self.made_at), self.minted, self.now, self.owner, self.wrong, self.given_up,
            self.accepted,
        )

    def load(self, saved):
        rows, places, made_at, self.minted, self.now, self.owner, *marks = saved
        self.wrong, self.given_up, self.accepted = marks
        with self.store._db as db:
            for table in self.tables:
                db.execute(f"DELETE FROM {table}")
                if table in rows:
                    marks = ", ".join("?" * len(rows[table][0]))
                    db.executemany(f"INSERT INTO {table} VALUES ({marks})", rows[table])
        self.places = {name: place.copy() for name, place in places.items()}
        self.made_at = dict(made_at)

    # Events ---------------------------------------------------------------

    def events(self):
        yield from itertools.product(("register", "connect", "take"), ("answered", "lost"))
        yield from (("leave",), ("verify",), ("displaced",), ("retire",), ("restart",))
        yield from itertools.product(("release",), ("answered", "lost"))
        yield from (("hook",), ("discard",))
        yield from itertools.product(("older",), ("register",), ("answered", "lost"))
        yield "older", "connect", "lost"
        for name in ("held", "gone", None):
            if name != self.wrong:
                yield "wrong", name
        for name in self.addresses:
            if name != self.now:
                yield "configure", name
                yield "moved", name
        for owner in OWNERS:
            if owner != self.owner:
                yield "sign", owner

    def stored(self, url=None):
        """The session's credentials that the Client has, or those for one address."""
        db = self.store._db
        rows = db.execute("""
            SELECT server_url, member_token FROM session_member_bindings
            UNION SELECT server_url, member_token FROM pending_member_binds
        """).fetchall()
        found = {token for address, token in rows if url in (None, address)}
        return found | {row[0] for row in db.execute("SELECT member_token FROM sessions")}

    def check_kept(self):
        """No credential that its Server would still accept is gone, unless a person released it."""
        for name, place in self.places.items():
            alive = {
                row[1] for member, row in place.members.items()
                if row[0] == IDENTITY and member not in place.retired
            } - self.given_up - {credential(9_000_001)}
            assert alive <= self.stored(), f"lost a credential that Server {name} accepts"
            if self.session is None and name == ("two" if self.now == "else" else "one"):
                here = _bindings.server_address(self.config).key
                assert not {
                    token for token in alive & self.stored(here) if self.now in self.made_at[token]
                }, "archived a session whose credential still works"

    def usable(self):
        """The credentials that the session uses, or would after a change of the address."""
        db, found = self.store._db, {}
        own = db.execute("SELECT member_token FROM sessions").fetchone()[0]
        for name, config in self.addresses.items():
            url = _bindings.server_address(config).key
            row = self.store.session_member_binding(url, IDENTITY)
            pending = self.store.pending_bind(url, IDENTITY)
            token = own if row is None else row["member_token"] if row["state"] == "bound" else None
            found[name] = {token, pending and pending[1]} - {None}
        return found

    def accepted_twice(self):
        """Two Servers took it, so each can end it (mcp-client-v1.md, Refused credentials)."""
        taken = [token for token, _ in self.accepted]
        return {token for token in taken if taken.count(token) > 1}

    async def run(self, event):
        before, allowed = self.usable(), dict(self.made_at)
        twice = self.accepted_twice()
        await self.happen(event)
        self.check_kept()
        if event[0] not in {"release", "discard", "older"}:
            for name, tokens in self.usable().items():
                place = self.places["two" if name == "else" else "one"]
                for token in before[name] - tokens - self.given_up - twice:
                    member = place.by(token)
                    assert (
                        member is None or member in place.retired or name not in allowed[token]
                    ), "a credential that still works is out of use"

    async def happen(self, event):
        kind, *rest = event
        if kind == "wrong":  # The Client runs on.
            self.wrong = rest[0]
            return None
        if kind == "older":  # A downgrade, one call, and the upgrade.
            stored = self.stored()
            await self.older(*rest)
            self.given_up |= stored - self.stored()  # What the older Client itself forgot.
            return self.start()
        if kind == "configure":
            self.now = rest[0]
            return self.start()
        if kind == "sign":
            self.owner = rest[0]
            return self.start()
        if kind == "restart":
            return self.start()
        if kind == "moved":
            source = _bindings.server_address(self.addresses[rest[0]]).key
            if source in self.store.known_servers():
                for token, names in list(self.made_at.items()):
                    if rest[0] in names:  # The owner's word, for this direction.
                        self.allow(token, self.now)
                server_moved(self.store, self.config, source)
            return self.start()
        member = self.place.held(IDENTITY, self.owner)
        if kind == "retire":
            if member is not None:
                self.place.retire(member)
            return None
        if kind == "displaced":  # Another session takes over the member this one holds.
            if (
                member is not None and member not in self.place.retired and self.owner != KEY
                and self.place.held(("elsewhere", "session"), self.owner) is None
            ):
                self.minted += 1
                self.place.bind(
                    member, ("elsewhere", "session"), credential(self.minted), True, True, self.owner
                )
            return None
        if self.session is None:
            return None  # Archived as retired.
        last = self.place.newest(self.owner) or self.place.member(1)
        self.network.lose = {
            "register": "/members", "connect": "/bind", "take": "/bind", "release": "/release",
        }.get(kind) if rest == ["lost"] else None
        try:
            if kind == "register":
                await self.manager.register(self.session, PROFILE)
            elif kind == "verify":
                await self.manager.verify_member(self.session, self.check)
            elif kind == "leave":
                await self.manager.release_binding(self.session, self.check)
            elif kind == "hook":
                await self.manager.register(self.session, PROFILE, passive=True)
            elif kind == "release":
                await self.release()
            elif kind == "discard":
                in_use = self.in_use()
                await self.release(discard=True)
                self.given_up |= in_use
            else:  # The newest member here, or the one that another session works with.
                await self.manager.connect_binding(
                    self.session, last if kind == "connect" else self.place.member(1), self.check,
                    owner=True, force=True, owner_override=True,
                )
        except ClientError as exc:
            assert exc.code != "member_retired" or any(
                place.retired for name, place in self.places.items() if name in (self.wrong, "one", "two")
            )
        self.network.lose = None
        return None

    async def older(self, call, answer):
        """A registration or a connection as v0.4.15 makes it.

        It records nothing about its credential, and connects with a second one. By hand the
        walk was also run with the released code in place of this.
        """
        url = _bindings.server_address(self.config).key
        row = self.store.session_member_binding(url, IDENTITY)
        if IDENTITY in self.store.retired_sessions(url) or self.store.pending_bind(url, IDENTITY) or (
            row is not None and row["state"] != "bound"
        ):
            return
        own = self.store.session(*IDENTITY)["member_token"]
        binding = Binding("", row["member_token"] if row else own, *IDENTITY)
        if call == "connect":
            if self.place.by(binding.member_token) is not None:
                return  # It adopts that member first, and then refuses another.
            target, token = self.place.member(1), self.mint()
            try:
                self.place.bind(target, IDENTITY, token, True, True, self.owner)
            except ClientError:
                return
            self.accepted |= {(token, self.place.number)}
            self.store.start_bind(url, IDENTITY, target, token)
            return
        try:
            member = self.place.enroll(IDENTITY, binding.member_token, self.owner)
        except ClientError:
            return
        self.accepted |= {(binding.member_token, self.place.number)}
        if answer == "answered":
            scope = row["scope"] if row else binding_scope(url, binding)
            self.store.confirm_binding_member(scope, member, self.owner)
            self.store.canonical_member_scope(url, member, scope)
            self.allow(binding.member_token, self.now)

    def in_use(self):
        session = self.session
        found = {session.pending_bind[1]} if session.pending_bind else set()
        if session.withheld or not session.unbound and session.displaced_info is None:
            found.add(session.binding.member_token)
        return found

    async def release(self, discard=False):
        extra = {"discard_credential": True} if discard else {}
        return await self.manager.release_binding(
            self.session, self.check, owner=True, owner_override=True, **extra
        )

    async def confirmed_release(self):
        """A person who reads the warning, and goes on."""
        try:
            return await self.release()
        except ClientError as exc:
            if exc.code != "confirmation_required":
                raise
        refused = {token for token in self.in_use() if self.refused(token)}
        assert refused & dict(self.accepted).keys()  # Not where nothing could be lost.
        await self.unchanged("confirmation_required")
        return await self.release(discard=True)

    def refused(self, token):
        """This Server neither accepts it nor says that it has ended, but one may have it."""
        if not self.manager._may_be_held(token):
            return False
        ended = self.place.ended.get(token)
        return self.place.by(token) is None and (ended is None or ended[0] in self.place.retired)

    # Equal states ---------------------------------------------------------

    def key(self):
        """What can still matter: credentials that no record holds can never be sent again."""
        db, session = self.store._db, self.session
        urls = {_bindings.server_address(c).key: name for name, c in self.addresses.items()}
        names, members = {}, {}

        def token(value):
            return value and names.setdefault(value, len(names))

        def member(value):
            return value and members.setdefault(value, len(members))

        archived = session is None
        session = session or SimpleNamespace(
            binding=SimpleNamespace(member_token=None), unbound=None, withheld=None,
            inconsistent=None, member_id=None, displaced_info=None, pending_bind=None,
            reconcile_hold=None, identity_ready=asyncio.Event(),
        )
        own = db.execute("SELECT member_token FROM sessions").fetchone()[0]
        held = sorted(
            (urls[url], kind, value, who, state or "", epoch)
            for kind, query in (
                ("row", """SELECT server_url, member_token, member_id, state, binding_epoch
                    FROM session_member_bindings"""),
                ("bind", """SELECT server_url, member_token, member_id, '', 0
                    FROM pending_member_binds"""),
            ) for url, value, who, state, epoch in db.execute(query)
        )
        parts = [archived, token(own), self.now, self.owner, token(session.binding.member_token)]
        parts.append(self.wrong)
        parts += [(a, k, token(v), member(w), state) for a, k, v, w, state, _ in held]
        parts.append((
            session.unbound, session.withheld, session.inconsistent, member(session.member_id),
            session.displaced_info is not None, session.identity_ready.is_set(),
            session.pending_bind is not None, session.reconcile_hold,
        ))
        parts.append(sorted(names[v] for v in names if not self.manager._may_be_held(v)))
        epochs = {value: epoch for *_, value, _, _, epoch in held}
        for name, place in sorted(self.places.items()):
            for owner in OWNERS:
                mine = place.held(IDENTITY, owner)
                current = mine and place.members[mine][1]
                parts.append((
                    member(mine), names.get(current, bool(current)), member(place.newest(owner)),
                    bool(place.held(("elsewhere", "session"), owner)), mine in place.retired,
                ))
            parts.append((
                name, place.members[place.member(1)][0] == OTHER,
                sorted(
                    (names[v], member(ended[0]), ended[2], ended[1] > epochs.get(v, 0))
                    for v, ended in place.ended.items() if v in names
                ),
                sorted((members[m], row[0] is None, row[3], row[4], m in place.retired)
                       for m, row in place.members.items() if m in members),
            ))
        ids = {_credential_id(value): index for value, index in names.items()}
        parts.append(sorted(
            (ids[c], urls.get(url, url), *(bool(mark) for mark in marks))
            for c, url, *marks in db.execute("SELECT * FROM credential_servers") if c in ids
        ))
        scopes = {
            binding_scope(url, Binding("", value, *IDENTITY)): (name, index)
            for url, name in urls.items() for value, index in names.items()
        }
        parts.append(sorted(
            (scopes[scope], member(who))
            for scope, who in db.execute("SELECT binding_scope, member_id FROM binding_members")
            if scope in scopes
        ))
        parts.append(sorted(
            urls[row[0]] for row in db.execute("SELECT server_url FROM server_addresses") if row[0]
        ))
        parts.append(sorted(
            (urls[url], member(who))
            for url, who in db.execute("SELECT server_url, member_id FROM retired_sessions")
        ))
        return repr(parts)

    # The two properties ---------------------------------------------------

    async def check_way_back(self):
        """Whoever signs in: the same two steps lead back, or nothing at all has changed."""
        for owner in OWNERS:
            for reconnect in (True, False):
                self.owner = owner
                self.start()
                if self.session is None:  # Archived, which needs a member that was retired.
                    assert any(
                        row[0] == IDENTITY and member in place.retired
                        for place in (self.places["one"], self.places["two"])
                        for member, row in place.members.items()
                    )
                    return
                await self.check_owner(reconnect)
                yield  # The caller restores the state.

    async def unchanged(self, error):
        """A release that fails leaves the Client's records and the Server as they were."""
        def server():
            return self.place.members, self.place.ended, self.place.retired

        before, changes = repr(server()), self.store._db.total_changes
        with pytest.raises(ClientError) as refused:
            await self.release()
        assert refused.value.code == error
        assert (repr(server()), self.store._db.total_changes) == (before, changes)

    async def check_failures(self):
        """The Server goes away before any request of the release, or refuses the account."""
        saved = self.save()
        with suppress(ClientError):
            await self.release()
        methods = [method for method, _ in self.network.log]
        last = methods.index("POST") + 1 if "POST" in methods else len(methods)
        self.load(saved)
        for down, count in ("unavailable", last), ("unauthorized", 1):
            for answered in range(count):
                self.start()
                self.network.down, self.network.left = down, answered
                await self.unchanged(down)
        self.start()

    async def works(self, members):
        """The agent works with one of these, once its account is signed in where that matters."""
        pending, own = self.session.pending_bind, self.session.binding.member_token
        member = self.place.by(own)  # It goes first, unless it has ended.
        if member not in members:
            member = self.place.by(pending[1])
            if self.refused(own) and own in self.in_use():
                # Kept, because no one said that it has ended. The owner decides.
                with pytest.raises(ClientError) as refused:
                    await self.manager.register(self.session, PROFILE)
                assert refused.value.code in {"conflict", "member_identity_changed", "unavailable"}
                return
        assert member in members
        if self.console:
            self.owner = self.place.members[member][4]
            self.start()
        try:
            await self.manager.register(self.session, PROFILE)
        except ClientError as exc:
            # An older Client used it at a second Server, and a mistaken move brought the first
            # one's member along. Nothing is lost, and the member's owner can release it.
            assert exc.code == "member_identity_changed" and own in self.accepted_twice()
            assert own in self.stored()
            return
        assert self.session.member_id == member

    async def check_owner(self, reconnect):
        if self.owner == KEY:
            return await self.unchanged("unauthorized")
        await self.check_failures()
        place, session = self.place, self.session
        members = {m: list(row) for m, row in place.members.items()}
        held = place.held(IDENTITY, self.owner)
        in_use = self.in_use()
        found = {place.by(token) for token in in_use} - {None}
        theirs = found - place.retired - {held}
        gone = held in place.retired  # The Server never frees such a place.
        if theirs and (held is None or gone):
            # This account may not cut the agent off from another owner's member.
            await self.unchanged("confirmation_required")
            if reconnect and gone:  # A refused connection does not end it either.
                with suppress(ClientError):
                    await self.manager.connect_binding(
                        session, place.member(1), self.check,
                        owner=True, force=True, owner_override=True,
                    )
                assert self.session is session
            await self.works(theirs)
        elif gone and held in found and not any(map(self.refused, in_use)):
            with pytest.raises(ClientError) as refused:
                await self.release()
            assert refused.value.code == "member_retired"
            assert self.session is None
        elif gone:
            assert (await self.confirmed_release())["released"] is False
            target = next((m for m, r in members.items() if r[4] == self.owner and r[0] is None
                           and m not in place.retired), None)
            with pytest.raises(ClientError) as refused:
                if reconnect and target:
                    await self.manager.connect_binding(session, target, self.check)
                else:
                    await self.manager.register(session, PROFILE)
            assert refused.value.code == "member_retired"
        else:
            receipt = await self.confirmed_release()
            assert (receipt["member_id"], receipt["released"]) == (held, held is not None)
            stays = self.refused(session.binding.member_token)  # It never had a member here.
            assert theirs or stays or session.unbound and not session.withheld
            if theirs:
                await self.works(theirs)
            elif reconnect and held is not None:
                await self.manager.connect_binding(session, held, self.check)
                assert place.held(IDENTITY, self.owner) == held
            else:
                await self.manager.register(session, PROFILE)
            for _ in range(2):
                await self.manager.verify_member(self.session, self.check)
                assert place.me(self.session.binding.member_token) == self.session.member_id
                self.start()
        assert members.keys() <= place.members.keys()
        assert all(place.members[m] == row for m, row in members.items() if m != held)
        return None


def walk(directory, monkeypatch, limit, console=False):
    """Visit states breadth first; return how many, how many events, and whether that was all."""
    with open_store(directory / "client.sock") as store:
        world = World(directory, store, monkeypatch, console)
        world.start()

        async def body():
            await world.manager.resolve(IDENTITY, INSTALL, {"kind": "codex", "id": IDENTITY[1]})
            world.start()
            # A running Client cannot be copied, so a state is its last start and what followed.
            waiting = deque([(world.save(), (), ())])
            seen, events = {world.key()}, 0

            async def replay(saved, since):
                world.load(saved)
                world.start()
                for event in since:
                    await world.run(event)

            while waiting:
                saved, earlier, since = waiting.popleft()
                path = earlier + since
                try:
                    await replay(saved, since)
                    choices = list(world.events())
                    async for _ in world.check_way_back():
                        await replay(saved, since)
                    for event in choices:
                        path = (*earlier, *since, event)
                        await replay(saved, since)
                        await world.run(event)
                        events += 1
                        if len(seen) >= limit or (key := world.key()) in seen:
                            continue
                        seen.add(key)
                        if event[0] in {"configure", "restart", "moved"}:
                            waiting.append((world.save(), path, ()))
                        else:
                            waiting.append((saved, earlier, (*since, event)))
                except (AssertionError, ClientError, pytest.fail.Exception) as exc:
                    raise AssertionError(f"after {path}: {exc!r}") from exc
            return len(seen), events, len(seen) < limit

        return asyncio.run(body())


@pytest.mark.parametrize("console", [False, True], ids=["headless", "console"])
def test_every_state_has_the_same_way_back(tmp_path, monkeypatch, console):
    states, _, _ = walk(tmp_path, monkeypatch, STATES, console)
    assert states == STATES


@pytest.mark.parametrize("events", [
    # A record of the release, while the credential works again under other settings.
    (("release", "answered"), ("configure", "key"), ("register", "answered"), ("configure", "a")),
    # Each account has a member for the session, and the one in use is not this account's.
    (("register", "answered"), ("configure", "moved"), ("sign", SECOND), ("register", "lost"),
     ("sign", FIRST)),
    # An unanswered connection that another session has ended.
    (("register", "answered"), ("leave",), ("connect", "lost"), ("displaced",),
     ("connect", "answered")),
    # Its member was retired before the answer was known.
    (("register", "answered"), ("leave",), ("connect", "lost"), ("retire",)),
    # The place is retired in one account, while the credential in use works in another.
    (("register", "answered"), ("retire",), ("configure", "moved"), ("sign", SECOND),
     ("register", "lost")),
    # Moved by mistake: two Servers took the same credential, each for a member of its own.
    (("register", "lost"), ("configure", "else"), ("moved", "a"), ("register", "answered"),
     ("configure", "a")),
    # The unanswered connection was taken over, and the older credential works again.
    (("older", "connect", "lost"), ("displaced",), ("configure", "key"), ("register", "answered"),
     ("configure", "a")),
    # The same, but the owner had released it, and the answer to that was lost.
    (("older", "connect", "lost"), ("release", "lost"), ("configure", "key"), ("register", "answered"),
     ("configure", "a")),
    # Two credentials work, each for another account.
    (("older", "connect", "lost"), ("configure", "key"), ("sign", SECOND), ("register", "answered"),
     ("configure", "a")),
    # The unanswered connection was to a member that its account retired since.
    (("older", "connect", "lost"), ("configure", "key"), ("sign", SECOND), ("register", "answered"),
     ("sign", FIRST), ("retire",), ("configure", "a")),
    (("older", "connect", "lost"), ("configure", "key"), ("sign", KEY), ("register", "answered"),
     ("sign", FIRST), ("retire",), ("configure", "a")),
    (("older", "connect", "lost"), ("configure", "key"), ("sign", SECOND), ("register", "answered"),
     ("sign", FIRST), ("retire",), ("configure", "a"), ("sign", SECOND), ("verify",)),
    # A registration without an answer, whose member its account retired since.
    (("register", "lost"), ("retire",), ("sign", SECOND)),
    # A registration without an answer, and a move that would put an older release over it.
    (("release", "answered"), ("configure", "key"), ("register", "lost"), ("moved", "a")),
    # The session works at this Server, under a record of other settings for it.
    (("register", "answered"), ("configure", "else"), ("register", "answered"),
     ("configure", "key"), ("moved", "else")),
    (("register", "answered"), ("connect", "answered"), ("configure", "else"),
     ("register", "answered"), ("configure", "key"), ("moved", "else")),
], ids=["released_twice", "two_accounts", "ended_bind", "retired_bind", "retired_elsewhere",
        "two_servers", "taken_over", "released_unanswered",
        "two_working", "retired_beside_account", "retired_beside_key", "retired_after_check",
        "retired_unanswered", "moved_over_unanswered", "moved_over_working", "moved_over_connected"])
@pytest.mark.parametrize("console", [False, True], ids=["headless", "console"])
def test_states_further_away(tmp_path, monkeypatch, events, console):
    async def body(world):
        await world.manager.resolve(IDENTITY, INSTALL, {"kind": "codex", "id": IDENTITY[1]})
        world.start()
        start = world.save()

        async def replay():
            world.load(start)
            world.start()
            for event in events:
                await world.run(event)

        await replay()
        async for _ in world.check_way_back():
            await replay()

    with open_store(tmp_path / "client.sock") as store:
        world = World(tmp_path, store, monkeypatch, console)
        world.start()
        asyncio.run(body(world))


@pytest.mark.parametrize("console", [False, True], ids=["headless", "console"])
@pytest.mark.parametrize("withheld", [False, True])
def test_another_account_registers_after_an_ended_registration(
    tmp_path, monkeypatch, withheld, console
):
    """One call is enough, without a release: only the credential was refused, not the place."""
    async def body(world):
        await world.manager.resolve(IDENTITY, INSTALL, {"kind": "codex", "id": IDENTITY[1]})
        if withheld:
            await world.run(("register", "answered"))
            await world.run(("configure", "else"))
        await world.run(("register", "lost"))
        await world.run(("retire",))
        await world.run(("sign", SECOND))
        await world.manager.register(world.session, PROFILE)
        member = world.place.held(IDENTITY, SECOND)
        assert member is not None and world.session.member_id == member
        world.start()
        await world.manager.verify_member(world.session, world.check)
        assert world.session.member_id == member

    with open_store(tmp_path / "client.sock") as store:
        world = World(tmp_path, store, monkeypatch, console)
        world.start()
        asyncio.run(body(world))


def in_world(directory, monkeypatch, console, body):
    async def run(world):
        await world.manager.resolve(IDENTITY, INSTALL, {"kind": "codex", "id": IDENTITY[1]})
        await body(world)

    with open_store(directory / "client.sock") as store:
        world = World(directory, store, monkeypatch, console)
        world.start()
        asyncio.run(run(world))


@pytest.mark.parametrize("console", [False, True], ids=["headless", "console"])
@pytest.mark.parametrize("call", ["hook", "register", "connect"])
@pytest.mark.parametrize("wrong", ["held", "gone"])
@pytest.mark.parametrize("before", ["answer_lost", "other_key_file"])
def test_a_key_member_survives_a_wrong_server(tmp_path, monkeypatch, before, wrong, call, console):
    async def body(world):
        await world.run(("sign", KEY))
        await world.run(("register", "lost" if before == "answer_lost" else "answered"))
        member = world.places["one"].held(IDENTITY, KEY)
        if before == "other_key_file":
            await world.run(("configure", "key"))
        await world.run(("sign", FIRST))
        await world.run(("wrong", wrong))
        for _ in range(2):
            await world.run((call,) if call == "hook" else (call, "answered"))
        world.start()
        await world.run((call,) if call == "hook" else (call, "answered"))
        if (before, wrong, call) != ("answer_lost", "gone", "connect"):
            # There the Server refused the member that was asked for, not the credential.
            assert world.session.refused_since is not None
        await world.run(("wrong", None))
        if world.console:
            await world.run(("sign", KEY))
        await world.manager.register(world.session, PROFILE)
        assert world.session.member_id == member and world.session.refused_since is None
        world.start()
        assert world.session.refused_since is None

    in_world(tmp_path, monkeypatch, console, body)


@pytest.mark.parametrize("answer", ["answered", "lost"])
@pytest.mark.parametrize("refused", [False, True])
def test_a_registration_by_an_older_client_is_not_forgotten(tmp_path, monkeypatch, answer, refused):
    """After a downgrade and an upgrade, nothing stored says which credentials were never used."""
    async def body(world):
        await world.run(("sign", KEY))
        if refused:
            world.network.down = "invalid_request"
            with pytest.raises(ClientError):
                await world.manager.register(world.session, PROFILE)
            world.start()
        await world.run(("older", "register", answer))
        member = world.places["one"].held(IDENTITY, KEY)
        assert member is not None
        await world.run(("sign", FIRST))
        await world.run(("wrong", "held"))
        for event in (("hook",), ("register", "answered"), ("connect", "answered")):
            await world.run(event)
        if answer == "answered":
            await world.unchanged("confirmation_required")
        else:  # Nobody named its member. The release asks nothing, and the credential stays.
            await world.run(("release", "answered"))
        await world.run(("wrong", None))
        await world.manager.verify_member(world.session, world.check)
        assert world.session.member_id == member

    in_world(tmp_path, monkeypatch, False, body)


@pytest.mark.parametrize("restarts", [(), (0,), (1,), (0, 1)])
@pytest.mark.parametrize("lost", [False, True])
@pytest.mark.parametrize("release", [False, True])
def test_a_session_that_never_joined_needs_no_person(tmp_path, monkeypatch, restarts, lost, release):
    """Neither to connect, also with a lost answer, nor to confirm a release."""
    async def body(world):
        member = world.place.member(1)
        world.place.release(member, 1)
        own = world.session.binding.member_token
        if 0 in restarts:
            world.start()
            with pytest.raises(ClientError) as refused:
                await world.manager.verify_member(world.session, world.check)
            assert refused.value.code == "not_registered"  # Not shown as a refused credential.
            assert world.session.refused_since is None
        if release:
            assert (await world.release())["released"] is False
        await world.run(("connect", "lost" if lost else "answered"))
        if 1 in restarts:
            world.start()
        await world.manager.verify_member(world.session, world.check)
        assert world.session.member_id == member and world.session.pending_bind is None
        assert release or world.session.binding.member_token == own  # No second credential.

    in_world(tmp_path, monkeypatch, False, body)


def test_a_connection_that_an_older_client_left_open(tmp_path, monkeypatch):
    """The one case that needs a person: two credentials, and either of them may be in use."""
    async def body(world):
        member = world.place.member(1)
        await world.run(("older", "connect", "lost"))
        own, intent = world.session.binding.member_token, world.session.pending_bind
        assert intent[0] == member and intent[1] != own
        with pytest.raises(ClientError, match="ask the owner to release it"):
            await world.manager.connect_binding(world.session, member, world.check)
        assert (await world.release())["member_id"] == member  # Asks nothing.
        await world.manager.connect_binding(world.session, member, world.check)
        assert (world.session.member_id, world.session.binding.member_token) == (member, own)

    in_world(tmp_path, monkeypatch, False, body)


def test_a_discarded_connection_is_gone(tmp_path, monkeypatch):
    """One of another account that works, beside a credential that never had a member."""
    async def body(world):
        await world.run(("sign", SECOND))
        await world.run(("register", "answered"))
        member = world.session.member_id
        await world.run(("leave",))
        await world.run(("connect", "lost"))
        await world.run(("sign", FIRST))
        await world.unchanged("confirmation_required")
        await world.run(("discard",))
        assert world.session.pending_bind is None and member != world.session.member_id

    in_world(tmp_path, monkeypatch, False, body)


def test_a_withheld_sessions_connection_is_not_released_at_a_wrong_server(tmp_path, monkeypatch):
    async def body(world):
        member = world.place.member(1)
        await world.run(("configure", "moved"))
        await world.run(("connect", "lost"))
        await world.run(("wrong", "held"))
        await world.unchanged("confirmation_required")
        await world.run(("wrong", None))
        await world.manager.verify_member(world.session, world.check)
        assert world.session.member_id == member

    in_world(tmp_path, monkeypatch, False, body)


def test_a_credential_that_had_a_member_takes_no_other(tmp_path, monkeypatch):
    """The key file changed, so the session does not name the member, but the Client has it."""
    async def body(world):
        await world.run(("register", "answered"))
        own, member = world.session.binding.member_token, world.session.member_id
        await world.run(("configure", "key"))
        await world.run(("wrong", "held"))
        world.place.release(world.place.held(IDENTITY), 1)  # So only the Client refuses.
        with pytest.raises(ClientError) as refused:
            await world.manager.connect_binding(
                world.session, world.place.member(1), world.check,
                owner=True, force=True, owner_override=True,
            )
        assert refused.value.code == "conflict" and world.place.by(own) is None
        await world.run(("wrong", None))
        await world.manager.verify_member(world.session, world.check)
        assert world.session.member_id == member

    in_world(tmp_path, monkeypatch, False, body)


def test_an_ended_credential_of_another_address_is_not_used_again(tmp_path, monkeypatch):
    """An older Client asked about it at the new address, and recorded there that it has ended."""
    async def body(world):
        await world.run(("register", "answered"))
        own, member = world.session.binding.member_token, world.session.member_id
        await world.run(("leave",))
        world.now = "moved"
        url = _bindings.server_address(world.config).key
        world.store.save_session_member_binding(
            url, IDENTITY, member_id=member, member_token=own, scope="ended", state="unbound",
        )
        world.start()
        await world.manager.connect_binding(world.session, member, world.check)
        assert world.session.member_id == member and world.session.binding.member_token != own

    in_world(tmp_path, monkeypatch, False, body)


def test_a_release_ends_the_wait_after_a_refusal(tmp_path, monkeypatch):
    async def body(world):
        monkeypatch.setattr(_bindings, "monotonic", lambda: 0.0)
        await world.run(("register", "lost"))
        member = world.places["one"].held(IDENTITY, FIRST)
        await world.run(("wrong", "held"))
        await world.run(("hook",))
        await world.run(("release", "answered"))
        await world.run(("wrong", None))
        await world.manager.verify_member(world.session, world.check, ask=False)
        assert world.session.member_id == member

    in_world(tmp_path, monkeypatch, False, body)


def test_a_refused_connection_does_not_block_another(tmp_path, monkeypatch):
    async def body(world):
        member = world.place.member(1)
        for name in (world.place.member(7), member):  # The first one does not exist.
            world.start()
            with suppress(ClientError):
                await world.manager.connect_binding(world.session, name, world.check, force=True)
        assert world.session.member_id == member

    in_world(tmp_path, monkeypatch, False, body)


def test_an_unanswered_connection_survives_a_wrong_server(tmp_path, monkeypatch):
    async def body(world):
        await world.run(("connect", "lost"))
        intent = world.session.pending_bind
        await world.run(("wrong", "held"))
        with pytest.raises(ClientError):  # The same member again, which this Server does not know.
            await world.manager.connect_binding(world.session, intent[0], world.check, force=True)
        assert world.session.pending_bind == intent
        with pytest.raises(ClientError, match="release") as refused:
            await world.manager.connect_binding(world.session, world.place.member(1), world.check)
        assert refused.value.code == "conflict"
        await world.run(("wrong", None))
        await world.manager.verify_member(world.session, world.check)
        assert world.session.member_id == intent[0] and world.session.pending_bind is None

    in_world(tmp_path, monkeypatch, False, body)


def test_a_confirmed_credential_makes_no_second_member(tmp_path, monkeypatch):
    """The key file changed, and a wrong Server has a free place for the session."""
    async def body(world):
        await world.run(("sign", SECOND))
        await world.run(("register", "answered"))
        member = world.session.member_id
        await world.run(("configure", "key"))
        await world.run(("wrong", "held"))
        with pytest.raises(ClientError) as refused:
            await world.manager.register(world.session, PROFILE)
        assert refused.value.code == "conflict"
        assert world.place.held(IDENTITY, SECOND) is None
        await world.run(("wrong", None))
        await world.manager.register(world.session, PROFILE)
        assert world.session.member_id == member

    in_world(tmp_path, monkeypatch, False, body)


def test_a_new_credential_that_no_server_took_needs_no_confirmation(tmp_path, monkeypatch):
    async def body(world):
        await world.run(("register", "answered"))
        member = world.session.member_id
        await world.run(("configure", "moved"))
        await world.run(("register", "answered"))  # The place is held, so this is refused.
        assert (await world.release())["member_id"] == member

    in_world(tmp_path, monkeypatch, False, body)


def test_an_answered_connection_does_not_replace_a_working_key_member(tmp_path, monkeypatch):
    async def body(world):
        await world.run(("older", "connect", "lost"))
        intent = world.session.pending_bind
        await world.run(("configure", "key"))
        await world.run(("sign", KEY))
        await world.run(("register", "answered"))
        member = world.session.member_id
        await world.run(("configure", "a"))
        await world.manager.verify_member(world.session, world.check)
        assert (world.session.member_id, world.session.pending_bind) == (member, intent)
        await world.run(("sign", FIRST))
        assert (await world.release())["member_id"] == intent[0]
        await world.manager.verify_member(world.session, world.check)
        assert (world.session.member_id, world.session.pending_bind) == (member, None)

    in_world(tmp_path, monkeypatch, False, body)


def test_the_owner_sees_a_refused_credential_also_after_a_restart(tmp_path, monkeypatch):
    async def body(world):
        def report():
            return world.check.__self__.session_report()[0].get("refused")

        await world.run(("register", "answered"))
        assert report() is None
        await world.run(("wrong", "held"))
        await world.run(("verify",))
        assert (found := report()) and found["server"] == world.manager.server_label
        world.start()
        assert report() == found

    in_world(tmp_path, monkeypatch, False, body)


def test_a_server_from_an_older_backup_needs_no_confirmation_for_a_listed_member(tmp_path, monkeypatch):
    async def body(world):
        await world.run(("register", "answered"))
        member = world.session.member_id
        world.place.members[member][1] = credential(9_000_001)
        await world.run(("verify",))
        assert world.session.refused_since is not None
        assert (await world.release())["member_id"] == member
        await world.manager.connect_binding(world.session, member, world.check)
        assert world.session.member_id == member

    in_world(tmp_path, monkeypatch, False, body)


@pytest.mark.parametrize("retired", [True, False])
def test_an_unanswered_connection_keeps_the_session_from_being_archived(tmp_path, monkeypatch, retired):
    async def body(world):
        await world.run(("older", "connect", "lost"))
        intent = world.session.pending_bind
        await world.run(("configure", "key"))
        await world.run(("sign", KEY))
        await world.run(("register", "answered"))
        await world.run(("configure", "a"))
        world.place.members[intent[0]][1] = credential(9_000_001)
        if retired:
            await world.run(("retire",))
            await world.run(("verify",))
        else:
            with pytest.raises(ClientError) as refused:
                await world.check.__self__.retire(world.session)
            assert refused.value.code == "conflict"
        assert world.session.pending_bind == intent

    in_world(tmp_path, monkeypatch, False, body)


def test_a_retired_place_does_not_hide_an_unanswered_connection(tmp_path, monkeypatch):
    async def body(world):
        await world.run(("connect", "lost"))
        intent, place = world.session.pending_bind, world.place
        place.members[intent[0]][:2] = None, None  # An older backup, with a retired member here.
        place.members[place.member(9)] = [IDENTITY, "retired", 1, False, FIRST]
        place.retired.add(place.member(9))
        with pytest.raises(ClientError) as refused:
            await world.manager.connect_binding(world.session, intent[0], world.check)
        assert refused.value.code == "member_retired" and world.session.pending_bind == intent

    in_world(tmp_path, monkeypatch, False, body)


def test_the_message_names_waiting_before_the_release(tmp_path, monkeypatch):
    async def body(world):
        await world.run(("register", "lost"))
        await world.run(("wrong", "held"))
        for call in (
            world.manager.register(world.session, PROFILE),
            world.manager.connect_binding(world.session, world.place.member(1), world.check, force=True),
        ):
            with pytest.raises(ClientError) as refused:
                await call
            text = refused.value.message
            assert refused.value.code == "conflict"
            assert 0 < text.index("waiting or correcting") < text.index("sessions --config <path> release")
        assert "enrollment key" in _bindings.BindingManager.loss_error(False).message
        world.owner = KEY
        world.start()
        assert "sign in" in world.manager.held_error(world.session).message
        assert "sessions release" in world.manager.member_changed_error().message

    in_world(tmp_path, monkeypatch, False, body)


def test_calls_repeat_a_refusal_without_asking(tmp_path, monkeypatch):
    async def body(world):
        now = [0.0]
        monkeypatch.setattr(_bindings, "monotonic", lambda: now[0])
        await world.run(("register", "lost"))
        await world.run(("wrong", "held"))
        await world.run(("hook",))
        world.network.log.clear()
        since = world.session.refused_since
        for _ in range(3):
            await world.run(("hook",))
            with pytest.raises(ClientError):
                await world.manager.verify_member(world.session, world.check, ask=False)
        assert world.network.log == []
        now[0] = _bindings.REFUSAL_REPEAT_SECONDS
        await world.run(("hook",))
        assert world.network.log and world.session.refused_since == since
        world.network.log.clear()
        await world.run(("wrong", None))
        await world.run(("verify",))  # The Client's own check does not wait.
        assert world.network.log and world.session.last_refusal is None
        await world.manager.verify_member(world.session, world.check, ask=False)

    in_world(tmp_path, monkeypatch, False, body)


@pytest.mark.parametrize("answer", [
    {"kind": "released", "binding_epoch": 2},  # Names no member.
    {"kind": "released", "binding_epoch": 2, "member_id": "00000009-0000-4000-8000-000000000001"},
    {"kind": "else", "binding_epoch": 2, "member_id": "00000001-0000-4000-8000-000000000002"},
    ClientError("not_found", ""),
])
def test_only_a_receipt_for_the_recorded_member_ends_a_credential(tmp_path, monkeypatch, answer):
    async def body(world):
        await world.run(("register", "answered"))
        token = world.session.binding.member_token
        await world.run(("wrong", "held"))
        ask = world.network.request

        async def request(method, path, token=None, **kwargs):
            if path == "/members/me/displacement":
                if isinstance(answer, ClientError):
                    raise answer
                return answer
            return await ask(method, path, token, **kwargs)

        world.network.request = request
        try:
            assert not await world.manager.may_drop(world.session, token)
        except ClientError as exc:
            assert exc.code == "unavailable"

    in_world(tmp_path, monkeypatch, False, body)


# Each place that writes over, deletes or archives a session's credential, and what allows it.
WRITERS = {
    "BindingManager._detach": "a receipt, or _judge in _join and _release_place",
    "BindingManager.reset_unbound_session_for_enroll": "the session is unbound: it has ended",
    "BindingManager._join": "_judge",
    "BindingManager._archive": "_judge",
    "BindingManager._request_bind": "_judge",
    "BindingManager._recover_bind": "_may_replace",
    "BindingManager._clear_intent": "see its callers",
    "BindingManager._release_place": "_judge, or a person",
    "BindingManager.connect_binding": "_may_replace for the session's, may_drop for the bind's",
    "BindingManager._apply_local_unbound": "a receipt",
    "BindingManager._apply_local_displacement": "a receipt",
    "BindingManager.set_wake_connected": "the same credential",
    "BindingManager._reject": "a person's rejection",
    "BindingManager.release_rejected": "a person's rejection",
    "SessionLifecycle.sync_retirement": "a receipt, and may_drop for a pending bind",
    "SessionLifecycle._retire_session": "an explicit retirement, after _prepare_retirement",
    "NoticeStore.forget_bind": "called through _clear_intent",
    "NoticeStore.refuse_binding": "called by _join",
    "NoticeStore.save_session_member_binding": "see its callers",
    "NoticeStore.settle_session_release": "called for a rejected session",
    "NoticeStore._save_binding_row": "called by _bring",
    "NoticeStore._bring": "server-moved, for empty places only",
}


def test_no_other_place_gives_up_a_credential():
    """A new one has to ask the Server first, and to be listed here with its reason."""
    calls = {
        "_detach", "_clear_intent", "_archive", "archive_session", "forget_bind", "refuse_binding",
        "save_session_member_binding", "settle_session_release", "_save_binding_row",
    }
    tables = r"(DELETE FROM|REPLACE INTO|UPDATE)\s+(session_member_bindings|pending_member_binds)"
    found = set()
    for path in Path(_bindings.__file__).parent.rglob("*.py"):
        for owner in ast.parse(path.read_text(encoding="utf-8")).body:
            for function in getattr(owner, "body", []) if isinstance(owner, ast.ClassDef) else [owner]:
                for node in ast.walk(function):
                    called = isinstance(node, ast.Call) and getattr(node.func, "attr", None) in calls
                    assigned = isinstance(node, ast.Assign) and any(
                        isinstance(part, ast.Attribute) and part.attr == "binding"
                        and getattr(part.value, "id", None) == "session"
                        for target in node.targets for part in ast.walk(target)
                    )
                    text = isinstance(node, ast.Constant) and isinstance(node.value, str) and (
                        re.search(tables, node.value)
                        or re.search(r"DELETE FROM sessions|UPDATE sessions SET member_token", node.value)
                    )
                    if called or assigned or text:
                        prefix = f"{owner.name}." if isinstance(owner, ast.ClassDef) else ""
                        found.add(prefix + getattr(function, "name", path.name))
    assert found == WRITERS.keys()


def outcome(call):
    try:
        return call()
    except (ClientError, CollaborationError) as exc:
        return exc.code


def test_the_stand_in_answers_like_the_server(tmp_path):
    """Every pair of the requests that decide a binding, once there is a member."""
    accounts = {KEY: credential(9_000_000)}
    core = Collaboration(tmp_path / "server.sqlite3", {"legacy": accounts[KEY]})
    for owner in (FIRST, SECOND):
        core.create_account(owner, "a sufficiently long password")
        accounts[owner] = core.login(owner, "a sufficiently long password")["access_token"]
    sessions = [("harness", "one"), ("harness", "two")]
    steps = [("enroll", s, t) for s, t in itertools.product((0, 1), (0, 1))]
    steps += [("enroll", 0, t, owner) for t in (0, 1) for owner in (SECOND, KEY)]
    steps += [
        ("bind", s, t, force, override) for s, t in ((0, 1), (0, 2), (1, 2))
        for force, override in ((False, False), (True, False), (True, True))
    ]
    steps += [("bind", 1, 2, True, True, owner) for owner in (SECOND, KEY)]
    steps += [("release", 0, False), ("release", 0, True), ("release", 1, True)]
    steps += [("release", 0, True, SECOND), ("release", 0, True, KEY), ("retire",)]

    for number, sequence in enumerate(itertools.product(steps, repeat=2)):
        place, ids = Place(), {}
        keys = [(harness, f"{key}-{number}") for harness, key in sessions]
        tokens = [credential(number * 3 + index + 1) for index in range(3)]

        def both(ours, real, ids=ids):
            """Both answers, with the stand-in's member IDs as the Server knows them."""
            left, right = outcome(ours), outcome(real)
            if isinstance(right, dict) and "member_id" in right:
                if isinstance(left, str):
                    ids.setdefault(left, right["member_id"])
                right = right["member_id"]
            return ids.get(left, left) if isinstance(left, str) else left, right

        def details(ids=ids, place=place, tokens=tokens):
            """Everything the Client can read, from both."""
            for owner in (FIRST, SECOND):
                listed = {
                    row["member_id"]: row
                    for row in core.list_account_members(accounts[owner])["members"]
                }
                for member, row in place.members.items():
                    left, right = both(
                        lambda m=member, o=owner: place.archive(m, o) and "archive",
                        lambda m=member, o=owner: core.list_retired_conversations(
                            accounts[o], ids[m]
                        ) and "archive",
                    )
                    assert left == right
                    real = listed.get(ids[member])
                    assert (real is None) == (row[4] != owner or member in place.retired)
                    if real is not None:
                        assert (real["bound_harness"], real["bound_session_key"]) == (
                            row[0] or (None, None)
                        )
                        assert real["binding_epoch"] == row[2]
            assert outcome(lambda: core.list_account_members(accounts[KEY])) == "unauthorized"
            for token in tokens:
                left, right = both(lambda t=token: place.me(t), lambda t=token: core.get_member(t))
                assert left == right
                left, right = both(
                    lambda t=token: place.retirement(t), lambda t=token: core.member_retirement(t)
                )
                assert left == right
                left = outcome(lambda t=token: list(place.displacement(t)))
                right = outcome(lambda t=token: core.member_displacement(t))
                if isinstance(right, dict):
                    left[0] = ids[left[0]]
                    right = [right["member_id"], right["binding_epoch"], right["kind"]]
                assert left == right

        for step, (kind, *arguments) in enumerate((("enroll", 0, 0), *sequence)):
            owner = arguments.pop() if arguments and arguments[-1] in OWNERS else FIRST
            member = place.member(1)
            if kind == "enroll":
                session, token = keys[arguments[0]], tokens[arguments[1]]
                left, right = both(
                    lambda: place.enroll(session, token, owner),  # noqa: B023
                    lambda: core.enroll(
                        accounts[owner], harness_instance_id=session[0], session_key=session[1],  # noqa: B023
                        member_token=token, **PROFILE,  # noqa: B023
                    ),
                )
            elif kind == "bind":
                session, token = keys[arguments[0]], tokens[arguments[1]]
                force, override = arguments[2:]
                left = outcome(lambda: place.bind(member, session, token, force, override, owner))  # noqa: B023
                right = outcome(lambda: core.bind_member(
                    accounts[owner], ids[member], harness_instance_id=session[0],  # noqa: B023
                    session_key=session[1], member_token=token, force=force, owner_action=True,  # noqa: B023
                    owner_override=override,  # noqa: B023
                )["binding_epoch"])
            elif kind == "release":
                stale, override = arguments
                epoch = place.members[member][2] + stale
                left = outcome(lambda: place.release(member, epoch, override, owner))  # noqa: B023
                right = outcome(lambda: core.owner_release_member_binding(
                    accounts[owner], ids[member], epoch, owner_override=override,  # noqa: B023
                )["binding_epoch"])
            else:
                place.retire(member)
                core.retire_member(accounts[FIRST], ids[member])
                left = right = None
            assert left == right, sequence
            if step == 2 or step == 1 and sequence[1] == steps[0]:
                details()
