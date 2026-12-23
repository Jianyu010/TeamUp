"""Model-free Codex and Claude Code sessions cycling through one focused room."""

import asyncio
import json
import time
from dataclasses import dataclass
from functools import partial
from uuid import uuid4

import httpx
from teamup_client.ipc import ClientError
from teamup_client.ipc import call as ipc_call

from tests.scenarios import _results, _stack
from tests.scenarios.perf import _http
from tests.scenarios.perf.benchmarks import metric, ms

BENCHMARK = "NP-20"
HARNESS_KINDS = ("codex", "claude-code")


@dataclass(frozen=True)
class Worker:
    call: partial
    member: dict
    task: dict
    harness_kind: str
    session_key: str
    registered_from: float

    @property
    def task_params(self):
        return {"room_id": self.task["room_id"], "task_id": self.task["task_id"]}

    @property
    def note(self):
        return f"{self.member['name']} verified the result."


async def batch(calls):
    # Let all already submitted requests settle before reporting a failure.
    results = await asyncio.gather(*calls, return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            raise result
    return results


async def expect_error(operation, code):
    try:
        await operation
    except ClientError as error:
        assert error.code == code, (error.code, code, error.message)
    else:
        raise AssertionError(f"Expected IPC error {code}")


async def read(api, path, **params):
    response = await api.get(path, params=params)
    response.raise_for_status()
    return response.json()


async def register_worker(socket, installs, task):
    number = task["task_number"]
    kind = HARNESS_KINDS[(number - 1) % len(HARNESS_KINDS)]
    session_key = str(uuid4())
    call = partial(
        ipc_call,
        socket,
        installs[kind],
        session={"id": session_key, "kind": kind},
    )
    profile = {
        "name": f"{kind} worker {number}",
        "description": f"Completes focused room task {number}.",
    }
    started = time.perf_counter()
    member = await call("register", profile)
    assert {field: member[field] for field in profile} == profile
    return Worker(call, member, task, kind, session_key, started)


async def acknowledge(call, room_id):
    board = await call("get_board", {"room_id": room_id})
    version = board["version"]
    assert await call("ack_board", {"room_id": room_id, "version": version}) == {
        "version": version
    }
    return board


async def join_worker(worker, board):
    room_id = board["room_id"]
    joined = await worker.call(
        "join_room",
        {"room_id": room_id, "client_request_id": "join-focused-room"},
    )
    assert joined["room_id"] == room_id
    await expect_error(
        worker.call("join_task", worker.task_params), "board_ack_required"
    )
    assert await acknowledge(worker.call, room_id) == board


async def complete_task(worker):
    params = worker.task_params
    joined = await worker.call("join_task", params)
    assert joined["participant_member_ids"] == [worker.member["member_id"]]
    assert (joined["version"], joined["status"]) == (2, "open")

    progress = params | {"client_progress_id": "checkpoint", "note": worker.note}
    reported = await worker.call("report_progress", progress)
    assert reported["version"] == 3 and reported["last_progress_at"]
    assert await worker.call("report_progress", progress) == reported

    finished = await worker.call("finish_task", params)
    assert (finished["version"], finished["status"]) == (4, "finished")
    assert finished["finished_at"]
    return finished


async def leave_room(worker):
    room_id = worker.task["room_id"]
    assert await worker.call(
        "leave_room",
        {"room_id": room_id, "client_request_id": "leave-focused-room"},
    ) == {"room_id": room_id}
    await expect_error(worker.call("get_task", worker.task_params), "not_found")


async def retire_worker(worker, api, enrollment_key):
    member = worker.member
    retired = await worker.call("retire_identity", {})
    elapsed = ms(time.perf_counter() - worker.registered_from)
    assert retired == {
        "member_id": member["member_id"],
        "role_description": member["role_description"],
        "retired": True,
    }
    assert await worker.call("retire_identity", {}) == retired
    profile = {field: member[field] for field in ("name", "description")}
    await expect_error(worker.call("register", profile), "member_retired")
    await expect_error(
        worker.call("join_room", {"room_id": worker.task["room_id"]}), "member_retired"
    )

    # An independent Server enrollment attempt cannot recreate the stable binding.
    response = await api.post(
        "/v1/members",
        headers={"Authorization": f"Bearer {enrollment_key}"},
        json=profile
        | {
            "harness_instance_id": worker.harness_kind,
            "session_key": worker.session_key,
            "member_token": _stack.new_secret(),
        },
    )
    assert response.status_code == 409, (member["name"], response.status_code)
    assert response.json()["error"]["code"] == "member_retired"
    return elapsed


async def verify_roster(api, path, leader_row, workers, board_version):
    rows = (await read(api, path + "/members", include_membership="true"))["members"]
    assert len(rows) == 1 + len(workers), rows
    assert len({row["membership_id"] for row in rows}) == len(rows), rows
    by_id = {row["member_id"]: row for row in rows}
    assert by_id.pop(leader_row["member_id"]) == leader_row
    assert {
        member_id: row["acked_board_version"] for member_id, row in by_id.items()
    } == {worker.member["member_id"]: board_version for worker in workers}


async def verify_tasks(api, path, leader_id, workers, receipts):
    page = await read(api, path + "/tasks", limit=100)
    # The page also carries next_before and the visible counts (room-tasks.md, #311).
    assert page["tasks"] == receipts
    assert page["next_after"] is None
    assert page["total_count"] == len(receipts)
    for worker in workers:
        task_id = worker.task["task_id"]
        member_id = worker.member["member_id"]
        history = await read(api, f"{path}/tasks/{task_id}/events")
        events = history["events"]
        assert history["next_after"] is None
        assert all(event["task_id"] == task_id for event in events)
        ids = [event["event_id"] for event in events]
        assert ids == sorted(set(ids)), ids
        assert [
            (event["kind"], event["actor_member_id"], event["note"]) for event in events
        ] == [
            ("created", leader_id, None),
            ("joined", member_id, None),
            ("progress", member_id, worker.note),
            ("finished", member_id, None),
        ], worker.member["name"]


async def churn(api, developer, installs, count, cohort_size):
    leader = partial(ipc_call, developer.socket_path, developer.binding_key)
    leader_id = (
        await leader(
            "register",
            {"name": "Focused Lead", "description": "Verifies focused work."},
        )
    )["member_id"]
    parent = await leader("create_room", {"name": "Worker coordination"})
    parent_id = parent["room_id"]
    await acknowledge(leader, parent_id)
    child = await leader(
        "create_linked_room",
        {
            "parent_room_id": parent_id,
            "name": "Focused worker tasks",
            "rules": "Keep each worker's result in its own task.",
            "protocol": "Join your task, report progress, and finish it.",
            "client_request_id": "worker-child",
        },
    )
    assert child["parent_room_id"] == parent_id
    room_id = child["room_id"]
    path, parent_path = f"/v1/rooms/{room_id}", f"/v1/rooms/{parent_id}"
    board = await acknowledge(leader, room_id)
    [leader_row] = (await read(api, path + "/members", include_membership="true"))[
        "members"
    ]
    assert leader_row["member_id"] == leader_id
    parent_roster = await read(api, parent_path + "/members", include_membership="true")

    tasks = []
    for index in range(1, count + 1):
        task = await leader(
            "create_task",
            {
                "room_id": room_id,
                "client_task_id": f"worker-task-{index}",
                "title": f"Verify result {index}",
            },
        )
        assert (task["task_number"], task["creator_member_id"]) == (index, leader_id)
        tasks.append(task)
    cohorts = [tasks[i : i + cohort_size] for i in range(0, count, cohort_size)]

    # Re-enroll as the binding's own owner: the account the Client signs in with.
    owner_token = json.loads(developer.config_path.read_text())["account_token"]
    retire = partial(retire_worker, api=api, enrollment_key=owner_token)
    workers, outgoing, receipts, lifetimes = [], [], [], []
    for transition, cohort_tasks in enumerate([*cohorts, []]):
        incoming = await batch(
            register_worker(developer.socket_path, installs, task)
            for task in cohort_tasks
        )
        workers.extend(incoming)

        # Alternate the split so each harness uses both departure paths.
        leave_first = transition % 2
        leavers = outgoing[leave_first::2]
        retirees = outgoing[1 - leave_first :: 2]
        _, _, direct_lifetimes = await batch(
            (
                batch(join_worker(worker, board) for worker in incoming),
                batch(leave_room(worker) for worker in leavers),
                batch(retire(worker) for worker in retirees),
            )
        )
        lifetimes.extend(direct_lifetimes)
        await verify_roster(api, path, leader_row, incoming, board["version"])
        assert (
            await read(api, parent_path + "/members", include_membership="true")
            == parent_roster
        )

        expected_active = {
            leader_id,
            *(worker.member["member_id"] for worker in incoming),
        }
        active = (await read(api, "/v1/members"))["members"]
        assert {member["member_id"] for member in active} == expected_active | {
            worker.member["member_id"] for worker in leavers
        }
        lifetimes.extend(await batch(retire(worker) for worker in leavers))
        active = (await read(api, "/v1/members"))["members"]
        assert {member["member_id"] for member in active} == expected_active
        receipts.extend(await batch(complete_task(worker) for worker in incoming))
        outgoing = incoming

    assert len(lifetimes) == count

    assert (
        len({leader_id, *(worker.member["member_id"] for worker in workers)})
        == count + 1
    )
    rooms = (await read(api, "/v1/rooms", include_membership="true"))["rooms"]
    assert {row["room_id"]: row["leader_member_id"] for row in rooms} == {
        parent_id: leader_id,
        room_id: leader_id,
    }
    await verify_tasks(api, path, leader_id, workers, receipts)
    return lifetimes


async def focused_session_churn(ws, quick, profile):
    if quick:
        count, cohort_size = 4, 2
    elif profile == "weekly":
        count, cohort_size = 50, 10
    else:
        count, cohort_size = 8, 4
    server, (developer,) = _stack.deploy(
        ws, names=("churn",), start=False, notify=False
    )
    installs = {kind: _stack.new_secret() for kind in HARNESS_KINDS}
    config = json.loads(developer.config_path.read_text())
    config["installs"] = [
        {"harness_instance_id": kind, "binding_key": key, "auto_approve": True}
        for kind, key in installs.items()
    ]
    config["codex_command"] = []
    server.start()
    # A human account owns the leader so it holds trusted room authority (#289).
    config.pop("enrollment_key", None)
    config["account_token"] = server.account_key("churn")
    developer.config_path.write_text(json.dumps(config))
    developer.start()
    async with (
        asyncio.timeout(_stack.allow(90)),
        httpx.AsyncClient(
            base_url=server.url,
            headers={
                "Authorization": f"Bearer {developer.bindings[0]['member_token']}"
            },
            timeout=_stack.allow(10),
            limits=_http.limits(),
            trust_env=False,
        ) as api,
    ):
        lifetimes = await churn(api, developer, installs, count, cohort_size)

    return [
        metric(
            BENCHMARK,
            "focused_worker_lifecycle",
            "ms",
            {"workers": count, "cohort_size": cohort_size},
            _results.stats(lifetimes),
        )
    ]


CHURN_BENCHMARKS = {
    BENCHMARK: ("Focused-room worker session churn", focused_session_churn)
}
