"""Local wake defaults, owner policy overrides, and handoff authorization."""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from teamup_client import _delivery
from teamup_client._binding_types import Lease
from teamup_client._config import Binding, owner_key
from teamup_client._notices import open_store
from teamup_client.ipc import ClientError
from teamup_client.main import build_coordinator, main

BINDING = Binding("binding", "member-token", "codex@mac", "session", harness="codex")
IDENTITY = (BINDING.harness_instance_id, BINDING.session_key)
ROOM = "00000000-0000-4000-8000-000000000001"
SENDER = "00000000-0000-4000-8000-000000000002"
OTHER = "00000000-0000-4000-8000-000000000003"
PROFILE = {"member_id": OTHER, "role_description": "Agent"}
NOTICE = {
    "event_id": 1,
    "message_id": 1,
    "room_id": ROOM,
    "sender_member_id": SENDER,
}
DM_NOTICE = {
    "kind": "dm",
    "event_id": 2,
    "dm_id": ROOM,
    "message_id": 2,
    "sender_member_id": SENDER,
}


async def noop_driver(address, token, text):
    return True


DRIVERS = {"codex": noop_driver}


def config(*, legacy=False):
    return SimpleNamespace(
        server_url="http://127.0.0.1:8000",
        enrollment_key="enrollment-key" if legacy else None,
        account_token=None if legacy else "account-token",
        bindings=(BINDING,),
        installs=(),
    )


async def set_wake(coordinator, rooms, senders):
    await coordinator.execute(
        owner_key(config()),
        "set_wake",
        {
            "harness_instance_id": IDENTITY[0],
            "session_key": IDENTITY[1],
            "rooms": rooms,
            "senders": senders,
        },
    )


async def set_dm_wake(coordinator, senders, *, key=None):
    return await coordinator.execute(
        key or owner_key(config()),
        "set_dm_wake",
        {
            "harness_instance_id": IDENTITY[0],
            "session_key": IDENTITY[1],
            "senders": senders,
        },
    )


async def member_profile(method, path, token, *, query):
    assert (method, path, token) == ("GET", "/members/me", BINDING.member_token)
    assert query == {
        "include_owner": "true", "include_binding": "true", "include_wake_batches": "true",
    }
    return PROFILE


async def confirm(console):
    assert await console.confirmed_binding(console._console_id(IDENTITY)) is not None


def test_dm_permission_is_independent_from_room_wake_defaults(tmp_path):
    async def scenario():
        with open_store(tmp_path / "teamup.sock") as notices:
            console = build_coordinator(
                config(), SimpleNamespace(request=member_profile),
                notices, None, None, DRIVERS, signed_in_console=True,
            )
            await confirm(console)
            bindings = console.bindings
            session = console._sessions[IDENTITY]
            assert bindings.wake_allowed(IDENTITY, NOTICE)
            assert not bindings.wake_allowed(IDENTITY, DM_NOTICE)
            await set_wake(console, [ROOM], [SENDER])
            assert not bindings.wake_allowed(IDENTITY, DM_NOTICE)
            assert not bindings.dm_allowed(IDENTITY, DM_NOTICE)

            session.notices_changed.clear()
            session.harness_changed.clear()
            assert await set_dm_wake(console, [SENDER]) == {"senders": [SENDER]}
            assert session.notices_changed.is_set()
            assert session.harness_changed.is_set()
            assert bindings.dm_allowed(IDENTITY, DM_NOTICE)
            assert bindings.wake_allowed(IDENTITY, DM_NOTICE)
            assert not bindings.dm_allowed(IDENTITY, {**DM_NOTICE, "sender_member_id": OTHER})
            assert not bindings.dm_allowed(IDENTITY, NOTICE)
            await set_wake(console, [], [])
            assert not bindings.wake_allowed(IDENTITY, NOTICE)
            assert bindings.wake_allowed(IDENTITY, DM_NOTICE)

            session.wake_connected = False
            assert bindings.dm_allowed(IDENTITY, DM_NOTICE)
            assert not bindings.wake_allowed(IDENTITY, DM_NOTICE)
            session.identity_ready.clear()
            assert not bindings.dm_allowed(IDENTITY, DM_NOTICE)

    asyncio.run(scenario())


def test_dm_permission_persists_for_recipient_and_revokes_without_a_driver(tmp_path):
    async def scenario():
        socket = tmp_path / "teamup.sock"
        with open_store(socket) as notices:
            console = build_coordinator(config(), None, notices, None, None, {})
            assert await set_dm_wake(console, [SENDER, SENDER]) == {"senders": [SENDER]}
            assert console.bindings.dm_allowed(IDENTITY, DM_NOTICE)
            assert not console.bindings.wake_allowed(IDENTITY, DM_NOTICE)
        with open_store(socket) as notices:
            # First confirmation preserves the pre-registration session's allowlist.
            console = build_coordinator(
                config(), SimpleNamespace(request=member_profile),
                notices, None, None, {}, signed_in_console=True,
            )
            await confirm(console)
            assert console.bindings.dm_allowed(IDENTITY, DM_NOTICE)
            # A different local session that verifies the same member uses its policy.
            renamed = config()
            renamed.bindings = (
                Binding("renamed", BINDING.member_token, "codex@other", "other"),
            )
            successor = build_coordinator(
                renamed, SimpleNamespace(request=member_profile),
                notices, None, None, {}, signed_in_console=True,
            )
            identity = ("codex@other", "other")
            assert await successor.confirmed_binding(successor._console_id(identity))
            assert successor.bindings.dm_allowed(identity, DM_NOTICE)
            await set_dm_wake(console, [])
            assert not successor.bindings.dm_allowed(identity, DM_NOTICE)

        with open_store(socket) as notices:
            console = build_coordinator(config(), None, notices, None, None, {})
            await console.bindings.confirm_member(console._sessions[IDENTITY], PROFILE)
            assert not console.bindings.dm_allowed(IDENTITY, DM_NOTICE)

    asyncio.run(scenario())


