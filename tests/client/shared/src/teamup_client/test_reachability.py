"""Reachability reports sent with presence heartbeats (member-liveness.md#reachability)."""

import asyncio
from types import SimpleNamespace

import pytest
from teamup_client import _coordinator
from teamup_client._binding_types import Lease
from teamup_client._config import Binding, owner_key
from teamup_client._notices import open_store
from teamup_client._reachability import (
    FAILURE_WINDOW_SECONDS,
    POLL_FRESH_SECONDS,
    POLL_INSTRUCTION,
    ROOM_LIMIT,
    WakeOutcomes,
    reachability_report,
)
from teamup_client.ipc import ClientError
from teamup_client.main import build_coordinator
from teamup_harnesses import drivers

BINDING = Binding("binding", "member-token", "codex@mac", "session", harness="codex")
IDENTITY = (BINDING.harness_instance_id, BINDING.session_key)
ROOM = "00000000-0000-4000-8000-000000000001"
SENDER = "00000000-0000-4000-8000-000000000002"
OTHER = "00000000-0000-4000-8000-000000000003"
PROFILE = {"member_id": OTHER, "role_description": "Agent"}
HEARTBEAT = ("POST", "/presence/heartbeat", BINDING.member_token)


def config(*, legacy=False, harness="codex"):
    return SimpleNamespace(
        server_url="http://127.0.0.1:8000",
        enrollment_key="enrollment-key" if legacy else None,
        account_token=None if legacy else "account-token",
        bindings=(Binding(
            BINDING.binding_key, BINDING.member_token,
            BINDING.harness_instance_id, BINDING.session_key, harness=harness,
        ),),
        installs=(),
    )


def report(state, rooms=None):
    return {"state": state, "rooms": rooms}


def compute(permission=None, *, default=True, driver=True, failing=False):
    return reachability_report(
        permission=permission, default_enabled=default, driver_attached=driver, failing=failing
    )


async def _noop_driver(address, token, text):
    return True


class Server:
    """Records heartbeats; ``reject_body`` emulates an older Server's 422."""

    def __init__(self, *, reject_body=False):
        self.reject_body = reject_body
        self.heartbeats = []
        self.received = asyncio.Event()

    async def request(self, method, path, token, *, query=None, body=None):
        if path == "/members/me":
            return PROFILE
        assert (method, path, token) == HEARTBEAT
        self.heartbeats.append(body)
        self.received.set()
        if body is not None and self.reject_body:
            raise ClientError("invalid_request", "Server rejected the request parameters")
        return {"observed_at": "2026-11-29T00:00:00Z"}

    async def next(self, count):
        while len(self.heartbeats) < count:
            self.received.clear()
            await asyncio.wait_for(self.received.wait(), 2)
        return self.heartbeats[count - 1]


async def coordinator(notices, server=None, driver_map=None, **options):
    console = build_coordinator(
        config(**options.pop("config", {})),
        server or Server(),
        notices,
        None,
        None,
        {"codex": _noop_driver} if driver_map is None else driver_map,
        **options,
    )
    assert await console.confirmed_binding(console._console_id(IDENTITY)) is not None
    return console, console._sessions[IDENTITY]


async def set_wake(console, rooms, senders):
    await console.execute(
        owner_key(config()),
        "set_wake",
        {"harness_instance_id": IDENTITY[0], "session_key": IDENTITY[1],
         "rooms": rooms, "senders": senders},
    )


def test_report_states_follow_permission_driver_and_outcomes():
    assert compute() == report("ready")
    assert compute(default=False) == report("disabled", [])
    assert compute(default=False, driver=False, failing=True) == report("disabled", [])
    assert compute({"rooms": [], "senders": []}) == report("disabled", [])
    assert compute({"rooms": [], "senders": [SENDER]}) == report("disabled", [])
    assert compute({"rooms": [ROOM], "senders": []}, default=False) == report("ready", [ROOM])
    assert compute(driver=False) == report("no_driver")
    assert compute({"rooms": [ROOM], "senders": [SENDER]}, driver=False) == report(
        "no_driver", [ROOM]
    )
    assert compute({"rooms": [ROOM], "senders": [SENDER]}) == report("restricted", [ROOM])
    assert compute({"rooms": [ROOM], "senders": [SENDER]}, failing=True) == report(
        "restricted", [ROOM]
    )
    assert compute(failing=True) == report("failing")
    assert compute({"rooms": [ROOM], "senders": []}, failing=True) == report("failing", [ROOM])


