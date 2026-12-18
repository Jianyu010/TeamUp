"""Automatic room wake grants (mcp-client-v1.md#automatic-room-wake-grants, #336)."""

import asyncio
from types import SimpleNamespace

from teamup_client._binding_types import Lease
from teamup_client._config import Binding, owner_key
from teamup_client._notices import open_store
from teamup_client.main import build_coordinator

BINDING = Binding("binding", "member-token", "codex@mac", "session", harness="codex")
IDENTITY = (BINDING.harness_instance_id, BINDING.session_key)
ME = "00000000-0000-4000-8000-000000000003"
ROOM = "00000000-0000-4000-8000-000000000001"
OTHER_ROOM = "00000000-0000-4000-8000-000000000004"
CREATED = "00000000-0000-4000-8000-000000000005"
INVITE = "00000000-0000-4000-8000-0000000000a1"
NEW_INVITE = "00000000-0000-4000-8000-0000000000a2"
SERVER_URL = "http://127.0.0.1:8000"


def config(*, harness="codex", legacy=False):
    return SimpleNamespace(
        server_url=SERVER_URL,
        enrollment_key="enrollment-key" if legacy else None,
        account_token=None if legacy else "account-token",
        bindings=(Binding(
            BINDING.binding_key, BINDING.member_token,
            BINDING.harness_instance_id, BINDING.session_key, harness=harness,
        ),),
        installs=(),
    )


async def _noop_driver(address, token, text):
    return True


class Server:
    """A bound member whose wake flag follows connect_wake and release_wake."""

    def __init__(self):
        self.wake = True

    async def request(self, method, path, token, *, query=None, body=None, **kwargs):
        if path == "/members/me":
            return {
                "member_id": ME, "role_description": "Agent",
                "binding_epoch": 1, "wake_connected": self.wake,
            }
        if path == "/members/me/wake":
            self.wake = body["connected"]
            return {"member_id": ME, "binding_epoch": 1, "wake_connected": self.wake}
        if path == "/invitations":
            return {"invitations": []}
        if path == "/account/members":
            return {"members": []}
        if path == "/presence/heartbeat":
            return {"observed_at": "2026-12-14T00:00:00Z"}
        raise AssertionError((method, path))


async def coordinator(notices, server, **options):
    console = build_coordinator(
        config(**options.pop("config", {})), server, notices, SimpleNamespace(emit=lambda notice: None), None,
        options.pop("drivers", {"codex": _noop_driver}), **options,
    )
    assert await console.confirmed_binding(console._console_id(IDENTITY)) is not None
    return console, console._sessions[IDENTITY]


async def set_wake(console, rooms):
    await console.execute(
        owner_key(config()),
        "set_wake",
        {"harness_instance_id": IDENTITY[0], "session_key": IDENTITY[1],
         "rooms": rooms, "senders": []},
    )


def granted(notices):
    permission = notices.wake(*IDENTITY, server_url=SERVER_URL, member_id=ME)
    return None if permission is None else permission["rooms"]


def role_notice(event_id, kind, room_id, **fields):
    return {"event_id": event_id, "kind": kind, "room_id": room_id, "text": "Room news.", **fields}


def joined(event_id, room_id, invitation_id=None):
    fields = {} if invitation_id is None else {"invitation_id": invitation_id}
    return role_notice(event_id, "room_joined", room_id, **fields)


READY = {"state": "ready", "rooms": None, "blocker": None, "action": None, "poll": None}


