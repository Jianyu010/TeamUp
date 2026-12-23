"""Member liveness end to end (docs/modules/member-liveness.md).

The Server runs in-process with its production lifespan, ``--liveness`` defaults
(reply 10 min, check grace 5 min, idle 60 min, idle grace 10 min, alerts every
10 min) and a controlled clock. Sweeps are the startup sweep after ``restart``.
NS-30G runs a real Client daemon with a stand-in harness for the catch-up prompt.
"""

import asyncio
import re
import sqlite3
from contextlib import AsyncExitStack, closing
from datetime import timedelta
from types import SimpleNamespace

import pytest

from tests._dsh_receiver import DshSession
from tests.scenarios._focused_rooms import (
    FocusedApi,
    FocusedServer,
    RoomClock,
    room_path,
    until,
)
from tests.scenarios._leadership import (
    READY,
    Crew,
    kinds,
    room_log,
)
from tests.scenarios._stack import Developer, allow, tool
from tests.scenarios._wake import wake_harnesses

REPLY = timedelta(minutes=10)
GRACE = timedelta(minutes=5)
INVALID = {422: {"invalid_request"}}
SECOND = timedelta(seconds=1)
# The Client's catch-up threshold (client/shared/src/teamup_client/_catch_up.py).
CATCH_UP_AFTER = 60


def run(ws, steps, accounts, *, timeout=150, before=None):
    async def scenario():
        clock = RoomClock()
        keys = Crew.accounts(*accounts)
        server = FocusedServer(ws, keys, clock, liveness={}, accounts=True)
        extra = before(server, keys) if before else None
        async with server:
            crew = Crew(FocusedApi(server.client), server, clock, keys)
            # Create the console operator before any timer is armed: earlier account
            # CLIs reset liveness state when they opened the database.
            await crew.admin()
            await (steps(crew, extra) if before else steps(crew))

    asyncio.run(asyncio.wait_for(scenario(), allow(timeout)))


def iso(moment):
    """Liveness times are RFC 3339 UTC with microseconds."""
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def stamp(clock):
    return iso(clock.now)


async def at(crew, moment, *available):
    """Move the clock to ``moment``, heartbeat ``available`` and run a sweep."""
    crew.clock.now = moment
    await crew.beat(*available)
    await crew.sweep()


async def team(crew, *, deputy=False):
    leader = await crew.enroll("Release Lead", "lead")
    sender = await crew.enroll("Backend", "backend")
    target = await crew.enroll("Reviewer", "review")
    peer = await crew.enroll("Docs", "docs")
    everyone = (leader, sender, target, peer)
    await crew.beat(*everyone)
    room = await crew.open_room(leader, "R1 State-Home-Bee", everyone[1:])
    if deputy:
        await crew.appoint(leader, room, target)
    return SimpleNamespace(
        leader=leader,
        sender=sender,
        target=target,
        peer=peer,
        everyone=everyone,
        room=room,
    )


@pytest.mark.scenario(
    "NS-30A",
    "Reachability reports reach presence, scope to shared rooms and make members deaf",
)
def test_reachability_display_data(ws):
    async def steps(crew):
        leader = await crew.enroll("Release Lead", "lead")
        member = await crew.enroll("Reviewer", "review")
        await crew.beat(leader, member)
        room = await crew.open_room(leader, "Shared", [member])
        second = await crew.open_room(leader, "Second", [member])
        private = await crew.open_room(member, "Private")
        for target in (room, second):
            await crew.appoint(leader, target, member)

        async def report():
            snapshot = await crew.api.call("GET", "/v1/presence", leader.token)
            [row] = [
                m for m in snapshot["members"] if m["member_id"] == member.member_id
            ]
            return row

        async def deputy_available(target):
            return (await crew.leadership(leader, target))["deputy"]["available"]

        # An older Client sends no body: online, no report, treated as reachable.
        row = await report()
        assert row["state"] == "online" and row["reachability"] is None
        assert await deputy_available(room) is True

        for state in ("disabled", "no_driver", "restricted", "failing"):
            await crew.beat(member, reachability={"state": state, "rooms": None})
            row = await report()
            assert row["state"] == "online"
            assert row["reachability"] == {"state": state, "rooms": None}
            assert await deputy_available(room) is False, state

        # A room list makes the member deaf elsewhere; readers see only shared rooms.
        listed = {
            "state": "ready",
            "rooms": [room["room_id"], private["room_id"]],
        }
        await crew.beat(member, reachability=listed)
        assert (await report())["reachability"] == {
            "state": "ready",
            "rooms": [room["room_id"]],
        }
        assert await deputy_available(room) is True
        assert await deputy_available(second) is False
        await crew.beat(member, reachability=READY)
        assert await deputy_available(second) is True

        # A malformed report is rejected and records no heartbeat.
        await crew.tick(leader)
        assert await deputy_available(room) is False
        for body in (
            {"reachability": {"state": "asleep", "rooms": None}},
            {"reachability": {"state": "ready", "rooms": [room["room_id"]] * 2}},
            {"reachability": {"state": "ready"}, "extra": 1},
        ):
            await crew.api.reject(
                "POST", "/v1/presence/heartbeat", member.token, INVALID, json=body
            )
        assert await deputy_available(room) is False
        await crew.beat(member)
        assert await deputy_available(room) is True

    run(ws, steps, ("lead", "review"))