def test_report_rooms_are_normalized_and_bounded():
    rooms = [f"00000000-0000-4000-8000-{index:012X}" for index in range(ROOM_LIMIT + 5)]
    result = compute({"rooms": [*reversed(rooms), rooms[0], "not-a-room"], "senders": []})
    assert result["state"] == "ready"
    assert result["rooms"] == sorted(room.lower() for room in rooms)[:ROOM_LIMIT]
    assert compute({"rooms": ["not-a-room"], "senders": []}) == report("disabled", [])


def test_failing_needs_the_last_three_attempts_failed_within_thirty_minutes():
    outcomes = WakeOutcomes()
    assert not outcomes.failing(0)
    outcomes.record(0, "failed")
    outcomes.record(1, "unknown")
    assert not outcomes.failing(2)
    outcomes.record(2, "failed")
    assert outcomes.failing(2)
    assert outcomes.failing(FAILURE_WINDOW_SECONDS)
    # The oldest of the three leaves the window.
    assert not outcomes.failing(FAILURE_WINDOW_SECONDS + 0.5)
    outcomes.record(FAILURE_WINDOW_SECONDS + 1, "unknown")
    assert outcomes.failing(FAILURE_WINDOW_SECONDS + 1)
    outcomes.record(FAILURE_WINDOW_SECONDS + 2, "submitted")
    assert not outcomes.failing(FAILURE_WINDOW_SECONDS + 2)
    for at in (10_000, 10_001):
        outcomes.record(at, "failed")
    assert not outcomes.failing(10_002)
    outcomes.record(10_002, "failed")
    assert outcomes.failing(10_002)


def test_missing_codex_command_means_no_codex_driver():
    assert set(drivers(())) == {"claude-code"}
    assert set(drivers(("codex",))) == {"claude-code", "codex"}


def test_coordinator_reports_each_state_for_the_session(tmp_path):
    async def scenario():
        with open_store(tmp_path / "teamup.sock") as notices:
            console, session = await coordinator(notices, signed_in_console=True)
            assert console.reachability(session) == report("no_driver")
            console._set_lease(IDENTITY, Lease("codex", "thread"))
            assert console.reachability(session) == report("ready")
            await console.console_wake_settings(False)
            assert console.reachability(session) == report("disabled", [])
            await set_wake(console, [ROOM], [])
            assert console.reachability(session) == report("ready", [ROOM])
            await set_wake(console, [ROOM], [SENDER])
            assert console.reachability(session) == report("restricted", [ROOM])
            await set_wake(console, [], [])
            await console.console_wake_settings(True)
            assert console.reachability(session) == report("disabled", [])
            await set_wake(console, [ROOM, OTHER], [])
            for outcome in ("failed", "unknown", "failed"):
                console._record_wake_outcome(session, outcome)
            assert console.reachability(session) == report("failing", sorted([ROOM, OTHER]))
            # Outcomes older than 30 minutes no longer count.
            now = asyncio.get_running_loop().time()
            session.wake_outcomes = WakeOutcomes()
            for offset in (FAILURE_WINDOW_SECONDS + 3, 2, 1):
                session.wake_outcomes.record(now - offset, "failed")
            assert console.reachability(session) == report("ready", sorted([ROOM, OTHER]))

        # A lease whose kind has no driver cannot start a turn.
        with open_store(tmp_path / "missing-driver.sock") as notices:
            missing, session = await coordinator(
                notices, config={"harness": "claude-code"}, signed_in_console=True
            )
            claude = Lease("claude-code", "/tmp/claude.sock", "token")
            missing._set_lease(IDENTITY, claude)
            assert missing.reachability(session)["state"] == "no_driver"

        with open_store(tmp_path / "headless.sock") as notices:
            # Headless uses the wake default too (#336); only the owner's off switch disables it.
            headless, session = await coordinator(notices)
            headless._set_lease(IDENTITY, Lease("codex", "thread"))
            assert headless.reachability(session) == report("ready")
            notices.set_console_wake_enabled(False)
            assert headless.reachability(session) == report("disabled", [])

    asyncio.run(scenario())


