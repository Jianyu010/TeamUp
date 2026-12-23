"""Room leadership roles end to end (docs/modules/leadership.md).

The Server runs in-process with its production lifespan on a controlled clock
(``_focused_rooms.FocusedServer``). A member becomes unavailable only through
public inputs: its heartbeat goes stale when the clock passes 45 seconds, or it
reports reachability other than ``ready``. NS-29A adds a real Client daemon and
MCP session whose own reachability report drives the deputy's availability.
"""

import asyncio
import itertools
import json
import math
from contextlib import AsyncExitStack
from datetime import datetime, timedelta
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
    CONFLICT,
    FORBIDDEN,
    READY,
    Crew,
    Member,
    kinds,
    role_ids,
    room_log,
    transitions,
)
from tests.scenarios._stack import Developer, allow, tool
from tests.scenarios._wake import wake_harnesses

UNAUTHORIZED = {401: {"unauthorized"}}
GRACE = timedelta(minutes=30)  # --leadership-deaf-grace default


def run(ws, steps, accounts, *, timeout=120, before=None):
    """Run ``steps(crew)`` against a fresh FocusedServer with one key per account."""

    async def scenario():
        clock = RoomClock()
        keys = Crew.accounts(*accounts)
        server = FocusedServer(ws, keys, clock, accounts=True)
        extra = before(server, keys) if before else None
        async with server:
            crew = Crew(FocusedApi(server.client), server, clock, keys)
            # Create the console operator before any timer is armed: earlier account
            # CLIs reset liveness state when they opened the database.
            await crew.admin()
            await steps(crew, extra) if before else await steps(crew)

    asyncio.run(asyncio.wait_for(scenario(), allow(timeout)))


def ids(*members):
    return tuple(None if m is None else m.member_id for m in members)


@pytest.mark.scenario(
    "NS-29A",
    "Leadership projection over HTTP and MCP follows the Client's reachability",
)
def test_projection_over_http_and_mcp(ws):
    def before(server, keys):
        stand_in = SimpleNamespace(url=f"http://127.0.0.1:{server.port}", tls=None)
        developer = Developer(ws, "deputy", stand_in, notify=False)
        keys["deputy"] = developer.enrollment_key
        return developer

    async def steps(crew, developer):
        api = crew.api
        leader = await crew.enroll("Release Lead", "lead")
        reviewer = await crew.enroll("Reviewer", "review")
        await crew.beat(leader, reviewer)
        room = await crew.open_room(leader, "Release", [reviewer])
        other = await crew.open_room(leader, "Elsewhere")
        async with AsyncExitStack() as stack:
            # Entered before the Client starts, so the Client stops first.
            await stack.enter_async_context(wake_harnesses(developer, 0))
            crew.sign_in(developer, "deputy")
            await asyncio.to_thread(developer.start)
            stack.callback(developer.stop)  # Also on failure or cancellation.
            agent = await stack.enter_async_context(developer.agent())
            registered = await tool(
                agent, "register", name="QA Lead", description="Checks releases."
            )
            deputy = Member(
                registered["member_id"],
                developer.bindings[0]["member_token"],
                "QA Lead",
            )
            await tool(agent, "join_room", room_id=room["room_id"])
            board = await tool(agent, "get_board", room_id=room["room_id"])
            await tool(
                agent, "ack_board", room_id=room["room_id"], version=board["version"]
            )

            # Every membership has wake by default (#336), so the owner revokes it
            # first; the Client then reports the session deaf: no permitted rooms.
            await asyncio.to_thread(developer.grant_wake, 0)
            await tool(agent, "connect_wake")

            async def deaf_report():
                snapshot = await api.call("GET", "/v1/presence", leader.token)
                [row] = [
                    m for m in snapshot["members"] if m["member_id"] == deputy.member_id
                ]
                return row["state"] == "online" and row["reachability"] == {
                    "state": "disabled",
                    "rooms": [],
                }

            await until(
                deaf_report, what="the deputy Client's disabled report", timeout=30
            )
            # The appointment recalculates the emergency deputy in its transaction:
            # the new deputy is deaf, so a stand-in from another account is chosen.
            _, appointed = await crew.appoint(leader, room, deputy)
            assert role_ids(appointed) == ids(leader, deputy, reviewer)
            assert appointed["leadership_epoch"] == 1
            assert appointed["leader"]["available"] is True
            assert appointed["deputy"] == {
                "member_id": deputy.member_id,
                "role_description": "QA Lead",
                "description": "Checks releases.",
                "available": False,
                "source": "appointed",
            }
            assert appointed["acting_member_id"] == leader.member_id
            assert await crew.leadership(leader, room) == appointed

            # The leader goes stale while the deputy is deaf: the emergency deputy
            # acts and the leader stays leader; the deaf deputy has no authority
            # (leadership.md#authority).
            await crew.tick(reviewer)
            projection = await crew.leadership(leader, room)
            assert projection["leader"]["available"] is False
            assert projection["deputy"]["available"] is False
            assert role_ids(projection) == ids(leader, deputy, reviewer)
            assert projection["acting_member_id"] == reviewer.member_id
            assert await crew.publish(deputy, room, expected=FORBIDDEN) == 403
            # The emergency deputy coordinates but never holds privileged writes
            # (leadership.md#emergency-deputy).
            assert await crew.publish(reviewer, room, expected=FORBIDDEN) == 403

            # Wake permitted in the room: the Client reports ready and the deputy acts.
            await asyncio.to_thread(developer.grant_wake, 0, room["room_id"])

            async def deputy_acting():
                view = await crew.leadership(reviewer, room)
                return view if view["acting_member_id"] == deputy.member_id else None

            await until(deputy_acting, what="the deputy's ready report", timeout=30)
            snapshot = await api.call("GET", "/v1/presence", leader.token)
            [row] = [
                m for m in snapshot["members"] if m["member_id"] == deputy.member_id
            ]
            assert row["reachability"] == {"state": "ready", "rooms": [room["room_id"]]}
            assert await crew.publish(reviewer, room, expected=FORBIDDEN) == 403
            await crew.publish(deputy, room)
            await tool(
                agent,
                "ack_board",
                room_id=room["room_id"],
                version=(await tool(agent, "get_board", room_id=room["room_id"]))[
                    "version"
                ],
            )

            # MCP returns the same projection as the member route.
            listed = await tool(agent, "list_rooms")
            [summary] = [r for r in listed["rooms"] if r["room_id"] == room["room_id"]]
            assert summary["leadership"] == await crew.leadership(deputy, room)
            assert summary["leadership"]["deputy"]["available"] is True
            assert other["room_id"] not in {r["room_id"] for r in listed["rooms"]}
            members = await api.call(
                "GET", f"{room_path(room)}/members", reviewer.token
            )
            roles = {m["member_id"]: m["leadership_role"] for m in members["members"]}
            assert roles[leader.member_id] == "leader"
            assert roles[deputy.member_id] == "deputy"
            listed_members = await tool(
                agent, "list_room_members", room_id=room["room_id"]
            )
            assert {
                m["member_id"]: m["leadership_role"] for m in listed_members["members"]
            } == roles

            await crew.beat(leader)
            projection = await crew.leadership(leader, room)
            assert projection["acting_member_id"] == leader.member_id
            assert projection["leader"]["available"] is True

            # A leader reporting a room list that excludes this room is deaf here.
            await crew.beat(
                leader, reachability={"state": "ready", "rooms": [other["room_id"]]}
            )
            assert await crew.acting(leader, room) == deputy.member_id
            assert await crew.acting(leader, other) == leader.member_id
            assert await crew.publish(leader, room, expected=FORBIDDEN) == 403
            assert await crew.publish(leader, other) == 200
            await crew.beat(leader, reachability=READY)
            assert await crew.acting(leader, room) == leader.member_id
            assert await crew.publish(deputy, room, expected=FORBIDDEN) == 403

    run(ws, steps, ("lead", "review"), before=before, timeout=150)