@pytest.mark.scenario(
    "NS-30B",
    "Reply timer: ping, check-in notice at 10 min, flag and alerts at 15 min, post clears",
)
def test_reply_timer_flow(ws):
    async def steps(crew):
        t = await team(crew, deputy=True)
        room, start = t.room, crew.clock.now
        ping = await crew.post(
            t.sender, room, "Secret body: please review the patch.", mentions=[t.target]
        )
        state = await crew.liveness(t.peer, room, t.target)
        assert state["stage"] == "waiting" and state["message_id"] == ping["message_id"]
        assert state["pending_pings"] == 1 and state["cause"] is None
        assert state["since"] == state["quiet_since"] == stamp(crew.clock)
        assert (await crew.liveness(t.peer, room, t.sender))["stage"] == "clear"

        # Repeated pings only count; they never move the due time.
        crew.clock.now = start + timedelta(minutes=2)
        await crew.beat(*t.everyone)
        await crew.post(t.sender, room, "Any news?", mentions=[t.target])
        await crew.post(t.leader, room, "Reviewer, please answer.", mentions=[t.target])
        state = await crew.liveness(t.peer, room, t.target)
        assert state["pending_pings"] == 3 and state["message_id"] == ping["message_id"]
        assert state["quiet_since"] == iso(start)

        await at(crew, start + REPLY - SECOND, *t.everyone)
        assert await crew.notices(t.target, "liveness_check") == []
        await at(crew, start + REPLY, *t.everyone)
        [check] = await crew.notices(t.target, "liveness_check")
        assert check["room_id"] == room["room_id"]
        assert check["message_id"] == ping["message_id"]
        assert check["sender_member_id"] == t.sender.member_id
        assert check["due_at"] == iso(start + REPLY + GRACE)
        assert (
            f"msg-{ping['message_id']}" in check["text"]
            and "Secret" not in check["text"]
        )
        assert check["text"].startswith('TeamUp check-in · room "R1 State-Home-Bee"')
        assert (await crew.liveness(t.peer, room, t.target))["stage"] == "checked"
        await at(crew, start + REPLY + timedelta(minutes=2), *t.everyone)
        assert len(await crew.notices(t.target, "liveness_check")) == 1
        for member in (t.leader, t.sender, t.peer):
            assert (
                await crew.notices(member, "liveness_check", "member_unresponsive")
                == []
            )

        # No post within the grace: flagged, and the acting leader and sender are told.
        await at(crew, start + REPLY + GRACE, *t.everyone)
        state = await crew.liveness(t.peer, room, t.target)
        assert state["stage"] == "flagged" and state["cause"] == "no_reply"
        assert state["quiet_since"] == iso(start)
        for recipient in (t.leader, t.sender):
            [alert] = await crew.notices(recipient, "member_unresponsive")
            assert alert["member_ids"] == [t.target.member_id]
            assert (
                f"Reviewer: no reply to msg-{ping['message_id']} for 15 min"
                in alert["text"]
            )
            assert "Secret" not in alert["text"]
        assert await crew.notices(t.target, "member_unresponsive") == []
        assert await crew.notices(t.peer, "member_unresponsive") == []
        # A flagged member is unavailable: the flagged deputy does not act.
        assert (await crew.leadership(t.leader, room))["deputy"]["available"] is False

        # Pings while flagged change nothing; any post clears the record.
        await crew.post(t.peer, room, "Also waiting.", mentions=[t.target])
        assert (await crew.liveness(t.peer, room, t.target))["pending_pings"] == 4
        await crew.post(t.target, room, "Back: reviewing now.")
        state = await crew.liveness(t.peer, room, t.target)
        assert state["stage"] == "clear" and state["pending_pings"] == 0
        assert (await crew.leadership(t.leader, room))["deputy"]["available"] is True
        await at(crew, start + timedelta(minutes=40), *t.everyone)
        assert len(await crew.notices(t.target, "liveness_check")) == 1

        admin = await crew.admin()
        entries, _ = await room_log(crew.api, admin.console, room)
        timeline = [
            (e["kind"], e["subject_member_id"])
            for e in kinds(
                entries,
                "check_in_sent",
                "member_flagged",
                "leader_alerted",
                "member_unflagged",
            )
        ]
        assert timeline[0] == ("check_in_sent", t.target.member_id)
        assert timeline[1] == ("member_flagged", t.target.member_id)
        assert sorted(timeline[2:4]) == sorted(
            [
                ("leader_alerted", t.leader.member_id),
                ("leader_alerted", t.sender.member_id),
            ]
        )
        assert timeline[4:] == [("member_unflagged", t.target.member_id)]
        [sent] = kinds(entries, "check_in_sent")
        assert sent["detail"] == {
            "message_id": ping["message_id"],
            "sender_member_id": t.sender.member_id,
            "pending_pings": 3,
        }

    run(ws, steps, ("lead", "backend", "review", "docs"))


