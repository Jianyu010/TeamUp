"""A late Console answer must not outlive the membership or account it was read under."""

from concurrent.futures import ThreadPoolExecutor

import pytest

from tests.scenarios._room_sync import room_sync_stack
from tests.scenarios._scenario_browser import account_cli


@pytest.mark.xfail(
    strict=True,
    reason="the loopback Console applies a late read after the member left (#667)",
)
def test_a_late_task_page_shows_nothing_after_the_member_left(ws):
    """A task page asked for before the member left must not arrive after it."""
    with room_sync_stack(ws) as stack:
        left = stack.create_room(name="Left room")
        kept = stack.create_room(name="Still a member")
        for room, title in ((left, "Task in the left room"), (kept, "Task in the kept room")):
            stack.api.call(
                "POST",
                f"/v1/rooms/{room}/tasks",
                stack.writer.token,
                json={"client_task_id": f"task-{room}", "title": title},
            )
        with stack.console(stack.first_reader) as console:
            with (
                ThreadPoolExecutor(max_workers=1) as pool,
                stack.relay.pause_exchange(f"/v1/rooms/{left}/tasks") as paused,
            ):
                page = pool.submit(
                    console.get, "/api/tasks", params={"room": left, "status": "open"}
                )
                assert paused.reached.wait(5)
                stack.api.call("POST", f"/v1/rooms/{left}/leave", stack.reader.token)
                # The Console has to have seen the leave before the held page
                # lands, otherwise it had no way to know.
                workspace = console.get("/api/workspace").json()
                assert not any(
                    item["id"] == left and item["memberships"]
                    for item in workspace["rooms"]
                ), workspace
                [session] = [
                    row for row in workspace["sessions"] if row["state"] == "ready"
                ]
                paused.release.set()
                late = page.result(timeout=8)

            # The same session is still there and still serves the other room.
            kept_page = console.get(
                "/api/tasks", params={"room": kept, "status": "open"}
            ).json()
            assert [task["title"] for task in kept_page["tasks"]] == [
                "Task in the kept room"
            ], kept_page
            assert session["member_id"] == stack.reader.member_id

            body = late.json()
            assert body.get("state") != "ready", body
            assert body.get("tasks") == [], body
            assert "Task in the left room" not in late.text


@pytest.mark.xfail(
    strict=True,
    reason="the loopback Console does not check the account before a Client setting (#663)",
)
def test_a_revoked_account_cannot_change_a_client_setting(ws):
    """A disabled account must not be able to change a setting stored by the Client."""
    with room_sync_stack(ws) as stack, stack.console(stack.first_reader) as console:
        origin = str(console.base_url).rstrip("/")
        before = console.get("/api/wake-settings").json()
        account_cli(stack.relay.upstream, "disable", stack.account)
        # Give the Console the same chance it gets in normal use to notice.
        console.get("/api/workspace")
        write = console.post(
            "/api/wake-settings",
            headers={"Origin": origin},
            json={"enabled": not before["enabled"]},
        )
        assert write.status_code == 409, write.text
        assert console.get("/api/wake-settings").json() == before