def test_released_claude_attachment_reports_no_driver(tmp_path, monkeypatch):
    monkeypatch.setattr("teamup_client._bindings.owned_socket", lambda address: True)

    async def scenario():
        with open_store(tmp_path / "teamup.sock") as notices:
            console, session = await coordinator(
                notices, driver_map={"claude-code": _noop_driver}, signed_in_console=True,
                config={"harness": "claude-code"},
            )
            session.reachability_changed.clear()
            release = console.attach(
                BINDING.binding_key,
                {"id": BINDING.session_key, "kind": "claude-code"},
                {"address": "/tmp/claude.sock", "token": "T" * 43},
            )
            assert session.reachability_changed.is_set()
            assert console.reachability(session) == report("ready")
            session.reachability_changed.clear()
            release()
            assert session.reachability_changed.is_set()
            assert console.reachability(session) == report("no_driver")

    asyncio.run(scenario())


def test_heartbeat_carries_the_report_and_renews_early_when_it_changes(tmp_path, monkeypatch):
    monkeypatch.setattr(_coordinator, "PRESENCE_INTERVAL", 30)
    monkeypatch.setattr(_coordinator, "REACHABILITY_RENEWAL_SPACING", 0)

    async def scenario():
        server = Server()
        with open_store(tmp_path / "teamup.sock") as notices:
            console, session = await coordinator(notices, server, signed_in_console=True)
            worker = asyncio.create_task(console._publish_presence(BINDING, session))
            try:
                assert await server.next(1) == {"reachability": report("no_driver")}
                console._set_lease(IDENTITY, Lease("codex", "thread"))
                assert await server.next(2) == {"reachability": report("ready")}
                await set_wake(console, [ROOM], [SENDER])
                assert await server.next(3) == {"reachability": report("restricted", [ROOM])}
                # A signal that leaves the report unchanged waits for the regular renewal.
                session.reachability_changed.set()
                await asyncio.sleep(0.05)
                assert len(server.heartbeats) == 3
                await set_wake(console, [ROOM], [])
                for outcome in ("failed", "failed", "unknown"):
                    console._record_wake_outcome(session, outcome)
                # Changes made together coalesce into one early renewal.
                assert await server.next(4) == {"reachability": report("failing", [ROOM])}
                await console.console_wake_settings(False)
                await asyncio.sleep(0.05)
                # Explicit permissions override the console default.
                assert len(server.heartbeats) == 4
                console._record_wake_outcome(session, "submitted")
                assert await server.next(5) == {"reachability": report("ready", [ROOM])}
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(scenario())