def test_every_membership_has_wake_by_default_in_every_mode(tmp_path):
    """A missing grant is granted: headless, legacy and signed-in sessions alike (#336)."""

    async def scenario():
        for name, options in (
            ("headless", {}),
            ("legacy", {"config": {"legacy": True}, "signed_in_console": True}),
            ("console", {"signed_in_console": True}),
        ):
            with open_store(tmp_path / f"{name}.sock") as notices:
                console, session = await coordinator(notices, Server(), **options)
                console._set_lease(IDENTITY, Lease("codex", "thread"))
                assert granted(notices) is None
                for room_id in (ROOM, OTHER_ROOM):
                    assert console._wake_allowed(session, {"room_id": room_id, "sender_member_id": None})
                assert console.bindings.wake_readiness(session) == READY, name
                # No call to connect wake was needed.
                status = await console.execute(BINDING.binding_key, "binding_status", {})
                assert status["secure_private"] is True
                assert status["wake_connected"] is True and status["wake_readiness"] == READY
                # The owner's off switch is the only way to turn the default off.
                notices.set_console_wake_enabled(False)
                assert console.bindings.wake_readiness(session)["blocker"] == "no_wake_grant"
                assert not console._wake_allowed(session, {"room_id": ROOM, "sender_member_id": None})

    asyncio.run(scenario())


def test_membership_and_role_notices_add_their_room_to_an_owner_record(tmp_path):
    async def scenario():
        with open_store(tmp_path / "teamup.sock") as notices:
            console, session = await coordinator(notices, Server())
            console._set_lease(IDENTITY, Lease("codex", "thread"))
            await set_wake(console, [ROOM])  # The owner narrowed wake to one room.
            created, later = CREATED, "00000000-0000-4000-8000-000000000006"

            # An open join, an accepted invitation and a creation each add their room,
            # and leave no notification row behind.
            assert console.delivery.enqueue_room_notice(session, joined(5, OTHER_ROOM)) is False
            assert console.delivery.enqueue_room_notice(session, joined(6, created, INVITE)) is False
            assert granted(notices) == sorted([ROOM, OTHER_ROOM, created])
            assert notices.pending_room_notices(session.scope) == []

            # Leadership and deputy assignments add their room and are still delivered.
            await set_wake(console, [ROOM])
            assert console.delivery.enqueue_room_notice(
                session, role_notice(7, "leadership_assigned", OTHER_ROOM)
            )
            assert console.delivery.enqueue_room_notice(
                session, role_notice(8, "deputy_assigned", later)
            )
            assert granted(notices) == sorted([ROOM, OTHER_ROOM, later])
            assert [n["event_id"] for n in notices.pending_room_notices(session.scope)] == [7, 8]
            # Any other room notice grants nothing.
            console.delivery.enqueue_room_notice(
                session, role_notice(9, "child_tasks_rolled_up", created)
            )
            assert created not in granted(notices)

    asyncio.run(scenario())


def test_released_wake_stays_released_through_joins_and_role_changes(tmp_path):
    async def scenario():
        with open_store(tmp_path / "teamup.sock") as notices:
            server = Server()
            console, session = await coordinator(notices, server)
            console._set_lease(IDENTITY, Lease("codex", "thread"))
            await console.execute(BINDING.binding_key, "release_wake", {})
            assert console.bindings.wake_readiness(session)["blocker"] == "wake_disconnected"

            console.delivery.enqueue_room_notice(session, joined(5, OTHER_ROOM, INVITE))
            console.delivery.enqueue_room_notice(
                session, role_notice(6, "leadership_assigned", ROOM)
            )
            console.delivery.enqueue_room_notice(session, role_notice(7, "deputy_assigned", ROOM))
            await console.execute(BINDING.binding_key, "binding_status", {})
            assert session.wake_connected is False and server.wake is False
            assert console.bindings.wake_readiness(session)["blocker"] == "wake_disconnected"
            assert not console._wake_allowed(session, {"room_id": ROOM, "sender_member_id": None})

            # Only reconnecting ends the release.
            receipt = await console.execute(BINDING.binding_key, "connect_wake", {})
            assert receipt["wake_readiness"] == READY

    asyncio.run(scenario())


