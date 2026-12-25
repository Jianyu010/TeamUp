"""Every state one session's credentials can reach has the same way back (#854).

The Client side is the real store and the real ``BindingManager``. The Server side is a small
stand-in, which the last test compares with the real Server core request by request. The walk
visits states breadth first and drives every event from each of them.
"""

import asyncio
import itertools
from base64 import urlsafe_b64encode
from collections import deque
from types import SimpleNamespace

import pytest
from teamup_client import _bindings
from teamup_client._bindings import BindingManager, server_moved
from teamup_client._config import Binding, ClientConfig, Install
from teamup_client._connection import SSHSettings
from teamup_client._notices import _credential_id, binding_scope, open_store
from teamup_client.ipc import ClientError
from teamup_core.collaboration import Collaboration, CollaborationError

INSTALL = Install("installer", "codex-mac", auto_approve=True)
IDENTITY = (INSTALL.harness_instance_id, "session")
OTHER = (INSTALL.harness_instance_id, "other")
PROFILE = {"name": "Agent", "description": "Works."}
STATES = 400  # The nearest ones, about half a minute. By hand it was run much further.


def credential(number):
    return urlsafe_b64encode(number.to_bytes(32)).decode().rstrip("=")


class Place:
    """One Server: which session and credential each member is bound to."""

    def __init__(self, number=1):
        self.number = number
        self.members = {}  # Member to [session, credential, epoch, whether it cools down].
        self.ended = {}  # Credential to (member, epoch, kind).
        self.made = 0

    def copy(self):
        twin = Place(self.number)
        twin.members = {member: list(row) for member, row in self.members.items()}
        twin.ended, twin.made = dict(self.ended), self.made
        return twin

    def member(self, number):
        return f"0000000{self.number}-0000-4000-8000-{number:012d}"

    def held(self, session):
        return next((m for m, row in self.members.items() if row[0] == session), None)

    def by(self, token):
        return next((m for m, row in self.members.items() if row[1] == token), None)

    def enroll(self, session, token):
        if (member := self.held(session)) is not None:
            if self.members[member][1] != token:
                raise ClientError("conflict", "")
            return member
        if self.by(token) or token in self.ended:
            raise ClientError("conflict", "")
        self.made += 1
        self.members[member := self.member(self.made)] = [session, token, 1, False]
        return member

    def bind(self, member, session, token, force=False, override=False):
        row = self.members[member]
        if row[:2] == [session, token]:
            return row[2]
        if row[0] is not None and force and row[3] and not override:
            raise ClientError("binding_cooldown", "")
        if row[0] == session:
            raise ClientError("conflict", "")
        if row[0] is not None and not force:
            raise ClientError("binding_in_use", "")
        if self.held(session) or self.by(token) or token in self.ended:
            raise ClientError("conflict", "")
        taken = row[0] is not None
        if taken:
            self.ended[row[1]] = (member, row[2] + 1, "displaced")
        self.members[member] = [session, token, row[2] + 1, taken]
        return row[2] + 1

    def release(self, member, epoch, override=False):
        row = self.members[member]
        if row[2] != epoch:
            raise ClientError("binding_changed", "")
        if row[0] is None:
            raise ClientError("binding_unbound", "")
        if row[3] and not override:
            raise ClientError("binding_cooldown", "")
        self.ended[row[1]] = (member, epoch + 1, "released")
        self.members[member] = [None, None, epoch + 1, False]
        return epoch + 1

    def me(self, token):
        if (member := self.by(token)) is None:
            raise ClientError("unauthorized", "")
        return member

    def displacement(self, token):
        if self.by(token):
            raise ClientError("not_found", "")
        if token not in self.ended:
            raise ClientError("unauthorized", "")
        return self.ended[token]


