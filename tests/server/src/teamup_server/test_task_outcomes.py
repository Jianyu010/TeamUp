"""Task outcomes, the leader's close and quiet open tasks (room-tasks.md#task-outcomes)."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta
from functools import partial
from threading import Barrier

import pytest
from teamup_core.collaboration import Collaboration, CollaborationError
from teamup_server.gateway import _RoomCommand
from test_contract import KEYS
from test_room_deputies import Roles
from test_room_leadership import race


class Tasks(Roles):
    """A room led by ``original`` with a manual clock and task shorthands."""

    def member(self, name, **kwargs):
        token = self.add(name, **kwargs)
        self.ack(token)
        return token

    def task(self, by, key="task", addressed=None, title="Check API"):
        return self.db.create_task(
            self.tokens[by], self.room, key, title, None,
            [self.id(self.tokens[name]) for name in addressed or ()],
        )

    def get(self, name, task):
        return self.db.get_task(self.tokens[name], self.room, task["task_id"])

    def join(self, name, task):  # type: ignore[override]
        return self.db.join_task(self.tokens[name], self.room, task["task_id"])

    def progress(self, name, task, key="progress", note="Fixture passes"):
        return self.db.report_progress(self.tokens[name], self.room, task["task_id"], key, note)

    def finish(self, name, task, **fields):
        return self.db.finish_task(self.tokens[name], self.room, task["task_id"], **fields)

    def close(self, name, task, outcome="stale", reason="Nobody is continuing this", version=None):
        if version is None:
            version = self.get(name, task)["version"]
        return self.finish(
            name, task, outcome=outcome, outcome_reason=reason, expected_version=version
        )

    def events(self, name, task):
        return self.db.task_history(self.tokens[name], self.room, task["task_id"])["events"]

    def listed(self, name, **filters):
        return self.db.list_tasks(self.tokens[name], self.room, **filters)

    def refused(self, code, action):
        with pytest.raises(CollaborationError) as raised:
            action()
        assert raised.value.code == code


@pytest.fixture
def tasks(tmp_path):
    team = Tasks(tmp_path / "outcomes.sqlite3")
    team.ack(team.leader)
    return team


def test_each_outcome_is_recorded_on_the_task_and_its_finished_event(tasks):
    worker = tasks.member("worker")
    plain = tasks.task("worker", "plain")
    assert (plain["outcome"], plain["outcome_reason"], plain["finished_by_member_id"]) == (
        None, None, None,
    )
    done = tasks.finish("worker", plain)
    # The finish every earlier Client sends claims nothing about how the work ended.
    assert (done["status"], done["outcome"], done["outcome_reason"]) == ("finished", None, None)
    assert done["finished_by_member_id"] == tasks.id(worker)
    assert tasks.events("worker", plain)[-1] == {
        **tasks.events("worker", plain)[-1],
        "kind": "finished", "outcome": None, "outcome_reason": None,
    }

    completed = tasks.finish("worker", tasks.task("worker", "done"), outcome="completed")
    assert (completed["outcome"], completed["outcome_reason"]) == ("completed", None)
    noted = tasks.finish(
        "worker", tasks.task("worker", "noted"), outcome="completed", outcome_reason="Shipped in 1.4"
    )
    assert (noted["outcome"], noted["outcome_reason"]) == ("completed", "Shipped in 1.4")

    for outcome in ("stale", "superseded"):
        task = tasks.task("worker", outcome)
        tasks.join("worker", task)
        closed = tasks.close("worker", task, outcome, "Replaced by task 9")
        assert closed["status"] == "finished"  # Still one of the two statuses.
        assert (closed["outcome"], closed["outcome_reason"]) == (outcome, "Replaced by task 9")
        created, joined, finished = tasks.events("worker", task)
        assert (created["outcome"], joined["outcome"], joined["outcome_reason"]) == (None, None, None)
        assert (finished["kind"], finished["outcome"], finished["outcome_reason"]) == (
            "finished", outcome, "Replaced by task 9",
        )
    # Filters and counts treat every outcome as finished, and nothing as a third state.
    page = tasks.listed("worker", status="finished")
    assert [task["outcome"] for task in page["tasks"]] == [
        None, "completed", "completed", "stale", "superseded",
    ]
    assert page["total_count"] == 5
    assert tasks.listed("worker", status="open")["total_count"] == 0


@pytest.mark.parametrize(
    "fields",
    [
        {"outcome": "abandoned"},
        {"outcome_reason": "No outcome named"},
        {"outcome": "completed", "outcome_reason": "   "},
        {"outcome": "completed", "outcome_reason": "x" * 501},
        {"outcome": "stale", "expected_version": 1},  # No reason.
        {"outcome": "stale", "outcome_reason": "Stopped"},  # No version.
        {"outcome": "superseded", "outcome_reason": "Replaced"},
        {"outcome": "completed", "expected_version": 0},
        {"outcome": "completed", "expected_version": True},
    ],
)
def test_invalid_finish_fields_change_nothing(tasks, fields):
    tasks.member("worker")
    task = tasks.task("worker")
    tasks.refused("invalid_request", lambda: tasks.finish("worker", task, **fields))
    assert tasks.get("worker", task) == task


def test_the_leader_closes_a_visible_task_without_completing_it(tasks):
    worker = tasks.member("worker")
    tasks.member("bystander")
    task = tasks.task("worker")
    tasks.join("worker", task)
    # A member with no authority still cannot finish someone else's task, whatever it sends.
    tasks.refused("not_found", lambda: tasks.finish("bystander", task))
    tasks.refused("not_found", lambda: tasks.close("bystander", task))
    # The leader is neither creator nor participant: it may close, never attest completion.
    tasks.refused("not_found", lambda: tasks.finish("original", task))
    tasks.refused("not_found", lambda: tasks.finish("original", task, outcome="completed"))
    assert tasks.get("worker", task)["status"] == "open"

    closed = tasks.close("original", task, "stale", "Owner left the project")
    assert (closed["status"], closed["outcome"], closed["outcome_reason"]) == (
        "finished", "stale", "Owner left the project",
    )
    assert closed["finished_by_member_id"] == tasks.id(tasks.leader) != tasks.id(worker)
    assert tasks.events("worker", task)[-1]["actor_member_id"] == tasks.id(tasks.leader)
    # The participant learns how it ended; its progress is refused like any after a finish.
    assert tasks.get("worker", task)["outcome"] == "stale"
    tasks.refused("conflict", lambda: tasks.progress("worker", task))


def test_a_leaders_close_reaches_the_creator_and_participants_without_a_notice(tasks):
    """No notice is sent, so the close must arrive through the reads members already make."""
    tasks.member("creator")
    tasks.member("helper")
    tasks.member("bystander")
    task = tasks.task("creator")
    tasks.join("helper", task)
    cursors = {}
    for name in ("creator", "helper", "bystander"):
        first = tasks.db.sync_room(
            tasks.tokens[name], tasks.room, tasks.id(tasks.tokens[name]), tasks.membership(name), None
        )
        cursors[name] = first["next_cursor"]
        assert [c["record"]["status"] for c in first["changes"] if c["collection"] == "tasks"] == ["open"]

    closed = tasks.close("original", task, reason="Paused until the audit ends")
    leader = tasks.id(tasks.leader)

    for name in ("creator", "helper", "bystander"):
        token = tasks.tokens[name]
        # The next incremental room sync carries the finished task with how it ended and who closed it.
        page = tasks.db.sync_room(token, tasks.room, tasks.id(token), tasks.membership(name), cursors[name])
        (change,) = [c for c in page["changes"] if c["collection"] == "tasks"]
        assert change["entity_id"] == task["task_id"]
        assert change["record"] == closed
        assert (
            change["record"]["status"], change["record"]["outcome"],
            change["record"]["outcome_reason"], change["record"]["finished_by_member_id"],
        ) == ("finished", "stale", "Paused until the audit ends", leader)
        assert (page["task_counts"]["open"], page["task_counts"]["finished"]) == (0, 1)
        # The task left their open list and is in their finished list, unchanged otherwise.
        assert tasks.listed(name, status="open")["tasks"] == []
        assert tasks.listed(name, status="finished")["tasks"] == [closed]
        assert tasks.get(name, task) == closed
        # Its history names the leader, the outcome and the reason.
        last = tasks.events(name, task)[-1]
        assert (last["kind"], last["actor_member_id"], last["outcome"], last["outcome_reason"]) == (
            "finished", leader, "stale", "Paused until the audit ends",
        )
    # A participant who tries to keep working learns at once that the task is closed.
    tasks.refused("conflict", lambda: tasks.progress("helper", task, key="late"))


def test_leadership_gives_no_access_to_an_addressed_task(tasks):
    tasks.member("worker")
    tasks.member("assignee")
    private = tasks.task("worker", "private", addressed=["assignee"])
    version = private["version"]
    # Reading and closing answer the same way a missing task does.
    tasks.refused("not_found", lambda: tasks.get("original", private))
    tasks.refused("not_found", lambda: tasks.close("original", private, version=version))
    tasks.refused("not_found", lambda: tasks.finish("original", private))
    tasks.refused("not_found", lambda: tasks.events("original", private))
    assert tasks.get("worker", private) == private
    tasks.now += timedelta(days=30)
    quiet = tasks.listed("original", status="open", inactive_for=3600)
    assert (quiet["tasks"], quiet["total_count"], quiet["unaddressed_count"]) == ([], 0, 0)
    # A task addressed to the leader is one it can already see, so it may close that.
    mine = tasks.task("worker", "mine", addressed=["original"])
    assert tasks.close("original", mine)["outcome"] == "stale"


@pytest.mark.parametrize(
    ("available", "closer"),
    [
        (("original", "deputy", "spare"), "original"),
        (("deputy", "spare"), "deputy"),
        (("spare",), "original"),  # Emergency deputy acts; authority stays with the leader.
    ],
)
def test_only_acting_privileged_authority_closes(tasks, available, closer):
    tasks.member("deputy")
    tasks.member("spare")
    tasks.member("worker")
    tasks.appoint("deputy")
    task = tasks.task("worker")
    tasks.tick(*available)
    tasks.settle(*available)
    for name in ("original", "deputy", "spare"):
        if name != closer:
            tasks.refused("not_found", lambda name=name: tasks.close(name, task))
    assert tasks.get("worker", task)["status"] == "open"
    assert tasks.close(closer, task)["finished_by_member_id"] == tasks.id(tasks.tokens[closer])


def test_a_close_is_idempotent_and_a_different_outcome_conflicts(tasks):
    tasks.member("worker")
    task = tasks.task("worker")
    tasks.join("worker", task)
    version = tasks.get("worker", task)["version"]
    closed = tasks.close("original", task, "stale", "Paused indefinitely", version=version)
    # The identical request again, with the version it first read: same task, no new event.
    assert tasks.close("original", task, "stale", "Paused indefinitely", version=version) == closed
    assert tasks.close("worker", task, "stale", "Paused indefinitely", version=version) == closed
    # A plain finish from an eligible member stays an idempotent success and shows the outcome.
    assert tasks.finish("worker", task) == closed
    for fields in (
        {"outcome": "completed"},
        {"outcome": "superseded", "outcome_reason": "Paused indefinitely", "expected_version": version},
        {"outcome": "stale", "outcome_reason": "Another reason", "expected_version": version},
    ):
        tasks.refused("conflict", lambda fields=fields: tasks.finish("worker", task, **fields))
    assert tasks.get("worker", task) == closed
    assert [event["kind"] for event in tasks.events("worker", task)] == [
        "created", "joined", "finished",
    ]
    # No outcome is ever added to a task that finished without one.
    plain = tasks.task("worker", "plain")
    finished = tasks.finish("worker", plain)
    tasks.refused("conflict", lambda: tasks.finish("worker", plain, outcome="completed"))
    assert tasks.get("worker", plain) == finished
    # Restart: the retry still succeeds and still writes nothing.
    tasks.restart()
    assert tasks.close("original", task, "stale", "Paused indefinitely", version=version) == closed
    assert len(tasks.events("worker", task)) == 3


def test_authority_lost_before_a_new_request_is_refused(tasks):
    tasks.member("worker")
    successor = tasks.member("successor")
    task = tasks.task("worker")
    version = task["version"]
    closed = tasks.close("original", task, version=version)
    row, = [
        row for row in tasks.candidates()["candidates"] if row["member_id"] == tasks.id(successor)
    ]
    tasks.handoff(
        tasks.leadership()["leadership_epoch"], "choose",
        member_id=row["member_id"], membership_id=row["membership_id"],
    )
    # The former leader's retry is a new request: nothing is granted from an earlier time.
    tasks.refused("not_found", lambda: tasks.close("original", task, version=version))
    assert tasks.get("worker", task) == closed
    other = tasks.task("worker", "other")
    tasks.refused("not_found", lambda: tasks.close("original", other))
    assert tasks.close("successor", other)["finished_by_member_id"] == tasks.id(successor)


def test_progress_before_a_close_refuses_the_close(tasks):
    tasks.member("worker")
    task = tasks.task("worker")
    read = tasks.join("worker", task)
    tasks.progress("worker", task)
    # The leader decided on the state it read; the work has moved since.
    tasks.refused("conflict", lambda: tasks.close("original", task, version=read["version"]))
    current = tasks.get("worker", task)
    assert (current["status"], current["outcome"]) == ("open", None)
    # A join moves the version too.
    tasks.member("second")
    stale_version = current["version"]
    tasks.join("second", task)
    tasks.refused("conflict", lambda: tasks.close("original", task, version=stale_version))
    # A completed finish may omit the version and then follows the progress.
    assert tasks.finish("worker", task, outcome="completed")["outcome"] == "completed"
    # With a matching version the same holds for completed.
    again = tasks.task("worker", "again")
    tasks.refused(
        "conflict",
        lambda: tasks.finish("worker", again, outcome="completed", expected_version=again["version"] + 1),
    )


def test_concurrent_progress_and_close_commit_in_one_order(tasks):
    tasks.member("worker")
    for round_number in range(12):
        task = tasks.task("worker", f"race-{round_number}")
        version = tasks.join("worker", task)["version"]
        together = Barrier(2)
        with ThreadPoolExecutor(max_workers=2) as pool:
            progressed = pool.submit(
                race, together, partial(tasks.progress, "worker", task, f"p-{round_number}")
            )
            closed = pool.submit(
                race, together, partial(tasks.close, "original", task, version=version)
            )
            progressed, closed = progressed.result(), closed.result()
        final = tasks.get("worker", task)
        kinds = [event["kind"] for event in tasks.events("worker", task)]
        # Exactly one of the two wins, and the loser is told so.
        if closed == "conflict":
            assert isinstance(progressed, dict)
            assert (final["status"], final["outcome"]) == ("open", None)
            assert kinds == ["created", "joined", "progress"]
        else:
            assert progressed == "conflict"
            assert (final["status"], final["outcome"]) == ("finished", "stale")
            assert kinds == ["created", "joined", "finished"]


def test_two_closers_record_exactly_one_outcome(tasks):
    tasks.member("worker")
    for round_number in range(8):
        task = tasks.task("worker", f"two-{round_number}")
        together = Barrier(2)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(
                race, together,
                partial(tasks.close, "original", task, "stale", "Stopped", task["version"]),
            )
            second = pool.submit(
                race, together,
                partial(tasks.close, "worker", task, "superseded", "See task 2", task["version"]),
            )
            results = [first.result(), second.result()]
        assert sorted(isinstance(result, dict) for result in results) == [False, True]
        assert "conflict" in results
        final = tasks.get("worker", task)
        winner = next(result for result in results if isinstance(result, dict))
        assert final == winner
        assert [event["kind"] for event in tasks.events("worker", task)].count("finished") == 1


def test_tasks_finished_before_outcomes_existed_have_no_recorded_outcome(tasks):
    worker = tasks.member("worker")
    old = tasks.task("worker", "old")
    tasks.join("worker", old)
    finished = tasks.finish("worker", old)
    events = tasks.events("worker", old)
    still_open = tasks.task("worker", "open")
    # The database as an earlier Server wrote it: no outcome table at all.
    with closing(sqlite3.connect(tasks.path)) as connection:
        connection.execute("DROP TABLE task_outcomes")
        connection.commit()
    tasks.restart()
    with closing(sqlite3.connect(tasks.path)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM task_outcomes").fetchone()[0] == 0
        assert connection.execute(
            "SELECT version FROM room_task_schema"
        ).fetchone()[0] == 1
    read = tasks.get("worker", old)
    assert read == finished
    assert (read["status"], read["outcome"], read["outcome_reason"]) == ("finished", None, None)
    assert read["finished_by_member_id"] == tasks.id(worker)  # From the event it already had.
    assert tasks.events("worker", old) == events
    assert events[-1]["outcome"] is None
    # Reading and listing wrote nothing: nothing is backfilled as completed.
    assert [task["outcome"] for task in tasks.listed("worker", status="finished")["tasks"]] == [None]
    with closing(sqlite3.connect(tasks.path)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM task_outcomes").fetchone()[0] == 0
    # New closes work on the upgraded database and survive another restart.
    closed = tasks.close("original", still_open)
    tasks.restart()
    assert tasks.get("worker", still_open) == closed


def test_a_binary_without_outcomes_can_still_delete_tasks(tasks):
    tasks.member("worker")
    task = tasks.task("worker")
    tasks.close("worker", task, "stale", "Private reason")
    with closing(sqlite3.connect(tasks.path)) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        # An older purge knows every task table except the outcomes.
        for table in ("task_events", "task_participants", "task_addressees", "task_retries"):
            connection.execute(f"DELETE FROM {table} WHERE task_id = ?", (task["task_id"],))
        connection.execute("DELETE FROM tasks WHERE task_id = ?", (task["task_id"],))
        connection.commit()
        assert connection.execute("SELECT COUNT(*) FROM task_outcomes").fetchone()[0] == 0


def test_every_page_of_every_ordering_holds_only_quiet_tasks(tasks):
    """Quiet and active tasks alternate, so a page that forgot the filter shows an active one."""
    tasks.member("worker")
    tasks.member("assignee")
    made = [
        tasks.task("worker", f"task-{number}", addressed=["assignee"] if number % 3 == 0 else None)
        for number in range(12)
    ]
    tasks.now += timedelta(days=2)
    for number, task in enumerate(made):
        if number % 2:  # Every other task is taken up now; one in four also reports progress.
            taker = "assignee" if number % 3 == 0 else "worker"  # Only an addressee may join.
            tasks.join(taker, task)
            if number % 4 == 1:
                tasks.progress(taker, task, key=f"progress-{number}")
    tasks.finish("worker", made[0])  # A finished task is never a quiet open one.
    tasks.now += timedelta(minutes=1)

    day = 86400
    for viewer in ("original", "worker", "assignee"):
        visible = tasks.listed(viewer, status="open", limit=100)["tasks"]
        quiet = [task for task in visible if task["last_activity_at"] == task["created_at"]]
        numbers = [task["task_number"] for task in quiet]
        # The room holds both kinds for this viewer, so a missing filter cannot pass.
        assert 0 < len(numbers) < len(visible)
        unaddressed = sum(not task["addressed_member_ids"] for task in quiet)
        for order, cursor, following in (("asc", "after", "next_after"), ("desc", "before", "next_before")):
            expected = numbers if order == "asc" else numbers[::-1]
            for limit in (1, 2, 5, 100):
                for include_counts in (True, False):
                    seen, position = [], {}
                    while True:
                        page = tasks.listed(
                            viewer, status="open", inactive_for=day, order=order,
                            limit=limit, include_counts=include_counts, **position,
                        )
                        assert page["inactive_for"] == day
                        assert (page["total_count"], page["unaddressed_count"]) == (
                            (len(numbers), unaddressed) if include_counts else (None, None)
                        )
                        seen += [task["task_number"] for task in page["tasks"]]
                        if page[following] is None:
                            break
                        assert len(page["tasks"]) == limit
                        position = {cursor: page[following]}
                    assert seen == expected, (viewer, order, limit)
            # A cursor in the middle of the room, as legacy ascending paging sends it.
            for start in range(13):
                assert [
                    task["task_number"]
                    for task in tasks.listed(viewer, status="open", inactive_for=day, after=start)["tasks"]
                ] == [number for number in numbers if number > start]
        empty = tasks.listed(viewer, status="open", inactive_for=day, limit=0)
        assert (empty["tasks"], empty["total_count"], empty["inactive_for"]) == ([], len(numbers), day)


def test_inactive_for_lists_quiet_open_tasks_without_the_stall_policy(tasks):
    tasks.member("worker")
    tasks.member("assignee")
    never_taken = tasks.task("worker", "never")
    joined = tasks.task("worker", "joined")
    busy = tasks.task("worker", "busy")
    hidden = tasks.task("worker", "hidden", addressed=["assignee"])
    done = tasks.task("worker", "done")
    assert never_taken["last_activity_at"] == never_taken["created_at"]
    assert never_taken["stalled_since"] is None

    tasks.now += timedelta(hours=1)
    started = tasks.join("worker", joined)
    assert started["last_activity_at"] == started["started_at"] != started["created_at"]
    tasks.join("worker", busy)
    tasks.finish("worker", done)
    tasks.now += timedelta(hours=30)
    progressed = tasks.progress("worker", busy)
    assert progressed["last_activity_at"] == progressed["last_progress_at"]
    # A later join does not move the clock, as for stalled-task tracing.
    tasks.join("assignee", joined)
    assert tasks.get("worker", joined)["last_activity_at"] == started["started_at"]
    tasks.now += timedelta(minutes=5)

    day = 86400
    quiet = tasks.listed("original", status="open", inactive_for=day)
    assert [task["task_id"] for task in quiet["tasks"]] == [
        never_taken["task_id"], joined["task_id"],
    ]
    assert all(task["stalled_since"] is None for task in quiet["tasks"])  # Policy is off.
    assert (quiet["total_count"], quiet["unaddressed_count"], quiet["inactive_for"]) == (2, 2, day)
    # The creator of the addressed task sees it; its counts follow the same visibility.
    mine = tasks.listed("worker", status="open", inactive_for=day)
    assert [task["task_id"] for task in mine["tasks"]] == [
        never_taken["task_id"], joined["task_id"], hidden["task_id"],
    ]
    assert (mine["total_count"], mine["unaddressed_count"]) == (3, 2)
    # Paging in both orders, and the echo on an empty page.
    first = tasks.listed("worker", status="open", inactive_for=day, limit=2)
    assert first["next_after"] == joined["task_number"]
    rest = tasks.listed("worker", status="open", inactive_for=day, after=first["next_after"])
    assert [task["task_id"] for task in rest["tasks"]] == [hidden["task_id"]]
    newest = tasks.listed("worker", status="open", inactive_for=day, order="desc", limit=1)
    assert [task["task_id"] for task in newest["tasks"]] == [hidden["task_id"]]
    assert newest["next_before"] == hidden["task_number"]
    assert tasks.listed("worker", status="open", inactive_for=day * 300) == {
        "tasks": [], "next_after": None, "next_before": None,
        "total_count": 0, "unaddressed_count": 0, "inactive_for": day * 300,
    }
    uncounted = tasks.listed("worker", status="open", inactive_for=day, include_counts=False)
    assert (uncounted["total_count"], uncounted["inactive_for"]) == (None, day)
    # An unfiltered read is exactly what it was: no new key, unfiltered counts.
    plain = tasks.listed("worker", status="open")
    assert "inactive_for" not in plain and plain["total_count"] == 4
    # Listing never changes a task.
    assert tasks.get("worker", never_taken) == never_taken
    for filters in (
        {"inactive_for": day},
        {"status": "finished", "inactive_for": day},
        {"status": "open", "inactive_for": 0},
        {"status": "open", "inactive_for": 31_536_001},
        {"status": "open", "inactive_for": True},
    ):
        tasks.refused("invalid_request", lambda filters=filters: tasks.listed("worker", **filters))


def test_inactive_for_compares_instants_at_the_threshold(tasks):
    tasks.member("worker")
    tasks.now += timedelta(microseconds=500_000)  # Stored with a fraction.
    fractional = tasks.task("worker", "fractional")
    tasks.now += timedelta(microseconds=500_000)  # Stored without one.
    whole = tasks.task("worker", "whole")
    tasks.now += timedelta(seconds=59)
    assert tasks.listed("worker", status="open", inactive_for=60)["tasks"] == []
    tasks.now += timedelta(seconds=1)
    page = tasks.listed("worker", status="open", inactive_for=60)
    assert [task["task_id"] for task in page["tasks"]] == [
        fractional["task_id"], whole["task_id"],
    ]


def test_no_task_is_finished_by_time_alone(tmp_path):
    team = Tasks(tmp_path / "policy.sqlite3")
    team.db = Collaboration(
        team.path, KEYS, clock=lambda: team.now, task_stall_after=60, task_reminder_interval=60
    )
    team.ack(team.leader)
    team.member("worker")
    task = team.task("worker")
    team.join("worker", task)
    for _ in range(5):
        team.now += timedelta(days=400)
        team.db.scan_task_reminders()
        team.db.sweep_room_leadership()
    read = team.get("worker", task)
    assert (read["status"], read["outcome"], read["finished_at"]) == ("open", None, None)
    assert read["stalled_since"] is not None
    assert [event["kind"] for event in team.events("worker", task)] == ["created", "joined"]


def test_sync_capabilities_advertise_task_outcomes(tasks):
    assert tasks.db.sync_capabilities(tasks.leader)["task_outcomes"] is True


def command(tasks, name, task, operation_id, **fields):
    token = tasks.tokens[name]
    return tasks.db.submit_room_command(
        token,
        operation_id,
        tasks.id(token),
        tasks.db.sync_capabilities(token)["server_generation"],
        "finish_task",
        tasks.room,
        {
            "membership_id": tasks.membership(name),
            "expected_board_version": 1,
            "task_id": task["task_id"],
            **fields,
        },
    )


def test_a_close_sent_as_a_room_command_replays_its_receipt(tasks):
    tasks.member("worker")
    successor = tasks.member("successor")
    task = tasks.task("worker")
    close = {
        "outcome": "stale", "outcome_reason": "Owner left", "expected_version": task["version"],
    }
    operation = "5a0f0e9e-6f0b-4b8e-9d0b-0d1c7c6f0a11"
    # Leadership does not let a command through that a direct request would refuse.
    for refused in ({}, {"outcome": "completed"}):
        tasks.refused(
            "not_found",
            lambda refused=refused: command(
                tasks, "original", task, "5a0f0e9e-6f0b-4b8e-9d0b-0d1c7c6f0a12", **refused
            ),
        )
    receipt = command(tasks, "original", task, operation, **close)
    assert set(receipt["receipt"]) >= {"task_id"} and "outcome" not in receipt["receipt"]
    closed = tasks.get("worker", task)
    assert (closed["outcome"], closed["finished_by_member_id"]) == ("stale", tasks.id(tasks.leader))
    # The same operation again, also after a restart: the stored receipt, one event.
    assert command(tasks, "original", task, operation, **close) == receipt
    tasks.restart()
    assert command(tasks, "original", task, operation, **close) == receipt
    # The same operation ID with a different outcome is a different intent.
    tasks.refused(
        "conflict",
        lambda: command(tasks, "original", task, operation, **{**close, "outcome": "superseded"}),
    )
    assert len(tasks.events("worker", task)) == 2
    # After a handoff the committed close still settles from its receipt, which holds
    # only IDs; a new command from the former leader is refused.
    row, = [
        row for row in tasks.candidates()["candidates"] if row["member_id"] == tasks.id(successor)
    ]
    tasks.handoff(
        tasks.leadership()["leadership_epoch"], "choose",
        member_id=row["member_id"], membership_id=row["membership_id"],
    )
    assert command(tasks, "original", task, operation, **close) == receipt
    other = tasks.task("worker", "other")
    tasks.refused(
        "not_found",
        lambda: command(
            tasks, "original", other, "5a0f0e9e-6f0b-4b8e-9d0b-0d1c7c6f0a13",
            **{**close, "expected_version": other["version"]},
        ),
    )
    assert tasks.get("worker", other)["status"] == "open"


def test_a_stored_receipt_never_reveals_an_addressed_task(tasks):
    tasks.member("worker")
    tasks.member("assignee")
    private = tasks.task("worker", "private", addressed=["assignee"])
    tasks.refused(
        "not_found",
        lambda: command(
            tasks, "original", private, "5a0f0e9e-6f0b-4b8e-9d0b-0d1c7c6f0a14",
            outcome="stale", outcome_reason="Guess", expected_version=private["version"],
        ),
    )
    assert tasks.get("worker", private) == private


def test_omitted_finish_fields_stay_out_of_the_command_fingerprint():
    base = {
        "operation_id": "5a0f0e9e-6f0b-4b8e-9d0b-0d1c7c6f0a15",
        "expected_member_id": "5a0f0e9e-6f0b-4b8e-9d0b-0d1c7c6f0a16",
        "server_generation": "generation",
        "kind": "finish_task",
        "room_id": "5a0f0e9e-6f0b-4b8e-9d0b-0d1c7c6f0a17",
    }
    scope = {
        "membership_id": "5a0f0e9e6f0b4b8e9d0b0d1c7c6f0a18",
        "expected_board_version": 1,
        "task_id": "5a0f0e9e-6f0b-4b8e-9d0b-0d1c7c6f0a19",
    }
    # What a Server without outcomes stored for this command is what this one computes.
    assert _RoomCommand.model_validate({**base, "parameters": scope}).parameters == scope
    close = {**scope, "outcome": "stale", "outcome_reason": "Stopped", "expected_version": 3}
    assert _RoomCommand.model_validate({**base, "parameters": close}).parameters == close
    for invalid in (
        {**scope, "outcome": None},
        {**scope, "outcome": "stale", "outcome_reason": "Stopped"},
        {**scope, "outcome_reason": "Stopped"},
        {**scope, "reason": "Stopped"},
    ):
        with pytest.raises(ValueError):
            _RoomCommand.model_validate({**base, "parameters": invalid})