def test_older_server_422_falls_back_to_an_empty_heartbeat_and_stops_sending(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(_coordinator, "PRESENCE_INTERVAL", 0.02)
    monkeypatch.setattr(_coordinator, "REACHABILITY_RENEWAL_SPACING", 0)

    async def scenario():
        server = Server(reject_body=True)
        with open_store(tmp_path / "teamup.sock") as notices:
            console, session = await coordinator(notices, server, signed_in_console=True)
            worker = asyncio.create_task(console._publish_presence(BINDING, session))
            try:
                assert await server.next(1) == {"reachability": report("no_driver")}
                assert await server.next(2) is None
                console._set_lease(IDENTITY, Lease("codex", "thread"))
                await server.next(6)
                assert server.heartbeats[1:6] == [None] * 5
                assert not console._reachability_supported
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(scenario())


@pytest.mark.parametrize("code", ["unavailable", "not_found"])
def test_other_heartbeat_errors_keep_sending_the_report(tmp_path, monkeypatch, code):
    monkeypatch.setattr(_coordinator, "PRESENCE_INTERVAL", 0.02)

    async def scenario():
        server = Server()
        original = server.request

        async def failing(method, path, token, *, query=None, body=None):
            await original(method, path, token, query=query, body=body)
            if path != "/members/me":
                raise ClientError(code, "Failed")
            return PROFILE

        server.request = failing
        with open_store(tmp_path / "teamup.sock") as notices:
            console, session = await coordinator(notices, server, signed_in_console=True)
            worker = asyncio.create_task(console._publish_presence(BINDING, session))
            try:
                await server.next(3)
                assert server.heartbeats[:3] == [{"reachability": report("no_driver")}] * 3
                assert console._reachability_supported
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(scenario())


@pytest.mark.parametrize("source", ["heartbeat", "inbox"])
@pytest.mark.parametrize("code", ["not_registered", "unauthorized", "unavailable"])
def test_a_refused_member_is_not_reported_as_a_temporary_outage(
    tmp_path, monkeypatch, source, code
):
    """A refusal ends the Console's reads at once; an outage leaves them retryable (#743)."""

    async def scenario():
        failed = asyncio.Event()

        def refuse(*_args):
            failed.set()
            raise ClientError(code, "Failed")

        async def heartbeat(*_args):
            refuse()

        with open_store(tmp_path / "teamup.sock") as notices:
            console, session = await coordinator(notices, signed_in_console=True)
            session_id, revision = console._console_id(IDENTITY), session.revision
            invalidated = []
            console.watch_console_room_hints(
                lambda identity, room, dropped: invalidated.append((identity, room, dropped))
            )
            if source == "heartbeat":
                monkeypatch.setattr(console, "_heartbeat", heartbeat)
                worker = asyncio.create_task(console._publish_presence(BINDING, session))
            else:
                monkeypatch.setattr(console, "_watcher", refuse)
                worker = asyncio.create_task(console._watch(session.binding, session))
            try:
                await asyncio.wait_for(failed.wait(), 5)
                await asyncio.sleep(0)
                refused = code != "unavailable"
                assert session.identity_ready.is_set() is not refused
                assert console.console_inactive_read_errors() == ({"not_found"} if refused else set())
                assert not console.console_read_interrupted(session_id, revision)
                assert invalidated == ([(session_id, None, True)] if refused else [])
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(scenario())


def test_failed_room_notice_wakes_mark_the_session_failing(tmp_path):
    async def scenario():
        attempts = []

        async def driver(address, token, text):
            attempts.append(text)
            return [False, None, False, True][len(attempts) - 1]

        class Rooms(Server):
            async def request(self, method, path, token, *, query=None, body=None):
                if path == f"/rooms/{ROOM}":
                    return {"room_id": ROOM, "name": "Room"}
                return await super().request(method, path, token, query=query, body=body)

        with open_store(tmp_path / "teamup.sock") as notices:
            console, session = await coordinator(
                notices, Rooms(), {"codex": driver}, signed_in_console=True
            )
            console._set_lease(IDENTITY, Lease("codex", "thread"))
            for notice_id in (1, 2, 3):
                assert notices.record_room_notice(session.scope, {
                    "event_id": notice_id, "room_id": ROOM, "kind": "child_tasks_rolled_up",
                    "text": f"check {notice_id}",
                })
            assert await console.delivery._deliver_room_notices(BINDING.member_token, session) is False
            assert len(attempts) == 3
            assert console.reachability(session) == report("failing")
            notices.record_room_notice(session.scope, {
                "event_id": 4, "room_id": ROOM, "kind": "child_tasks_rolled_up", "text": "check 4",
            })
            await console.delivery._deliver_room_notices(BINDING.member_token, session)
            assert len(attempts) == 4
            assert console.reachability(session) == report("ready")

    asyncio.run(scenario())


class WakeServer(Server):
    """Accepts connect_wake and binding_status for a bound static member (#336)."""

    wake = True

    async def request(self, method, path, token, *, query=None, body=None, **kwargs):
        if path == "/members/me":
            return {**PROFILE, "binding_epoch": 1, "wake_connected": self.wake}
        if path == "/members/me/wake":
            assert (method, token) == ("POST", BINDING.member_token)
            self.wake = body["connected"]
            return {"member_id": OTHER, "binding_epoch": 1, "wake_connected": self.wake}
        if path == "/invitations":
            return {"invitations": []}
        if path == "/account/members":
            return {"members": []}
        return await super().request(method, path, token, query=query, body=body)


def test_connect_wake_without_a_room_grant_reports_the_blocker_not_plain_success(tmp_path):
    """#336: wake_connected and a live lease are not enough when nothing grants room wake."""

    async def scenario():
        with open_store(tmp_path / "teamup.sock") as notices:
            # No member wake grant, and the owner turned the wake default off.
            notices.set_console_wake_enabled(False)
            console, session = await coordinator(notices, WakeServer())
            console._set_lease(IDENTITY, Lease("codex", "thread"))
            assert session.wake_connected
            assert console.reachability(session) == report("disabled", [])

            receipt = await console.execute(BINDING.binding_key, "connect_wake", {})
            assert receipt["wake_connected"] is True
            readiness = receipt["wake_readiness"]
            assert readiness["state"] != "ready"
            assert readiness["blocker"] == "no_wake_grant"
            assert "teamup-client wake" in readiness["action"]
            assert "teamup_connect_wake cannot grant it" in readiness["action"]

            status = await console.execute(BINDING.binding_key, "binding_status", {})
            assert status["state"] == "bound" and status["wake_connected"] is True
            assert status["wake_readiness"] == readiness

            await set_wake(console, [], [])
            status = await console.execute(BINDING.binding_key, "binding_status", {})
            assert status["wake_readiness"]["blocker"] == "no_permitted_rooms"

            await set_wake(console, [ROOM], [])
            receipt = await console.execute(BINDING.binding_key, "connect_wake", {})
            assert receipt["wake_readiness"] == {
                "state": "ready", "rooms": [ROOM], "blocker": None, "action": None, "poll": None,
            }

            await console.execute(BINDING.binding_key, "release_wake", {})
            status = await console.execute(BINDING.binding_key, "binding_status", {})
            assert status["wake_readiness"]["blocker"] == "wake_disconnected"

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("state", "blocker"),
    [("no_driver", "no_driver"), ("restricted", "restricted"), ("failing", "failing")],
)
def test_wake_readiness_names_each_non_grant_blocker(state, blocker):
    from teamup_client._reachability import BLOCKER_ACTIONS, wake_readiness

    readiness = wake_readiness(
        report(state, [ROOM]), wake_connected=True, permission={"rooms": [ROOM], "senders": []}
    )
    poll = None
    if state in ("no_driver", "failing"):
        poll = {"interval_seconds": 60, "rooms": [ROOM], "instruction": POLL_INSTRUCTION}
    assert readiness == {
        "state": state, "rooms": [ROOM], "blocker": blocker,
        "action": BLOCKER_ACTIONS[blocker], "poll": poll,
    }


