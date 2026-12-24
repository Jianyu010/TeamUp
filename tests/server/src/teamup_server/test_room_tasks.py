"""HTTP contract tests for room tasks owned by Collaboration."""

import json
import socket
import sqlite3
import subprocess
import sys
from base64 import urlsafe_b64encode
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from hashlib import sha256
from time import monotonic, sleep

import httpx
import pytest
from teamup_core.collaboration import _ACCOUNT_SCHEMA, _SCHEMA, Collaboration
from teamup_server.main import create_app

from tests._env import PROCESS_START_TIMEOUT, minimal_env
from tests._source import SERVER_PYTHONPATH


def credential(label):
    return urlsafe_b64encode(sha256(label.encode()).digest()).decode().rstrip("=")


KEYS = {"alice": credential("enroll-alice"), "bob": credential("enroll-bob")}


def server_command(db_path):
    return [sys.executable, "-m", "teamup_server.main", "--db", str(db_path)]


def server_env():
    return minimal_env({
        "PYTHONPATH": SERVER_PYTHONPATH,
        "TEAMUP_ENROLLMENT_KEYS": json.dumps(KEYS),
    })


@contextmanager
def live_server(db_path):
    with socket.socket() as candidate:
        candidate.bind(("127.0.0.1", 0))
        port = candidate.getsockname()[1]
    with (
        subprocess.Popen(
            [*server_command(db_path), "--port", str(port)],
            env=server_env(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        ) as process,
        httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as client,
    ):
        try:
            deadline = monotonic() + PROCESS_START_TIMEOUT
            while monotonic() < deadline and process.poll() is None:
                try:
                    response = client.get("/v1/members/me")
                except httpx.ConnectError:
                    sleep(0.02)
                    continue
                assert response.status_code == 401
                break
            else:
                if process.poll() is not None:
                    pytest.fail(f"Server exited on startup: {process.stderr.read()}")
                pytest.fail(f"Server did not start within {PROCESS_START_TIMEOUT:g} seconds")
            yield client
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


def auth(label):
    return {"Authorization": f"Bearer {credential(label)}"}


def enroll(client, label, *, owner="alice"):
    response = client.post(
        "/v1/members",
        headers={"Authorization": f"Bearer {KEYS[owner]}"},
        json={
            "harness_instance_id": "shared-harness",
            "session_key": label,
            "name": label,
            "description": "Coordinates assigned work.",
            "member_token": credential(label),
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def post(client, label, path, **kwargs):
    return client.post(f"/v1{path}", headers=auth(label), **kwargs)


def get(client, label, path):
    return client.get(f"/v1{path}", headers=auth(label))


def error(response, status, code):
    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code


def team_room(client):
    members = {
        label: enroll(client, label, owner=owner)
        for label, owner in (
            ("sender", "alice"),
            ("target", "bob"),
            ("reader", "bob"),
        )
    }
    created = post(client, "sender", "/rooms", json={"name": "Tasks"})
    assert created.status_code == 200, created.text
    room_path = f"/rooms/{created.json()['room_id']}"
    for label in ("target", "reader"):
        assert post(client, label, f"{room_path}/join").status_code == 200
    return members, room_path


def acknowledge(client, label, room_path):
    assert get(client, label, f"{room_path}/board").status_code == 200
    response = post(client, label, f"{room_path}/board/ack", json={"version": 1})
    assert response.status_code == 200, response.text


def create(client, label, room_path, key="task-1", **body):
    payload = {"client_task_id": key, "title": "Check API", **body}
    return post(client, label, f"{room_path}/tasks", json=payload)


def test_addressed_visibility_precedes_board_ack(tmp_path):
    with live_server(tmp_path / "team.sqlite3") as client:
        members, room_path = team_room(client)
        acknowledge(client, "sender", room_path)

        created = create(
            client,
            "sender",
            room_path,
            addressed_member_ids=[members["target"]["member_id"]],
        )
        assert created.status_code == 200, created.text
        task = created.json()
        path = f"{room_path}/tasks/{task['task_id']}"
        assert task["task_number"] == 1
        assert task["participant_member_ids"] == []
        assert task["addressed_member_ids"] == [members["target"]["member_id"]]
        assert task["status"] == "open"
        assert task["version"] == 1
        assert task["stalled_since"] is None
        assert task["started_at"] is None
        assert task["last_progress_at"] is None
        assert task["finished_at"] is None

        error(get(client, "reader", path), 404, "not_found")
        error(get(client, "target", path), 409, "board_ack_required")
        error(post(client, "target", f"{path}/join"), 409, "board_ack_required")
        error(get(client, "reader", f"{room_path}/tasks"), 409, "board_ack_required")

        acknowledge(client, "target", room_path)
        acknowledge(client, "reader", room_path)
        error(get(client, "reader", path), 404, "not_found")
        assert get(client, "reader", f"{room_path}/tasks").json() == {
            "tasks": [],
            "next_after": None,
            "next_before": None,
            "total_count": 0,
            "unaddressed_count": 0,
        }
        joined = post(client, "target", f"{path}/join")
        assert joined.status_code == 200, joined.text
        assert joined.json()["participant_member_ids"] == [
            members["target"]["member_id"]
        ]
        assert joined.json()["started_at"] is not None


def test_three_member_multi_join_progress_and_finish(tmp_path):
    with live_server(tmp_path / "team.sqlite3") as client:
        members, room_path = team_room(client)
        for label in ("sender", "target", "reader"):
            acknowledge(client, label, room_path)
        task = create(client, "sender", room_path).json()
        path = f"{room_path}/tasks/{task['task_id']}"

        first = post(client, "target", f"{path}/join").json()
        started_at = first["started_at"]
        second = post(client, "reader", f"{path}/join").json()
        assert second["started_at"] == started_at
        assert second["participant_member_ids"] == sorted(
            [members["target"]["member_id"], members["reader"]["member_id"]]
        )
        assert post(client, "target", f"{path}/join").json() == second

        progress = post(
            client,
            "target",
            f"{path}/progress",
            json={"client_progress_id": "progress-1", "note": "Fixture passes"},
        )
        assert progress.status_code == 200, progress.text
        assert progress.json()["last_progress_at"] is not None
        assert progress.json()["status"] == "open"

        finished = post(client, "sender", f"{path}/finish")
        assert finished.status_code == 200, finished.text
        assert finished.json()["status"] == "finished"
        assert finished.json()["finished_at"] is not None

        assert get(client, "target", f"{room_path}/tasks?status=open").json() == {
            "tasks": [],
            "next_after": None,
            "next_before": None,
            "total_count": 0,
            "unaddressed_count": 0,
        }
        finished_page = get(client, "target", f"{room_path}/tasks?status=finished")
        assert [task["task_id"] for task in finished_page.json()["tasks"]] == [
            task["task_id"]
        ]
        events = get(client, "target", f"{path}/events").json()
        assert [event["kind"] for event in events["events"]] == [
            "created",
            "joined",
            "joined",
            "progress",
            "finished",
        ]
        assert events["events"][3]["note"] == "Fixture passes"
        assert [event["event_id"] for event in events["events"]] == sorted(
            event["event_id"] for event in events["events"]
        )

        assert post(client, "target", f"{path}/finish").json() == finished.json()
        assert post(client, "target", f"{path}/join").json()["status"] == "finished"
        error(
            post(
                client,
                "reader",
                f"{path}/progress",
                json={"client_progress_id": "late-progress", "note": "Too late"},
            ),
            409,
            "conflict",
        )
        error(post(client, "sender", f"{path}/join"), 409, "conflict")


def test_retries_are_member_scoped_and_survive_finish(tmp_path):
    with live_server(tmp_path / "team.sqlite3") as client:
        _members, room_path = team_room(client)
        for label in ("sender", "target", "reader"):
            acknowledge(client, label, room_path)
        first = create(client, "sender", room_path, key="shared").json()
        path = f"{room_path}/tasks/{first['task_id']}"
        assert create(client, "sender", room_path, key="shared").json() == first

        changed = create(client, "sender", room_path, key="shared", title="Different")
        error(changed, 409, "conflict")

        other_room = post(client, "sender", "/rooms", json={"name": "Other"}).json()
        acknowledge(client, "sender", f"/rooms/{other_room['room_id']}")
        error(
            create(
                client,
                "sender",
                f"/rooms/{other_room['room_id']}",
                key="shared",
            ),
            409,
            "conflict",
        )

        independent = create(client, "target", room_path, key="shared")
        assert independent.status_code == 200, independent.text
        assert independent.json()["task_id"] != first["task_id"]

        assert post(client, "target", f"{path}/join").status_code == 200
        progress_body = {"client_progress_id": "progress-1", "note": "First"}
        updated = post(client, "target", f"{path}/progress", json=progress_body)
        assert updated.status_code == 200, updated.text
        assert (
            post(client, "target", f"{path}/progress", json=progress_body).json()
            == updated.json()
        )
        error(
            post(
                client,
                "target",
                f"{path}/progress",
                json={"client_progress_id": "progress-1", "note": "Changed"},
            ),
            409,
            "conflict",
        )

        finished = post(client, "sender", f"{path}/finish").json()
        retried_progress = post(
            client, "target", f"{path}/progress", json=progress_body
        )
        assert retried_progress.status_code == 200, retried_progress.text
        assert retried_progress.json() == finished
        assert create(client, "sender", room_path, key="shared").json() == finished
        assert post(client, "target", f"{path}/join").json() == finished
        assert post(client, "sender", f"{path}/finish").json() == finished
        events = get(client, "target", f"{path}/events").json()["events"]
        assert [event["kind"] for event in events] == [
            "created",
            "joined",
            "progress",
            "finished",
        ]

        error(
            post(
                client,
                "target",
                f"{path}/progress",
                json={"client_progress_id": "progress-2", "note": "After finish"},
            ),
            409,
            "conflict",
        )


def test_tasks_survive_restart_on_an_existing_database(tmp_path):
    db_path = tmp_path / "team.sqlite3"
    with closing(sqlite3.connect(db_path)) as connection, connection:
        for statement in (*_SCHEMA, *_ACCOUNT_SCHEMA):
            connection.execute(statement)
        # The v4 DM fixture predates operator sessions and expiry watermarks.
        connection.execute("ALTER TABLE account_sessions DROP COLUMN purpose")
        connection.execute("ALTER TABLE rooms DROP COLUMN expired_through_message_id")
        connection.execute("ALTER TABLE dms DROP COLUMN expired_through_message_id")
        connection.execute("PRAGMA user_version = 4")

    with live_server(db_path) as client:
        _members, room_path = team_room(client)
        acknowledge(client, "sender", room_path)
        acknowledge(client, "target", room_path)
        task = create(client, "sender", room_path, key="durable").json()
        path = f"{room_path}/tasks/{task['task_id']}"
        assert post(client, "target", f"{path}/join").status_code == 200
        progress = {"client_progress_id": "progress-1", "note": "Saved"}
        updated = post(client, "target", f"{path}/progress", json=progress)
        assert updated.status_code == 200, updated.text
        events = get(client, "target", f"{path}/events").json()
        assert [event["kind"] for event in events["events"]] == [
            "created",
            "joined",
            "progress",
        ]

    with closing(sqlite3.connect(db_path)) as connection, connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 19
        assert (
            connection.execute(
                "SELECT version FROM room_task_schema WHERE singleton = 1"
            ).fetchone()[0]
            == 1
        )
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert {
            "tasks",
            "task_addressees",
            "task_participants",
            "task_events",
            "task_assignments",
        } <= tables
        # Simulate the v1 database written before directed assignments existed.
        connection.execute("DROP TABLE task_assignments")

    with live_server(db_path) as client:
        assert get(client, "target", path).json() == updated.json()
        assert (
            create(client, "sender", room_path, key="durable", assignment=None).json()
            == updated.json()
        )
        assert get(client, "target", f"{path}/events").json() == events
        assert (
            create(client, "sender", room_path, key="durable").json() == updated.json()
        )
        assert len(get(client, "target", f"{path}/events").json()["events"]) == len(
            events["events"]
        )
        second = create(client, "sender", room_path, key="task-2")
        assert second.status_code == 200, second.text
        assert second.json()["task_number"] == 2


def test_directed_assignment_creates_one_scoped_mention_across_retries(tmp_path):
    database = tmp_path / "team.sqlite3"
    with live_server(database) as client:
        members, room_path = team_room(client)
        acknowledge(client, "sender", room_path)
        acknowledge(client, "reader", room_path)
        target = members["target"]["member_id"]
        sender = members["sender"]["member_id"]
        payload = {
            "title": "Private title",
            "description": "Private description",
            "addressed_member_ids": [target, sender],
            "assignment": {"closing_criteria": "Private criteria"},
        }
        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = [
                pool.submit(create, client, "sender", room_path, **payload)
                for _ in range(2)
            ]
            responses = [attempt.result() for attempt in attempts]
        for response in responses:
            assert response.status_code == 200, response.text
        task = responses[0].json()
        assert responses[1].json() == task
        assert task["assignment"] == {"closing_criteria": "Private criteria", "eta": None}
        assert task["participant_member_ids"] == []
        assert task["started_at"] is None
        assert task["creator_member_id"] == sender
        detail = f"{room_path}/tasks/{task['task_id']}"
        error(get(client, "reader", detail), 404, "not_found")
        assert get(client, "target", "/inbox?kinds=mention").json() == {"events": []}
        acknowledge(client, "target", room_path)
        events = get(client, "target", "/inbox?kinds=mention").json()["events"]
        assert len(events) == 1
        assert events[0]["kind"] == "mention"
        message = events[0]["message"]
        assert message["mention_member_id"] == target
        assert f"Task #{task['task_number']}" in message["text"]
        assert "ETA" in message["text"]
        assert "Private" not in message["text"]
        for label in ("sender", "reader"):
            assert get(client, label, "/inbox?kinds=mention").json() == {"events": []}
        assert get(client, "target", detail).json() == task
        assert create(client, "sender", room_path, **payload).json() == task
        error(
            create(
                client,
                "sender",
                room_path,
                **{**payload, "assignment": {**payload["assignment"], "eta": "Tomorrow"}},
            ),
            409,
            "conflict",
        )
        silent = create(
            client, "sender", room_path, key="silent", addressed_member_ids=[target]
        ).json()
        assert "assignment" not in silent
        assert get(client, "target", "/inbox?kinds=mention").json()["events"] == events

    with live_server(database) as client:
        assert create(client, "sender", room_path, **payload).json() == task
        assert get(client, "target", "/inbox?kinds=mention").json()["events"] == events
        assert get(client, "target", detail).json() == task


def test_directed_assignment_validates_before_writing_anything(tmp_path):
    with live_server(tmp_path / "team.sqlite3") as client:
        members, room_path = team_room(client)
        for label in members:
            acknowledge(client, label, room_path)
        target = members["target"]["member_id"]
        sender = members["sender"]["member_id"]
        assignment = {"closing_criteria": "Checks pass", "eta": "In an hour"}
        for payload in (
            {"assignment": assignment},
            {"assignment": assignment, "addressed_member_ids": [sender]},
            {"assignment": {**assignment, "extra": True}, "addressed_member_ids": [target]},
            {"assignment": {**assignment, "eta": " "}, "addressed_member_ids": [target]},
        ):
            error(create(client, "sender", room_path, **payload), 422, "invalid_request")
        assert get(client, "sender", f"{room_path}/tasks").json()["tasks"] == []
        assert get(client, "target", "/inbox?kinds=mention").json() == {"events": []}


def test_task_desc_before_paging_validation_and_visibility_counts(tmp_path):
    with live_server(tmp_path / "team.sqlite3") as client:
        members, room_path = team_room(client)
        for label in ("sender", "target", "reader"):
            acknowledge(client, label, room_path)
        target = members["target"]["member_id"]

        # Create 5 tasks: #1 unaddressed finished, #2 addressed to target finished,
        # #3 unaddressed finished, #4 unaddressed open, #5 addressed to target open.
        for idx, (addressed, should_finish) in enumerate(
            [
                ([], True),
                ([target], True),
                ([], True),
                ([], False),
                ([target], False),
            ],
            start=1,
        ):
            created = create(
                client,
                "sender",
                room_path,
                key=f"task-{idx}",
                title=f"Task {idx}",
                addressed_member_ids=addressed,
            ).json()
            if should_finish:
                assert post(client, "sender", f"{room_path}/tasks/{created['task_id']}/finish").status_code == 200

        # Invalid parameter combinations -> 422 invalid_request
        for query in (
            "order=asc&before=3",
            "order=desc&after=1",
            "order=desc&after=0",
            "after=1&before=5",
            "order=desc&after=1&before=5",
        ):
            error(get(client, "sender", f"{room_path}/tasks?{query}"), 422, "invalid_request")

        # Descending paging for sender (sees all 3 finished tasks: #3, #2, #1)
        page1 = get(client, "sender", f"{room_path}/tasks?status=finished&order=desc&limit=2").json()
        assert [t["task_number"] for t in page1["tasks"]] == [3, 2]
        assert page1["next_after"] is None
        assert page1["next_before"] == 2
        assert page1["total_count"] == 3
        assert page1["unaddressed_count"] == 2

        page2 = get(
            client, "sender", f"{room_path}/tasks?status=finished&order=desc&before=2&limit=2"
        ).json()
        assert [t["task_number"] for t in page2["tasks"]] == [1]
        assert page2["next_after"] is None
        assert page2["next_before"] is None
        assert page2["total_count"] == 3
        assert page2["unaddressed_count"] == 2

        # Visibility-scoped counts: reader cannot see #2 (finished) or #5 (open)
        reader_fin = get(client, "reader", f"{room_path}/tasks?status=finished&order=desc").json()
        assert [t["task_number"] for t in reader_fin["tasks"]] == [3, 1]
        assert reader_fin["total_count"] == 2
        assert reader_fin["unaddressed_count"] == 2

        reader_open = get(client, "reader", f"{room_path}/tasks?status=open").json()
        assert [t["task_number"] for t in reader_open["tasks"]] == [4]
        assert reader_open["total_count"] == 1
        assert reader_open["unaddressed_count"] == 1
        assert reader_open["next_before"] is None

        reader_all = get(client, "reader", f"{room_path}/tasks").json()
        assert reader_all["total_count"] == 3
        assert reader_all["unaddressed_count"] == 3

        # Target sees all 5 tasks (3 finished, 2 open)
        target_all = get(client, "target", f"{room_path}/tasks").json()
        assert target_all["total_count"] == 5
        assert target_all["unaddressed_count"] == 3


def test_task_counts_single_pass_matches_visibility_and_board_ack(tmp_path):
    """Verify _task_counts matches _VISIBLE_TASK + _require_current_board across a mixed fixture."""
    with live_server(tmp_path / "team.sqlite3") as client:
        members, room_path = team_room(client)
        for label in ("sender", "target"):
            acknowledge(client, label, room_path)
        target = members["target"]["member_id"]
        viewer = members["reader"]["member_id"]

        # Unacked reader cannot list tasks or read counts
        error(get(client, "reader", f"{room_path}/tasks?status=open"), 409, "board_ack_required")
        acknowledge(client, "reader", room_path)

        # Mixed fixture: open/finished x (unaddressed / addressed-to-viewer / created-by-viewer / invisible)
        fixture = [
            ("sender", [], False),            # open, unaddressed -> visible to reader, unaddressed
            ("sender", [viewer], False),      # open, addressed to reader -> visible, addressed
            ("reader", [target], False),      # open, created by reader for target -> visible, addressed
            ("sender", [target], False),      # open, sender->target -> invisible to reader
            ("sender", [], True),             # finished, unaddressed -> visible to reader, unaddressed
            ("sender", [viewer], True),       # finished, addressed to reader -> visible, addressed
            ("reader", [target], True),       # finished, created by reader for target -> visible, addressed
            ("sender", [target], True),       # finished, sender->target -> invisible to reader
        ]
        for idx, (creator, addressed, should_finish) in enumerate(fixture, start=1):
            created = create(
                client,
                creator,
                room_path,
                key=f"mix-{idx}",
                title=f"Mix {idx}",
                addressed_member_ids=addressed,
            ).json()
            if should_finish:
                assert (
                    post(client, creator, f"{room_path}/tasks/{created['task_id']}/finish").status_code
                    == 200
                )

        # For every status filter, total_count and unaddressed_count must exactly match the visible list
        for status_param, expected_total, expected_unaddressed in (
            ("status=open", 3, 1),
            ("status=finished", 3, 1),
            ("", 6, 2),
        ):
            suffix = f"?{status_param}" if status_param else ""
            body = get(client, "reader", f"{room_path}/tasks{suffix}").json()
            assert len(body["tasks"]) == expected_total
            assert body["total_count"] == expected_total
            assert body["unaddressed_count"] == expected_unaddressed
            assert sum(1 for t in body["tasks"] if not t["addressed_member_ids"]) == expected_unaddressed


def test_task_counts_opt_in_via_include_counts(tmp_path, monkeypatch):
    """Verify _task_counts runs by default (including continuations) and is skipped only when include_counts=false."""
    import asyncio

    calls = 0
    original_task_counts = Collaboration._task_counts

    def spy_task_counts(connection, room_id, member_id):
        nonlocal calls
        calls += 1
        return original_task_counts(connection, room_id, member_id)

    monkeypatch.setattr(Collaboration, "_task_counts", staticmethod(spy_task_counts))

    async def scenario():
        nonlocal calls
        app = create_app(tmp_path / "team.sqlite3", enrollment_keys=KEYS)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://teamup.test"
        ) as client:
            members = {}
            for label, owner in (("sender", "alice"), ("target", "bob"), ("reader", "bob")):
                resp = await client.post(
                    "/v1/members",
                    headers={"Authorization": f"Bearer {KEYS[owner]}"},
                    json={
                        "harness_instance_id": "shared-harness",
                        "session_key": label,
                        "name": label,
                        "description": "Coordinates assigned work.",
                        "member_token": credential(label),
                    },
                )
                assert resp.status_code == 200, resp.text
                members[label] = resp.json()

            room = (
                await client.post(
                    "/v1/rooms",
                    headers=auth("sender"),
                    json={"name": "counts-room"},
                )
            ).json()
            room_path = f"/v1/rooms/{room['room_id']}"
            for label in ("target", "reader"):
                assert (
                    await client.post(f"{room_path}/join", headers=auth(label))
                ).status_code == 200
            for label in ("sender", "target"):
                assert (
                    await client.get(f"{room_path}/board", headers=auth(label))
                ).status_code == 200
                assert (
                    await client.post(
                        f"{room_path}/board/ack", headers=auth(label), json={"version": 1}
                    )
                ).status_code == 200

            # Unacked reader still gets 409 board_ack_required regardless of include_counts
            for query in ("", "?include_counts=false", "?after=1&limit=2&include_counts=false"):
                unacked = await client.get(f"{room_path}/tasks{query}", headers=auth("reader"))
                error(unacked, 409, "board_ack_required")
                assert calls == 0

            assert (
                await client.get(f"{room_path}/board", headers=auth("reader"))
            ).status_code == 200
            assert (
                await client.post(
                    f"{room_path}/board/ack", headers=auth("reader"), json={"version": 1}
                )
            ).status_code == 200

            target_id = members["target"]["member_id"]
            for idx, addressed in enumerate(([], [target_id], [], []), start=1):
                resp = await client.post(
                    f"{room_path}/tasks",
                    headers=auth("sender"),
                    json={
                        "client_task_id": f"k-{idx}",
                        "title": f"Task {idx}",
                        "addressed_member_ids": addressed,
                    },
                )
                assert resp.status_code == 200, resp.text

            # First pages and continuation pages without include_counts=false compute counts (backward compatible)
            for query in (
                "",
                "?after=0&limit=2",
                "?order=asc&after=0&limit=2",
                "?order=desc&limit=2",
                "?after=1&limit=2",
                "?order=asc&after=1&limit=2",
                "?order=desc&before=4&limit=2",
                "?order=desc&before=4&limit=2&include_counts=true",
            ):
                calls = 0
                body = (
                    await client.get(f"{room_path}/tasks{query}", headers=auth("reader"))
                ).json()
                assert calls == 1, f"Expected 1 _task_counts call for {query!r}, got {calls}"
                assert body["total_count"] == 3
                assert body["unaddressed_count"] == 3
                assert len(body["tasks"]) > 0

            # Continuation pages with include_counts=false skip _task_counts and return null
            for query in (
                "?after=1&limit=2&include_counts=false",
                "?order=asc&after=1&limit=2&include_counts=false",
                "?order=desc&before=4&limit=2&include_counts=false",
            ):
                calls = 0
                body = (
                    await client.get(f"{room_path}/tasks{query}", headers=auth("reader"))
                ).json()
                assert calls == 0, f"Expected 0 _task_counts calls for {query!r}, got {calls}"
                assert body["total_count"] is None
                assert body["unaddressed_count"] is None
                assert len(body["tasks"]) > 0

    asyncio.run(scenario())


def test_addressed_task_numbers_union_counts_and_authorization(tmp_path):
    """Addressed numbers are scoped like the task list and give an exact multi-session union."""
    with live_server(tmp_path / "team.sqlite3") as client:
        members, room_path = team_room(client)
        numbers_path = f"{room_path}/addressed-task-numbers"
        for label in ("sender", "target"):
            acknowledge(client, label, room_path)
        target = members["target"]["member_id"]
        viewer = members["reader"]["member_id"]

        # Board acknowledgment is enforced before the read.
        error(get(client, "reader", f"{numbers_path}?status=finished"), 409, "board_ack_required")
        acknowledge(client, "reader", room_path)

        fixture = [
            ("sender", []),          # 1 unaddressed: visible to everyone
            ("sender", [viewer]),    # 2 sender + reader
            ("reader", [target]),    # 3 reader + target (reader created it)
            ("sender", [target]),    # 4 sender + target, invisible to reader
            ("sender", []),          # 5 unaddressed
        ]
        for idx, (creator, addressed) in enumerate(fixture, start=1):
            created = create(
                client, creator, room_path, key=f"n-{idx}", title=f"N {idx}",
                addressed_member_ids=addressed,
            ).json()
            finish = post(client, creator, f"{room_path}/tasks/{created['task_id']}/finish")
            assert finish.status_code == 200, finish.text
        create(client, "sender", room_path, key="open-1", addressed_member_ids=[viewer])

        expected = {"sender": [2, 4], "target": [3, 4], "reader": [2, 3]}
        for label, numbers in expected.items():
            body = get(client, label, f"{numbers_path}?status=finished").json()
            assert body == {"task_numbers": numbers, "next_after": None, "unaddressed_count": 2}
            listed = get(client, label, f"{room_path}/tasks?status=finished").json()
            assert listed["total_count"] == listed["unaddressed_count"] + len(numbers)
        union = set().union(*expected.values())
        assert 2 + len(union) == 5

        assert get(client, "reader", f"{numbers_path}?status=open").json()["task_numbers"] == [6]

        # Paging: unaddressed_count only on the first page, cursor is exclusive.
        first = get(client, "sender", f"{numbers_path}?status=finished&limit=1").json()
        assert first == {"task_numbers": [2], "next_after": 2, "unaddressed_count": 2}
        second = get(client, "sender", f"{numbers_path}?status=finished&after=2&limit=1").json()
        assert second == {"task_numbers": [4], "next_after": None, "unaddressed_count": None}

        for query in ("", "?status=bogus", "?status=open&limit=0", "?status=open&limit=5001",
                      "?status=open&after=-1"):
            error(get(client, "reader", f"{numbers_path}{query}"), 422, "invalid_request")

        # Non-members get the same not_found as a missing room.
        enroll(client, "outsider", owner="bob")
        error(get(client, "outsider", f"{numbers_path}?status=finished"), 404, "not_found")


def test_finish_accepts_an_outcome_and_still_accepts_the_empty_finish(tmp_path):
    db_path = tmp_path / "team.sqlite3"
    with live_server(db_path) as client:
        members, room_path = team_room(client)
        for label in ("sender", "target", "reader"):
            acknowledge(client, label, room_path)
        assert get(client, "sender", "/sync/capabilities").json()["task_outcomes"] is True

        def task(key):
            created = create(client, "target", room_path, key=key).json()
            return created, f"{room_path}/tasks/{created['task_id']}"

        # The request every earlier Client sends: no body, no claim about the outcome.
        old, old_path = task("old-client")
        plain = post(client, "target", f"{old_path}/finish")
        assert plain.status_code == 200, plain.text
        assert (plain.json()["status"], plain.json()["outcome"]) == ("finished", None)
        assert plain.json()["finished_by_member_id"] == members["target"]["member_id"]
        assert post(client, "target", f"{old_path}/finish").json() == plain.json()
        _, empty_path = task("empty-object")
        assert post(client, "target", f"{empty_path}/finish", json={}).json()["outcome"] is None

        stale, stale_path = task("stale")
        for invalid in (
            {"outcome": None},
            {"outcome": "stale", "outcome_reason": "Stopped"},
            {"outcome": "stale", "expected_version": 1},
            {"outcome": "stale", "outcome_reason": "Stopped", "expected_version": 1, "note": "x"},
            {"outcome": "stale", "outcome_reason": "Stopped", "expected_version": "1"},
            {"outcome_reason": "Stopped"},
            {"reason": "Stopped"},
            {"outcome": "completed", "outcome_reason": "x" * 501},
        ):
            error(post(client, "target", f"{stale_path}/finish", json=invalid), 422, "invalid_request")
        assert get(client, "target", stale_path).json() == stale

        close = {"outcome": "stale", "outcome_reason": "Owner left", "expected_version": 1}
        # Nobody but the creator may close it here: this room's leader was enrolled
        # without a trusted human account, so it holds no privileged authority.
        error(post(client, "reader", f"{stale_path}/finish", json=close), 404, "not_found")
        error(post(client, "sender", f"{stale_path}/finish", json=close), 404, "not_found")
        error(post(client, "sender", f"{stale_path}/finish"), 404, "not_found")
        error(
            post(client, "target", f"{stale_path}/finish", json={**close, "expected_version": 2}),
            409,
            "conflict",
        )
        assert get(client, "target", stale_path).json() == stale
        closed = post(client, "target", f"{stale_path}/finish", json=close)
        assert closed.status_code == 200, closed.text
        assert (closed.json()["status"], closed.json()["outcome"], closed.json()["outcome_reason"]) == (
            "finished", "stale", "Owner left",
        )
        assert closed.json()["finished_by_member_id"] == members["target"]["member_id"]
        assert post(client, "target", f"{stale_path}/finish", json=close).json() == closed.json()
        error(
            post(client, "target", f"{stale_path}/finish", json={"outcome": "completed"}),
            409,
            "conflict",
        )
        events = get(client, "target", f"{stale_path}/events").json()["events"]
        assert [(event["kind"], event["outcome"], event["outcome_reason"]) for event in events] == [
            ("created", None, None), ("finished", "stale", "Owner left"),
        ]
        # An addressed task the leader cannot see answers as a missing one.
        hidden = create(
            client, "target", room_path, key="hidden",
            addressed_member_ids=[members["reader"]["member_id"]],
        ).json()
        hidden_path = f"{room_path}/tasks/{hidden['task_id']}"
        error(get(client, "sender", hidden_path), 404, "not_found")
        error(post(client, "sender", f"{hidden_path}/finish", json=close), 404, "not_found")
        # A malformed finish is refused by shape before access to the task is examined.
        error(
            post(client, "sender", f"{hidden_path}/finish", json={"outcome": "stale"}),
            422,
            "invalid_request",
        )
        assert get(client, "target", hidden_path).json() == hidden

        finished = get(client, "target", f"{room_path}/tasks?status=finished").json()
        assert [task["outcome"] for task in finished["tasks"]] == [None, None, "stale"]
        assert finished["total_count"] == 3

    # A restart keeps the outcome and the tasks that never had one.
    with live_server(db_path) as client:
        assert get(client, "target", stale_path).json() == closed.json()
        assert get(client, "target", old_path).json() == plain.json()


def test_inactive_for_is_validated_and_echoed(tmp_path):
    db_path = tmp_path / "team.sqlite3"
    with live_server(db_path) as client:
        _, room_path = team_room(client)
        for label in ("sender", "target", "reader"):
            acknowledge(client, label, room_path)
        quiet = create(client, "sender", room_path, key="quiet").json()
        fresh = create(client, "sender", room_path, key="fresh").json()
        assert quiet["last_activity_at"] == quiet["created_at"]
        for query in (
            "inactive_for=60",
            "status=finished&inactive_for=60",
            "status=open&inactive_for=0",
            "status=open&inactive_for=31536001",
            "status=open&inactive_for=soon",
        ):
            error(get(client, "sender", f"{room_path}/tasks?{query}"), 422, "invalid_request")
        with closing(sqlite3.connect(db_path)) as connection:
            connection.execute(
                "UPDATE tasks SET created_at = '2026-01-01T00:00:00Z' WHERE task_id = ?",
                (quiet["task_id"],),
            )
            connection.commit()
        page = get(client, "reader", f"{room_path}/tasks?status=open&inactive_for=86400").json()
        assert [task["task_id"] for task in page["tasks"]] == [quiet["task_id"]]
        assert page["tasks"][0]["last_activity_at"] == "2026-01-01T00:00:00Z"
        assert page["tasks"][0]["stalled_since"] is None  # No stall policy is configured.
        assert (page["total_count"], page["inactive_for"]) == (1, 86400)
        unfiltered = get(client, "reader", f"{room_path}/tasks?status=open").json()
        assert [task["task_id"] for task in unfiltered["tasks"]] == [
            quiet["task_id"], fresh["task_id"],
        ]
        assert "inactive_for" not in unfiltered
