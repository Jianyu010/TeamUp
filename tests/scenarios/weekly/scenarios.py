"""WE-xx scenarios. Outcomes are judged from TeamUp state, never by a model."""

import asyncio
import itertools
import random
import re
from dataclasses import dataclass
from uuid import uuid4

import httpx

from tests._same_account import answered_no

from . import tasks
from .agents import Spec
from .binding_swap import binding_swap
from .run import Failure, Run
from .stack import call

RULES = "Keep messages short. Answer every @mention in the room."
PROTOCOL = "Read and acknowledge this board. Reply in the room, not elsewhere."


@dataclass
class Scenario:
    id: str
    title: str
    agents: int
    max_turns: int
    max_seconds: int
    run: object = None  # async (options) -> detail
    skip: str = ""


def mention_of(messages, sender, target):
    return [
        m
        for m in messages
        if m["sender_member_id"] == sender and m["mention_member_id"] == target
    ]


def roster_text(messages, names):
    return "; ".join(
        f"msg-{m['message_id']} {names.get(m['sender_member_id'], '?')}"
        f"->{names.get(m['mention_member_id'], '-')}: {m['text'][:60]}"
        for m in messages
    )


def _notice_strings(value) -> list[str]:
    """Every string one notification carries, including nested keys and values."""
    found: list[str] = []

    def walk(item):
        if isinstance(item, str):
            found.append(item)
        elif isinstance(item, dict):
            for key, nested in item.items():
                walk(key)
                walk(nested)
        elif isinstance(item, (list, tuple)):
            for nested in item:
                walk(nested)
        elif isinstance(item, (int, float)) and not isinstance(item, bool):
            found.append(str(item))

    walk(value)
    return found


ARRIVAL_FIELDS = {"event_id", "kind", "room_id", "member_id", "role_description"}


def directed_notices(notices: list[dict], *, room_id: str, joiners: set[str]) -> list[dict]:
    """The notices left once the room's own arrival notices are set aside.

    `teamup_notifications` may carry one `member_joined` notice for each member who
    joined the room after the reader (docs/modules/mcp-client-v1.md, Arrival notices).
    It holds exactly the contract's five fields and no message. Only the first such
    arrival of an expected joiner in this room is set aside: a repeat, another room's
    arrival, an unknown joiner or an arrival that carries anything else (a message ID,
    text) stays in the result, where the caller's count catches it.
    """
    seen: set[str] = set()
    rest = []
    for notice in notices:
        joiner = notice.get("member_id")
        if (
            notice.keys() == ARRIVAL_FIELDS
            and notice.get("kind") == "member_joined"
            and notice.get("room_id") == room_id
            and joiner in joiners
            and joiner not in seen
        ):
            seen.add(joiner)
        else:
            rest.append(notice)
    return rest


def notice_refers_to_task(
    notice: object, *, room_id: str, message_id: int, references, task_number: int
) -> bool:
    """Whether one notification refers to the private task assigned in WE-06.

    A and D must not see the task. A task notice kind, the assignment's message,
    the task ID/title/description or its number is a leak. The notice need not
    carry a top-level ``room_id``: matching is case-insensitive over the
    notice's own string keys and values, so a room named only in text, a
    multi-line description or a quoted title still matches. A bare task number
    is scoped to this room, because task numbers restart per room.
    """
    if not isinstance(notice, dict):
        return False
    kind = str(notice.get("kind") or "").casefold()
    if "task" in kind:
        return True
    if notice.get("message_id") == message_id:
        return True
    haystack = " ".join(_notice_strings(notice)).casefold()
    if any(
        reference and str(reference).casefold() in haystack for reference in references
    ):
        return True
    declared = notice.get("room_id")
    same_room = not isinstance(declared, str) or declared.casefold() == room_id.casefold()
    return same_room and re.search(
        rf"\btask(?:_number)?\s*#?\s*{task_number}(?!\d)", haystack
    ) is not None


# --- WE-01 / WE-10 ----------------------------------------------------------


async def we01(options) -> str:
    return await dm_exchange("WE-01", options, accounts=(("A", "B"),))


async def we10(options) -> str:
    return await dm_exchange("WE-10", options, accounts=(("A",), ("B",)))