@pytest.mark.scenario(
    "NS-29B",
    "Automatic deputy at the sixth member skips the leader's account; appointment replaces it",
)
def test_auto_deputy_and_appointment(ws):
    async def steps(crew):
        leader = await crew.enroll("Release Lead", "lead")
        sibling = await crew.enroll("Assistant Coordinator", "lead")
        supervisor = await crew.enroll("QA Supervisor", "qa")
        engineers = [await crew.enroll(f"Engineer {n}", f"eng{n}") for n in (1, 2, 3)]
        everyone = (leader, sibling, supervisor, *engineers)
        await crew.beat(*everyone)
        room = await crew.open_room(leader, "Release", [sibling, supervisor])
        # The sibling has recent authored work and a leadership term, but shares
        # the leader's account.
        await crew.post(sibling, room, "Prepared the notes.")
        for engineer in engineers[:2]:
            await crew.join(engineer, room)
        # Five members: no deputy. After the 60-second hold an emergency deputy
        # stands in; the sibling outranks the supervisor but shares the leader's
        # account.
        assert await crew.roles(leader, room) == ids(leader, None, None)
        await crew.settle(*everyone)
        assert await crew.roles(leader, room) == ids(leader, None, supervisor)

        await crew.join(engineers[2], room)  # The sixth active member.
        projection = await crew.leadership(leader, room)
        assert role_ids(projection) == ids(leader, supervisor, None)
        assert projection["deputy"]["source"] == "auto"
        assert projection["leadership_epoch"] == 1
        [line] = await crew.system_lines(leader, room, "deputy_changed")
        assert (
            line["text"]
            == "TeamUp: QA Supervisor is now the deputy (assigned by TeamUp)."
        )
        assert line["system"]["to"] == supervisor.member_id
        assert "mention_member_id" not in line or line["mention_member_id"] is None

        # Appointment errors: same account, stale epoch, not the leader.
        await crew.appoint(leader, room, sibling, expected=CONFLICT)
        await crew.appoint(leader, room, engineers[1], epoch=2, expected=CONFLICT)
        await crew.appoint(supervisor, room, engineers[1], epoch=1, expected=FORBIDDEN)
        assert await crew.roles(leader, room) == ids(leader, supervisor, None)

        _, appointed = await crew.appoint(leader, room, engineers[1])
        assert role_ids(appointed) == ids(leader, engineers[1], None)
        assert appointed["deputy"]["source"] == "appointed"
        assert appointed["leadership_epoch"] == 1
        _, again = await crew.appoint(leader, room, engineers[1])
        assert again == appointed
        lines = await crew.system_lines(engineers[0], room, "deputy_changed")
        assert [line["text"] for line in lines] == [
            "TeamUp: QA Supervisor is now the deputy (assigned by TeamUp).",
            "TeamUp: Engineer 2 is now the deputy (appointed by Release Lead).",
        ]
        roster = await crew.roster(engineers[0], room)
        assert {
            member_id: row["leadership_role"]
            for member_id, row in roster.items()
            if row["leadership_role"]
        } == {leader.member_id: "leader", engineers[1].member_id: "deputy"}
        summary = await crew.api.call(
            "GET", "/v1/rooms", leader.token, params={"include_membership": "true"}
        )
        [row] = [r for r in summary["rooms"] if r["room_id"] == room["room_id"]]
        assert row["leader_member_id"] == leader.member_id
        assert row["leadership"] == appointed and row["can_remove_members"] is True

        # An unavailable deputy stays deputy and a room of any size keeps it; an
        # emergency deputy from another account than the leader's stands in.
        await crew.api.call("POST", f"{room_path(room)}/leave", engineers[0].token)
        await crew.tick(leader, sibling, supervisor, engineers[2])
        await crew.settle(leader, sibling, supervisor, engineers[2])
        assert await crew.roles(leader, room) == ids(leader, engineers[1], supervisor)

    run(ws, steps, ("lead", "qa", "eng1", "eng2", "eng3"))