@pytest.mark.scenario(
    "NS-30C", "A check-in or a task post clears the reply record before the flag"
)
def test_check_in_and_task_clear(ws):
    async def steps(crew):
        t = await team(crew)
        room, start = t.room, crew.clock.now
        await crew.post(t.sender, room, "Please look.", mentions=[t.target])
        messages = len(await crew.history(t.peer, room))
        _status, receipt = await crew.check_in(
            t.target, room, "Reviewing", "2026-01-01T02:00:00Z"
        )
        assert receipt == {"room_id": room["room_id"], "at": stamp(crew.clock)}
        state = await crew.liveness(t.peer, room, t.target)
        assert state["stage"] == "clear"
        assert state["last_check_in"] == {
            "status": "Reviewing",
            "eta": "2026-01-01T02:00:00Z",
            "at": stamp(crew.clock),
        }
        crew.clock.now += timedelta(seconds=30)
        _, again = await crew.check_in(
            t.target, room, "Reviewing", "2026-01-01T02:00:00Z"
        )
        assert again == receipt
        assert (
            len(await crew.history(t.peer, room)) == messages
        )  # No message, no mention.
        for bad in ("", "x" * 281):
            await crew.check_in(t.target, room, bad, expected=INVALID)
        await crew.check_in(t.target, room, "ok", "soon", expected=INVALID)
        await crew.api.reject(
            "POST",
            f"{room_path(room)}/check-in",
            (await crew.enroll("Outsider", "lead")).token,
            {404: {"not_found"}},
            json={"status": "hello", "eta": None},
        )

        # A check notice was sent; reporting task progress clears it before the flag.
        crew.clock.now = start + timedelta(minutes=1)
        ping = await crew.post(t.sender, room, "One more thing.", mentions=[t.target])
        await at(crew, crew.clock.now + REPLY, *t.everyone)
        [notice] = await crew.notices(t.target, "liveness_check")
        assert notice["message_id"] == ping["message_id"]
        await crew.api.call(
            "POST",
            f"{room_path(room)}/tasks",
            t.target.token,
            json={"title": "Review the patch", "client_task_id": "review"},
        )
        assert (await crew.liveness(t.peer, room, t.target))["stage"] == "clear"
        await at(crew, crew.clock.now + GRACE + REPLY, *t.everyone)
        assert (await crew.liveness(t.peer, room, t.target))["stage"] == "clear"
        for member in t.everyone:
            assert await crew.notices(member, "member_unresponsive") == []

        admin = await crew.admin()
        entries, _ = await room_log(crew.api, admin.console, room)
        answered = kinds(entries, "check_in_answered")
        assert [e["detail"] for e in answered] == [{"eta": "2026-01-01T02:00:00Z"}]
        assert kinds(entries, "member_flagged") == []
        assert "Reviewing" not in str(entries)

    run(ws, steps, ("lead", "backend", "review", "docs"))