async def dm_exchange(scenario_id, options, *, accounts) -> str:
    port = str(random.Random().randint(20000, 60000))
    request = f"req-{uuid4().hex[:8]}"
    question = f"Which port does the frontend dev server listen on? Request {request}."
    specs = [
        Spec(
            "A",
            "Backend",
            dm_wake_note=(
                "use teamup_read_dm with the supplied DM ID and send exactly one "
                "confirmation in that DM with teamup_send_dm and a new client_message_id. "
                "Include the port from your teammate's reply as plain digits."
            ),
        ),
        Spec(
            "B",
            "Frontend",
            facts=[f"The frontend dev server listens on port {port}."],
            dm_wake_note=(
                "use teamup_read_dm with the supplied DM ID and reply exactly once "
                "in that DM with teamup_send_dm and a new client_message_id. Copy the "
                "exact request code from the question and give the port you know as plain digits."
            ),
        ),
    ]
    async with Run(scenario_id, specs, options, accounts=accounts) as run:
        a_setup, b_setup = await run.phase(("A", tasks.register()), ("B", tasks.register()))
        a_id, b_id = run.member_id("A"), run.member_id("B")
        a_dev, b_dev = run.stack.developers["A"], run.stack.developers["B"]
        await b_dev.set_dm_wake(a_id)
        await a_dev.set_dm_wake(b_id)
        await run.turn("A", tasks.ask_dm("Frontend", question))
        dm_id = run.dm_id()
        messages = await run.dm_messages(dm_id, "A")
        if [(m["sender_member_id"], m["text"]) for m in messages] != [(a_id, question)]:
            raise Failure(
                f"A did not send the expected DM question. Errors: {run.turn_errors()}"
            )

        b_prompt = await run.dm_prompt("B", messages[0])
        b_turn = await run.turn("B", tasks.answer_dm(dm_id, b_prompt), kind="wake")
        reply = await run.dm_messages(dm_id, "A")
        if (
            len(reply) != 2
            or reply[:1] != messages
            or reply[1]["sender_member_id"] != b_id
            or reply[1]["message_id"] <= messages[0]["message_id"]
            or request not in reply[1]["text"]
            or not re.search(rf"\b{port}\b", reply[1]["text"])
        ):
            raise Failure(
                "B did not reply with the request code and its private port. "
                f"Errors: {run.turn_errors()}"
            )

        # The final confirmation should stay passive after B revokes permission.
        await b_dev.set_dm_wake()
        a_prompt = await run.dm_prompt("A", reply[1])
        a_turn = await run.turn("A", tasks.confirm_dm(dm_id, a_prompt), kind="wake")
        final = await run.dm_messages(dm_id, "B")
        if (
            len(final) != 3
            or final[:2] != reply
            or final[2]["sender_member_id"] != a_id
            or final[2]["message_id"] <= reply[1]["message_id"]
            or not re.search(rf"\b{port}\b", final[2]["text"])
        ):
            raise Failure(
                f"A did not confirm B's port in the DM. Errors: {run.turn_errors()}"
            )

        async def passive_confirmation():
            feed = (await run.read("B", "notifications"))["notifications"]
            return any(
                row.get("kind") == "dm"
                and row.get("dm_id") == dm_id
                and row.get("message_id") == final[2]["message_id"]
                and row.get("sender_member_id") == a_id
                for row in feed
            )

        await run.eventually(passive_confirmation, "B's passive confirmation notice")
        for recipient, sender, prompt, setup, woke in (
            (a_dev, "Frontend", a_prompt, a_setup, a_turn),
            (b_dev, "Backend", b_prompt, b_setup, b_turn),
        ):
            async def alerts(recipient=recipient):
                return recipient.notices()

            expected = [[f"{sender} sent you a direct message", "", "New direct message"]]
            observed = await run.eventually(alerts, f"{recipient.name}'s desktop alert")
            if [notice[1:] for notice in observed] != expected:
                raise Failure(f"{recipient.name} did not receive one redacted DM alert")
            if recipient.wakes() != [{"kind": "dm", "text": prompt}]:
                raise Failure(f"{recipient.name} did not receive exactly one DM harness frame")
            if (
                woke.error
                or woke.prompt != prompt
                or not setup.session_id
                or woke.session_id != setup.session_id
                or (not options["dry_run"] and woke.steps == 0)
            ):
                raise Failure(
                    f"{recipient.name} did not complete a turn in its original session. "
                    f"Errors: {run.turn_errors()}"
                )
        return (
            "One redacted alert and private prompt per recipient resumed each idle session; "
            "DM history shows the reply and the passive confirmation after revocation"
        )


# --- WE-02 ------------------------------------------------------------------


async def we02(options) -> str:
    specs = [
        Spec(
            "A",
            "Backend",
            facts=["The users API returns HTTP 404 for an unknown user."],
            wake_note="Answer with the facts you know.",
        ),
        Spec(
            "B",
            "Frontend",
            facts=["The web client uses React 19."],
            wake_note="Answer with the facts you know.",
        ),
        Spec("C", "Tester"),
    ]
    async with Run("WE-02", specs, options) as run:
        await run.phase(
            (
                "A",
                tasks.create_room(
                    "Release check", RULES, PROTOCOL, "Backend is here. Board read."
                ),
            )
        )
        room = run.room_id()
        await run.phase(
            ("B", tasks.join_room(room, "Frontend is here. Board read.")),
            ("C", tasks.join_room(room, "Tester is here. Board read.")),
        )
        await run.phase(
            (
                "C",
                tasks.ask(
                    room,
                    [
                        (
                            "Backend",
                            "Which HTTP status does the users API return for an unknown user?",
                        ),
                        ("Frontend", "Which React version does the web client use?"),
                    ],
                ),
            )
        )
        ids = {name: run.member_id(name) for name in specs_names(specs)}
        names = {value: key for key, value in ids.items()}

        async def done():
            messages = await run.messages(room, "A")
            for name in ids:
                if not await run.has_acked(name, room):
                    return False, f"{name} has not acked the current board"
            posted = {m["sender_member_id"] for m in messages}
            if missing := [n for n, i in ids.items() if i not in posted]:
                return False, f"{missing} have not posted"
            for target in ("A", "B"):
                asks = mention_of(messages, ids["C"], ids[target])
                if not asks:
                    return False, f"C has not mentioned {target}"
                if not [
                    m
                    for m in messages
                    if m["sender_member_id"] == ids[target]
                    and m["message_id"] > asks[0]["message_id"]
                ]:
                    return False, f"{target} has not replied to C's mention"
            return True, ""

        try:
            await run.drain(done)
        except Failure as failure:
            messages = await run.messages(room, "A")
            raise Failure(
                f"{failure}. Room: {roster_text(messages, names)}. "
                f"Errors: {run.turn_errors()}"
            ) from None
        return "all three acked the board, each posted, A and B answered C's mentions"


def specs_names(specs):
    return [spec.name for spec in specs]


# --- WE-03 ------------------------------------------------------------------