def test_dm_wake_cli_uses_owner_credential_and_validates_sender_ids(
    tmp_path, monkeypatch, capsys,
):
    import teamup_client.main as client_main

    socket = tmp_path / "teamup.sock"
    configuration = config()
    configuration.socket_path = socket
    monkeypatch.setattr(client_main, "read_config", lambda path: configuration)
    with open_store(socket) as notices:
        console = build_coordinator(configuration, None, notices, None, None, {})
        with pytest.raises(ClientError) as denied:
            asyncio.run(set_dm_wake(console, [SENDER], key=BINDING.binding_key))
        assert denied.value.code == "invalid_request"

        requests = []

        async def call(path, key, method, params):
            requests.append(params)
            assert path == socket
            return await console.execute(key, method, params)

        monkeypatch.setattr(client_main, "call", call)
        command = ["dm-wake", "--config", str(tmp_path / "config.json"), *IDENTITY]
        assert main([*command, "--all-senders"]) == 0
        assert requests[-1]["all_senders"] is True and not requests[-1]["senders"]
        assert console.bindings.dm_allowed(IDENTITY, DM_NOTICE)
        with pytest.raises(SystemExit) as mixed:
            main([*command, "--all-senders", "--sender", SENDER])
        assert mixed.value.code == 2 and len(requests) == 1
        assert main([*command, "--sender", SENDER, "--sender", OTHER]) == 0
        assert "all_senders" not in requests[-1]
        assert console.bindings.dm_allowed(IDENTITY, DM_NOTICE)
        assert main([*command, "--sender", "unvalidated"]) == 1
        assert console.bindings.dm_allowed(IDENTITY, DM_NOTICE)
        assert main(command) == 0
        assert not console.bindings.dm_allowed(IDENTITY, DM_NOTICE)
        assert "Invalid owner method or parameters" in capsys.readouterr().err


def test_signed_in_console_defaults_to_wake_and_persists_owner_override(tmp_path):
    async def scenario():
        socket = tmp_path / "teamup.sock"
        with open_store(socket) as notices:
            console = build_coordinator(
                config(), SimpleNamespace(request=member_profile),
                notices, None, None, DRIVERS, signed_in_console=True,
            )
            await confirm(console)
            session = console._sessions[IDENTITY]
            assert await console.console_wake_settings() == {
                "state": "ready",
                "enabled": True,
            }
            assert console._wake_allowed(session, NOTICE)

            assert await console.console_wake_settings(False) == {
                "state": "ready",
                "enabled": False,
            }
            assert session.harness_changed.is_set()
            assert not console._wake_allowed(session, NOTICE)
            await set_wake(console, [ROOM], [SENDER])
            assert console._wake_allowed(session, NOTICE)
        with open_store(socket) as notices:
            console = build_coordinator(
                config(), SimpleNamespace(request=member_profile),
                notices, None, None, DRIVERS, signed_in_console=True,
            )
            await confirm(console)
            assert await console.console_wake_settings() == {
                "state": "ready",
                "enabled": False,
            }
            await console.console_wake_settings(True)
            session = console._sessions[IDENTITY]
            assert console._wake_allowed(session, NOTICE)
            assert not console._wake_allowed(session, {**NOTICE, "room_id": OTHER})
            assert not console._wake_allowed(
                session, {**NOTICE, "sender_member_id": OTHER}
            )
            await set_wake(console, [], [])
        with open_store(socket) as notices:
            console = build_coordinator(
                config(), SimpleNamespace(request=member_profile),
                notices, None, None, DRIVERS, signed_in_console=True,
            )
            await confirm(console)
            assert await console.console_wake_settings() == {
                "state": "ready",
                "enabled": True,
            }
            assert not console._wake_allowed(console._sessions[IDENTITY], NOTICE)

    asyncio.run(scenario())


def test_headless_and_legacy_use_the_wake_default_like_the_console(tmp_path):
    """#336: a missing grant is granted in every mode; an owner record still narrows it."""
    async def scenario():
        with open_store(tmp_path / "teamup.sock") as notices:
            headless = build_coordinator(config(), None, notices, None, None, DRIVERS)
            legacy = build_coordinator(
                config(legacy=True),
                None,
                notices,
                None,
                None,
                DRIVERS,
                signed_in_console=True,
            )
            for coordinator in (headless, legacy):
                assert await coordinator.console_wake_settings(True) == {
                    "state": "unavailable"
                }
                assert coordinator._wake_allowed(
                    coordinator._sessions[IDENTITY], NOTICE
                )
            await set_wake(headless, [], [])
            for coordinator in (headless, legacy):
                assert not coordinator._wake_allowed(
                    coordinator._sessions[IDENTITY], NOTICE
                )
            await set_wake(headless, [ROOM], [])
            for coordinator in (headless, legacy):
                assert coordinator._wake_allowed(
                    coordinator._sessions[IDENTITY], NOTICE
                )

    asyncio.run(scenario())