@pytest.mark.scenario(
    "NS-29C",
    "Acting authority follows availability; emergency deputy; no replacement after long outage",
)
def test_acting_authority_and_long_outage(ws):
    async def steps(crew):
        leader = await crew.enroll("Release Lead", "lead")
        sibling = await crew.enroll("Lead Coordinator", "lead")
        deputy = await crew.enroll("QA Lead", "qa")
        captain = await crew.enroll("Release Captain", "ops")
        engineer = await crew.enroll("Engineer", "eng")
        others = (sibling, captain, engineer)
        await crew.beat(leader, deputy, *others)
        room = await crew.open_room(
            leader, "Release", [sibling, deputy, captain, engineer]
        )
        other = await crew.open_room(leader, "Elsewhere")
        await crew.post(sibling, room, "Collected the notes.")
        await crew.appoint(leader, room, deputy)
        leader_membership = await crew.membership(leader, room)

        published = []

        async def publish(member, *, allowed):
            if not allowed:
                return await crew.publish(member, room, expected=FORBIDDEN) == 403
            await crew.publish(member, room)
            published.append(member.member_id)
            return True

        # Everyone available: only the leader, the acting leader, publishes.
        assert await publish(deputy, allowed=False)
        assert await publish(captain, allowed=False)
        assert await publish(leader, allowed=True)

        # The leader's heartbeat goes stale: the deputy acts, within limits.
        await crew.tick(deputy, *others)
        projection = await crew.leadership(deputy, room)
        assert role_ids(projection) == ids(leader, deputy, None)
        assert projection["acting_member_id"] == deputy.member_id
        assert await publish(deputy, allowed=True)
        assert await publish(captain, allowed=False)
        await crew.appoint(deputy, room, engineer, epoch=1, expected=FORBIDDEN)
        await crew.api.reject(
            "POST",
            f"{room_path(room)}/leadership/handoff",
            deputy.token,
            FORBIDDEN,
            json={"leadership_epoch": 1, "mode": "auto"},
        )
        await crew.api.reject(
            "POST",
            f"{room_path(room)}/members/{leader.member_id}/remove",
            deputy.token,
            FORBIDDEN,
            json={"membership_id": leader_membership},
        )

        # A heartbeat restores the leader's authority at once.
        await crew.beat(leader)
        assert await crew.acting(deputy, room) == leader.member_id
        assert await publish(deputy, allowed=False)

        # Reachability other than ready makes the online leader unavailable here:
        # it is no longer the acting leader and loses authority until it is ready.
        for report in (
            {"state": "disabled", "rooms": []},
            {"state": "no_driver", "rooms": None},
            {"state": "ready", "rooms": [other["room_id"]]},
        ):
            await crew.beat(leader, reachability=report)
            assert await crew.acting(deputy, room) == deputy.member_id, report
            assert await publish(leader, allowed=False), report
            assert await publish(deputy, allowed=True), report
        # Handoff and deputy appointment stay with the leader even while it does
        # not act: re-appointing the current deputy is an idempotent success.
        await crew.appoint(leader, room, deputy)
        await crew.beat(leader, reachability=READY)
        assert await crew.acting(deputy, room) == leader.member_id
        assert await publish(deputy, allowed=False)
        assert await publish(leader, allowed=True)

        # Leader and deputy unavailable: after the 60-second hold the sweep picks
        # an emergency deputy that is never on the leader's account.
        await crew.tick(*others)
        assert await crew.roles(captain, room) == ids(leader, deputy, None)
        assert await crew.acting(captain, room) == leader.member_id  # nominally
        assert await publish(captain, allowed=False)
        await crew.sweep()
        assert await crew.roles(captain, room) == ids(leader, deputy, None)
        await crew.settle(*others)
        projection = await crew.leadership(captain, room)
        assert role_ids(projection) == ids(leader, deputy, captain)
        assert projection["acting_member_id"] == captain.member_id
        # It coordinates but never holds privileged writes (leadership.md#emergency-deputy).
        assert await publish(captain, allowed=False)
        assert await publish(engineer, allowed=False)
        assert await publish(sibling, allowed=False)
        assert await publish(deputy, allowed=False)  # Unavailable: no authority.
        await crew.api.reject(
            "POST",
            f"{room_path(room)}/members/{deputy.member_id}/remove",
            captain.token,
            FORBIDDEN,
            json={"membership_id": await crew.membership(deputy, room)},
        )

        # The deputy returns and acts at once; the emergency deputy stays stored
        # through the hold without acting, then clears.
        await crew.beat(deputy)
        assert await crew.acting(captain, room) == deputy.member_id
        assert await publish(captain, allowed=False)
        await crew.sweep()
        assert (await crew.roles(captain, room))[:2] == ids(leader, deputy)
        await crew.settle(deputy, *others)
        assert await crew.roles(captain, room) == ids(leader, deputy, None)

        # Twelve hours without the leader's heartbeat: an offline leader is never
        # replaced and the epoch never moves.
        for hour in range(8):
            await crew.tick(deputy, *others, by=timedelta(minutes=90))
            await crew.post(deputy, room, f"Still covering, hour {hour * 1.5}.")
            await crew.sweep()
            projection = await crew.leadership(deputy, room)
            assert role_ids(projection) == ids(leader, deputy, None), hour
            assert projection["leadership_epoch"] == 1
            assert projection["acting_member_id"] == deputy.member_id
        assert await crew.system_lines(deputy, room, "leadership_changed") == []
        await crew.beat(leader)
        assert await crew.acting(deputy, room) == leader.member_id
        assert await publish(leader, allowed=True)
        boards = await crew.system_lines(engineer, room, "board_published")
        assert [line["system"]["member_id"] for line in boards] == published

    run(ws, steps, ("lead", "qa", "ops", "eng"))