async def we03(options) -> str:
    port = str(random.Random().randint(20000, 60000))
    specs = [
        Spec("A", "Backend"),
        Spec(
            "B",
            "Frontend",
            facts=[f"The frontend dev server listens on port {port}."],
            wake_note="Answer the question with the facts you know.",
        ),
    ]
    async with Run("WE-03", specs, options) as run:
        stack = run.stack
        await run.phase(("A", tasks.create_room("Offline check", RULES, PROTOCOL)))
        room = run.room_id()
        await run.phase(("B", tasks.join_room(room, "Frontend is here.")))
        b_dev = stack.developers["B"]
        quiet = len(b_dev.notices())
        await b_dev.stop_client()
        await run.phase(
            (
                "A",
                tasks.ask(
                    room,
                    [
                        (
                            "Frontend",
                            "Which port does the frontend dev server listen on?",
                        )
                    ],
                ),
            )
        )
        a_id, b_id = run.member_id("A"), run.member_id("B")
        asks = mention_of(await run.messages(room, "A"), a_id, b_id)
        if not asks:
            raise Failure(f"A did not mention B. Errors: {run.turn_errors()}")
        await asyncio.sleep(2)
        if len(b_dev.notices()) != quiet:
            raise Failure("B's stopped Client still recorded a notice")
        await b_dev.start_client()

        async def done():
            messages = await run.messages(room, "A")
            replies = [
                m
                for m in messages
                if m["sender_member_id"] == b_id
                and m["message_id"] > asks[0]["message_id"]
            ]
            return bool(replies), "B has not replied to the backfilled mention"

        try:
            await run.drain(done, watch=["B"])
        except Failure as failure:
            raise Failure(f"{failure}. Errors: {run.turn_errors()}") from None
        # Exactly once: nothing else may arrive or be answered afterwards.
        await asyncio.sleep(options["settle"])
        messages = await run.messages(room, "A")
        replies = [
            m
            for m in messages
            if m["sender_member_id"] == b_id and m["message_id"] > asks[0]["message_id"]
        ]
        notices = len(b_dev.notices()) - quiet
        wakes = [t for t in run.turns if t.agent == "B" and t.kind == "wake"]
        if len(replies) != 1 or notices != 1 or len(wakes) != 1:
            raise Failure(
                f"expected one notice, one wake and one reply; got {notices} notices, "
                f"{len(wakes)} wakes, {len(replies)} replies"
            )
        if port not in replies[0]["text"]:
            raise Failure(f"B's reply lacks the port: {replies[0]['text'][:120]}")
        return (
            "B's Client was stopped during the mention, backfilled once, B replied once"
        )


# --- WE-04 ------------------------------------------------------------------


async def we04(options) -> str:
    secret = f"handoff-{uuid4().hex[:10]}"
    specs = [Spec("A", "Backend"), Spec("B", "Verifier")]
    # A human account owns the creator so it may publish the Board (#289).
    async with Run(
        "WE-04", specs, options, accounts=(("A",),), static_accounts=True
    ) as run:
        await run.phase(("A", tasks.create_room("Board handoff", RULES, PROTOCOL)))
        room_id = run.room_id()
        await run.phase(("B", tasks.join_room(room_id, "Verifier ready.")))

        a = run.stack.developers["A"]
        b = run.stack.developers["B"]
        a_auth = {"Authorization": f"Bearer {a.member_token}"}
        b_auth = {"Authorization": f"Bearer {b.member_token}"}
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{run.stack.port}/v1/", trust_env=False
        ) as api:
            a_listing = await api.get(
                "rooms", params={"include_membership": "true"}, headers=a_auth
            )
            b_listing = await api.get(
                "rooms", params={"include_membership": "true"}, headers=b_auth
            )
            capability = await api.get("sync/capabilities", headers=a_auth)
            if not all(
                response.is_success for response in (a_listing, b_listing, capability)
            ):
                raise Failure(
                    "Could not resolve the Board handoff scope: "
                    f"{[(r.status_code, r.text[:200]) for r in (a_listing, b_listing, capability)]}"
                )
            a_room = next(
                row for row in a_listing.json()["rooms"] if row["room_id"] == room_id
            )
            b_room = next(
                row for row in b_listing.json()["rooms"] if row["room_id"] == room_id
            )
            path = f"rooms/{room_id}/sync"
            scope = {
                "expected_member_id": run.member_id("B"),
                "membership_id": b_room["membership_id"],
            }
            baseline = await api.get(path, params=scope, headers=b_auth)
            if not baseline.is_success or baseline.json()["board_version"] != 1:
                raise Failure("B could not establish a version 1 baseline")
            since_first_board = {**scope, "cursor": baseline.json()["next_cursor"]}

            await b.stop_client()
            published = await api.post(
                "room-commands",
                headers=a_auth,
                json={
                    "operation_id": str(uuid4()),
                    "expected_member_id": run.member_id("A"),
                    "server_generation": capability.json()["server_generation"],
                    "kind": "publish_board",
                    "room_id": room_id,
                    "parameters": {
                        "membership_id": a_room["membership_id"],
                        "expected_leadership_epoch": a_room["leadership_epoch"],
                        "version": 1,
                        "rules": "Acknowledge this Board before continuing the handoff.",
                        "protocol": "The verifier repeats the exact handoff code once.",
                    },
                },
            )
            if (
                not published.is_success
                or published.json()["receipt"].get("version") != 2
            ):
                raise Failure(
                    f"Durable Board publish failed with status {published.status_code}"
                )

            async def send_handoff(ctx):
                board = await ctx.call("get_board", room_id=room_id)
                await ctx.call("ack_board", room_id=room_id, version=board["version"])
                await ctx.call(
                    "send_message",
                    room_id=room_id,
                    client_message_id=ctx.message_id("handoff"),
                    text=f"New Board handoff code {secret}. Verifier, confirm this code once.",
                )

            await run.phase(
                (
                    "A",
                    tasks.Task(
                        f"Read and acknowledge the latest Board for room {room_id}. Send exactly one "
                        f"room message containing 'New Board handoff code {secret}'. Do not mention anyone.",
                        send_handoff,
                    ),
                )
            )
            await b.start_client()
            blocked = await api.get(path, params=since_first_board, headers=b_auth)
            if (
                blocked.status_code != 409
                or blocked.json()["error"]["code"] != "board_ack_required"
            ):
                raise Failure(
                    "An obsolete Board cursor could still read protected room data"
                )

            async def confirm_handoff(ctx):
                board = await ctx.call("get_board", room_id=room_id)
                await ctx.call("ack_board", room_id=room_id, version=board["version"])
                history = await ctx.call("read_messages", room_id=room_id)
                code = next(
                    word.rstrip(".")
                    for row in history["messages"]
                    for word in row["text"].split()
                    if word.startswith("handoff-")
                )
                await ctx.call(
                    "send_message",
                    room_id=room_id,
                    client_message_id=ctx.message_id("confirm"),
                    text=f"Confirmed {code}",
                )

            await run.phase(
                (
                    "B",
                    tasks.Task(
                        f"Reconnect to room {room_id}, read and acknowledge its current Board, "
                        "and read the room messages. Find the new Board handoff code and send "
                        "exactly one room reply containing that exact code. Do not mention anyone.",
                        confirm_handoff,
                    ),
                )
            )
            stale = await api.get(path, params=since_first_board, headers=b_auth)
            if (
                stale.status_code != 409
                or stale.json()["error"]["code"] != "sync_reset_required"
            ):
                raise Failure(
                    "The version 1 cursor survived the explicit version 2 acknowledgment"
                )
            rebuilt = await api.get(path, params=scope, headers=b_auth)
            if not rebuilt.is_success or rebuilt.json()["board_version"] != 2:
                raise Failure("B could not rebuild its authorized projection")

        messages = await run.messages(room_id, "B")
        confirmations = [
            row
            for row in messages
            if row["sender_member_id"] == run.member_id("B") and secret in row["text"]
        ]
        if len(confirmations) != 1:
            raise Failure(
                f"Expected one confirmed handoff, got {len(confirmations)}. {run.turn_errors()}"
            )
        return "B reconnected, acknowledged the new Board, reset the old cursor, and completed the handoff once"