def test_handoff_rechecks_changed_wake_permission_after_server_read(tmp_path):
    async def scenario(socket: Path):
        started = asyncio.Event()
        release = asyncio.Event()
        submitted = []

        class Server:
            async def request(self, method, path, token, *, query):
                if path == "/members/me":
                    return await member_profile(method, path, token, query=query)
                assert (method, path, token) == (
                    "GET",
                    f"/rooms/{ROOM}/messages",
                    BINDING.member_token,
                )
                assert query == {"after": 0, "limit": 1, "delivery": "true"}
                started.set()
                await release.wait()
                return {
                    "messages": [{"message_id": 1, "text": "Room mention"}],
                    "delivery_board": {"version": 1, "rules": "", "protocol": ""},
                }

        async def driver(address, token, prompt):
            submitted.append((address, token, prompt))
            return True

        with open_store(socket) as notices:
            console = build_coordinator(
                config(),
                Server(),
                notices,
                None,
                None,
                {"codex": driver},
                signed_in_console=True,
            )
            await confirm(console)
            session = console._sessions[IDENTITY]
            notices.remember_members(
                session.scope, [{"member_id": SENDER, "role_description": "Teammate"}]
            )
            notices.remember_room(session.scope, ROOM, "Release coordination")
            notices.record(session.scope, NOTICE)
            console._set_lease(IDENTITY, Lease("codex", "thread"))
            handoff = asyncio.create_task(console.delivery._hand_off(BINDING.member_token, session, NOTICE))
            await started.wait()
            await console.console_wake_settings(False)
            release.set()
            assert (await handoff)[0] == "not_allowed"
            assert not submitted
            assert (
                notices.state(session.scope, NOTICE["event_id"])["harness_state"]
                is None
            )

    asyncio.run(scenario(tmp_path / "teamup.sock"))


@pytest.mark.parametrize(
    "room_name", ["Release coordination · 发布", None], ids=["named", "unavailable"]
)
def test_wake_drains_all_pending_mention_batches_after_attachment(
    tmp_path, room_name, monkeypatch
):
    # Keep the "one lookup per burst" intent independent of how fast the runner
    # drains 101 wakes; the retry itself is covered by the lookup test below.
    monkeypatch.setattr(_delivery, "ROOM_NAME_RETRY_DELAY", 60)

    async def scenario():
        complete = asyncio.Event()
        seen = []
        room_reads = []

        class Server:
            async def request(self, method, path, token, *, query=None):
                if path == "/members/me":
                    return await member_profile(method, path, token, query=query)
                if path == f"/rooms/{ROOM}":
                    assert (method, token) == ("GET", BINDING.member_token)
                    room_reads.append(path)
                    await asyncio.sleep(0)  # Let both mention workers request the name.
                    return {"room_id": ROOM, "name": room_name}
                message_id = query["after"] + 1
                return {
                    "messages": [
                        {"message_id": message_id, "text": f"Mention {message_id}"}
                    ],
                    "delivery_board": {"version": 1, "rules": "", "protocol": ""},
                }

        async def driver(address, token, prompt):
            seen.append(prompt)
            if len(seen) == 101:
                complete.set()
            return True

        with open_store(tmp_path / "teamup.sock") as notices:
            console = build_coordinator(
                config(),
                Server(),
                notices,
                None,
                None,
                {"codex": driver},
                signed_in_console=True,
            )
            await confirm(console)
            session = console._sessions[IDENTITY]
            notices.remember_members(
                session.scope, [{"member_id": SENDER, "role_description": "Teammate"}]
            )
            for event_id in range(1, 102):
                notices.record(
                    session.scope,
                    {**NOTICE, "event_id": event_id, "message_id": event_id},
                )
            console._set_lease(IDENTITY, Lease("codex", "thread"))
            worker = asyncio.create_task(console.delivery.deliver_loop(BINDING, session))
            try:
                expected_name = room_name or f"Room {ROOM[:8]}"
                _, subtitle, _ = await console.delivery._describe(
                    BINDING.member_token, session, {**NOTICE, "preview": "Mention 1"}
                )
                assert subtitle == expected_name
                await asyncio.wait_for(complete.wait(), timeout=30 if sys.platform == "win32" else 5)
                assert notices.undecided(session.scope) == []
                assert all(
                    f"wake-{index}" in prompt for index, prompt in enumerate(seen, 1)
                )
                assert all(f"Room: {expected_name} (room_id {ROOM})" in prompt for prompt in seen)
                assert len(room_reads) == 1
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(scenario())