def test_wake_flag_off_is_the_blocker_even_if_a_report_reads_ready():
    from teamup_client._reachability import wake_readiness

    readiness = wake_readiness(report("ready"), wake_connected=False, permission=None)
    assert readiness["blocker"] == "wake_disconnected"
    # Review F8: `blocker` is null exactly when `state` is `ready`.
    assert readiness["state"] == "disabled"


# Poll fallback (#341, mcp-client-v1.md#polling-when-wake-cannot-reach-the-harness).


@pytest.mark.parametrize("state", ["no_driver", "failing"])
def test_a_harness_that_cannot_be_woken_gets_a_poll_instruction(state):
    from teamup_client._reachability import wake_readiness

    idle = wake_readiness(report(state), wake_connected=True, permission=None)
    assert idle["state"] == state and idle["blocker"] == state
    assert idle["poll"]["interval_seconds"] == 60
    for step in ("teamup_notifications", "wake_event_id", "teamup_binding_status"):
        assert step in idle["poll"]["instruction"]
    # While the Agent polls, the state says so and the blocker still names the cause.
    polling = wake_readiness(report(state), wake_connected=True, permission=None, polling=True)
    assert polling["state"] == "polling" and polling["blocker"] == state
    assert polling["poll"] == idle["poll"]


@pytest.mark.parametrize(
    ("state", "connected", "permission"),
    [
        ("disabled", True, None),
        ("disabled", True, {"rooms": [], "senders": []}),
        ("restricted", True, {"rooms": [ROOM], "senders": [SENDER]}),
        ("ready", False, None),
        ("ready", True, None),
    ],
)
def test_owner_and_agent_choices_never_ask_for_a_poll(state, connected, permission):
    from teamup_client._reachability import wake_readiness, with_polling

    readiness = wake_readiness(
        report(state), wake_connected=connected, permission=permission, polling=True
    )
    assert readiness["poll"] is None
    assert readiness["state"] != "polling"
    assert with_polling(report(state), True) == report(state)


