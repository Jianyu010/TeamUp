"""Exercise concurrent outbound mentions and inbound notices on one Client."""

import asyncio
import json
import sys
import time
from contextlib import AsyncExitStack, ExitStack
from functools import partial

from teamup_client.ipc import ClientError, attach, call

from tests._dsh_receiver import DshReceiver, DshSession
from tests._env import assert_isolated_drivers
from tests.scenarios import _results, _stack
from tests.scenarios.perf.benchmarks import (
    BenchmarkFailure,
    metric,
    ms,
    ran_out_of_time,
)

BENCHMARK = "NP-19"
# Sessions, total pings, and seconds allowed for the batch.
NIGHTLY = ((5, 20, 60), (5, 100, 60), (10, 100, 60))
WEEKLY = ((50, 500, 300), (50, 750, 300), (50, 1_000, 480))
SESSIONS_PER_ROOM = 10
NOTICE_PAGE_SIZE = 100
RETRYABLE_ERRORS = {
    "unavailable",
    "command_outcome_unknown",
    "command_result_unavailable",
}


class _LoadPointFailure(AssertionError):
    """A workload violated a delivery or availability invariant."""


async def _call_session(socket_path, install_key, session, method, params):
    try:
        return await call(socket_path, install_key, method, params, session=session)
    except ClientError as exc:
        raise _LoadPointFailure(
            f"{session['id']} {method} failed ({exc.code})"
        ) from exc


async def _join_room(invoke, room_id, *, join):
    if join:
        await invoke("join_room", {"room_id": room_id})
    board = await invoke("get_board", {"room_id": room_id})
    await invoke("ack_board", {"room_id": room_id, "version": board["version"]})


async def _traffic(
    calls, members, rooms, room_size, ping_count, timeout, poll_interval
):
    count = len(calls)
    rounds, remainder = divmod(ping_count, count)
    if remainder:
        raise ValueError("each session must send and receive the same number of pings")
    sent = []
    received = [{} for _ in calls]
    cursors = [0 for _ in calls]
    retries = {"send_message": 0, "notifications": 0}

    async def request(invoke, method, params):
        delay = 0.25
        while True:
            try:
                return await invoke(method, params)
            except _LoadPointFailure as failure:
                error = failure.__cause__
                if (
                    not isinstance(error, ClientError)
                    or error.code not in RETRYABLE_ERRORS
                ):
                    raise
                retries[method] += 1
                await asyncio.sleep(delay)
                delay = min(2, delay * 2)

    async def send(index, invoke):
        room, seat = divmod(index, room_size)
        for round_number in range(rounds):
            step = 1 if round_number % 2 == 0 else -1
            target = room * room_size + (seat + step) % room_size
            params = {
                "room_id": rooms[room],
                "client_message_id": f"ping-{index}-{round_number}",
                "text": f"Ping {round_number} from session {index}",
                "mention_member_id": members[target],
            }
            started = time.perf_counter()
            # Retry with the original message ID so a lost receipt cannot duplicate a ping.
            receipt = await request(invoke, "send_message", params)
            sent.append(
                (receipt["message_id"], index, target, started, time.perf_counter())
            )

    async def read_page(index, invoke):
        page = (
            await request(
                invoke,
                "notifications",
                {"after": cursors[index], "limit": NOTICE_PAGE_SIZE},
            )
        )["notifications"]
        observed_at = time.perf_counter()
        for notice in page:
            # A notice recorded behind the cursor is returned once, out of order.
            cursors[index] = max(cursors[index], notice["event_id"])
            if "kind" in notice:
                continue
            message_id = notice["message_id"]
            assert notice["room_id"] == rooms[index // room_size], (
                f"unexpected room for ping {message_id}"
            )
            assert message_id not in received[index], (
                f"duplicate ping {message_id} for session {index}"
            )
            received[index][message_id] = notice["sender_member_id"], observed_at
        return len(page)

    async def receive(index, invoke):
        while True:
            if await read_page(index, invoke) == NOTICE_PAGE_SIZE:
                continue
            if len(received[index]) >= rounds:
                return
            await asyncio.sleep(poll_interval)

    started = time.perf_counter()
    try:
        async with asyncio.timeout(timeout):
            async with asyncio.TaskGroup() as group:
                for index, invoke in enumerate(calls):
                    group.create_task(send(index, invoke))
                    group.create_task(receive(index, invoke))
            settle = ms(time.perf_counter() - started)

            # Check again after all readers have caught up, including those that finished early.
            async with asyncio.TaskGroup() as group:
                for index, invoke in enumerate(calls):
                    group.create_task(read_page(index, invoke))
    except* (AssertionError, TimeoutError) as failures:
        first = failures.exceptions[0]
        reason = (
            f"{timeout}s deadline exceeded"
            if isinstance(first, TimeoutError)
            else str(first)
        )
        raise _LoadPointFailure(
            f"{reason} with {len(sent)}/{ping_count} receipts and "
            f"{sum(map(len, received))}/{ping_count} notices after {sum(retries.values())} retries"
        ) from failures

    if len({message_id for message_id, *_ in sent}) != ping_count:
        raise _LoadPointFailure("missing or duplicate receipts")
    expected = [{} for _ in calls]
    for message_id, sender, target, _, _ in sent:
        expected[target][message_id] = members[sender]
    for index, notices in enumerate(received):
        actual = {message_id: sender for message_id, (sender, _) in notices.items()}
        if actual != expected[index]:
            missing = sorted(expected[index].items() - actual.items())[:4]
            unexpected = sorted(actual.items() - expected[index].items())[:4]
            raise _LoadPointFailure(
                f"session {index} missing or misrouted notices {missing}, "
                f"unexpected notices {unexpected}"
            )

    send_times = [ms(accepted - begin) for _, _, _, begin, accepted in sent]
    delivery_times = [
        ms(received[target][message_id][1] - begin)
        for message_id, _, target, begin, _ in sent
    ]
    return send_times, delivery_times, settle, retries