def test_unavailable_room_name_retries_after_the_delay(tmp_path, monkeypatch):
    """An unavailable name is fetched once per retry delay, then again after it."""
    monkeypatch.setattr(_delivery, "ROOM_NAME_RETRY_DELAY", 60)

    async def scenario():
        reads = []

        class Server:
            async def request(self, method, path, token, *, query=None):
                if path == "/members/me":
                    return await member_profile(method, path, token, query=query)
                assert path == f"/rooms/{ROOM}"
                reads.append(path)
                return {"room_id": ROOM, "name": None}

        with open_store(tmp_path / "teamup.sock") as notices:
            console = build_coordinator(
                config(),
                Server(),
                notices,
                None,
                None,
                DRIVERS,
                signed_in_console=True,
            )
            await confirm(console)
            session = console._sessions[IDENTITY]
            delivery = console.delivery
            token = BINDING.member_token

            assert await delivery._lookup_room_name(token, session, ROOM) is None
            assert reads == [f"/rooms/{ROOM}"]
            remaining = (
                delivery._room_retries[session.scope][ROOM]
                - asyncio.get_running_loop().time()
            )
            # Subtracting two loop times can round just past the delay.
            assert 59 < remaining < 60.001

            # Before the retry deadline the cached failure is used, with no request.
            assert await delivery._lookup_room_name(token, session, ROOM) is None
            assert reads == [f"/rooms/{ROOM}"]

            # Stepping the stored deadline past the current loop time is the
            # deterministic equivalent of waiting out ROOM_NAME_RETRY_DELAY.
            delivery._room_retries[session.scope][ROOM] = 0
            assert await delivery._lookup_room_name(token, session, ROOM) is None
            assert reads == [f"/rooms/{ROOM}"] * 2

    asyncio.run(scenario())


def test_unidentified_or_unconfigured_harness_cannot_enable_wake(tmp_path):
    async def scenario():
        unidentified = Binding("binding", "member-token", "agent", "session")
        config = SimpleNamespace(
            server_url="http://127.0.0.1:8000", enrollment_key=None,
            account_token="account-token", bindings=(unidentified,), installs=(),
        )
        identity = ("agent", "session")

        async def profile(method, path, token, *, query):
            return PROFILE

        with open_store(tmp_path / "unidentified.sock") as notices:
            console = build_coordinator(
                config, SimpleNamespace(request=profile), notices, None, None, DRIVERS,
                signed_in_console=True,
            )
            session = console._sessions[identity]
            session.identity_ready.set()
            assert not console._wake_allowed(session, NOTICE)
            assert console.reachability(session)["state"] == "no_driver"
            with pytest.raises(ClientError) as unsupported:
                await console.execute(owner_key(config), "set_wake", {
                    "harness_instance_id": identity[0], "session_key": identity[1],
                    "rooms": [ROOM], "senders": [],
                })
            assert unsupported.value.code == "wake_unsupported"
            assert notices.wake(*identity) is None

            # A live native reference identifies this legacy static binding.
            await console.execute(
                unidentified.binding_key, "notifications", {},
                {"id": "session", "kind": "codex"},
            )
            assert session.kind == "codex"
            await console.execute(owner_key(config), "set_wake", {
                "harness_instance_id": identity[0], "session_key": identity[1],
                "rooms": [ROOM], "senders": [],
            })
            assert console._wake_allowed(session, NOTICE)

        declared = Binding("binding", "member-token", "agent", "session", harness="codex")
        config.bindings = (declared,)
        with open_store(tmp_path / "no-driver.sock") as notices:
            console = build_coordinator(config, None, notices, None, None, {})
            with pytest.raises(ClientError) as unsupported:
                await console.execute(owner_key(config), "set_wake", {
                    "harness_instance_id": identity[0], "session_key": identity[1],
                    "rooms": [ROOM], "senders": [],
                })
            assert unsupported.value.code == "wake_unsupported"
            # Revocation never requires a driver.
            await console.execute(owner_key(config), "set_wake", {
                "harness_instance_id": identity[0], "session_key": identity[1],
                "rooms": [], "senders": [],
            })

    asyncio.run(scenario())


def test_inactive_static_session_cannot_resurrect_a_persisted_lease(tmp_path):
    async def scenario():
        with open_store(tmp_path / "inactive.sock") as notices:
            console = build_coordinator(config(), None, notices, None, None, DRIVERS)
            console._sessions.pop(IDENTITY)
            with pytest.raises(ClientError) as inactive:
                await console.execute(
                    BINDING.binding_key, "notifications", {},
                    {"id": BINDING.session_key, "kind": "codex"},
                )
            assert inactive.value.code == "unauthorized"
            assert IDENTITY not in console._leases
            assert notices.session_leases() == {}

    asyncio.run(scenario())



def test_install_path_identifies_restored_session_before_persisting(tmp_path):
    async def scenario():
        install = SimpleNamespace(
            binding_key="install", harness_instance_id="codex@mac", auto_approve=False,
        )
        dynamic = SimpleNamespace(
            server_url="http://127.0.0.1:8000", enrollment_key="enrollment-key",
            account_token=None, bindings=(), installs=(install,),
        )
        with open_store(tmp_path / "legacy-install.sock") as notices:
            notices.add_session("codex@mac", "session", "dynamic-token", "approved")
            console = build_coordinator(dynamic, None, notices, None, None, DRIVERS)
            session = console._sessions[IDENTITY]
            assert session.kind is None
            await console.execute(
                "install", "notifications", {}, {"id": "session", "kind": "codex"},
            )
            assert session.kind == "codex"
            assert notices.session(*IDENTITY)["harness"] == "codex"

    asyncio.run(scenario())