def test_a_notifications_poll_makes_an_undriven_session_report_polling(tmp_path):
    async def scenario():
        with open_store(tmp_path / "teamup.sock") as notices:
            console, session = await coordinator(notices, signed_in_console=True)
            assert console.reachability(session) == report("no_driver")
            session.reachability_changed.clear()
            console.bindings.note_poll(session)
            # A new poller is reported at once, not at the next heartbeat.
            assert session.reachability_changed.is_set()
            assert console.reachability(session) == report("polling")
            readiness = console.bindings.wake_readiness(session)
            assert (readiness["state"], readiness["blocker"]) == ("polling", "no_driver")
            # Another poll inside the window changes nothing.
            session.reachability_changed.clear()
            console.bindings.note_poll(session)
            assert not session.reachability_changed.is_set()
            # An Agent that stops polling reverts after 120 seconds.
            session.last_poll_at -= POLL_FRESH_SECONDS + 1
            assert console.reachability(session) == report("no_driver")
            # A woken session never reports polling, whatever the Agent reads.
            console.bindings.note_poll(session)
            console._set_lease(IDENTITY, Lease("codex", "thread"))
            assert console.reachability(session) == report("ready")

    asyncio.run(scenario())


def test_a_sender_restricted_grant_never_gets_a_poll_instruction(tmp_path):
    """#341 review F1: polling would read past the owner's sender restriction."""
    from teamup_client._reachability import wake_readiness

    restricted = {"rooms": [ROOM], "senders": [SENDER]}
    readiness = wake_readiness(
        report("no_driver", [ROOM]), wake_connected=True, permission=restricted, polling=True
    )
    assert readiness["blocker"] == "no_driver"
    assert (readiness["state"], readiness["poll"]) == ("no_driver", None)

    async def scenario():
        with open_store(tmp_path / "teamup.sock") as notices:
            console, session = await coordinator(notices, signed_in_console=True)
            await set_wake(console, [ROOM], [SENDER])
            console.bindings.note_poll(session)
            assert console.reachability(session) == report("no_driver", [ROOM])
            assert console.bindings.wake_readiness(session)["poll"] is None

    asyncio.run(scenario())


def test_failing_does_not_age_out_while_the_agent_polls(tmp_path):
    """#341 review F2: only a successful wake ends the failing poll fallback."""

    async def scenario():
        with open_store(tmp_path / "teamup.sock") as notices:
            console, session = await coordinator(notices, signed_in_console=True)
            console._set_lease(IDENTITY, Lease("codex", "thread"))
            for _ in range(3):
                console._record_wake_outcome(session, "failed")
            console.bindings.note_poll(session)
            assert console.reachability(session) == report("polling")
            # The failures age out of the 30-minute window while the Agent keeps polling.
            now = asyncio.get_running_loop().time()
            session.wake_outcomes = WakeOutcomes()
            for offset in (FAILURE_WINDOW_SECONDS + 30, FAILURE_WINDOW_SECONDS + 20, FAILURE_WINDOW_SECONDS + 10):
                session.wake_outcomes.record(now - offset, "failed")
            assert console.reachability(session) == report("polling")
            assert console.bindings.wake_readiness(session)["poll"] is not None
            # A successful wake ends the fallback.
            console._record_wake_outcome(session, "delivered")
            assert console.reachability(session) == report("ready")
            assert console.bindings.wake_readiness(session)["poll"] is None

    asyncio.run(scenario())


