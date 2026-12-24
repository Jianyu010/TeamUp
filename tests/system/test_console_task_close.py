"""Finishing with an outcome and the leader's close through the real Console (#581).

A real Server, Client and Console on loopback. The Console's session leads one room
and is a plain member of another, so the same requests meet both answers.
"""

from concurrent.futures import ThreadPoolExecutor

from tests.scenarios._room_sync import console_session_id, room_sync_stack

CLOSE = {"outcome": "stale", "outcome_reason": "Nobody is continuing this"}


def post(console, path, body=None, **params):
    return console.post(
        path,
        params=params,
        headers={"Origin": str(console.base_url).rstrip("/")},
        **({} if body is None else {"json": body}),
    )


class Room:
    def __init__(self, stack, console, session, room):
        self.stack, self.console, self.room = stack, console, room
        self.scope = {"session": session, "room": room}
        self.path = f"/v1/rooms/{room}/tasks"

    def task(self, title, **more):
        return self.stack.api.call(
            "POST", self.path, self.stack.writer.token,
            json={"client_task_id": title, "title": title, **more},
        )

    def writer(self, task, action, error=None, **body):
        return self.stack.api.call(
            "POST", f"{self.path}/{task['task_id']}/{action}", self.stack.writer.token,
            error=error, **({"json": body} if body else {}),
        )

    def read(self, task):
        return self.stack.api.call(
            "GET", f"{self.path}/{task['task_id']}", self.stack.writer.token
        )

    def finish(self, task, body=None):
        """The Console's finish for the selected session: its state and task."""
        answer = post(
            self.console, f"/api/tasks/{task['task_id']}/finish", body, **self.scope
        ).json()
        return answer["state"], answer.get("task")

    def listed(self, status):
        page = self.console.get("/api/tasks", params={"room": self.room, "status": status})
        assert page.json()["state"] == "ready", page.text
        return {task["title"]: task for task in page.json()["tasks"]}


def led_room(stack):
    """A room the Console's own session leads, with the writer as a member."""
    room = stack.api.create_room(stack.reader, name="Led by the Console's session")
    stack.api.join(stack.writer, room)
    for member in (stack.reader, stack.writer):
        stack.api.read_and_ack_board(member, room)
    return room


def test_the_leader_closes_a_quiet_task_from_the_console_and_nothing_else(ws):
    with room_sync_stack(ws) as stack:
        led = led_room(stack)
        elsewhere = stack.create_room(name="Led by the writer")
        with stack.console(stack.first_reader) as console:
            session = console_session_id(console, stack.reader)
            mine = Room(stack, console, session, led)
            theirs = Room(stack, console, session, elsewhere)

            quiet = mine.task("Quiet work")
            mine.writer(quiet, "join")
            hidden = mine.task("Private work", addressed_member_ids=[stack.writer.member_id])
            version = mine.read(quiet)["version"]

            # The page draws its controls from these records: they carry the outcome field,
            # and a task the session cannot see is not listed at all.
            open_tasks = mine.listed("open")
            assert set(open_tasks) == {"Quiet work"}
            assert open_tasks["Quiet work"]["outcome"] is None
            assert open_tasks["Quiet work"]["version"] == version

            # Leadership grants no reach over a task the leader cannot see.
            assert mine.finish(hidden, {**CLOSE, "expected_version": hidden["version"]}) == (
                "not_found", None,
            )
            assert mine.read(hidden)["status"] == "open"
            # The leader may not finish plainly or call another's work completed.
            assert mine.finish(quiet)[0] == "not_found"
            assert mine.finish(quiet, {"outcome": "completed"})[0] == "not_found"
            # A close names the version that was read.
            assert mine.finish(quiet, {**CLOSE, "expected_version": version - 1})[0] == "conflict"
            assert mine.read(quiet)["status"] == "open"

            state, closed = mine.finish(quiet, {**CLOSE, "expected_version": version})
            assert state == "ready"
            assert (closed["status"], closed["outcome"], closed["outcome_reason"]) == (
                "finished", "stale", CLOSE["outcome_reason"],
            )
            assert closed["finished_by_member_id"] == stack.reader.member_id
            # The same close again is the same answer; a different one is refused.
            assert mine.finish(quiet, {**CLOSE, "expected_version": version}) == ("ready", closed)
            assert mine.finish(
                quiet,
                {"outcome": "superseded", "outcome_reason": "Replaced", "expected_version": version},
            )[0] == "conflict"
            # The participant sees how it ended, and its late progress is refused.
            assert mine.read(quiet)["outcome"] == "stale"
            mine.writer(quiet, "progress", error="conflict", client_progress_id="late", note="Still on it")
            events = stack.api.call(
                "GET", f"{mine.path}/{quiet['task_id']}/events", stack.writer.token
            )["events"]
            assert [(event["kind"], event["outcome"]) for event in events] == [
                ("created", None), ("joined", None), ("finished", "stale"),
            ]
            assert events[-1]["actor_member_id"] == stack.reader.member_id

            # In a room it does not lead, the same session closes nothing.
            other = theirs.task("Someone else's room")
            assert theirs.finish(other, {**CLOSE, "expected_version": other["version"]})[0] == "not_found"
            assert theirs.read(other)["status"] == "open"