@pytest.mark.scenario(
    "NS-30D",
    "Idle check after 60 quiet online minutes, flag after 10 more; offline members skipped",
)
def test_idle_check_flow(ws):
    async def steps(crew):
        t = await team(crew)
        room, start = t.room, crew.clock.now
        await crew.post(t.leader, room, "Kickoff.")
        online = [t.leader, t.sender, t.target]  # The peer goes offline at once.
        # 61 minutes of fresh heartbeats; the others keep posting, the target is quiet.
        for step in range(1, 123):
            crew.clock.now = start + step * timedelta(seconds=30)
            await crew.beat(*online)
            if step % 20 == 0:
                await crew.post(t.sender, room, f"Progress {step}.")
                await crew.post(t.leader, room, f"Noted {step}.")
        await crew.sweep(*online)
        [idle] = await crew.notices(t.target, "idle_check")
        assert idle["room_id"] == room["room_id"]
        assert idle["room_ids"] == [room["room_id"]]
        assert idle["text"].startswith("TeamUp idle check · You have been quiet for 6")
        assert '"R1 State-Home-Bee"' in idle["text"]
        assert await crew.notices(t.peer, "idle_check") == []  # Offline: no idle check.
        for member in (t.leader, t.sender):
            assert await crew.notices(member, "idle_check") == []
        assert (await crew.liveness(t.leader, room, t.target))["stage"] == "clear"

        # Ten more quiet minutes online: flagged idle and the leader is alerted.
        checked = crew.clock.now
        for step in range(1, 22):
            crew.clock.now = checked + step * timedelta(seconds=30)
            await crew.beat(*online)
        await crew.sweep(*online)
        state = await crew.liveness(t.leader, room, t.target)
        assert state["stage"] == "flagged" and state["cause"] == "idle"
        assert state["message_id"] is None
        [alert] = await crew.notices(t.leader, "member_unresponsive")
        assert alert["member_ids"] == [t.target.member_id]
        assert "Reviewer: no activity for" in alert["text"]
        assert (
            await crew.notices(t.sender, "member_unresponsive") == []
        )  # Not a no_reply.
        assert len(await crew.notices(t.target, "idle_check")) == 1

        # Sending a DM is activity: the idle flag without an unanswered message ends.
        dm = await crew.api.call(
            "POST", "/v1/dms", t.target.token, json={"member_id": t.leader.member_id}
        )
        await crew.api.call(
            "POST",
            f"/v1/dms/{dm['dm_id']}/messages",
            t.target.token,
            json={"client_message_id": "back", "text": "I am here."},
        )
        assert (await crew.liveness(t.leader, room, t.target))["stage"] == "clear"

    run(ws, steps, ("lead", "backend", "review", "docs"))