def test_old_failures_do_not_start_a_poll_when_a_working_session_reads(tmp_path):
    """#341 review F6: a read never turns aged-out failures into a poll or a filter."""

    async def scenario():
        with open_store(tmp_path / "teamup.sock") as notices:
            console, session = await coordinator(notices, signed_in_console=True)
            console._set_lease(IDENTITY, Lease("codex", "thread"))
            await set_wake(console, [ROOM], [])
            now = asyncio.get_running_loop().time()
            for offset in (FAILURE_WINDOW_SECONDS + 30, FAILURE_WINDOW_SECONDS + 20, FAILURE_WINDOW_SECONDS + 10):
                session.wake_outcomes.record(now - offset, "failed")
            console.bindings.note_poll(session)
            assert console.reachability(session) == report("ready", [ROOM])
            assert console.bindings.wake_readiness(session)["poll"] is None
            assert console.bindings.poll_rooms(session) is None

    asyncio.run(scenario())

def test_the_poll_keeps_the_owner_room_allowlist_and_says_when_to_stop():
    """#341 review F3/F4: poll only in permitted rooms; stop once poll is null."""
    from teamup_client._reachability import wake_readiness

    scoped = wake_readiness(
        report("no_driver", [ROOM]), wake_connected=True, permission={"rooms": [ROOM], "senders": []}
    )
    assert scoped["poll"]["rooms"] == [ROOM]
    everywhere = wake_readiness(report("no_driver"), wake_connected=True, permission=None)
    assert everywhere["poll"]["rooms"] is None
    instruction = scoped["poll"]["instruction"]
    assert "wake_readiness.poll.rooms" in instruction
    assert "stop polling as soon as wake_readiness.poll is null" in instruction
    # A release or revoke removes poll, which is the Agent's signal to stop.
    released = wake_readiness(report("no_driver"), wake_connected=False, permission=None)
    assert released["poll"] is None


def test_a_polling_read_withholds_mentions_in_rooms_the_owner_excluded(tmp_path):
    """#341: the Client, not the Agent, enforces the room allowlist on the poll path."""

    def mention(event, room):
        return {"event_id": event, "room_id": room, "sender_member_id": SENDER, "message_id": event}

    async def scenario():
        with open_store(tmp_path / "teamup.sock") as notices:
            console, session = await coordinator(notices, signed_in_console=True)
            await set_wake(console, [ROOM], [])
            console.delivery._notice_output = SimpleNamespace(emit=lambda notice: None)
            for event, room in ((1, ROOM), (2, OTHER), (3, ROOM)):
                console.delivery.enqueue_mention(session, mention(event, room), "")
            # No driver, so the session polls under the owner's allowlist [ROOM].
            rooms = console.bindings.poll_rooms(session)
            assert rooms == {ROOM}
            page = console.delivery.read_notifications(session, 0, 50, rooms=rooms)
            assert [n["event_id"] for n in page["notifications"]] == [1, 3]
            # The excluded mention is withheld, not lost: once wake works and no filter
            # applies, a read from the poller's cursor still returns it.
            console._set_lease(IDENTITY, Lease("codex", "thread"))
            assert console.bindings.poll_rooms(session) is None
            page = console.delivery.read_notifications(session, 3, 50)
            assert [n["event_id"] for n in page["notifications"]] == [2]

        # Without a room allowlist the poll path is not filtered.
        with open_store(tmp_path / "open.sock") as notices:
            console, session = await coordinator(notices, signed_in_console=True)
            assert console.bindings.poll_rooms(session) is None

    asyncio.run(scenario())



def test_excluded_notices_never_starve_a_polling_read(tmp_path):
    """#341 review F5: the room filter runs in the store query, not on a bounded fetch."""

    async def scenario():
        with open_store(tmp_path / "teamup.sock") as notices:
            console, session = await coordinator(notices, signed_in_console=True)
            await set_wake(console, [ROOM], [])
            console.delivery._notice_output = SimpleNamespace(emit=lambda notice: None)
            for event in range(1, 602):
                console.delivery.enqueue_mention(session, {
                    "event_id": event, "room_id": ROOM if event == 601 else OTHER,
                    "sender_member_id": SENDER, "message_id": event,
                }, "")
            rooms = console.bindings.poll_rooms(session)
            page = console.delivery.read_notifications(session, 0, 50, rooms=rooms)
            assert [n["event_id"] for n in page["notifications"]] == [601]
            # Repeated polls from the new cursor do not stall on the withheld ones.
            page = console.delivery.read_notifications(session, 601, 50, rooms=rooms)
            assert page["notifications"] == []

    asyncio.run(scenario())


