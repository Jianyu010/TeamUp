"""Joining without a question, step 1 (#983, #957): docs/modules/joining.md at
7cce4d52b10f74c17de4c5d7f13cd95d8e21ea15, the row J17 of "Use cases / Joining".

One profile, a real Server behind a relay, and three starts of its Client: the new one, the
released v0.5.3 with the same data, and the new one again.
"""

from __future__ import annotations

from uuid import uuid4

import pytest
from teamup_client.ipc import ClientError
from test_loop import (
    Developer,
    available_port,
    private_data_dir,
    process,
    seed_accounts,
    tcp_is_ready,
    wait_for_start,
)
from test_member_origin_approval import relayed
from test_member_origin_released_clients import PROFILE, Device, install

from tests._env import short_socket_dir
from tests._old_release import RELEASES, client_paths, unpack

CHATS = "codex@mac"


def test_a_session_that_joined_by_itself_works_in_an_older_client_and_a_new_one_waits(tmp_path):
    """J17: A session that joined by itself, then an older Client with the same data: the session
    works. A new one waits. After the update it joins."""
    older = client_paths(unpack(RELEASES["v0.5.3"], tmp_path / "release"))
    with short_socket_dir() as root:
        relay_port, server_port = available_port(), available_port()
        dev = Developer(root, "alice", relay_port)
        db = private_data_dir(root) / "server.db"
        seed_accounts(db, dev)
        device = Device(dev, relay_port, [])
        device.configure(installs=[install(CHATS)])
        joined, fresh = (CHATS, str(uuid4())), (CHATS, str(uuid4()))
        with process(
            "teamup_server.main", "server/src", ["--db", db, "--port", server_port], root / "server.log"
        ) as server:
            wait_for_start(lambda: tcp_is_ready(server_port), server)
            with relayed(server_port, relay_port):
                with device.client():  # the new Client: the chat joins by itself
                    member = device.ask(joined, "register", **PROFILE)["member_id"]
                device.sources = older
                with device.client():  # the older Client with the same data
                    assert device.ask(joined, "list_rooms")["rooms"] == []
                    status = device.ask(joined, "binding_status")
                    assert status["state"] == "bound" and status["bound_member"]["member_id"] == member
                    with pytest.raises(ClientError) as refused:
                        device.ask(fresh, "register", **PROFILE)
                    assert refused.value.code == "session_pending", refused.value
                device.sources = []
                with device.client():  # after the update
                    assert device.ask(fresh, "register", **PROFILE)["member_id"]