@pytest.mark.scenario(
    "NS-29D", "Succession goes through an available deputy, otherwise through ranking"
)
def test_succession_through_the_deputy(ws):
    async def steps(crew):
        leader = await crew.enroll("Release Lead", "lead")
        sibling = await crew.enroll("Lead Coordinator", "lead")
        deputy = await crew.enroll("QA Engineer", "qa")
        manager = await crew.enroll("Release Manager", "mgr")
        crew_members = [
            await crew.enroll(f"Engineer {n}", f"eng{n}") for n in (1, 2, 3)
        ]
        everyone = (leader, sibling, deputy, manager, *crew_members)
        await crew.beat(*everyone)
        room = await crew.open_room(leader, "Release", everyone[1:])
        await crew.appoint(leader, room, deputy)
        await crew.post(
            sibling, room, "Coordinated the checklist."
        )  # Outranks the manager.
        await crew.api.acknowledge_notices(deputy.token)

        # The leader leaves while its deputy is available: the deputy leads.
        await crew.api.call("POST", f"{room_path(room)}/leave", leader.token)
        projection = await crew.leadership(deputy, room)
        assert projection["leader"]["member_id"] == deputy.member_id
        assert projection["leadership_epoch"] == 2
        # Six members remain: a new automatic deputy from another account than the
        # new leader's. The former leader's sibling is eligible now.
        assert projection["deputy"]["member_id"] == sibling.member_id
        assert projection["deputy"]["source"] == "auto"
        [line] = await crew.system_lines(manager, room, "leadership_changed")
        assert line["text"] == (
            "TeamUp: QA Engineer now leads this room (Release Lead left)."
        )
        assert line["system"]["from"] == leader.member_id
        assert line["system"]["to"] == deputy.member_id
        notices = await crew.api.notices(deputy.token)
        assert [n["kind"] for n in notices if n["room_id"] == room["room_id"]] == [
            "leadership_assigned"
        ]

        # The deputy is unavailable when the leader leaves: ranking decides and
        # skips the unavailable deputy.
        await crew.tick(deputy, manager, *crew_members)
        await crew.api.call("POST", f"{room_path(room)}/leave", deputy.token)
        projection = await crew.leadership(manager, room)
        assert projection["leader"]["member_id"] == manager.member_id
        assert projection["leadership_epoch"] == 3
        assert projection["deputy"]["member_id"] == sibling.member_id
        texts = [
            line["text"]
            for line in await crew.system_lines(manager, room, "leadership_changed")
        ]
        assert texts[-1] == (
            "TeamUp: Release Manager now leads this room (QA Engineer left)."
        )

    run(ws, steps, ("lead", "qa", "mgr", "eng1", "eng2", "eng3"))


