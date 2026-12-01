import pytest

from tests.scenarios._desktop_offline import (
    WORKSPACE,
    delayed_transport,
    live,
    populate,
    read,
    sign_in,
)
from tests.scenarios._room_sync import room_sync_stack
from tests.scenarios._scenario_browser import console_listener


@pytest.mark.macos
@pytest.mark.scenario("NS-21", "Desktop opens saved chats and tasks during a delayed connection")
def test_desktop_offline_startup(ws, workspace_venv):
    with room_sync_stack(ws, workspace_venv, desktop=True) as stack:
        delayed_transport(stack)


@pytest.mark.scenario("NS-22", "Reconnection removes saved views of a former room membership")
def test_desktop_revokes_cached_room_on_reconnect(ws, workspace_venv):
    with room_sync_stack(ws, workspace_venv, desktop=True) as stack:
        grant, actor, room, _ = populate(stack)
        stack.relay.online.clear()
        try:
            with console_listener(stack.first_reader, desktop=True) as (console, _):
                messages = "/api/room"
                assert read(console, messages, grant, session=actor, room=room)["messages"]
                stack.api.call("POST", f"/v1/rooms/{room}/leave", stack.reader.token)
                stack.relay.online.set()
                assert sign_in(console, stack, grant)["offline_grant"] == grant
                workspace = live(console, grant)
                assert not any(item["id"] == room and item["memberships"] for item in workspace["rooms"])
                result = read(console, messages, grant, session=actor, room=room)
                assert result["state"] == "not_found" and not result.get("messages")
                stack.relay.online.clear()
                assert read(console, WORKSPACE, grant)["connection"] == "connecting"
                assert read(console, messages, grant, session=actor, room=room) == {"state": "unavailable"}
        finally:
            stack.relay.online.set()
