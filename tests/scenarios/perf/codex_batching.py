"""NP-28. Real TeamUp wake batching against a controllable Codex queue."""

import asyncio
import json
import re
import time
from contextlib import suppress
from dataclasses import dataclass
from uuid import uuid4

import httpx
from teamup_client.ipc import call

from tests.scenarios import _results, _stack
from tests.scenarios._binding_handoff import Installation
from tests.scenarios._focused_rooms import FocusedApi, until
from tests.scenarios._scenario_browser import account_cli
from tests.scenarios._shared_files import write_text
from tests.scenarios.perf import _http
from tests.scenarios.perf._progress import BenchmarkProgress
from tests.scenarios.perf.benchmarks import BenchmarkFailure, metric, ms

BENCHMARK = "NP-28"
MAX_MENTIONS = 64
MAX_RENDERED_BYTES = 36_000
ROOM_GROUP = re.compile(
    r"^Room: (.+) \(room_id (.+)\)\nmention_count: (\d+)\n\n"
    r"([\s\S]+?)\n\nRoom board v(\d+):\nRules: (.+)\nProtocol: (.+)$",
    re.MULTILINE,
)
EVENT = r"^Event: (\d+), message msg-(\d+)$"
MENTION = re.compile(
    EVENT + r"\nFrom: (.+) \(member (.+)\)\n"
    r"Message:\n([\s\S]+?)(?=\n\n---\n\nEvent: |\Z)",
    re.MULTILINE,
)


@dataclass(frozen=True)
class Load:
    name: str
    mentions: int
    rate: int
    sessions: int
    rooms: int
    versions: int
    padding: int = 0


def loads(profile, quick):
    if quick:
        return [Load("smoke", 12, 24, 2, 2, 2)]
    scale = 10 if profile == "weekly" else 1
    return [
        Load("single-room", 24 * scale, 12, 1, 1, 1),
        Load("shared-rooms", 72 * scale, 36, 2, 2, 2),
        Load("long-messages", 180 * scale, 90, 3, 4, 3, padding=3000),
    ]


@dataclass(frozen=True)
class Session:
    thread: str
    member: str


@dataclass(frozen=True)
class Room:
    id: str
    index: int
    version: int = 1

    @property
    def path(self):
        return f"/v1/rooms/{self.id}"

    @property
    def name(self):
        return f"Batch load room {self.index}"

    @property
    def board(self):
        return {
            "rules": f"Room {self.index} version {self.version} verification rules",
            "protocol": f"Room {self.index} version {self.version} reporting protocol",
        }


@dataclass(frozen=True)
class Ping:
    session: Session
    room: Room
    text: str
    started: float