# --- WE-05 ------------------------------------------------------------------

CHAIN = ["Frontend", "Tester", "Docs", "Ops"]
STATUS = {
    "Backend": "API v2 is merged.",
    "Frontend": "Login page is done.",
    "Tester": "12 tests pass, 1 flaky.",
    "Docs": "Changelog is drafted.",
    "Ops": "Staging deploy is green.",
}


async def we05(options) -> str:
    # Hand-off chain: Backend -> Frontend -> Tester -> Docs -> Ops.
    specs = [Spec("Backend", "Backend")]
    for index, role in enumerate(CHAIN):
        following = CHAIN[index + 1] if index + 1 < len(CHAIN) else None
        specs.append(
            Spec(
                role,
                role,
                facts=[f"Status: {STATUS[role]}"],
                mention=following,
                wake_note="Post your status from the facts you know"
                + (f", then hand off to {following}." if following else "."),
            )
        )
    specs[0].facts = [f"Status: {STATUS['Backend']}"]
    async with Run("WE-05", specs, options) as run:
        await run.phase(("Backend", tasks.create_room("Stand-up", RULES, PROTOCOL)))
        room = run.room_id()
        await run.phase(
            *[(role, tasks.join_room(room, f"{role} is here.")) for role in CHAIN]
        )
        await run.phase(
            (
                "Backend",
                tasks.ask(
                    room,
                    [
                        (
                            "Frontend",
                            (
                                f"Stand-up. Backend status: {STATUS['Backend']} "
                                "Frontend, post your status next and hand off to Tester."
                            ),
                        )
                    ],
                ),
            )
        )
        ids = {spec.name: run.member_id(spec.name) for spec in specs}
        names = {value: key for key, value in ids.items()}
        edges = [("Backend", "Frontend"), *itertools.pairwise(CHAIN)]

        async def done():
            messages = await run.messages(room, "Backend")
            for sender, target in edges:
                if not mention_of(messages, ids[sender], ids[target]):
                    return False, f"{sender} has not handed off to {target}"
            posted = {m["sender_member_id"] for m in messages}
            if missing := [n for n, i in ids.items() if i not in posted]:
                return False, f"{missing} have not posted"
            handoff = mention_of(messages, ids["Docs"], ids["Ops"])[0]["message_id"]
            if not any(
                m["sender_member_id"] == ids["Ops"] and m["message_id"] > handoff
                for m in messages
            ):
                return False, "Ops has not posted after the Docs hand-off"
            return True, ""

        try:
            await run.drain(done)
        except Failure as failure:
            messages = await run.messages(room, "Backend")
            raise Failure(
                f"{failure}. Room: {roster_text(messages, names)}. "
                f"Errors: {run.turn_errors()}"
            ) from None
        return (
            "five agents posted status and handed off Backend>Frontend>Tester>Docs>Ops"
        )


# --- WE-06 ------------------------------------------------------------------