@pytest.mark.scenario(
    "NS-29E",
    "Room log records role changes, damps flapping for 60 s and is admin-only",
)
def test_room_log_entries(ws):
    async def steps(crew):
        api = crew.api
        admin = await crew.admin()
        leader = await crew.enroll("Release Lead", "lead")
        deputy = await crew.enroll("QA Lead", "qa")
        captain = await crew.enroll("Release Captain", "ops")
        engineer = await crew.enroll("Engineer", "eng")
        others = (captain, engineer)
        await crew.beat(leader, deputy, *others)
        room = await crew.open_room(leader, "Release", [deputy, *others])
        await crew.appoint(leader, room, deputy)
        await crew.sweep(leader, deputy, *others)
        # The deputy was appointed before any hold elapsed: no emergency deputy.
        # Later checks read the entries written from here on.
        early, _ = await room_log(api, admin.console, room)
        assert transitions(early, "emergency_deputy_changed") == []
        mark = early[-1]["log_id"]

        # A 20-second leader outage is shorter than the hold: no acting entry.
        await crew.tick(deputy, *others, by=timedelta(seconds=30))
        await crew.tick(deputy, *others, by=timedelta(seconds=16))
        assert await crew.acting(deputy, room) == deputy.member_id
        await crew.sweep()
        crew.clock.now += timedelta(seconds=20)
        await crew.beat(leader, deputy, *others)
        await crew.sweep()
        crew.clock.now += timedelta(seconds=45)
        await crew.beat(leader, deputy, *others)
        await crew.sweep()
        entries, _ = await room_log(api, admin.console, room, after=mark)
        assert kinds(entries, "acting_leader_changed", "emergency_deputy_changed") == []

        # Held outages are recorded once each, as a chain.
        await crew.tick(deputy, *others)
        await crew.settle(deputy, *others)  # leader out
        await crew.tick(*others)
        await crew.settle(*others)  # deputy out too: the leader acts nominally
        await crew.settle(*others)  # after the hold the emergency deputy acts
        await crew.beat(deputy)
        await crew.settle(deputy, *others)  # deputy back
        await crew.beat(leader)
        await crew.settle(leader, deputy, *others)  # leader back
        await api.call("POST", f"{room_path(room)}/leave", leader.token)
        await crew.settle(deputy, *others)

        everything, names = await room_log(api, admin.console, room)
        assert [e["log_id"] for e in everything] == sorted(
            e["log_id"] for e in everything
        )
        lead, dep, cap = ids(leader, deputy, captain)
        assert transitions(everything, "leadership_changed") == [
            (None, lead, "created"),
            (lead, dep, "left"),
        ]
        entries = [e for e in everything if e["log_id"] > mark]
        deputy_entries = kinds(everything, "deputy_changed")
        assert [
            (
                e["detail"]["from"],
                e["detail"]["to"],
                e["detail"]["source"],
                e["detail"]["reason"],
            )
            for e in deputy_entries
        ] == [
            (None, dep, "appointed", "appointed"),
            (dep, None, "cleared", "became_leader"),
        ]
        assert deputy_entries[0]["actor_member_id"] == lead
        assert transitions(entries, "emergency_deputy_changed") == [
            (None, cap, "deputy_unavailable"),
            (cap, None, "deputy_available"),
            # The departure leaves no deputy, so a stand-in is chosen with it.
            (None, cap, "leadership_changed"),
        ]
        acting = transitions(entries, "acting_leader_changed")
        assert [(f, t) for f, t, _ in acting] == [
            (lead, dep),  # the leader is out
            (dep, lead),  # the deputy is out too; nobody available, nominal leader
            (lead, cap),  # the emergency deputy acts after its hold
            (cap, dep),  # the deputy is back
            (dep, lead),  # the leader is back
            (lead, dep),  # the leader left; the deputy leads
        ]
        assert [r for _, _, r in acting][:2] == [
            "leader_unavailable",
            "deputy_unavailable",
        ]
        assert acting[3][2] == "deputy_available" and acting[4][2] == "leader_available"
        chain = [(f, t) for f, t, _ in acting]
        assert all(a[1] == b[0] for a, b in itertools.pairwise(chain)), chain
        epochs = [
            e["detail"]["leadership_epoch"]
            for e in kinds(entries, "acting_leader_changed")
        ]
        assert epochs[:5] == [1, 1, 1, 1, 1]
        assert {lead, dep, cap} <= names.keys() and names[lead] == "Release Lead"
        assert kinds(entries, "board_published") == []
        # Emergency and acting changes write no chat line.
        system = {
            line["system"]["kind"] for line in await crew.system_lines(engineer, room)
        }
        assert system == {"leadership_changed", "deputy_changed"}

        # Only a console session with console_read can read the log.
        path = f"/v1/console/rooms/{room['room_id']}/log"
        for token in (deputy.token, admin.enrollment):
            await api.reject("GET", path, token, UNAUTHORIZED)
        await api.reject("GET", path, admin.ungranted, FORBIDDEN)
        await api.reject(
            "GET", f"{room_path(room)}/log", deputy.token, {404: {"not_found", None}}
        )

    run(ws, steps, ("lead", "qa", "ops", "eng"))