class Exercise:
    def __init__(self, load, api, sender, client):
        self.load, self.api, self.sender, self.client = load, api, sender, client
        self.sessions = []
        self.rooms = []
        self.pings = {}
        self.notices = {}
        self.processed = set()
        self.settled = set()
        self.last_event = {}
        self.batch_sizes = []
        self.payload_bytes = []
        self.wake_latency = []
        self.queue_depths = []
        self.shared_contexts = 0
        self.mixed_version_batches = 0
        self.codex_records = []
        self.codex_offset = 0

    def codex_log(self):
        path = self.client.directory / "harness.jsonl"
        with suppress(FileNotFoundError), path.open("rb") as recorded:
            recorded.seek(self.codex_offset)
            for line in recorded:
                if not line.endswith(b"\n"):
                    break
                self.codex_records.append(json.loads(line))
                self.codex_offset += len(line)
        return self.codex_records

    async def invoke(self, thread, operation, **params):
        return await call(
            self.client.socket_path,
            self.client.install_key,
            operation,
            params,
            session={"id": thread, "kind": "codex"},
        )

    async def setup(self):
        for index in range(self.load.rooms):
            room = Room("", index)
            receipt = await self.api.call(
                "POST",
                "/v1/rooms",
                self.sender.token,
                json={"name": room.name, **room.board},
            )
            self.rooms.append(Room(receipt["room_id"], index))
        for index in range(self.load.sessions):
            thread = str(uuid4())
            receipt = await self.invoke(
                thread,
                "register",
                name=f"Checker {index}",
                description="Handles numbered verification requests.",
            )
            self.sessions.append(Session(thread, receipt["member_id"]))
            for room in self.rooms:
                await self.invoke(thread, "join_room", room_id=room.id)
            await self.client.owner(
                "wake",
                self.client.name,
                thread,
                "--sender",
                self.sender.member_id,
                *(f"--room={room.id}" for room in self.rooms),
            )
        for room in self.rooms:
            await self.acknowledge(room)

    async def acknowledge(self, room):
        await self.api.acknowledge(room.path, self.sender.token)
        for session in self.sessions:
            board = await self.invoke(session.thread, "get_board", room_id=room.id)
            assert board["version"] == room.version
            await self.invoke(
                session.thread, "ack_board", room_id=room.id, version=room.version
            )

    async def revise_board(self):
        current = self.rooms[0]
        room = Room(current.id, current.index, current.version + 1)
        receipt = await self.api.call(
            "POST",
            f"{room.path}/board",
            self.sender.token,
            json={"version": current.version, **room.board},
        )
        assert receipt["version"] == room.version
        self.rooms[0] = room
        await self.acknowledge(room)

    async def send(self, phase, seq):
        sessions = len(self.sessions)
        session = self.sessions[seq % sessions]
        # Each recipient's first two pings share context. Later pings span rooms.
        room = self.rooms[(seq // (2 * sessions)) % len(self.rooms)]
        key = f"batch-load-{phase}-{seq}"
        body = f"Verify artifact {key}.\nDetails follow.{'x' * self.load.padding}"
        started = time.perf_counter()
        receipt = await self.api.call(
            "POST",
            f"{room.path}/messages",
            self.sender.token,
            json={
                "text": body,
                "client_message_id": key,
                "mention_member_id": session.member,
            },
        )
        message = receipt["message_id"]
        assert message not in self.pings
        self.pings[message] = Ping(session, room, body, started)
        return message

    async def arrivals(self, phase, count):
        width = len(self.sessions)
        records_before = len(self.codex_log())
        for seed, operation in enumerate(("wake", "queue_update")):
            await asyncio.gather(
                *(self.send(phase, seed * width + offset) for offset in range(width))
            )

            async def reached_all(operation=operation):
                return {
                    row["thread"]
                    for row in self.codex_log()[records_before:]
                    if row["operation"] == operation
                } == {session.thread for session in self.sessions}

            await until(reached_all, what=f"{operation} on every thread", timeout=30)

        started = time.perf_counter()
        wave_size = max(width, self.load.rate // 10)
        for start in range(2 * width, count, wave_size):
            deadline = started + (start - 2 * width) / self.load.rate
            await asyncio.sleep(max(0, deadline - time.perf_counter()))
            await asyncio.gather(
                *(
                    self.send(phase, seq)
                    for seq in range(start, min(start + wave_size, count))
                )
            )

    async def await_notices(self):
        async def available():
            self.notices.update(
                (row["message_id"], row["event_id"])
                for row in self.client.notices()
                if row["message_id"] in self.pings
            )
            return self.notices.keys() == self.pings.keys()

        await until(
            available, what=f"all {len(self.pings)} persisted mentions", timeout=120
        )

    def queued(self, log):
        outstanding = {}
        for row in log:
            submission = row.get("submission_id")
            if (
                row["operation"] in {"wake", "queue_update"}
                and submission not in self.settled
            ):
                outstanding[submission] = row
        threads = [row["thread"] for row in outstanding.values()]
        assert len(set(threads)) == len(threads), (
            "multiple outstanding submissions in a thread"
        )
        if threads:
            self.queue_depths.append(len(threads))
        return outstanding

    def verify_input(self, row):
        text = row["text"]
        groups = list(ROOM_GROUP.finditer(text))
        assert groups, "Codex received a wake without room groups"
        assert text.count('client_message_id "wake-<event_id>"') == 1
        payload_size = len(text.encode())
        group_keys = set()
        first_events = []
        events = []
        for group in groups:
            name, room_id, count, payload, version, rules, protocol = group.groups()
            key = room_id, int(version)
            assert key not in group_keys, "duplicate room and Board version group"
            group_keys.add(key)
            entries = [match.groups() for match in MENTION.finditer(payload)]
            assert len(entries) == int(count) > 0
            group_events = []
            for event_id, message_id, role, sender, body in entries:
                event, message = int(event_id), int(message_id)
                ping = self.pings[message]
                assert ping.session.thread == row["thread"]
                assert event == self.notices[message]
                assert role == self.sender.role and sender == self.sender.member_id
                assert body == ping.text
                room = ping.room
                assert key == (room.id, room.version) and name == room.name
                assert rules == room.board["rules"] and protocol == room.board["protocol"]
                assert event not in self.processed
                self.processed.add(event)
                group_events.append(event)
                self.wake_latency.append(ms(time.perf_counter() - ping.started))
            assert group_events == sorted(group_events)
            first_events.append(group_events[0])
            events.extend(group_events)
        assert first_events == sorted(first_events)
        events.sort()
        assert 1 <= len(events) <= MAX_MENTIONS
        assert payload_size <= MAX_RENDERED_BYTES or len(events) == 1
        assert events[0] > self.last_event.get(row["thread"], 0)
        self.last_event[row["thread"]] = events[-1]
        self.shared_contexts += len(events) - len(groups)
        if len({version for _, version in group_keys}) > 1:
            self.mixed_version_batches += 1
        self.batch_sizes.append(len(events))
        self.payload_bytes.append(payload_size)
        return events

    def set_turn(self, submission, state):
        write_text(self.client.directory / f"turn-{submission}", state)

    async def consume(self, submission, queued):
        self.set_turn(submission, "inProgress")
        thread = queued["thread"]
        await self.invoke(thread, "turn_settled", outcome="interrupted")

        async def exact_turn():
            rows = self.codex_log()
            self.queued(rows)
            return next(
                (
                    row
                    for row in rows
                    if row["operation"] == "observed"
                    and row["submission_id"] == submission
                    and row["state"] == "inProgress"
                ),
                None,
            )

        received = await until(
            exact_turn, what=f"started Codex turn {submission}", timeout=25
        )
        assert received["client_id"] == queued["client_id"]
        events = self.verify_input(received)
        await self.invoke(thread, "notifications", complete_event_ids=events, limit=1)
        self.set_turn(submission, "completed")
        self.settled.add(submission)
        await self.invoke(thread, "turn_settled", outcome="completed")

    async def drain(self):
        async def next_queue():
            return self.queued(self.codex_log())

        while len(self.processed) < len(self.pings):
            outstanding = await until(
                next_queue, what="the next queued batch", timeout=25
            )
            await asyncio.gather(
                *(
                    self.consume(submission, row)
                    for submission, row in outstanding.items()
                )
            )
        assert self.processed == set(self.notices.values())

    async def audit(self, owner):
        log = self.codex_log()
        added, client_ids, prior_events = {}, set(), {}
        updates = 0
        for row in log:
            if row["operation"] not in {"wake", "queue_update"}:
                continue
            submission = row["submission_id"]
            identity = (row["thread"], row["client_id"])
            events = tuple(
                sorted(int(event) for event, _ in re.findall(EVENT, row["text"], re.MULTILINE))
            )
            if row["operation"] == "wake":
                assert submission not in added and row["client_id"] not in client_ids
                added[submission] = identity
                client_ids.add(row["client_id"])
            else:
                updates += 1
                assert identity == added[submission]
                previous = prior_events[submission]
                assert (
                    len(events) > len(previous) and events[: len(previous)] == previous
                )
            prior_events[submission] = events
        assert added.keys() == self.settled
        assert updates >= len(self.sessions) * self.load.versions
        assert len(self.processed) == self.load.mentions
        assert len(added) < len(self.processed), "each mention queued its own turn"
        assert self.shared_contexts >= len(self.sessions) * self.load.versions
        if self.load.name in {"shared-rooms", "long-messages"}:
            assert self.mixed_version_batches > 0, (
                "no batch mixed revised and original Boards"
            )
        if self.load.padding:
            assert max(self.payload_bytes) + self.load.padding > MAX_RENDERED_BYTES
        elif (
            self.load.mentions // self.load.versions // self.load.sessions
            >= MAX_MENTIONS
        ):
            assert max(self.batch_sizes) == MAX_MENTIONS
        for session in self.sessions:
            released = await self.invoke(session.thread, "release_binding")
            assert released["released"] and released["member_id"] == session.member
            token = _stack.new_secret()
            await self.api.call(
                "POST",
                f"/v1/members/{session.member}/bind",
                owner,
                json={
                    "harness_instance_id": "batch-audit",
                    "session_key": session.thread,
                    "member_token": token,
                    "connect_wake": False,
                },
            )
            page = await self.api.call(
                "GET",
                "/v1/inbox",
                token,
                params={"kinds": "mention", "unprocessed": "true"},
            )
            assert page["events"] == [], "handled mentions survived in the Server inbox"
        return len(added), updates


async def sample(ws, load, profile, mark):
    server = _stack.Server(ws, {})
    password, writer_password = _stack.new_secret(), _stack.new_secret()
    await asyncio.to_thread(
        account_cli, server, "create", "batchowner", password=password
    )
    # The sender creates and revises the rooms, so a human account owns it (#289).
    await asyncio.to_thread(
        account_cli, server, "create", "batchwriter", password=writer_password
    )
    await asyncio.to_thread(server.start)
    async with httpx.AsyncClient(
        base_url=server.url, limits=_http.limits(), trust_env=False
    ) as http:
        mark("login")
        login = await http.post(
            "/v1/auth/login", json={"username": "batchowner", "password": password}
        )
        login.raise_for_status()
        owner = login.json()["access_token"]
        login = await http.post(
            "/v1/auth/login",
            json={"username": "batchwriter", "password": writer_password},
        )
        login.raise_for_status()
        api = FocusedApi(http)
        mark("sender registration")
        sender = await api.enroll(login.json()["access_token"], "Artifact Writer")
        client = Installation(ws, "batch-client", server, owner, codex_mode="load")
        mark("Client startup")
        await asyncio.to_thread(client.start)
        try:
            exercise = Exercise(load, api, sender, client)
            mark("session and room setup")
            await exercise.setup()
            started = time.perf_counter()
            for phase in range(load.versions):
                step = f"phase {phase + 1}/{load.versions}"
                if phase:
                    mark(f"{step} Board revision")
                    await exercise.revise_board()
                mark(f"{step} arrivals")
                await exercise.arrivals(phase, load.mentions // load.versions)
                mark(f"{step} notice wait")
                await exercise.await_notices()
                mark(f"{step} drain")
                await exercise.drain()
            duration = ms(time.perf_counter() - started)
            mark("audit")
            adds, updates = await exercise.audit(owner)
        finally:
            await asyncio.to_thread(client.stop)

    labels = {
        "profile": profile,
        "load": load.name,
        "mentions": load.mentions,
        "arrival_rate": load.rate,
        "sessions": load.sessions,
        "rooms": load.rooms,
        "board_versions": load.versions,
    }
    return [
        metric(BENCHMARK, name, unit, labels, stats)
        for name, unit, stats in [
            ("codex_batch_settle", "ms", _results.single(duration)),
            ("codex_wake_latency", "ms", _results.stats(exercise.wake_latency)),
            (
                "codex_mentions_processed",
                "count",
                _results.single(len(exercise.processed)),
            ),
            ("codex_queue_adds", "count", _results.single(adds)),
            ("codex_queue_updates", "count", _results.single(updates)),
            ("codex_queue_depth", "count", _results.stats(exercise.queue_depths)),
            ("codex_batch_mentions", "count", _results.stats(exercise.batch_sizes)),
            ("codex_payload_bytes", "bytes", _results.stats(exercise.payload_bytes)),
            (
                "codex_shared_contexts",
                "count",
                _results.single(exercise.shared_contexts),
            ),
            (
                "codex_mixed_board_version_batches",
                "count",
                _results.single(exercise.mixed_version_batches),
            ),
        ]
    ]


async def batching(_ws, quick, profile):
    metrics = []
    for load in loads(profile, quick):
        progress = BenchmarkProgress(f"{BENCHMARK} {load.name}", "Server setup")
        work = None
        try:
            work = _stack.Workspace(prefix="tu-codex-")
            async with asyncio.timeout(_stack.allow(300 if profile == "weekly" else 180)):
                metrics.extend(await sample(work, load, profile, progress.stage))
        except (AssertionError, TimeoutError) as exc:
            if work is None:
                exc.add_note(progress.failure_detail(exc, include_message=False))
                raise
            detail = progress.failure_detail(exc)
            print(work.logs(2200))
            raise BenchmarkFailure(detail, metrics) from exc
        except httpx.HTTPError as exc:
            # The runner records HTTP failures as errors and keeps the traceback.
            exc.add_note(progress.failure_detail(exc))
            raise
        except Exception as exc:
            exc.add_note(progress.failure_detail(exc, include_message=False))
            raise
        finally:
            if work is not None:
                await asyncio.to_thread(work.close)
    return metrics


CODEX_BATCH_BENCHMARKS = {
    BENCHMARK: ("Codex wake batching under room mention load", batching)
}