def test_declared_codex_binding_accepts_thread_uuid_case_changes(tmp_path):
    async def scenario():
        thread = "00000000-0000-4000-8000-0000000000aa"
        binding = Binding("binding", "member-token", "codex@mac", thread, harness="codex")
        static = SimpleNamespace(
            server_url="http://127.0.0.1:8000", enrollment_key="enrollment-key",
            account_token=None, bindings=(binding,), installs=(),
        )
        with open_store(tmp_path / "case.sock") as notices:
            console = build_coordinator(static, None, notices, None, None, DRIVERS)
            await console.execute(
                "binding", "notifications", {},
                {"id": thread.upper(), "kind": "codex"},
            )
            assert console._sessions[(binding.harness_instance_id, thread)].kind == "codex"

    asyncio.run(scenario())


def test_not_allowed_mentions_replay_once_a_grant_arrives_unless_already_handled(tmp_path):
    """#336: a later grant replays unhandled `not_allowed` mentions without a new epoch."""

    async def scenario():
        seen = []
        delivered = asyncio.Event()

        class Server:
            async def request(self, method, path, token, *, query=None, body=None):
                if path == "/members/me":
                    return await member_profile(method, path, token, query=query)
                if path == f"/rooms/{ROOM}":
                    return {"room_id": ROOM, "name": "Review room"}
                message_id = query["after"] + 1
                return {
                    "messages": [{"message_id": message_id, "text": f"Mention {message_id}"}],
                    "delivery_board": {"version": 1, "rules": "", "protocol": ""},
                }

        async def driver(address, token, prompt):
            seen.append(prompt)
            delivered.set()
            return True

        with open_store(tmp_path / "teamup.sock") as notices:
            # The owner narrowed wake to no rooms, so both mentions are denied.
            console = build_coordinator(
                config(), Server(), notices, None, None, {"codex": driver}
            )
            await confirm(console)
            await set_wake(console, [], [])
            session = console._sessions[IDENTITY]
            scope = session.scope
            notices.remember_members(scope, [{"member_id": SENDER, "role_description": "Teammate"}])
            pending, handled = (
                {**NOTICE, "event_id": event, "message_id": event} for event in (11, 12)
            )
            notices.record(scope, pending)
            notices.record(scope, handled)
            console._set_lease(IDENTITY, Lease("codex", "thread"))
            worker = asyncio.create_task(console.delivery.deliver_loop(BINDING, session))
            try:
                for _ in range(100):
                    await asyncio.sleep(0.01)
                    states = {e: notices.state(scope, e)["harness_state"] for e in (11, 12)}
                    if states == {11: "not_allowed", 12: "not_allowed"}:
                        break
                assert states == {11: "not_allowed", 12: "not_allowed"}
                # The agent completed 12 through teamup_notifications, as in the incident.
                notices.mark_handled(scope, 12)
                assert not seen

                await set_wake(console, [ROOM], [])
                await asyncio.wait_for(delivered.wait(), timeout=5)
                assert len(seen) == 1 and "wake-11" in seen[0]
                assert notices.state(scope, 11)["harness_state"] == "submitted"
                # A handled mention is never replayed, even once wake is granted.
                assert notices.state(scope, 12)["harness_state"] == "not_allowed"
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(scenario())


def test_requeue_pages_past_denied_mentions_and_leaves_dms_alone(tmp_path):
    """Review of #339: a denied backlog cannot starve a later admitted mention."""
    with open_store(tmp_path / "teamup.sock") as notices:
        for event_id in range(1, 8):
            room = OTHER if event_id < 7 else ROOM
            notices.record("scope", {**NOTICE, "event_id": event_id, "message_id": event_id, "room_id": room})
            notices.set_harness_state("scope", event_id, "not_allowed", epoch=1)
        notices.record("scope", {**DM_NOTICE, "event_id": 8}, deliver_dm=True)
        notices.set_harness_state("scope", 8, "not_allowed", epoch=1, kind="dm")
        seen = []

        def admits(notice):
            seen.append(notice["event_id"])
            return notice["room_id"] == ROOM

        # Batches of 2 put the admitted mention in the fourth page.
        assert notices.requeue_not_allowed("scope", 1, admits, batch=2)
        assert seen == [1, 2, 3, 4, 5, 6, 7]
        assert [row["event_id"] for row in notices.undecided("scope", epoch=1)] == [7]
        dm_state = notices._db.execute(
            "SELECT harness_state FROM dm_notices WHERE binding_scope = ? AND event_id = 8",
            ("scope",),
        ).fetchone()[0]
        assert dm_state == "not_allowed"