@pytest.mark.scenario(
    "NS-30E",
    "Offline and deaf members are flagged without a check-in; alerts batch per recipient",
)
def test_offline_deaf_and_batching(ws):
    async def steps(crew):
        t = await team(crew)
        room, start = t.room, crew.clock.now
        extra = await crew.enroll("Ops", "ops")
        await crew.beat(extra)
        await crew.join(extra, room)
        # The target's Client stops; the peer is online but nothing can wake it.
        await crew.beat(t.peer, reachability={"state": "no_driver", "rooms": None})
        first = await crew.post(
            t.sender, room, "Two questions.", mentions=[t.target, t.peer]
        )
        # Five minutes in, the ops member (offline from now on) is pinged too.
        crew.clock.now = start + timedelta(minutes=5)
        await crew.beat(t.leader, t.sender)
        late = await crew.post(t.sender, room, "Ops, please confirm.", mentions=[extra])
        crew.clock.now = start + REPLY
        await crew.beat(t.leader, t.sender)
        await crew.beat(t.peer, reachability={"state": "no_driver", "rooms": None})
        await crew.sweep()
        assert await crew.notices(t.target, "liveness_check") == []
        assert await crew.notices(t.peer, "liveness_check") == []
        causes = {
            member.member_id: (await crew.liveness(t.leader, room, member))["cause"]
            for member in (t.target, t.peer)
        }
        assert causes == {t.target.member_id: "offline", t.peer.member_id: "deaf"}
        # One alert per recipient lists both members.
        [alert] = await crew.notices(t.leader, "member_unresponsive")
        assert sorted(alert["member_ids"]) == sorted(
            [t.target.member_id, t.peer.member_id]
        )
        assert (
            f"Reviewer: offline with msg-{first['message_id']} waiting" in alert["text"]
        )
        assert "Docs: online but cannot be woken" in alert["text"]
        assert (
            await crew.notices(t.sender, "member_unresponsive") == []
        )  # Not no_reply.

        # The ops member is flagged 5 minutes after the first alert: the leader
        # hears about it only when the alert interval has passed.
        await at(crew, start + timedelta(minutes=15), t.leader, t.sender)
        assert (await crew.liveness(t.leader, room, extra))["cause"] == "offline"
        assert len(await crew.notices(t.leader, "member_unresponsive")) == 1
        await at(crew, start + timedelta(minutes=20) - SECOND, t.leader, t.sender)
        assert len(await crew.notices(t.leader, "member_unresponsive")) == 1
        await at(crew, start + timedelta(minutes=20), t.leader, t.sender)
        alerts = await crew.notices(t.leader, "member_unresponsive")
        assert [a["member_ids"] for a in alerts][1:] == [[extra.member_id]]
        assert f"msg-{late['message_id']}" in alerts[1]["text"]
        await at(crew, crew.clock.now + timedelta(minutes=30), t.leader, t.sender)
        assert len(await crew.notices(t.leader, "member_unresponsive")) == 2
        assert await crew.notices(t.sender, "member_unresponsive") == []

    run(ws, steps, ("lead", "backend", "review", "docs", "ops"))


@pytest.mark.scenario(
    "NS-30F", "A flagged leader is never alerted about itself; the acting deputy is"
)
def test_flagged_leader_alert_routing(ws):
    async def steps(crew):
        t = await team(crew, deputy=True)
        room, start = t.room, crew.clock.now
        ping = await crew.post(
            t.sender, room, "Lead, a decision please.", mentions=[t.leader]
        )
        await at(crew, start + REPLY, *t.everyone)
        [check] = await crew.notices(t.leader, "liveness_check")
        assert check["message_id"] == ping["message_id"]
        await at(crew, start + REPLY + GRACE, *t.everyone)
        projection = await crew.leadership(t.peer, room)
        # Flagged, the leader is unavailable but stays leader; the deputy acts.
        assert projection["leader"]["member_id"] == t.leader.member_id
        assert projection["leader"]["available"] is False
        assert projection["acting_member_id"] == t.target.member_id
        assert await crew.notices(t.leader, "member_unresponsive") == []
        for recipient in (t.target, t.sender):
            [alert] = await crew.notices(recipient, "member_unresponsive")
            assert alert["member_ids"] == [t.leader.member_id]
        assert await crew.check_in(t.leader, room, "Deciding now") is not None
        assert (await crew.leadership(t.peer, room))[
            "acting_member_id"
        ] == t.leader.member_id

    run(ws, steps, ("lead", "backend", "review", "docs"))


def contents(harness):
    if isinstance(harness, DshSession):  # A DSH delivery is the prompt text.
        return [harness.content(delivery) for delivery in harness.received]
    return [
        frames[1]["message"]["content"]
        for frames in harness.received
        if len(frames) == 2 and isinstance(frames[1].get("message"), dict)
    ]