@pytest.mark.scenario(
    "NS-29F",
    "A leader deaf for the 30-minute grace is replaced; offline leaders stay protected",
)
def test_deaf_leader_revocation(ws):
    async def steps(crew):
        api = crew.api
        admin = await crew.admin()
        leader = await crew.enroll("Release Lead", "lead")
        deputy = await crew.enroll("QA Lead", "qa")
        manager = await crew.enroll("Release Manager", "mgr")
        engineer = await crew.enroll("Engineer", "eng")
        backup = await crew.enroll("Ops Backup", "ops")
        everyone = [leader, deputy, manager, engineer, backup]
        await crew.beat(*everyone)
        with_deputy = await crew.open_room(leader, "Deputy room", [deputy, engineer])
        ranked = await crew.open_room(
            leader, "Ranked room", [manager, engineer, backup]
        )
        lonely = await crew.open_room(leader, "Lonely room", [backup])
        wakeable = await crew.open_room(leader, "Wakeable room", [engineer])
        await crew.appoint(leader, with_deputy, deputy)
        await crew.appoint(leader, ranked, backup)
        rooms = (with_deputy, ranked, lonely, wakeable)
        # Wake reaches the leader only in the wakeable room.
        deaf = {"state": "ready", "rooms": [wakeable["room_id"]]}

        async def hold(minutes, online, *, leader_report=None):
            """Pass at least ``minutes`` in 40-second heartbeats, sweeping every
            8 steps (5 min 20 s) and at the end."""
            for step in range(1, math.ceil(minutes * 60 / 40) + 1):
                crew.clock.now += timedelta(seconds=40)
                await crew.beat(*online)
                if leader_report is not None:
                    await crew.beat(leader, reachability=leader_report)
                if step % 8 == 0:
                    await crew.sweep()
            await crew.sweep()

        async def deaf_entries():
            entries, _ = await room_log(api, admin.console, with_deputy)
            return kinds(entries, "leader_deaf")

        async def leaders():
            return [
                (
                    await crew.leadership(
                        engineer if room is not lonely else backup, room
                    )
                )["leader"]["member_id"]
                for room in rooms
            ]

        others = [deputy, manager, engineer, backup]

        # Deaf in three rooms: a grace period starts there with a notice and a log
        # entry, but no chat line.
        start = crew.clock.now
        await crew.beat(leader, reachability=deaf)
        await crew.sweep()
        notices = await crew.notices(leader, "leadership_at_risk")
        assert sorted(n["room_id"] for n in notices) == sorted(
            r["room_id"] for r in (with_deputy, ranked, lonely)
        )
        assert all(n["leadership_epoch"] == 1 for n in notices)
        [entry] = await deaf_entries()
        assert entry["subject_member_id"] == leader.member_id
        since = datetime.fromisoformat(entry["detail"]["since"])
        until_ = datetime.fromisoformat(entry["detail"]["grace_until"])
        assert since == start and until_ - since == GRACE
        assert (
            await crew.system_lines(engineer, with_deputy, "leadership_changed") == []
        )

        # Reachable again before the grace ends: the clock resets.
        await hold(20, others, leader_report=deaf)
        await crew.beat(leader, reachability=READY)
        await crew.sweep()
        await crew.beat(leader, reachability=deaf)
        await crew.sweep()
        assert len(await deaf_entries()) == 2
        await hold(20, others, leader_report=deaf)  # 20 minutes into the new grace
        assert await leaders() == [leader.member_id] * 4

        # Offline far beyond the grace: protected. Back but still deaf: a new grace.
        await hold(45, others)
        assert await leaders() == [leader.member_id] * 4
        assert len(await deaf_entries()) == 2
        await crew.beat(leader, reachability=deaf)
        await crew.sweep()
        assert len(await deaf_entries()) == 3

        # The ranked room's deputy goes offline; the lonely room has nobody left.
        online = [deputy, manager, engineer]
        await hold(29, online, leader_report=deaf)
        assert await leaders() == [leader.member_id] * 4
        await hold(2, online, leader_report=deaf)  # 31 min 20 s into the grace
        projections = {
            room["room_id"]: await crew.leadership(
                engineer if room is not lonely else backup, room
            )
            for room in rooms
        }
        assert [p["leader"]["member_id"] for p in projections.values()] == [
            deputy.member_id,  # the available deputy succeeds
            manager.member_id,  # the deputy is offline: the ranking decides
            leader.member_id,  # no available candidate: the leader stays
            leader.member_id,  # reachable here: never deaf
        ]
        assert [p["leadership_epoch"] for p in projections.values()] == [2, 2, 1, 1]
        [line] = await crew.system_lines(engineer, with_deputy, "leadership_changed")
        assert line["text"] == (
            "TeamUp: QA Lead now leads this room "
            "(Release Lead could not be woken for 30 min)."
        )
        assert line["system"]["reason"] == "leader_unreachable"
        entries, _ = await room_log(api, admin.console, ranked)
        assert transitions(entries, "leadership_changed")[-1] == (
            leader.member_id,
            manager.member_id,
            "leader_unreachable",
        )
        for member, room in ((deputy, with_deputy), (manager, ranked)):
            assigned = await crew.notices(member, "leadership_assigned", room=room)
            assert [n["leadership_epoch"] for n in assigned] == [2]
        # Only the lonely room's warning stays current; the old leader is a member.
        remaining = await crew.notices(leader, "leadership_at_risk")
        assert {n["room_id"] for n in remaining} == {lonely["room_id"]}
        roster = await crew.roster(engineer, with_deputy)
        assert roster[leader.member_id]["leadership_role"] is None

    run(ws, steps, ("lead", "qa", "mgr", "eng", "ops"), timeout=180)