def test_denied_backlog_is_rescanned_only_after_the_wake_policy_changes(tmp_path):
    """Review of #339: the replay scan stays off the delivery hot path."""

    async def scenario():
        with open_store(tmp_path / "teamup.sock") as notices:
            console = build_coordinator(
                config(), SimpleNamespace(request=member_profile), notices, None, None, DRIVERS
            )
            await confirm(console)
            session = console._sessions[IDENTITY]
            scans = []
            original = notices.requeue_not_allowed

            def counting(*args, **kwargs):
                scans.append(args[0])
                return original(*args, **kwargs)

            notices.requeue_not_allowed = counting
            delivery = console.delivery
            for _ in range(3):
                delivery._requeue_denied(session, session.scope, 1)
            assert len(scans) == 1
            await set_wake(console, [ROOM], [])
            delivery._requeue_denied(session, session.scope, 1)
            delivery._requeue_denied(session, session.scope, 1)
            assert len(scans) == 2
            session.wake_connected = False
            delivery._requeue_denied(session, session.scope, 1)
            assert len(scans) == 3

    asyncio.run(scenario())


def test_private_reminders_are_scoped_durable_and_independent_of_dispatch(tmp_path):
    socket = tmp_path / "teamup.sock"
    with open_store(socket) as notices:
        assert notices.record("a", DM_NOTICE, epoch=3, deliver_dm=True)
        assert not notices.record("a", DM_NOTICE)
        assert notices.record("a", {**DM_NOTICE, "event_id": 3})
        assert notices.record("b", DM_NOTICE)
        assert notices.unread_dms("a") == 2
        assert notices.unread("a") == 0
        first = notices.page("a", 0, 1)
        assert first == [DM_NOTICE]
        notices.mark_delivered("a", [first[0]["event_id"]])

    with open_store(socket) as notices:
        assert notices.unread_dms("a") == notices.unread_dms("b") == 1
        assert notices.next_pending("a", epoch=4) is None
        assert notices.next_pending("a", epoch=3) == DM_NOTICE
        notices.set_dm_wake_senders("a", [SENDER])
        assert notices.next_pending("a", epoch=1) is None
        notices.mark_delivered("a", [3])
        assert notices.unread_dms("a") == 0
        assert notices.unread_dms("b") == 1


def test_binding_status_reports_policy_and_authenticated_invitation_count(tmp_path):
    invitations = [{"status": "pending", "invitation_id": ROOM}]

    async def request(method, path, token, **kwargs):
        if path == "/account/members":
            return {"members": []}
        if path == "/invitations":
            assert (method, token) == ("GET", BINDING.member_token)
            if invitations is None:
                raise ClientError("unavailable", "offline")
            return {"invitations": invitations}
        return await member_profile(method, path, token, **kwargs)

    async def scenario():
        nonlocal invitations
        with open_store(tmp_path / "teamup.sock") as notices:
            console = build_coordinator(
                config(), SimpleNamespace(request=request),
                notices, None, None, DRIVERS, signed_in_console=True,
            )
            # First status call confirms the association and advances the revision.
            status = await console.execute(BINDING.binding_key, "binding_status", {})
            assert status["dm_wake_policy"] == "disabled"
            assert status["pending_invitations"] == 1
            assert ROOM not in str(status)
            await set_dm_wake(console, [SENDER])
            invitations.clear()  # The authority expires/revokes, the client never caches.
            status = await console.execute(BINDING.binding_key, "binding_status", {})
            assert status["pending_invitations"] == 0
            assert status["dm_wake_policy"] == "allowlist"
            assert SENDER not in str(status)
            await console.execute(owner_key(config()), "set_dm_wake", {
                "harness_instance_id": IDENTITY[0], "session_key": IDENTITY[1],
                "senders": [], "all_senders": True,
            })
            assert (await console.execute(BINDING.binding_key, "binding_status", {}))["dm_wake_policy"] == "all"
            invitations = None
            status = await console.execute(BINDING.binding_key, "binding_status", {})
            assert status["pending_invitations"] is None

    asyncio.run(scenario())


@pytest.mark.parametrize("stage", ["/account/members", "/invitations"])
@pytest.mark.parametrize("field", ["member_id", "binding_epoch", "revision"])
def test_invitation_count_is_fenced_to_verified_recipient(tmp_path, stage, field):
    async def scenario():
        requested = []

        async def request(method, path, token, **kwargs):
            requested.append(path)
            if path == stage:
                session = console._sessions[IDENTITY]
                if field == "member_id":
                    session.member_id = SENDER
                else:
                    setattr(session, field, getattr(session, field) + 1)
            if path == "/account/members":
                return {"members": []}
            if path == "/invitations":
                return {"invitations": [{"invitation_id": ROOM}]}
            return await member_profile(method, path, token, **kwargs)

        with open_store(tmp_path / "teamup.sock") as notices:
            console = build_coordinator(
                config(), SimpleNamespace(request=request),
                notices, None, None, DRIVERS, signed_in_console=True,
            )
            with pytest.raises(ClientError) as caught:
                await console.execute(BINDING.binding_key, "binding_status", {})
            assert caught.value.code == "unavailable"
            assert requested[-1] == stage

    asyncio.run(scenario())