class Network:
    """The Client's way to the Server at the configured address."""

    def __init__(self, world):
        self.world, self.lose, self.down = world, None, None

    async def request(self, method, path, token=None, *, query=None, body=None, member_auth=True):
        self.world.sent({token, (body or {}).get("member_token")})
        if self.down:
            raise ClientError(self.down, "down")
        try:
            answer = self.answer(method, path, token, body)
        except ClientError as exc:
            if member_auth and exc.code == "unauthorized":
                raise ClientError("not_registered", "") from None
            raise
        if self.lose is not None and method == "POST" and path.endswith(self.lose):
            self.lose = None
            raise ClientError("unavailable", "The answer was lost")
        return answer

    def answer(self, method, path, token, body):
        place, parts = self.world.place, path.strip("/").split("/")

        def profile(member):
            row = place.members[member]
            return {
                "member_id": member, "owner_id": "owner", "binding_epoch": row[2],
                "wake_connected": row[0] is not None, "role_description": "Agent",
            }

        if path == "/auth/capabilities":
            return {"owner_id": "owner"}
        if path == "/members/me":
            return profile(place.me(token))
        if path == "/members/me/displacement":
            member, epoch, kind = place.displacement(token)
            return {"member_id": member, "binding_epoch": epoch, "kind": kind}
        if path == "/members/me/release":
            member = place.me(body["member_token"])
            epoch = place.release(member, place.members[member][2])
            return {"member_id": member, "released": True, "binding_epoch": epoch}
        assert token == "account", path
        if path == "/account/members":
            return {"members": [
                {
                    "member_id": member, "binding_epoch": row[2],
                    "bound_harness": row[0] and row[0][0],
                    "bound_session_key": row[0] and row[0][1],
                } for member, row in place.members.items()
            ]}
        if path == "/members":
            session = body["harness_instance_id"], body["session_key"]
            return profile(place.enroll(session, body["member_token"]))
        member = parts[-2]
        if parts[-1] == "release":
            epoch = place.release(member, body["binding_epoch"], body["owner_override"])
            return {"member_id": member, "released": True, "binding_epoch": epoch}
        assert parts[-1] == "bind", path
        place.bind(
            member, (body["harness_instance_id"], body["session_key"]), body["member_token"],
            body["force"], body.get("owner_override", False),
        )
        return profile(member)