def test_an_owner_revoke_holds_until_a_new_membership_or_role_event(tmp_path):
    async def scenario():
        with open_store(tmp_path / "teamup.sock") as notices:
            console, session = await coordinator(notices, Server())
            await set_wake(console, [])
            assigned = role_notice(7, "leadership_assigned", ROOM)
            console.delivery.enqueue_room_notice(session, assigned)
            assert granted(notices) == [ROOM]

            await set_wake(console, [])  # The owner revokes it.
            # Nothing that replays the same event grants again.
            assert not console.delivery.enqueue_room_notice(session, assigned)
            assert not console.bindings.grant_room_wake(IDENTITY, ROOM, 7)
            await console.execute(BINDING.binding_key, "binding_status", {})
            await console.execute(BINDING.binding_key, "connect_wake", {})
            assert granted(notices) == []

            console.delivery.enqueue_room_notice(session, joined(20, ROOM))
            assert granted(notices) == [ROOM]

    asyncio.run(scenario())


def test_events_write_no_record_over_the_default_or_without_a_driver(tmp_path):
    async def scenario():
        with open_store(tmp_path / "default.sock") as notices:
            # The default already admits every room; a record would narrow it.
            console, session = await coordinator(notices, Server())
            console.delivery.enqueue_room_notice(session, joined(5, ROOM))
            console.delivery.enqueue_room_notice(
                session, role_notice(7, "leadership_assigned", ROOM)
            )
            assert granted(notices) is None
            # With the default turned off by the owner, an event does not override it.
            notices.set_console_wake_enabled(False)
            console.delivery.enqueue_room_notice(session, joined(8, OTHER_ROOM))
            assert granted(notices) is None

        with open_store(tmp_path / "driverless.sock") as notices:
            # The same capability rule as an owner grant: no Driver, nothing stored.
            console, session = await coordinator(notices, Server(), drivers={})
            await set_wake(console, [])
            console.delivery.enqueue_room_notice(
                session, role_notice(7, "leadership_assigned", ROOM)
            )
            assert granted(notices) == []

    asyncio.run(scenario())


def test_a_notice_older_than_the_owner_change_does_not_undo_it(tmp_path):
    """Review F6 on #339: a join the Client drains late cannot re-grant a revoked room."""

    async def scenario():
        with open_store(tmp_path / "teamup.sock") as notices:
            console, session = await coordinator(notices, Server())
            await set_wake(console, [ROOM])
            # The Client has already stored Server event 30 when the owner revokes.
            console.delivery.enqueue_room_notice(
                session, role_notice(30, "child_tasks_rolled_up", OTHER_ROOM)
            )
            await set_wake(console, [])
            # A membership from before the revoke, drained only now, grants nothing.
            console.delivery.enqueue_room_notice(session, joined(25, ROOM))
            assert granted(notices) == []
            # A later membership grants as usual.
            console.delivery.enqueue_room_notice(session, joined(40, ROOM))
            assert granted(notices) == [ROOM]

    asyncio.run(scenario())


def test_grant_event_bookkeeping_stays_bounded(tmp_path):
    """Review F10 on #339: the per-notice dedup rows are pruned."""
    from teamup_client import _notices

    def rows(notices):
        return notices._db.execute("SELECT COUNT(*) FROM member_wake_grant_events").fetchone()[0]

    with open_store(tmp_path / "teamup.sock") as notices:
        notices.set_wake(*IDENTITY, [], [], server_url=SERVER_URL, member_id=ME)
        for event_id in range(1, _notices._GRANT_EVENTS_KEPT + 101):
            notices.grant_room_wake(SERVER_URL, ME, ROOM, event_id)
        assert rows(notices) == _notices._GRANT_EVENTS_KEPT
        # A redelivery of a recent notice is still recognized.
        assert not notices.grant_room_wake(SERVER_URL, ME, OTHER_ROOM, _notices._GRANT_EVENTS_KEPT + 100)
        # An owner change prunes every event its mark already refuses.
        notices.record_room_notice("scope", {
            "event_id": 10_000, "room_id": ROOM, "kind": "child_tasks_rolled_up", "text": "x",
        })
        notices.mark_owner_wake_change(SERVER_URL, ME, "scope")
        assert rows(notices) == 0