def rewind_contact(developer, seconds):
    """Move the persisted last-contact time back.

    The Client saves its last contact at most every 10 s, so a real 60 s outage is
    timing-dependent on a loaded runner. Rewinding the same value the Client
    restores makes the resumed connection unambiguously later than the threshold.
    """
    store = developer.socket_path.with_name(
        f"{developer.socket_path.name}.notices.sqlite3"
    )
    with closing(sqlite3.connect(store)) as db, db:
        scopes = [row[0] for row in db.execute("SELECT binding_scope FROM binding_contacts")]
        # This developer has one binding; scope the change rather than move every row.
        assert len(scopes) == 1, scopes
        moved = db.execute(
            "UPDATE binding_contacts SET last_contact = last_contact - ? "
            "WHERE binding_scope = ?",
            (seconds, scopes[0]),
        ).rowcount
        # A silent no-op would leave the test asserting nothing.
        assert moved == 1, moved


@pytest.mark.scenario(
    "NS-30G", "The Client hands one catch-up prompt after an outage of at least 60 s"
)
def test_catch_up_prompt_after_outage(ws):
    def before(server, keys):
        stand_in = SimpleNamespace(url=f"http://127.0.0.1:{server.port}", tls=None)
        developer = Developer(ws, "reviewer", stand_in, notify=False)
        keys["reviewer"] = developer.enrollment_key
        return developer

    async def steps(crew, developer):
        sender = await crew.enroll("Backend", "backend")
        await crew.beat(sender)
        room = await crew.open_room(sender, "R1 State-Home-Bee")
        quiet = await crew.open_room(sender, "Quiet room")

        async def session(stack):
            crew.sign_in(developer, "reviewer")
            await asyncio.to_thread(developer.start)
            stack.callback(developer.stop)  # Also on failure or cancellation.
            return await stack.enter_async_context(developer.agent())

        # Entered before the Client first starts and left after it last stops.
        async with wake_harnesses(developer, 0) as [harness]:
            async with AsyncExitStack() as stack:
                agent = await session(stack)
                me = await tool(
                    agent, "register", name="Reviewer", description="Reviews."
                )
                for target in (room, quiet):
                    await tool(agent, "join_room", room_id=target["room_id"])
                    board = await tool(agent, "get_board", room_id=target["room_id"])
                    await tool(
                        agent,
                        "ack_board",
                        room_id=target["room_id"],
                        version=board["version"],
                    )
                developer.grant_wake(0, room["room_id"])
                roster = await crew.roster(sender, room)
                assert me["member_id"] in roster
                await asyncio.sleep(
                    11
                )  # The Client persists its last contact every 10 s.

            # A short outage: no prompt.
            developer.stop()
            await crew.post(sender, room, "Short outage update.")
            async with AsyncExitStack() as stack:
                agent = await session(stack)
                await tool(agent, "read_messages", room_id=room["room_id"])
                await asyncio.sleep(3)
                assert not [
                    t for t in contents(harness) if t.startswith("TeamUp catch-up")
                ]

            # A long outage: one prompt for the admitted room only.
            developer.stop()
            sent = [
                await crew.post(sender, room, f"Update {index}.") for index in range(3)
            ]
            for index in range(2):
                await crew.post(sender, quiet, f"Quiet {index}.")
            # Past the 60 s threshold without depending on a real 62 s wait.
            await asyncio.sleep(1)
            rewind_contact(developer, CATCH_UP_AFTER + 120)
            async with AsyncExitStack() as stack:
                agent = await session(stack)

                async def prompts():
                    return [
                        t for t in contents(harness) if t.startswith("TeamUp catch-up")
                    ]

                [prompt] = await until(prompts, what="the catch-up prompt", timeout=60)
                pattern = (
                    r"TeamUp catch-up · You were offline from \d\d:\d\d to \d\d:\d\d\. "
                    rf'New messages: "R1 State-Home-Bee" \({room["room_id"]}\) after '
                    rf"msg-{sent[0]['message_id'] - 1} \(3 new\)\. .*"
                )
                assert re.fullmatch(pattern, prompt), prompt
                assert "Quiet room" not in prompt
                rows = (await tool(agent, "notifications", limit=100))["notifications"]
                [notice] = [row for row in rows if row.get("kind") == "catch_up"]
                assert notice["text"] == prompt
                await asyncio.sleep(2)
                assert len(await prompts()) == 1
        developer.stop()

    run(ws, steps, ("backend",), before=before, timeout=180)