async def _point(ws, count, pings, timeout, poll_interval):
    tag = f"{count}-{pings}"
    server = _stack.Server(ws, {}, db=ws.path(f"{tag}.db"))
    client = _stack.Developer(ws, f"shared-{tag}", server, bindings=0, notify=False)
    server.keys = {client.name: client.enrollment_key}
    install_key = _stack.new_secret()
    config = json.loads(client.config_path.read_text())
    config["installs"] = [
        {
            "binding_key": install_key,
            "harness_instance_id": "session-pings",
        }
    ]
    # Native Windows accepts no harness socket address (wake_driver.owned_socket),
    # so the sessions are DSH sessions behind one loopback receiver. The Client
    # builds its driver list when it starts, so the receiver has to run first.
    windows = sys.platform == "win32"
    sessions = []
    # Every stop runs, last added first, even if an earlier one fails.
    with ExitStack() as cleanup:
        if windows:
            sessions = [DshSession(f"session-{index}") for index in range(count)]
            state = client.directory / "wake-state.json"
            receiver = DshReceiver(
                state,
                {session.session_id: session.received.append for session in sessions},
            )
            cleanup.callback(receiver.stop)
            receiver.start()
            config["dsh_state"] = str(state)
        cleanup.callback(server.stop)
        cleanup.callback(client.stop)
        assert_isolated_drivers(
            config, ("claude-code", "dsh") if windows else ("claude-code",)
        )
        server.start()
        # Signed in, the sessions join by themselves (docs/modules/joining.md).
        config.pop("enrollment_key", None)
        config["account_token"] = server.account_key(client.name)
        client.config_path.write_text(json.dumps(config))
        client.start()
        async with AsyncExitStack() as stack:
            calls = []
            connections = []
            for index in range(count):
                if windows:
                    # A DSH session carries its own reference on every call; the
                    # Client records the lease, so there is nothing to attach.
                    session = {"id": sessions[index].session_id, "kind": "dsh"}
                else:
                    address = client.directory / f"harness-{index}.sock"
                    # Only the harness endpoint is simulated. The IPC attachment remains live.
                    harness = await asyncio.start_unix_server(
                        lambda _reader, writer: writer.close(), address
                    )
                    await stack.enter_async_context(harness)
                    session = {"id": f"session-{index}", "kind": "claude-code"}
                    try:
                        connections.append(
                            await stack.enter_async_context(
                                attach(
                                    client.socket_path,
                                    install_key,
                                    session,
                                    str(address),
                                    _stack.new_secret(),
                                )
                            )
                        )
                    except ClientError as exc:
                        raise _LoadPointFailure(
                            f"{session['id']} attach failed ({exc.code})"
                        ) from exc
                calls.append(
                    partial(_call_session, client.socket_path, install_key, session)
                )

            async with asyncio.TaskGroup() as group:
                registrations = [
                    group.create_task(
                        invoke(
                            "register",
                            {
                                "name": f"Session {index}",
                                "description": "Exercises concurrent pings.",
                            },
                        )
                    )
                    for index, invoke in enumerate(calls)
                ]
            members = [
                registration.result()["member_id"] for registration in registrations
            ]
            if len(set(members)) != count:
                raise _LoadPointFailure("sessions share a member identity")
            room_size = min(count, SESSIONS_PER_ROOM)
            if count % room_size:
                raise ValueError("each test room must have the same number of sessions")
            rooms = []
            for index in range(0, count, room_size):
                room = await calls[index](
                    "create_room", {"name": f"Shared Client pings {len(rooms) + 1}"}
                )
                rooms.append(room["room_id"])
            async with asyncio.TaskGroup() as group:
                for index, invoke in enumerate(calls):
                    room, seat = divmod(index, room_size)
                    group.create_task(_join_room(invoke, rooms[room], join=seat != 0))

            send_times, delivery_times, settle, retries = await _traffic(
                calls, members, rooms, room_size, pings, timeout, poll_interval
            )
            if not client.proc.alive() or not server.proc.alive():
                raise _LoadPointFailure("a daemon exited during the load")
            if any(connection.is_set() for connection in connections):
                raise _LoadPointFailure("a session lost its IPC attachment")

    labels = {"sessions": count, "pings": pings, "rooms": len(rooms)}
    return [
        metric(
            BENCHMARK,
            "session_ping_send_latency",
            "ms",
            labels,
            _results.stats(send_times),
        ),
        metric(
            BENCHMARK,
            "session_ping_delivery_latency",
            "ms",
            labels,
            _results.stats(delivery_times),
        ),
        metric(
            BENCHMARK,
            "session_ping_batch_settle",
            "ms",
            labels,
            _results.single(settle),
        ),
        metric(
            BENCHMARK,
            "session_ping_retries",
            "count",
            labels,
            _results.single(sum(retries.values())),
            send_retries=retries["send_message"],
            notification_retries=retries["notifications"],
        ),
    ]