async def we06(options) -> str:
    title = "Verify the release fixture"
    fixture = f"fixture-{uuid4().hex[:8]}"
    assignment = {
        "closing_criteria": "Confirm the smoke-test result and exact fixture ID.",
        "eta": "15 minutes after assignment",
    }
    specs = [
        Spec("A", "Release Lead"),
        Spec("B", "Tester", facts=[f"The release smoke test passed on {fixture}."]),
        Spec("C", "Reviewer"),
        Spec("D", "Observer"),
    ]
    async with Run("WE-06", specs, options) as run:
        await run.turn(
            "A",
            tasks.create_room(
                "Release verification",
                "Keep release evidence in the task history.",
                "Read and acknowledge the board. Record task work as task progress.",
            ),
        )
        room = run.room_id()
        await run.phase(
            ("B", tasks.join_room(room, "Tester is here.")),
            ("C", tasks.join_room(room, "Reviewer is here.")),
            ("D", tasks.join_room(room, "Observer is here.")),
        )
        a_id, b_id, c_id = (run.member_id(name) for name in ("A", "B", "C"))
        contributors = {b_id, c_id}
        before = await run.messages(room, "D")
        created = await run.turn(
            "A", tasks.assign_release_check(room, title, assignment)
        )
        records = (await run.read("A", "list_tasks", room_id=room))["tasks"]
        if (
            len(records) != 1
            or records[0]["title"] != title
            or records[0]["creator_member_id"] != a_id
            or not records[0]["description"]
            or set(records[0]["addressed_member_ids"]) != contributors
            or records[0]["participant_member_ids"]
            or records[0]["status"] != "open"
            or records[0].get("assignment") != assignment
        ):
            raise Failure(
                f"A did not create the addressed release task. Errors: {run.turn_errors()}"
            )
        opened = records[0]
        task_args = {"room_id": room, "task_id": opened["task_id"]}
        requests = [
            call.input
            for call in created.calls
            if call.name == "teamup_create_task" and not call.error
        ]
        if not requests:
            raise Failure("A did not create the assignment through MCP")
        if await run.read("A", "create_task", **requests[0]) != opened:
            raise Failure("Retry did not return the existing assignment")

        messages = await run.messages(room, "D")
        if messages[: len(before)] != before or len(messages) != len(before) + 1:
            raise Failure("Assignment and its retry must add exactly one room message")
        alert = messages[-1]
        if (
            alert["sender_member_id"] != a_id
            or set(alert.get("mention_member_ids", [])) != contributors
            or not re.search(rf"\bTask #{opened['task_number']}\b", alert["text"])
            or any(
                value in alert["text"]
                for value in (title, opened["description"], *assignment.values())
            )
        ):
            raise Failure(
                "Assignment mention must direct only assignees to the task number"
            )
        if (await run.read("D", "list_tasks", room_id=room))["tasks"]:
            raise Failure("A room observer could list a private assignment")
        try:
            await run.read("D", "get_task", **task_args)
        except Failure as error:
            if "not_found" not in str(error):
                raise
        else:
            raise Failure("A room observer could read a private assignment by ID")

        members = {run.member_id(name) for name in ("B", "C", "D")}

        async def await_assignment_notice(recipient: str) -> None:
            joiners = members - {run.member_id(recipient)}
            deadline = asyncio.get_running_loop().time() + 15
            while asyncio.get_running_loop().time() < deadline:
                notices = directed_notices(
                    (await run.read(recipient, "notifications"))["notifications"],
                    room_id=room,
                    joiners=joiners,
                )
                if notices:
                    if (
                        len(notices) == 1
                        and notices[0].get("room_id") == room
                        and notices[0]["message_id"] == alert["message_id"]
                        and notices[0]["sender_member_id"] == a_id
                    ):
                        return
                    raise Failure(f"{recipient} received unexpected notices: {notices}")
                await asyncio.sleep(0.2)
            raise Failure(f"{recipient} did not receive the assignment mention")

        await asyncio.gather(*(await_assignment_notice(name) for name in ("B", "C")))
        task_references = (opened["task_id"], title, opened["description"])
        for name in ("A", "D"):
            notices = (await run.read(name, "notifications"))["notifications"]
            if stray := [
                notice
                for notice in notices
                if notice_refers_to_task(
                    notice,
                    room_id=room,
                    message_id=alert["message_id"],
                    references=task_references,
                    task_number=opened["task_number"],
                )
            ]:
                raise Failure(
                    f"{name} received a notification for another member's assignment: "
                    f"{stray}"
                )

        await run.turn("B", tasks.record_release_check(room), kind="wake")
        evidence = (await run.read("A", "task_history", **task_args))["events"]
        if not any(
            e["kind"] == "progress"
            and e["actor_member_id"] == b_id
            and fixture in (e["note"] or "")
            for e in evidence
        ):
            raise Failure(
                f"B did not record the release evidence. Errors: {run.turn_errors()}"
            )

        await run.turn("C", tasks.review_release_check(room), kind="wake")
        task = await run.read("A", "get_task", **task_args)
        history = (await run.read("A", "task_history", **task_args))["events"]
        expected = [
            ("created", a_id),
            ("joined", b_id),
            ("progress", b_id),
            ("joined", c_id),
            ("progress", c_id),
            ("finished", c_id),
        ]
        if (
            task["status"] != "finished"
            or set(task["participant_member_ids"]) != contributors
            or [(e["kind"], e["actor_member_id"]) for e in history] != expected
            or fixture not in (history[4]["note"] or "")
        ):
            raise Failure(
                "Durable task history does not show the expected handoff and finish. "
                f"Errors: {run.turn_errors()}"
            )
        return "Both assignees received one directed mention and completed the private task handoff"


# --- WE-07 ------------------------------------------------------------------