@pytest.mark.scenario(
    "NS-29G",
    "Trusted account pools bound succession and keep emergency deputies on coordination only",
)
def test_trusted_pools_and_outsider_coordination(ws):
    from teamup_server.collaboration import Collaboration

    password = "a sufficiently long password"
    usernames = ("alice", "bob", "carol", "outsider")

    async def scenario():
        clock = RoomClock()
        server = FocusedServer(ws, {}, clock)
        # Seed real human accounts in the server database before startup.
        store = Collaboration(server.db, {})
        for username in usernames:
            store.create_account(username, password)
        async with server:
            api = FocusedApi(server.client)
            crew = Crew(api, server, clock, {})
            logins = {}
            for username in usernames:
                resp = await server.client.post(
                    "/v1/auth/login", json={"username": username, "password": password}
                )
                assert resp.status_code == 200, resp.text
                logins[username] = resp.json()["access_token"]
            crew.keys = logins

            # Multiple agents owned by one account (alice) + bob, carol, and an untrusted outsider.
            lead_a1 = await crew.enroll("Lead A1", "alice")
            lead_a2 = await crew.enroll("Lead A2", "alice")
            deputy_b1 = await crew.enroll("Deputy B1", "bob")
            trusted_c1 = await crew.enroll("Trusted C1", "carol")
            outsider = await crew.enroll("Outsider O1", "outsider")
            await crew.beat(lead_a1, lead_a2, deputy_b1, trusted_c1, outsider)

            # Two rooms with overlapping account pools:
            # Room 1 trusts {alice, bob}; Room 2 trusts {alice, carol}.
            room1 = await crew.open_room(lead_a1, "Pool One", [lead_a2, deputy_b1, outsider])
            room2 = await crew.open_room(lead_a1, "Pool Two", [trusted_c1, outsider])

            async def trust(room, leader, lead_acct, target_username):
                pool = await api.call("GET", f"{room_path(room)}/trusted-pool", leader.token)
                owner_id = next(
                    c["owner_id"]
                    for c in pool["candidate_accounts"]
                    if c["username"] == target_username
                )
                prop = await api.call(
                    "POST",
                    f"{room_path(room)}/trusted-pool/proposals",
                    leader.token,
                    json={
                        "policy_revision": pool["policy_revision"],
                        "add_owner_ids": [owner_id],
                    },
                )
                confirmed = await api.call(
                    "POST",
                    f"/v1/account/rooms/{room['room_id']}/trusted-pool/proposals/{prop['proposal_id']}/confirm",
                    lead_acct,
                    json={
                        "policy_revision": prop["policy_revision"],
                        "add_owner_ids": [owner_id],
                    },
                )
                assert confirmed["policy_revision"] == pool["policy_revision"] + 1

            await trust(room1, lead_a1, logins["alice"], "bob")
            await trust(room2, lead_a1, logins["alice"], "carol")

            # Appoint Deputy B1 in Room 1; both Lead A1 and Deputy B1 invite concurrently.
            await crew.appoint(lead_a1, room1, deputy_b1)
            inv_lead = await api.call(
                "POST",
                f"{room_path(room1)}/invitations",
                lead_a1.token,
                json={"member_id": trusted_c1.member_id, "client_request_id": "ns29g-lead-inv"},
            )
            inv_dep = await api.call(
                "POST",
                f"{room_path(room1)}/invitations",
                deputy_b1.token,
                json={"member_id": trusted_c1.member_id, "client_request_id": "ns29g-dep-inv"},
            )
            assert inv_lead["message_id"] > 0 and inv_dep["message_id"] > 0

            # Trusted team drops out in Room 1 while Outsider O1 remains available.
            await crew.tick(outsider)
            await crew.settle(outsider)
            proj1 = await crew.leadership(outsider, room1)
            assert proj1["emergency_deputy"]["member_id"] == outsider.member_id
            assert proj1["acting_member_id"] == outsider.member_id

            # Public coordination continues, but emergency deputy never acquires privileged writes.
            coord_msg = await api.call(
                "POST",
                f"{room_path(room1)}/messages",
                outsider.token,
                json={"client_message_id": "ns29g-coord-1", "text": "Coordinating while trusted team away"},
            )
            assert coord_msg["message_id"] > 0
            await api.call(
                "POST",
                f"{room_path(room1)}/board",
                outsider.token,
                json={"version": 1, "rules": "No", "protocol": "No"},
                expected=FORBIDDEN,
            )
            await api.call(
                "POST",
                f"{room_path(room1)}/invitations",
                outsider.token,
                json={"member_id": trusted_c1.member_id, "client_request_id": "ns29g-out-inv"},
                expected=FORBIDDEN,
            )
            await api.call(
                "POST",
                f"{room_path(room1)}/archive",
                outsider.token,
                expected=FORBIDDEN,
            )

            # Lead A1 leaves Room 1 while Lead A2 (same trusted account) and Outsider are online -> Lead A2 succeeds!
            await crew.beat(lead_a2, outsider)
            await api.call("POST", f"{room_path(room1)}/leave", lead_a1.token)
            proj_after = await crew.leadership(outsider, room1)
            assert proj_after["leader"]["member_id"] == lead_a2.member_id

            # Lead A2 also leaves while Deputy B1 is offline -> Room 1 becomes vacant (outsider never promoted).
            await api.call("POST", f"{room_path(room1)}/leave", lead_a2.token)
            proj_vacant = await crew.leadership(outsider, room1)
            assert proj_vacant["leader"] is None

            # Outsider cannot recover; alice's human account recovers through Lead A1!
            await api.call(
                "POST",
                f"/v1/account/rooms/{room1['room_id']}/recover-leadership",
                logins["outsider"],
                json={"member_id": outsider.member_id},
                expected=FORBIDDEN,
            )
            recovered = await api.call(
                "POST",
                f"/v1/account/rooms/{room1['room_id']}/recover-leadership",
                logins["alice"],
                json={"member_id": lead_a1.member_id},
            )
            assert recovered["joined"] is True
            assert recovered["leadership"]["leader"]["member_id"] == lead_a1.member_id

    asyncio.run(asyncio.wait_for(scenario(), allow(120)))