async def _isolated_point(count, pings, timeout, poll_interval):
    # Every point starts a Server on a new database. On Windows a provisioned root
    # allows one first setup, so a second database needs a root of its own.
    ws = _stack.Workspace(prefix="tu-ping-")
    try:
        return await _point(ws, count, pings, timeout, poll_interval)
    except BaseException:
        print(ws.logs(1500))
        raise
    finally:
        await asyncio.to_thread(ws.close)


async def session_pings(_ws, quick, profile):
    points = ((2, 4, 60),) if quick else WEEKLY if profile == "weekly" else NIGHTLY
    # Limit observer traffic while 50 Client watchers drain their Server inboxes.
    poll_interval = 0.5 if profile == "weekly" and not quick else 0.1
    metrics = []
    failures, slow = [], True
    for count, pings, timeout in points:
        timeout = _stack.allow(timeout)
        try:
            metrics.extend(await _isolated_point(count, pings, timeout, poll_interval))
        except* _LoadPointFailure as case_failures:
            detail = f"{count} sessions, {pings} pings: {case_failures.exceptions[0]}"
            print(detail, flush=True)
            failures.append(detail)
            slow = slow and ran_out_of_time(case_failures)
    if failures:
        raise BenchmarkFailure("\n".join(failures), metrics, too_slow=slow)
    return metrics


SESSION_PING_BENCHMARKS = {
    BENCHMARK: ("Concurrent session pings on one Client", session_pings)
}