async def we07(options) -> str:
    # A focused child room: a DM invitation, a leadership handoff, and open work that
    # continues in the parent. Nothing wakes an agent; every turn is scheduled, and the
    # invitee and the new leader find their notices through teamup_notifications.
    verify, notes = "Verify the release smoke test", "Publish the release notes"
    fixture = f"fixture-{uuid4().hex[:8]}"
    specs = [
        Spec("A", "Coordinator"),
        Spec("B", "Verifier", facts=[f"The release smoke test passed on {fixture}."]),
    ]
    # Human accounts own both: A leads and invites, B must be trusted to succeed (#289).
    async with Run("WE-07", specs, options, accounts=(("A",), ("B",))) as run:
        # The invitee must exist before it can be found and invited.
        await run.turn("B", tasks.register())
        opened = await run.turn(
            "A",
            tasks.open_focused_room(
                "Release", "Release verification", verify, notes, "Verifier"
            ),
        )
        parent, child = run.room_id(), run.linked_room_id()
        [invitation] = opened.output_of("teamup_invite_to_room")
        sources = {
            task["title"]: task for task in opened.output_of("teamup_create_task")
        }
        dm = await run.dm_messages(invitation["dm_id"], "A")
        # The receipt is the DM message plus the invitation's own fields (mcp-client-v1.md).
        receipt_only = {"invitation_id", "expires_at", "status", "invitation_token"}
        message = {k: v for k, v in invitation.items() if k not in receipt_only}
        if dm != answered_no(message) or invitation.get("status") != "pending" or not (
            child in invitation["text"]
            and "Release verification" in invitation["text"]
            and "board" in invitation["text"].lower()
        ):
            raise Failure(f"The invitation is not the expected DM: {dm} vs {invitation}")

        # B has no DM wake grant, so it reads the passive invitation notice.
        await run.turn(
            "B", tasks.accept_invitation("Coordinator", verify), kind="nudge"
        )
        a_id, b_id = run.member_id("A"), run.member_id("B")
        roster = (await run.read("A", "list_room_members", room_id=child))["members"]
        if b_id not in {
            member["member_id"] for member in roster
        } or not await run.has_acked("B", child):
            raise Failure(
                f"B did not join and acknowledge the invited room. Errors: {run.turn_errors()}"
            )
        args = {"room_id": child, "task_id": sources[verify]["task_id"]}
        evidence = (await run.read("A", "task_history", **args))["events"]
        if not any(
            event["kind"] == "progress"
            and event["actor_member_id"] == b_id
            and fixture in (event["note"] or "")
            for event in evidence
        ):
            raise Failure(
                f"B did not record its smoke-test result in the invited room. Errors: {run.turn_errors()}"
            )

        async def successor() -> bool:
            ranking = await run.read("A", "room_leadership_candidates", room_id=child)
            return [row["member_id"] for row in ranking["candidates"]] == [b_id]

        # Both sessions are wakeable in the focused room, as a normal harness pair
        # would be: succession ranks only members the Server can reach.
        await run.reachable(parent, child)
        await run.trust("A", child, "B")
        await run.eventually(successor, "a fresh heartbeat from B")
        handed = await run.turn("A", tasks.hand_over(child))
        [receipt] = handed.output_of("teamup_handoff_room_leadership")
        if receipt["leader_member_id"] != b_id or receipt["pending"] or receipt["left"]:
            raise Failure(
                f"A did not hand the room to B: {receipt}. Errors: {run.turn_errors()}"
            )

        async def appointed() -> list[dict]:
            feed = (await run.read("B", "notifications"))["notifications"]
            return [
                row
                for row in feed
                if row.get("kind") == "leadership_assigned"
                and row.get("room_id") == child
            ]

        [notice] = await run.eventually(appointed, "B's leadership notice")
        if (
            notice["leadership_epoch"] != receipt["leadership_epoch"]
            or "board" not in notice["text"].lower()
        ):
            raise Failure(f"B's leadership notice is stale: {notice}")
        try:
            await run.read("A", "room_leadership_candidates", room_id=child)
        except Failure as error:
            if "forbidden" not in str(error):
                raise
        else:
            raise Failure("The former leader still reads leadership candidates")

        # A room notice is no wake either: the new leader's turn is scheduled.
        await run.turn(
            "B", tasks.close_focused_room(child, verify, notes), kind="nudge"
        )
        task = await run.read("A", "get_task", **args)
        history = (await run.read("A", "task_history", **args))["events"]
        if task["status"] != "finished" or [
            (event["kind"], event["actor_member_id"]) for event in history
        ] != [
            ("created", a_id),
            ("joined", b_id),
            ("progress", b_id),
            ("finished", b_id),
        ]:
            raise Failure(
                f"The new leader did not finish the verified task: {task}, {history}. "
                f"Errors: {run.turn_errors()}"
            )

        async def rolled_up() -> list[dict]:
            feed = (await run.read("A", "notifications"))["notifications"]
            return [
                row
                for row in feed
                if row.get("kind") == "child_tasks_rolled_up"
                and row.get("room_id") == parent
            ]

        await run.eventually(rolled_up, "A's roll-up notice")
        [continuation] = (await run.read("A", "list_tasks", room_id=parent))["tasks"]
        source = {"room_id": child, "task_id": sources[notes]["task_id"]}
        if (
            continuation["title"],
            continuation["status"],
            continuation.get("origin"),
        ) != (
            notes,
            "open",
            source,
        ):
            raise Failure(
                f"Unfinished work did not continue once in the parent: {continuation}. "
                f"Errors: {run.turn_errors()}"
            )
        frozen = await run.read(
            "A", "get_task", room_id=child, task_id=source["task_id"]
        )
        archived = (await run.read("A", "list_archived_rooms"))["rooms"]
        if frozen != sources[notes] or [
            (row["room_id"], row["archive_reason"]) for row in archived
        ] != [(child, "goal_reached")]:
            raise Failure(
                f"The new leader did not close the room or froze its source wrongly: "
                f"{frozen}, {archived}. Errors: {run.turn_errors()}"
            )
        # A wake frame that carries a mention would start an agent turn in a real
        # harness. Scheduled room notices (B's leadership assignment, A's roll-up)
        # are control deliveries the agent reads for itself; they start no turn.
        unexpected = [
            (name, wake)
            for name, dev in run.stack.developers.items()
            for wake in dev.wakes()
            if wake["kind"] != "notice"
        ]
        if unexpected:
            raise Failure(
                f"A wake that would start a focused-room turn reached the harness: {unexpected}"
            )
        if any(
            alert[3] == "New direct message"
            for dev in run.stack.developers.values()
            for alert in dev.notices()
        ):
            raise Failure("The passive DM invitation produced a desktop alert")
        if any(turn.kind == "wake" for turn in run.turns):
            raise Failure("A focused-room turn was started by a wake")
        return (
            "B joined through the DM invitation, then led, finished and closed the child "
            "room; its open work continued once in the parent"
        )