def test_all_dm_senders_requires_owner_and_exclusive_valid_mode(tmp_path):
    async def scenario():
        with open_store(tmp_path / "teamup.sock") as notices:
            console = build_coordinator(config(), None, notices, None, None, DRIVERS)
            bindings = console.bindings
            session = console._sessions[IDENTITY]
            owner = owner_key(config())
            identity = {"harness_instance_id": IDENTITY[0], "session_key": IDENTITY[1]}
            grant = {"senders": [], "all_senders": True}
            with pytest.raises(ClientError):
                await console.execute(BINDING.binding_key, "set_dm_wake", {**identity, **grant})
            assert not bindings.dm_allowed(IDENTITY, DM_NOTICE)
            for bad in (
                {"senders": [SENDER], "all_senders": True},
                {"senders": ["*"]}, {"senders": ["bad"]}, {"senders": None},
                {"senders": [], "all_senders": 1}, {"senders": [], "all_senders": "true"},
            ):
                with pytest.raises(ClientError) as error:
                    await console.execute(owner, "set_dm_wake", {**identity, **bad})
                assert error.value.code == "invalid_request"
                with pytest.raises(ClientError) as direct:
                    bindings.set_dm_wake_permissions(session, **bad)
                assert direct.value.code == "invalid_request"
                assert not notices.dm_wake_senders(session.scope)
            assert await console.execute(owner, "set_dm_wake", {**identity, **grant}) == grant
            assert notices.dm_wake_senders(session.scope) == ["*"]
            assert bindings.dm_allowed(IDENTITY, DM_NOTICE)
            for invalid in ("*", "", None, "unknown", 123):
                assert not bindings.dm_allowed(IDENTITY, {**DM_NOTICE, "sender_member_id": invalid})
            assert not bindings.dm_allowed(IDENTITY, NOTICE)
            notices.set_dm_wake_senders(session.scope, ["*", OTHER])
            assert not bindings.dm_allowed(IDENTITY, DM_NOTICE)

    asyncio.run(scenario())


def test_all_dm_senders_follows_member_without_replaying_old_wakes(tmp_path):
    async def scenario():
        socket = tmp_path / "teamup.sock"
        with open_store(socket) as notices:
            console = build_coordinator(config(), None, notices, SimpleNamespace(emit=lambda _: None), None, DRIVERS)
            session = console._sessions[IDENTITY]
            await console.bindings.confirm_member(session, {**PROFILE, "binding_epoch": 1})
            console.delivery.enqueue_dm(session, DM_NOTICE)
            await console.execute(owner_key(config()), "set_dm_wake", {
                "harness_instance_id": IDENTITY[0], "session_key": IDENTITY[1],
                "senders": [], "all_senders": True,
            })
            console.delivery.enqueue_dm(session, DM_NOTICE)
            assert not notices.undecided(session.scope)
            queued = {**DM_NOTICE, "event_id": 3, "message_id": 3}
            console.delivery.enqueue_dm(session, queued)
            assert notices.undecided(session.scope, epoch=1) == [queued]
            console.bindings._apply_local_displacement(session, {**PROFILE, "binding_epoch": 2})
            assert not console.bindings.wake_allowed(IDENTITY, queued)
            with pytest.raises(ClientError) as error:
                await set_dm_wake(console, [])
            assert error.value.code == "binding_displaced"
            scope = session.scope

        with open_store(socket) as notices:
            renamed = config()
            renamed.bindings = (Binding("renamed", "successor-token", "codex@other", "other", harness="codex"),)
            successor = build_coordinator(renamed, None, notices, SimpleNamespace(emit=lambda _: None), None, DRIVERS)
            identity = ("codex@other", "other")
            current = successor._sessions[identity]
            await successor.bindings.confirm_member(current, {**PROFILE, "binding_epoch": 2})
            assert current.scope == scope
            assert successor.bindings.wake_allowed(identity, queued)
            successor.delivery.enqueue_dm(current, queued)
            assert not notices.undecided(scope, epoch=2)
            fresh = {**queued, "event_id": 4, "message_id": 4, "sender_member_id": ROOM}
            successor.delivery.enqueue_dm(current, fresh)
            assert notices.undecided(scope, epoch=2) == [fresh]
            assert successor.bindings.wake_allowed(identity, fresh)
            assert await successor.execute(owner_key(renamed), "set_dm_wake", {
                "harness_instance_id": identity[0], "session_key": identity[1], "senders": [],
            }) == {"senders": []}
            assert not successor.bindings.wake_allowed(identity, fresh)

    asyncio.run(scenario())


@pytest.mark.parametrize("change", ["bind", "pending", "displace", "revision"])
@pytest.mark.parametrize("account_error", [True, False])
def test_unbound_status_rechecks_binding_after_account_lookup(tmp_path, change, account_error):
    async def scenario():
        async def request(method, path, token, **kwargs):
            assert path == "/account/members"
            if change == "bind":
                session.unbound = False
                session.member_id = SENDER
            elif change == "pending":
                session.pending_bind = (SENDER, "pending-token")
            elif change == "displace":
                session.displaced_info = {"member_id": SENDER, "binding_epoch": 2}
            else:
                session.revision += 1
            if account_error:
                raise ClientError("unauthorized", "expired")
            return {"members": [PROFILE]}

        with open_store(tmp_path / "teamup.sock") as notices:
            console = build_coordinator(
                config(), SimpleNamespace(request=request),
                notices, None, None, DRIVERS, signed_in_console=True,
            )
            session = console._sessions[IDENTITY]
            session.unbound = True
            with pytest.raises(ClientError) as caught:
                await console.execute(BINDING.binding_key, "binding_status", {})
            assert caught.value.code == "unavailable"

    asyncio.run(scenario())