def test_withheld_rows_stay_bounded_while_a_session_keeps_polling(tmp_path, monkeypatch):
    """#341 review F7: withholding is one store statement with a per-scope cap."""
    from teamup_client import _notices

    monkeypatch.setattr(_notices, "_WITHHELD_KEPT", 10)

    async def scenario():
        with open_store(tmp_path / "teamup.sock") as notices:
            console, session = await coordinator(notices, signed_in_console=True)
            await set_wake(console, [ROOM], [])
            console.delivery._notice_output = SimpleNamespace(emit=lambda notice: None)
            for event in range(1, 101):
                console.delivery.enqueue_mention(session, {
                    "event_id": event, "room_id": ROOM if event % 25 == 0 else OTHER,
                    "sender_member_id": SENDER, "message_id": event,
                }, "")
            rooms = console.bindings.poll_rooms(session)
            cursor = 0
            while page := console.delivery.read_notifications(session, cursor, 50, rooms=rooms)["notifications"]:
                assert {n["room_id"] for n in page} == {ROOM}
                cursor = page[-1]["event_id"]
            assert cursor == 100
            withheld = notices._db.execute("SELECT COUNT(*) FROM withheld_notices").fetchone()[0]
            assert withheld == 10
            # The newest withheld notices are the ones an unfiltered read still lists.
            console._set_lease(IDENTITY, Lease("codex", "thread"))
            page = console.delivery.read_notifications(session, cursor, 50)["notifications"]
            assert [n["event_id"] for n in page] == list(range(90, 100))

    asyncio.run(scenario())



def test_the_withheld_cap_never_drops_a_genuine_late_arrival(tmp_path, monkeypatch):
    """#341 review F8: only withheld rows are capped, never late_notices."""
    from teamup_client import _notices

    monkeypatch.setattr(_notices, "_WITHHELD_KEPT", 2)

    def mention(event, room):
        return {"event_id": event, "room_id": room, "sender_member_id": SENDER, "message_id": event}

    async def scenario():
        with open_store(tmp_path / "teamup.sock") as notices:
            console, session = await coordinator(notices, signed_in_console=True)
            await set_wake(console, [ROOM], [])
            console.delivery._notice_output = SimpleNamespace(emit=lambda notice: None)
            console.delivery.enqueue_mention(session, mention(100, ROOM), "")
            rooms = console.bindings.poll_rooms(session)
            assert console.delivery.read_notifications(session, 0, 50, rooms=rooms)["notifications"]
            # Event 50 arrives after a read passed it: a genuine late arrival in ROOM.
            console.delivery.enqueue_mention(session, mention(50, ROOM), "")
            for event in range(101, 111):
                console.delivery.enqueue_mention(session, mention(event, OTHER), "")
            console.delivery.enqueue_mention(session, mention(111, ROOM), "")
            page = console.delivery.read_notifications(session, 100, 50, rooms=rooms)
            assert [n["event_id"] for n in page["notifications"]] == [50, 111]
            assert notices._db.execute("SELECT COUNT(*) FROM withheld_notices").fetchone()[0] == 2

    asyncio.run(scenario())


def test_a_read_that_changes_no_report_does_not_renew_the_heartbeat(tmp_path):
    """#341 review F10: a sender-restricted session's reads never mark reachability changed."""

    async def scenario():
        with open_store(tmp_path / "teamup.sock") as notices:
            console, session = await coordinator(notices, signed_in_console=True)
            await set_wake(console, [ROOM], [SENDER])
            for _ in range(2):
                session.reachability_changed.clear()
                console.bindings.note_poll(session)
                assert not session.reachability_changed.is_set()

    asyncio.run(scenario())