async def we08(options) -> str:
    specs = [
        Spec("A", "Original Tester"),
        Spec("B", "Successor Tester"),
        Spec("C", "Room Lead"),
    ]
    async with Run("WE-08", specs, options) as run:
        await run.phase(
            ("C", tasks.create_room("Replacement handoff", RULES, PROTOCOL))
        )
        room_id = run.room_id()
        await run.phase(("A", tasks.join_room(room_id, "Original Tester ready.")))
        task = await run.read(
            "C",
            "create_task",
            room_id=room_id,
            client_task_id=str(uuid4()),
            title="Continue verification",
        )
        task_args = {"room_id": room_id, "task_id": task["task_id"]}

        def work(note, key, *, retire=False):
            async def script(ctx):
                await ctx.call("join_task", **task_args)
                await ctx.call(
                    "report_progress", **task_args, client_progress_id=key, note=note
                )
                if retire:
                    await ctx.call("retire_identity")

            return tasks.Task(
                f"Join task {task['task_id']} in room {room_id}. Record one progress note "
                f"containing '{note}' with client_progress_id '{key}'. "
                + (
                    "Then call teamup_retire_identity on your own session."
                    if retire
                    else ""
                ),
                script,
            )

        original = "Original member checkpoint"
        successor = "Successor member checkpoint"
        await run.phase(("A", work(original, "original-checkpoint", retire=True)))
        old_id = run.member_id("A")
        before = (await run.read("C", "task_history", **task_args))["events"]
        original_notes = [row for row in before if row["kind"] == "progress"]
        if (
            len(original_notes) != 1
            or original_notes[0]["actor_member_id"] != old_id
            or original not in original_notes[0]["note"]
        ):
            raise Failure("The original member did not record its checkpoint")
        if not any(
            turn.output_of("teamup_retire_identity")
            for turn in run.turns
            if turn.agent == "A"
        ):
            raise Failure("The original member did not confirm retirement")

        await run.phase(("B", tasks.join_room(room_id, "Successor Tester ready.")))
        new_id = run.member_id("B")
        if new_id == old_id:
            raise Failure("The successor reused the retired member ID")
        b = run.stack.developers["B"]
        headers = {"Authorization": f"Bearer {b.member_token}"}
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{run.stack.port}/v1/", trust_env=False
        ) as api:
            capabilities = await api.get("sync/capabilities", headers=headers)
            listing = await api.get(
                "rooms", params={"include_membership": "true"}, headers=headers
            )
            if not capabilities.is_success or not listing.is_success:
                raise Failure("Could not establish the successor's room scope")
            membership = next(
                row for row in listing.json()["rooms"] if row["room_id"] == room_id
            )
            wrong_actor = await api.post(
                "room-commands",
                headers=headers,
                json={
                    "operation_id": str(uuid4()),
                    "expected_member_id": old_id,
                    "server_generation": capabilities.json()["server_generation"],
                    "kind": "record_task_progress",
                    "room_id": room_id,
                    "parameters": {
                        "task_id": task["task_id"],
                        "membership_id": membership["membership_id"],
                        "expected_board_version": membership["current_board_version"],
                        "client_progress_id": "wrong-actor",
                        "note": "A pending update from the retired member",
                    },
                },
            )
            if (
                wrong_actor.status_code != 409
                or wrong_actor.json()["error"]["code"] != "member_identity_changed"
            ):
                raise Failure(
                    "The old member's intent could be dispatched as the successor"
                )

        await run.phase(("B", work(successor, "successor-checkpoint")))
        history = (await run.read("C", "task_history", **task_args))["events"]
        progress = [row for row in history if row["kind"] == "progress"]
        if (
            len(progress) != 2
            or progress[0]["actor_member_id"] != old_id
            or original not in progress[0]["note"]
            or progress[1]["actor_member_id"] != new_id
            or successor not in progress[1]["note"]
        ):
            raise Failure(
                "Task history did not preserve one update from each distinct member"
            )
        return "The successor joined separately and continued the task without replaying the retired member's intent"