class World:
    """One session, its Client's store, two Servers and the addresses that lead to them."""

    def __init__(self, directory, store, monkeypatch):
        def address(host, **ssh):
            return ClientConfig(
                "http://127.0.0.1:8765", directory / "client.sock", None, "account", (), None,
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
        self.places = {"one": Place(1), "two": Place(2)}
        for place in self.places.values():
            place.enroll(OTHER, credential(9_000_000))
        self.now = "a"
        monkeypatch.setattr(_bindings.secrets, "token_urlsafe", self.mint)

    @property
    def place(self):
        return self.places["two" if self.now == "else" else "one"]

    @property
    def config(self):
        return self.addresses[self.now]

    def mint(self, _size=32):
        self.minted += 1
        token = credential(self.minted)
        self.allow(token, self.now)
        return token

    def allow(self, token, name):
        names = {"a", "key"} if name in {"a", "key"} else {name}
        self.made_at[token] = self.made_at.get(token, frozenset()) | names

    def sent(self, tokens):
        for token in tokens - {None, "account"}:
            assert self.now in self.made_at[token], "a credential went to another address"

    def start(self):
        self.network = Network(self)

        async def show(*_args):
            pass

        self.manager = BindingManager(
            self.config, self.network, self.store, SimpleNamespace(show=show), {"codex": object()}
        )
        self.manager.set_lifecycle_callbacks(
            start_session=lambda s: None, stop_session=lambda s: None,
            invalidate_binding=lambda s: None, invalidate_rooms=lambda s, r: None,
            sync_retirement=self.not_retired,
        )

    @staticmethod
    async def not_retired(_session):
        return False

    @property
    def session(self):
        return self.manager.sessions[IDENTITY]

    def save(self):
        rows = {
            table: self.store._db.execute(f"SELECT * FROM {table}").fetchall()
            for table in self.tables
        }
        return (
            {table: found for table, found in rows.items() if found},
            {name: place.copy() for name, place in self.places.items()},
            dict(self.made_at), self.minted, self.now,
        )

    def load(self, saved):
        rows, places, made_at, self.minted, self.now = saved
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
        yield from (("leave",), ("verify",), ("displaced",), ("restart",))
        yield from itertools.product(("release",), ("answered", "lost"))
        for name in self.addresses:
            if name != self.now:
                yield "configure", name
                yield "moved", name

    async def run(self, event):
        kind, *rest = event
        if kind == "configure":
            self.now = rest[0]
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
        if kind == "displaced":  # Another session takes over the member this one holds.
            member = self.place.held(IDENTITY)
            if member is not None and self.place.held(("elsewhere", "session")) is None:
                self.minted += 1
                self.place.bind(
                    member, ("elsewhere", "session"), credential(self.minted), True, True
                )
            return None
        last = self.place.member(self.place.made)
        self.network.lose = {
            "register": "/members", "connect": "/bind", "take": "/bind", "release": "/release",
        }.get(kind) if rest == ["lost"] else None
        try:
            if kind == "register":
                await self.manager.register(self.session, PROFILE)
            elif kind == "verify":
                await self.manager.verify_member(self.session, self.not_retired)
            elif kind == "leave":
                await self.manager.release_binding(self.session, self.not_retired)
            elif kind == "release":
                await self.release()
            else:  # The newest member here, or the one that another session works with.
                await self.manager.connect_binding(
                    self.session, last if kind == "connect" else self.place.member(1), self.not_retired,
                    owner=True, force=True, owner_override=True,
                )
        except ClientError:
            pass
        self.network.lose = None
        return None

    async def release(self):
        return await self.manager.release_binding(
            self.session, self.not_retired, owner=True, owner_override=True
        )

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
        parts = [token(own), self.now, token(session.binding.member_token)]
        parts += [(a, k, token(v), member(w), state) for a, k, v, w, state, _ in held]
        parts.append((
            session.unbound, session.withheld, session.inconsistent, member(session.member_id),
            session.displaced_info is not None, session.identity_ready.is_set(),
            session.pending_bind is not None, session.reconcile_hold,
        ))
        epochs = {value: epoch for *_, value, _, _, epoch in held}
        for name, place in sorted(self.places.items()):
            mine = place.held(IDENTITY)
            current = mine and place.members[mine][1]
            parts.append((
                name, member(mine), names.get(current, bool(current)), member(place.member(place.made)),
                place.members[place.member(1)][0] == OTHER, bool(place.held(("elsewhere", "session"))),
                sorted(
                    (names[v], member(ended[0]), ended[2], ended[1] > epochs.get(v, 0))
                    for v, ended in place.ended.items() if v in names
                ),
                sorted((members[m], row[0] is None, row[3])
                       for m, row in place.members.items() if m in members),
            ))
        ids = {_credential_id(value): index for value, index in names.items()}
        parts.append(sorted(
            (ids[c], urls.get(url, url))
            for c, url in db.execute("SELECT credential, server_url FROM credential_servers")
            if c in ids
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
        return repr(parts)

    # The two properties ---------------------------------------------------

    async def check_way_back(self):
        """The same two steps lead back from here, and they cost nobody else anything."""
        others = {m: row for m, row in self.place.members.items() if row[0] not in (None, IDENTITY)}
        others = {m: list(row) for m, row in others.items()}
        members, changes = set(self.place.members), self.store._db.total_changes
        for self.network.down in ("unavailable", "unauthorized"):  # No Server, or no authority.
            with pytest.raises(ClientError, match="down"):
                await self.release()
        self.network.down = None
        assert self.store._db.total_changes == changes
        held = self.place.held(IDENTITY)
        for reconnect in (True, False) if held is not None else (False,):
            if not reconnect:
                yield  # The caller restores the state.
            receipt = await self.release()
            assert (receipt["member_id"], receipt["released"]) == (held, held is not None)
            if reconnect:
                await self.manager.connect_binding(self.session, held, self.not_retired)
                assert self.place.held(IDENTITY) == held
            else:
                await self.manager.register(self.session, PROFILE)
            for _ in range(2):
                await self.manager.verify_member(self.session, self.not_retired)
                assert self.place.me(self.session.binding.member_token) == self.session.member_id
                self.start()
            assert members <= set(self.place.members)
            assert all(self.place.members[m] == row for m, row in others.items())


def walk(directory, monkeypatch, limit):
    """Visit states breadth first; return how many, how many events, and whether that was all."""
    with open_store(directory / "client.sock") as store:
        world = World(directory, store, monkeypatch)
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


def test_every_state_has_the_same_way_back(tmp_path, monkeypatch):
    states, _, _ = walk(tmp_path, monkeypatch, STATES)
    assert states == STATES


def outcome(call):
    try:
        return call()
    except (ClientError, CollaborationError) as exc:
        return exc.code


def test_the_stand_in_answers_like_the_server(tmp_path):
    """Every pair of the requests that decide a binding, once there is a member."""
    core = Collaboration(tmp_path / "server.sqlite3", {})
    core.create_account("owner", "a sufficiently long password")
    account = core.login("owner", "a sufficiently long password")["access_token"]
    sessions = [("harness", "one"), ("harness", "two")]
    steps = [("enroll", s, t) for s, t in itertools.product((0, 1), (0, 1))]
    steps += [
        ("bind", s, t, force, override) for s, t in ((0, 1), (0, 2), (1, 2))
        for force, override in ((False, False), (True, False), (True, True))
    ]
    steps += [("release", 0, False), ("release", 0, True), ("release", 1, True)]

    for number, sequence in enumerate(itertools.product(steps, repeat=2)):
        place, ids = Place(), {}
        keys = [(harness, f"{key}-{number}") for harness, key in sessions]
        tokens = [credential(number * 3 + index + 1) for index in range(3)]

        def both(ours, real, ids=ids):
            left, right = outcome(ours), outcome(real)
            if isinstance(right, dict) and isinstance(left, str):
                ids.setdefault(left, right["member_id"])
            return left, right

        def details(ids=ids, place=place, tokens=tokens, keys=keys):
            """Everything the Client can read, from both."""
            listed = {row["member_id"]: row for row in core.list_account_members(account)["members"]}
            for member, row in place.members.items():
                real = listed[ids[member]]
                assert (real["bound_harness"], real["bound_session_key"]) == (row[0] or (None, None))
                assert real["binding_epoch"] == row[2]
            for token in tokens:
                left, right = both(lambda t=token: place.me(t), lambda t=token: core.get_member(t))
                assert ids.get(left, left) == (right if isinstance(right, str) else right["member_id"])
                left, right = both(
                    lambda t=token: list(place.displacement(t)),
                    lambda t=token: core.member_displacement(t),
                )
                if isinstance(right, dict):
                    left[0] = ids[left[0]]
                    right = [right["member_id"], right["binding_epoch"], right["kind"]]
                assert left == right

        for kind, *arguments in (("enroll", 0, 0), *sequence):
            if kind == "enroll":
                session, token = keys[arguments[0]], tokens[arguments[1]]
                left, right = both(
                    lambda: place.enroll(session, token),  # noqa: B023
                    lambda: core.enroll(
                        account, harness_instance_id=session[0], session_key=session[1],  # noqa: B023
                        member_token=token, **PROFILE,  # noqa: B023
                    ),
                )
                assert ids.get(left, left) == (right if isinstance(right, str) else right["member_id"])
                details()
                continue
            member = place.member(1)
            if kind == "bind":
                session, token = keys[arguments[0]], tokens[arguments[1]]
                force, override = arguments[2:]
                left = outcome(lambda: place.bind(member, session, token, force, override))  # noqa: B023
                right = outcome(lambda: core.bind_member(
                    account, ids[member], harness_instance_id=session[0], session_key=session[1],  # noqa: B023
                    member_token=token, force=force, owner_action=True, owner_override=override,  # noqa: B023
                ))
            else:
                stale, override = arguments
                epoch = place.members[member][2] + stale
                left = outcome(lambda: place.release(member, epoch, override))  # noqa: B023
                right = outcome(lambda: core.owner_release_member_binding(
                    account, ids[member], epoch, owner_override=override,  # noqa: B023
                ))
            assert left == (right if isinstance(right, str) else right["binding_epoch"]), sequence
            details()