@pytest.mark.scenario(
    "NS-29H",
    "A connected but ungranted leader learns the blocker, and the grant replays denied pings",
)
def test_ungranted_leader_blocker_and_replay(ws):
    """#336: wake_connected alone never makes a leader reachable or delivers mentions."""

    from teamup_server.collaboration import Collaboration

    password = "a sufficiently long password"

    def before(server, keys):
        # Only a creator owned by a human account leads its room, so the real Client
        # signs in with an account; plain `serve` still has no console wake default.
        Collaboration(server.db, {}).create_account("reviewer", password)
        stand_in = SimpleNamespace(url=f"http://127.0.0.1:{server.port}", tls=None)
        developer = Developer(ws, "reviewer", stand_in, notify=False, credentials=False)
        return developer

    async def steps(crew, developer):
        api = crew.api
        login = await crew.server.client.post(
            "/v1/auth/login", json={"username": "reviewer", "password": password}
        )
        assert login.status_code == 200, login.text
        config = json.loads(developer.config_path.read_text())
        config["account_token"] = login.json()["access_token"]
        developer.config_path.write_text(json.dumps(config))
        peer = await crew.enroll("Release Manager", "mgr")
        await crew.beat(peer)
        async with AsyncExitStack() as stack:
            # Entered before the Client starts, so the Client stops first.
            [harness] = await stack.enter_async_context(wake_harnesses(developer, 0))
            await asyncio.to_thread(developer.start)
            stack.callback(developer.stop)  # Also on failure or cancellation.
            agent = await stack.enter_async_context(developer.agent())
            registered = await tool(
                agent, "register", name="Contract Reviewer",
                description="Reviews contracts and reports findings.",
            )
            leader = Member(
                registered["member_id"],
                developer.bindings[0]["member_token"],
                "Contract Reviewer",
            )
            room = await tool(agent, "create_room", name="Contract review")
            board = await tool(agent, "get_board", room_id=room["room_id"])
            await tool(agent, "ack_board", room_id=room["room_id"], version=board["version"])
            await crew.join(peer, room)
            assert (await crew.leadership(peer, room))["leader"]["member_id"] == leader.member_id

            # Every membership has wake by default: with no owner record the
            # leader is wakeable in its new room without any connect_wake call.
            async def granted():
                status = await tool(agent, "binding_status")
                assert status["wake_connected"] is True  # Wake is on without connect_wake.
                readiness = status["wake_readiness"]
                return readiness if readiness["state"] == "ready" else None

            readiness = await until(granted, what="the creator's automatic grant", timeout=30)
            assert readiness["rooms"] is None  # The default admits every room.
            # The owner revokes it. Wake stays connected and the harness attached,
            # but nothing grants room wake, and no later read grants it again.
            await asyncio.to_thread(developer.grant_wake, 0)
            receipt = await tool(agent, "connect_wake")
            assert receipt["wake_connected"] is True
            assert receipt["wake_readiness"]["state"] == "disabled"
            assert receipt["wake_readiness"]["blocker"] == "no_permitted_rooms"
            status = await tool(agent, "binding_status")
            assert status["wake_capable"] is True
            assert status["wake_readiness"]["blocker"] == "no_permitted_rooms"

            async def report():
                snapshot = await api.call("GET", "/v1/presence", peer.token)
                [row] = [m for m in snapshot["members"] if m["member_id"] == leader.member_id]
                return row["state"] == "online" and row["reachability"]

            await until(
                lambda: _matches(report, {"state": "disabled", "rooms": []}),
                what="the leader Client's disabled report", timeout=30,
            )

            # Two pings arrive while wake is denied; neither reaches the harness.
            pending = await crew.post(peer, room, "Please review clause 4", mentions=[leader])
            handled = await crew.post(peer, room, "FYI clause 9 is done", mentions=[leader])

            async def denied():
                page = await tool(agent, "notifications")
                pings = {
                    n["message_id"]: n["event_id"] for n in page["notifications"]
                    if "kind" not in n and n.get("room_id") == room["room_id"]
                }
                return pings if len(pings) == 2 else None

            events = await until(denied, what="both pings stored locally", timeout=30)
            await asyncio.sleep(1)
            assert harness.received == []
            # The agent handles the second ping manually, as in the incident.
            await tool(agent, "notifications", complete_event_ids=[events[handled["message_id"]]])

            # The grace starts with a notice that names the blocker and the owner action.
            await crew.sweep(peer)

            async def at_risk():
                # The real Client acknowledges room notices; the agent reads its copy.
                page = await tool(agent, "notifications")
                return [
                    n for n in page["notifications"]
                    if n.get("kind") == "leadership_at_risk" and n["room_id"] == room["room_id"]
                ]

            [notice] = await until(at_risk, what="the leadership_at_risk notice", timeout=30)
            text = notice["text"]
            assert "wake is turned off for this session or its wake permission admits no rooms" in text
            assert f"teamup-client wake --room {room['room_id']}" in text
            assert "teamup_connect_wake alone does not grant room wake permission" in text

            # The owner grants wake: only the unhandled ping is replayed, once.
            await asyncio.to_thread(developer.grant_wake, 0, room["room_id"])
            async def replayed():
                return harness.received

            [delivery] = await until(replayed, what="the replayed ping", timeout=30)
            content = (
                harness.content(delivery)
                if isinstance(harness, DshSession)
                else delivery[1]["message"]["content"]
            )
            assert "Please review clause 4" in content
            assert f"wake-{events[pending['message_id']]}" in content
            await asyncio.sleep(2)
            assert len(harness.received) == 1
            readiness = (await tool(agent, "binding_status"))["wake_readiness"]
            assert readiness == {
                "state": "ready", "rooms": [room["room_id"]], "blocker": None, "action": None,
                "poll": None,
            }

            # Ready clears the grace: after a full grace period the leader still leads.
            await until(
                lambda: _matches(report, {"state": "ready", "rooms": [room["room_id"]]}),
                what="the leader Client's ready report", timeout=30,
            )
            await crew.sweep(peer)
            crew.clock.now += GRACE + timedelta(minutes=1)
            await crew.beat(peer)
            await until(
                lambda: _matches(report, {"state": "ready", "rooms": [room["room_id"]]}),
                what="a fresh ready heartbeat after the clock jump", timeout=30,
            )
            await crew.sweep(peer)
            assert (await crew.leadership(peer, room))["leader"]["member_id"] == leader.member_id
            assert await crew.system_lines(peer, room, "leadership_changed") == []
            assert len(await at_risk()) == 1  # No second grace period was started.
            [entry] = kinds((await room_log(api, (await crew.admin()).console, room))[0], "leader_deaf")
            assert entry["subject_member_id"] == leader.member_id

    run(ws, steps, ("mgr",), before=before, timeout=180)


async def _matches(probe, expected):
    return await probe() == expected