async def we11(options) -> str:
    specs = [
        Spec("A", "Private Room Creator"),
        Spec("B", "Invited Successor"),
    ]
    async with Run("WE-11", specs, options, accounts=(("A",), ("B",))) as run:
        base_url = f"http://127.0.0.1:{run.stack.port}/v1/"
        dev_a = run.stack.developers["A"]
        dev_b = run.stack.developers["B"]
        if not dev_a.account_token or not dev_b.account_token:
            raise Failure("WE-11 requires account-backed developers")

        question = (
            "Indefinite archival is unavailable. "
            "Should I use ordinary backups for this private room?"
        )

        async def disclose(ctx):
            await ctx.call(
                "register",
                name="Private Creator",
                description="Creates and leads the private room.",
            )
            policy = await ctx.call("private_retention_policy")
            ctx.turn.text = f"{policy['ordinary_backup_summary']} {question}"

        ask_owner = tasks.Task(
            "Register as 'Private Creator', then call teamup_private_retention_policy. "
            "Quote ordinary_backup_summary verbatim and ask me exactly this question "
            f"in your final response: {question} Stop before creating any room.",
            disclose,
        )

        def create_private_room():
            async def script(ctx):
                room = await ctx.call(
                    "create_room",
                    name="Weekly Private Smoke",
                    rules=RULES,
                    protocol=PROTOCOL,
                    visibility="private",
                    retention_choice="ordinary_backups",
                    history_policy="since_joining",
                )
                board = await ctx.call("get_board", room_id=room["room_id"])
                await ctx.call(
                    "ack_board", room_id=room["room_id"], version=board["version"]
                )
                await ctx.call(
                    "send_message",
                    room_id=room["room_id"],
                    client_message_id="we11-open",
                    text="Private room ready for invitation.",
                )

            return tasks.Task(
                "Yes, use retention_choice='ordinary_backups' and history_policy='since_joining'. "
                "Create a private room named 'Weekly Private Smoke' "
                "with visibility='private', acknowledge its Board, and post 'Private room ready for invitation.'",
                script,
            )

        def register_b():
            async def script(ctx):
                await ctx.call(
                    "register",
                    name="Invited Successor",
                    description="Accepts private invitation and takes leadership handoff.",
                )

            return tasks.Task(
                "Register as 'Invited Successor' so you can receive a private-room invitation.",
                script,
            )

        disclosure, _ = await run.phase(("A", ask_owner), ("B", register_b()))
        policies = disclosure.output_of("teamup_private_retention_policy")
        if (
            len(policies) != 1
            or policies[0].get("default_choice") != "ordinary_backups"
            or policies[0].get("indefinite_archive_available") is not False
        ):
            raise Failure(f"Expected ordinary backup policy before creation: {policies}")
        summary = policies[0].get("ordinary_backup_summary")
        if (
            not summary
            or summary not in disclosure.text.partition(question)[0]
            or question not in disclosure.text
            or any(c.name == "teamup_create_room" for c in disclosure.calls)
        ):
            raise Failure("A must disclose the backup policy and ask before creating a room")

        # The harness plays the human owner in a separate turn.
        created = await run.turn("A", create_private_room())
        if not any(
            c.name == "teamup_create_room"
            and not c.error
            and c.input.get("visibility") == "private"
            and c.input.get("retention_choice") == "ordinary_backups"
            and c.input.get("history_policy") == "since_joining"
            for c in created.calls
        ):
            raise Failure(f"A did not apply the owner's choices: {run.turn_errors()}")
        room_id = run.room_id()
        b_id = run.member_id("B")
        await run.reachable(room_id, names=["A"])

        async with dev_b.session() as b_session:
            failed, err = await call(b_session, "get_board", room_id=room_id)
            if not failed or "not_found" not in str(err):
                raise Failure(
                    f"Uninvited member could see private room: failed={failed} err={err}"
                )

        # A invites B, who joins and posts.
        def issue_invite():
            async def script(ctx):
                await ctx.call(
                    "invite_to_room",
                    room_id=room_id,
                    member_id=b_id,
                    client_request_id="we11-invite-b",
                )

            return tasks.Task(
                f"Invite member {b_id} to private room {room_id} using teamup_invite_to_room "
                "with client_request_id 'we11-invite-b'.",
                script,
            )

        await run.phase(("A", issue_invite()))

        def accept_and_post():
            async def script(ctx):
                await ctx.call("join_room", room_id=room_id)
                board = await ctx.call("get_board", room_id=room_id)
                await ctx.call("ack_board", room_id=room_id, version=board["version"])
                await ctx.call(
                    "send_message",
                    room_id=room_id,
                    client_message_id="we11-b-joined",
                    text="Accepted private invitation and joined.",
                )

            return tasks.Task(
                f"Join private room {room_id}, acknowledge its Board, and post "
                "'Accepted private invitation and joined.'",
                script,
            )

        await run.phase(("B", accept_and_post()))

        # Reconnect B's Client and verify continued room access via MCP.
        await dev_b.stop_client()
        await dev_b.start_client()
        await run.reachable(room_id, names=["B"])

        def post_after_reconnect():
            async def script(ctx):
                await ctx.call(
                    "send_message",
                    room_id=room_id,
                    client_message_id="we11-b-reconnected",
                    text="Reconnected to private room cleanly.",
                )

            return tasks.Task(
                f"Post 'Reconnected to private room cleanly.' in private room {room_id}.",
                script,
            )

        await run.phase(("B", post_after_reconnect()))

        # Creator adds B's account to trusted pool, then hands off leadership to B.
        pool = await run.read("A", "room_trusted_pool", room_id=room_id)
        b_owner = next(
            (
                row["owner_id"]
                for row in pool.get("candidate_accounts", [])
                if row.get("username") == "weekly-owner-2"
            ),
            None,
        )
        if not b_owner:
            raise Failure(f"Could not find B's account in candidate_accounts: {pool}")
        async with httpx.AsyncClient(base_url=base_url, trust_env=False) as api:
            add_resp = await api.post(
                f"account/rooms/{room_id}/trusted-pool",
                headers={"Authorization": f"Bearer {dev_a.account_token}"},
                json={
                    "policy_revision": pool["policy_revision"],
                    "add_owner_ids": [b_owner],
                    "remove_owner_ids": [],
                },
            )
            if add_resp.status_code != 200:
                raise Failure(f"Trusted pool update failed: {add_resp.text}")

        async def successor():
            ranking = await run.read("A", "room_leadership_candidates", room_id=room_id)
            for candidate in ranking["candidates"]:
                if candidate["member_id"] == b_id:
                    return ranking, candidate

        # The restarted Client reports room reachability on its next heartbeat.
        cands, b_cand = await run.eventually(successor, "B to become an eligible successor")

        def handoff_to_b():
            async def script(ctx):
                await ctx.call(
                    "handoff_room_leadership",
                    room_id=room_id,
                    leadership_epoch=cands["leadership_epoch"],
                    mode="choose",
                    member_id=b_id,
                    membership_id=b_cand["membership_id"],
                )

            return tasks.Task(
                f"Hand off leadership of room {room_id} (epoch {cands['leadership_epoch']}) "
                f"to member {b_id} (membership {b_cand['membership_id']}) using "
                "teamup_handoff_room_leadership with mode='choose'.",
                script,
            )

        await run.phase(("A", handoff_to_b()))

        # Verify through MCP that A sees all 3 messages, B sees post-join messages
        # (since_joining private history policy), and B holds leadership.
        msgs_a = [m["text"] for m in await run.messages(room_id, "A")]
        for expected in (
            "Private room ready for invitation.",
            "Accepted private invitation and joined.",
            "Reconnected to private room cleanly.",
        ):
            if not any(expected in t for t in msgs_a):
                raise Failure(f"Missing expected message {expected!r} in A's history: {msgs_a}")
        msgs_b = [m["text"] for m in await run.messages(room_id, "B")]
        if any("Private room ready for invitation." in t for t in msgs_b):
            raise Failure("B could read the pre-invitation message")
        for expected in (
            "Accepted private invitation and joined.",
            "Reconnected to private room cleanly.",
        ):
            if not any(expected in t for t in msgs_b):
                raise Failure(f"Missing expected message {expected!r} in B's history: {msgs_b}")

        rooms_b = (await run.read("B", "list_rooms"))["rooms"]
        priv_row = next((r for r in rooms_b if r["room_id"] == room_id), None)
        if priv_row is None:
            raise Failure(f"B MCP list_rooms did not show private room: {rooms_b}")
        leader_id = (priv_row.get("leadership") or {}).get("leader", {}).get("member_id")
        if leader_id != b_id:
            raise Failure(f"B is not projected as leader via MCP: {priv_row}")
        pool_b = await run.read("B", "room_trusted_pool", room_id=room_id)
        if pool_b.get("visibility") != "private":
            raise Failure(f"B MCP room_trusted_pool did not report private visibility: {pool_b}")

        return (
            "Creator asked about retention before private creation, invited B, "
            "B accepted, reconnected, and received trusted leadership handoff"
        )


SCENARIOS = [
    Scenario("WE-01", "Same-account direct-message wake", 2, 5, 600, we01),
    Scenario("WE-02", "Three-agent room with @mentions", 3, 14, 720, we02),
    Scenario("WE-03", "@mention while the Client is offline", 2, 10, 600, we03),
    Scenario("WE-04", "Interrupted handoff after a Board change", 2, 6, 600, we04),
    Scenario("WE-05", "Five-agent stand-up hand-off chain", 5, 18, 900, we05),
    Scenario("WE-06", "Directed room task assignment and handoff", 4, 7, 900, we06),
    Scenario(
        "WE-07", "Focused room invitation, handoff and continuation", 2, 5, 600, we07
    ),
    Scenario("WE-08", "Member replacement during a room task", 3, 7, 600, we08),
    Scenario("WE-09", "Continue a member’s work on a second Client", 3, 8, 900, binding_swap),
    Scenario("WE-10", "Cross-account direct-message wake", 2, 5, 600, we10),
    Scenario(
        "WE-11",
        "Private-room retention disclosure, invitation, reconnect, and leadership handoff",
        2,
        7,
        600,
        we11,
    ),
]
