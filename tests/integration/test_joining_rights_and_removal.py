"""Joining without a question, step 1 (#983, #957): docs/modules/joining.md at
7cce4d52b10f74c17de4c5d7f13cd95d8e21ea15, the rows R3, R8 and R9 of "Use cases / Rights, list and
removal".

The cases run on the rig of test_member_origin_approval: a real Client behind a relay, a real
Server, and the owner and its sessions on the ways they really take.
"""

from __future__ import annotations

import json
from uuid import uuid4

import pytest
from teamup_client.ipc import ClientError
from test_member_origin_approval import desk  # noqa: F401 - the fixture of the rig


def join(desk, session, name):  # noqa: F811
    """A chat that is a member: by itself where the Client lets it in, else after the owner's
    decision. For the sessions that only play a part."""
    try:
        return desk.ask(session, "register", name=name, description="Joins.")["member_id"]
    except ClientError as error:
        assert error.code == "session_pending", error
        desk.decide(session)
        return desk.ask(session, "register", name=name, description="Joins.")["member_id"]


def test_a_chat_that_joined_by_itself_is_in_no_room_and_needs_an_invitation(desk):  # noqa: F811
    """R3: A chat joined by itself: it is in no room, and a private room still needs an
    invitation."""
    reader, chat = str(uuid4()), str(uuid4())
    with desk.client():
        join(desk, reader, "Reader")
        private = desk.ask(
            reader, "create_room", name="Private", visibility="private", rules="By invitation."
        )["room_id"]
        desk.ask(chat, "register", name="New chat", description="Joins.")  # by itself
        assert desk.ask(chat, "list_rooms")["rooms"] == []
        with pytest.raises(ClientError):
            desk.ask(chat, "join_room", room_id=private, client_request_id="join-1")
        assert desk.ask(chat, "list_rooms")["rooms"] == []


def test_after_a_removal_a_new_chat_of_the_same_app_gets_its_own_member(desk):  # noqa: F811
    """R8: After the removal, a new chat of the same app registers: it joins with a member of its
    own."""
    removed, fresh = str(uuid4()), str(uuid4())
    with desk.client():
        first = desk.ask(removed, "register", name="Removed chat", description="Joins.")["member_id"]
        desk.decide(removed, state="rejected")
        assert desk.state(removed) == "rejected"
        second = desk.ask(fresh, "register", name="New chat", description="Joins.")["member_id"]
        assert second != first
        assert desk.state(fresh) == "approved"


def test_the_server_learns_nothing_about_how_a_chat_joined(desk):  # noqa: F811
    """R9: The Server and another account look at the member: nothing about how it joined, the
    folder or the time. Holds today."""
    session = str(uuid4())
    with desk.client():
        join(desk, session, "New chat")
        record = json.dumps(desk.recorded(session))
        directory = json.dumps(desk.ask(session, "find_members", q="New chat"))
        for seen in (record, directory):
            lowered = seen.lower()
            assert str(desk.dev.config_path.parent) not in seen, "the folder reached the Server"
            for word in ("itself", "admit", "joined", "folder"):
                assert word not in lowered, f"the Server was told about {word}: {seen}"