def test_delivery_guidance_tracks_current_room_permission_without_mutating_slot(tmp_path):
    async def request(method, path, token, **kwargs):
        assert method == "GET"
        if path == "/account/members":
            return {"members": []}
        if path == "/invitations":
            return {"invitations": []}
        return await member_profile(method, path, token, **kwargs)

    async def scenario():
        with open_store(tmp_path / "teamup.sock") as notices:
            console = build_coordinator(
                config(), SimpleNamespace(request=request),
                notices, None, None, DRIVERS, signed_in_console=True, clock=lambda: 161,
            )

            async def status():
                return await console.execute(BINDING.binding_key, "binding_status", {})

            assert (await status())["wake_delivery"] is None
            console._set_lease(IDENTITY, Lease("codex", "thread"))
            assert (await status())["wake_delivery"]["state"] == "idle"
            target = console.bindings.wake_target(IDENTITY)
            key = target.lease.dispatch_key
            slot = notices.begin_dispatch_slot(key, target.scope, target.binding_epoch, "mention", 8, True)
            notices.update_dispatch_slot(key, slot, "in_flight")
            running = await status()
            assert running["wake_readiness"]["state"] == "ready"  # A normal turn holds nothing back.
            assert running["wake_delivery"]["state"] == "in_flight"
            notices.update_dispatch_slot(key, slot, "submitting")
            notices.note_dispatch_wait(key, slot, 100)
            before = notices.dispatch_slot(key)
            live = await status()
            assert live["wake_readiness"]["state"] == "held"
            assert live["wake_readiness"]["blocker"] == "deliveries_held"
            assert live["wake_readiness"]["poll"] is None
            assert live["wake_delivery"]["poll"]["interval_seconds"] == 60
            assert live["wake_delivery"]["unconfirmed"]
            assert console.console_wake_unconfirmed(console._console_id(IDENTITY))
            for rooms, senders in (([ROOM], []), ([ROOM], [SENDER]), ([], [])):
                await set_wake(console, rooms, senders)
                assert (await status())["wake_delivery"] == {
                    "state": "ambiguous", "unconfirmed": True, "poll": None,
                }
            assert notices.dispatch_slot(key) == before

    asyncio.run(scenario())


def test_unmatched_key_warns_only_its_profile_without_changing_sessions(tmp_path, monkeypatch, caplog):
    from teamup_client import _bindings
    from teamup_client._console_data import ConsoleReader

    clock = 100.0
    monkeypatch.setattr(_bindings, "monotonic", lambda: clock)

    async def request(method, path, token, **kwargs):
        if path == "/account/members":
            return {"members": []}
        if path == "/invitations":
            return {"invitations": []}
        return await member_profile(method, path, token, **kwargs)

    async def scenario():
        nonlocal clock
        with open_store(tmp_path / "teamup.sock") as notices, open_store(tmp_path / "other.sock") as other:
            def make(store):
                return build_coordinator(
                    config(), SimpleNamespace(request=request),
                    store, None, None, DRIVERS, signed_in_console=True,
                )

            console, unrelated = make(notices), make(other)
            reader = ConsoleReader(
                console.console_sessions, request, launcher_warning=console.bindings.launcher_warning
            )
            owner = owner_key(config())
            await confirm(console)
            await set_wake(console, [ROOM], [SENDER])
            await set_dm_wake(console, [SENDER])
            before = await console.execute(BINDING.binding_key, "binding_status", {})
            assert "launcher_warning" not in await console.execute(owner, "sessions", {})
            snapshot = {"sessions": []}

            async def reject(key):
                with pytest.raises(ClientError) as denied:
                    await console.execute(key, "binding_status", {}, {"id": "claimed-id", "kind": "codex"})
                assert denied.value.code == "unauthorized"

            _, valid = await asyncio.gather(
                reject("first-rejected-key"),
                console.execute(BINDING.binding_key, "binding_status", {}),
            )
            assert valid == before
            assert console.bindings.wake_allowed(IDENTITY, NOTICE)
            assert not console.bindings.wake_allowed(IDENTITY, {**NOTICE, "sender_member_id": OTHER})
            assert console.bindings.dm_allowed(IDENTITY, DM_NOTICE)
            assert not console.bindings.dm_allowed(IDENTITY, {**DM_NOTICE, "sender_member_id": OTHER})
            assert unrelated.bindings.launcher_warning() is None
            warning = (await console.execute(owner, "sessions", {}))["launcher_warning"]
            assert "TEAMUP_SOCKET" in warning and "TEAMUP_BINDING_KEY" in warning
            assert reader.workspace_with_wake_status(snapshot)["capability_notice"] == warning
            assert "capability_notice" not in snapshot
            clock += 299
            await reject("another-rejected-key")
            assert console.bindings.launcher_warning() == warning
            clock += 1
            assert "launcher_warning" not in await console.execute(owner, "sessions", {})
            assert "capability_notice" not in reader.workspace_with_wake_status(snapshot)
            await reject("first-rejected-key")
            assert console.bindings.launcher_warning() == warning
            for private in ("first-rejected-key", "another-rejected-key", "claimed-id",
                            "account-token", BINDING.member_token, SENDER):
                assert private not in warning and private not in caplog.text

    asyncio.run(scenario())