def test_an_owner_says_how_its_task_ended_and_the_console_keeps_showing_it(ws):
    with room_sync_stack(ws) as stack:
        led = led_room(stack)
        with stack.console(stack.first_reader) as console:
            session = console_session_id(console, stack.reader)
            room = Room(stack, console, session, led)

            def own(title):
                return stack.api.call(
                    "POST", room.path, stack.reader.token,
                    json={"client_task_id": title, "title": title},
                )

            done, replaced, plain = own("Done"), own("Replaced"), own("Plain")
            state, task = room.finish(done, {"outcome": "completed", "outcome_reason": "Shipped"})
            assert (state, task["outcome"], task["outcome_reason"]) == ("ready", "completed", "Shipped")
            # A close without its reason or version is refused by the Client, unsent.
            assert room.finish(replaced, {"outcome": "superseded"})[0] == "invalid_request"
            assert room.finish(
                replaced, {"outcome": "superseded", "outcome_reason": "By task 9"}
            )[0] == "invalid_request"
            assert room.read(replaced)["status"] == "open"
            state, task = room.finish(
                replaced,
                {"outcome": "superseded", "outcome_reason": "By task 9", "expected_version": 1},
            )
            assert (state, task["outcome"]) == ("ready", "superseded")
            # The finish with no body still records no outcome.
            state, task = room.finish(plain)
            assert (state, task["status"], task["outcome"]) == ("ready", "finished", None)

        # A Console started again reads what the Server recorded.
        with stack.console(stack.first_reader) as console:
            session = console_session_id(console, stack.reader)
            finished = Room(stack, console, session, led).listed("finished")
            assert {title: (task["outcome"], task["outcome_reason"]) for title, task in finished.items()} == {
                "Done": ("completed", "Shipped"),
                "Replaced": ("superseded", "By task 9"),
                "Plain": (None, None),
            }
            assert all(
                task["finished_by_member_id"] == stack.reader.member_id for task in finished.values()
            )


def test_a_close_and_a_participants_progress_at_once_leave_one_winner(ws):
    with room_sync_stack(ws) as stack:
        led = led_room(stack)
        with stack.console(stack.first_reader) as console:
            session = console_session_id(console, stack.reader)
            room = Room(stack, console, session, led)
            outcomes = set()
            for attempt in range(4):
                task = room.task(f"Race {attempt}")
                version = room.writer(task, "join")["version"]

                def progress(task=task, attempt=attempt):
                    return stack.api.raw(
                        "POST", f"{room.path}/{task['task_id']}/progress", stack.writer.token,
                        json={"client_progress_id": f"race-{attempt}", "note": "Still working"},
                    ).status_code

                with ThreadPoolExecutor(2) as pool:
                    reported = pool.submit(progress)
                    closing = pool.submit(room.finish, task, {**CLOSE, "expected_version": version})
                    status, (state, _) = reported.result(), closing.result()
                final = room.read(task)
                # Exactly one of the two took effect, and the task says which.
                assert (status == 200) != (state == "ready"), (status, state)
                assert (status, state) in ((200, "conflict"), (409, "ready"))
                assert (final["status"], final["outcome"]) == (
                    ("finished", "stale") if state == "ready" else ("open", None)
                )
                outcomes.add(state)
            assert outcomes <= {"ready", "conflict"}
