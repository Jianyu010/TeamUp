"""A member can always confirm the Board version that is current (#1068).

Contract: docs/modules/room-sync.md, "Command and session contract", and the decision on #1068. An
acknowledgement whose outcome stayed unknown never stands in the way of a new one. This holds only
for the acknowledgement: every other command that ended like that is still not sent again.

The queue and its store are real, and the Server behind them is the fake one of
test_room_commands, which here refuses what needs an acknowledged Board. A background worker with
the real Server is in tests/integration/test_worker_board_acknowledgement.py.
"""

import asyncio

import pytest
from teamup_client._room_store import open_room_store
from teamup_client.ipc import ClientError
from teamup_mcp.main import outcome_support_hint
from test_room_command_outcomes import SCOPE, older_store
from test_room_commands import MEMBER, PARAMS, ROOM, Binding, Server


class GatedServer(Server):
    """Messages can be written and read only after the current Board version is acknowledged."""

    acknowledged = gone = False

    async def request(self, method, path, token, *, query=None, body=None):
        if self.gone and path.startswith(f"/rooms/{ROOM}"):
            raise ClientError("not_found", "Unknown room")
        kind = (body or {}).get("kind")
        if not self.acknowledged and (path == f"/rooms/{ROOM}/messages" or kind == "send_message"):
            raise ClientError("board_ack_required", "Confirm the current board before exchanging messages")
        answer = await super().request(method, path, token, query=query, body=body)
        if path == "/rooms":  # The member leads the room, so it can publish a Board.
            answer["rooms"][0] |= {"acting_member_id": MEMBER, "acting_epoch": 1, "leadership_epoch": 1}
        if kind == "acknowledge_board":
            self.acknowledged = True
        return answer

    def operations(self, kind="acknowledge_board"):
        return [attempt["operation_id"] for attempt in self.attempts if attempt["kind"] == kind]


def execute(server, store, method, **params):
    return asyncio.run(server.client(store).execute(Binding(), method, {"room_id": ROOM, **params}))


def acknowledge(server, store):
    return execute(server, store, "ack_board", version=server.version)


def refused(action, *args, **params):
    with pytest.raises(ClientError) as error:
        action(*args, **params)
    return error.value


def close(server, store, ending, method="ack_board", **params):
    """The request is lost on its way, and the Client can't find out any more what became of it."""
    params = params or {"version": server.version}
    server.fail_before_commit = True
    lost = refused(execute, server, store, method, **params)
    assert lost.code == "command_outcome_unknown"
    commands = server.commands
    if ending == "restored":
        server.generation = "generation-2"
    elif ending == "joined again":
        server.membership = "2" * 32
    elif ending == "refused":
        server.deny = True
    else:
        server.commands = [kind for kind in commands if kind != server.attempts[-1]["kind"]]
    closed = refused(execute, server, store, method, **params)
    assert (closed.code, closed.disposition["can_retry"]) == ("command_outcome_unknown", False)
    server.deny, server.commands = False, commands
    return closed


def told(error, tool):
    """Everything that a chat reads: the Client's text and what the adapter adds to it."""
    return str(error) + outcome_support_hint(tool, {"room_id": ROOM}, error.code, error.disposition)


ENDINGS = ["restored", "joined again", "refused", "capability lost"]


@pytest.mark.parametrize("restart", [False, True], ids=["same Client", "Client restarted"])
@pytest.mark.parametrize("ending", ENDINGS)
def test_after_a_closed_acknowledgement_the_same_version_can_be_acknowledged_again(tmp_path, ending, restart):
    server = GatedServer()
    with open_room_store(tmp_path / "client.sock") as store:
        advice = told(close(server, store, ending), "teamup_ack_board").lower()
        assert "read the board" in advice and "acknowledge" in advice, advice
        assert not [wrong for wrong in ("do not post", "do not resend") if wrong in advice], advice
        assert not server.acknowledged
        if not restart:
            assert_free(server, store)
    if restart:
        with open_room_store(tmp_path / "client.sock") as store:
            assert_free(server, store)


def assert_free(server, store):
    before = server.operations()
    assert acknowledge(server, store) == {"version": server.version}
    new, = server.operations()[len(before):]
    assert new not in before, "the closed request itself was sent again"
    # Sending also reads the message back, and the Server refuses both without the acknowledgement.
    assert execute(server, store, "send_message", client_message_id="after", text="Back")["text"] == "Back"


def test_an_acknowledgement_that_an_older_client_closed_does_not_block_a_new_one(tmp_path):
    """Somebody who is stuck since v0.5.3 is free at the next attempt, and v0.5.3 can still open the store."""
    path, server = tmp_path / "client.sock", GatedServer()
    with open_room_store(path) as store:
        server.fail_before_commit = True
        assert refused(acknowledge, server, store).code == "command_outcome_unknown"
    with older_store().open_room_store(path) as older:
        older.block_command(server.operations()[0], redact=True)
    with open_room_store(path) as store:
        assert_free(server, store)
    with older_store().open_room_store(path) as older:
        assert older.pending_command(SCOPE) is None


@pytest.mark.parametrize("closed_before", [False, True], ids=["first", "after a closed one"])
def test_an_open_acknowledgement_is_shared(tmp_path, closed_before):
    """Two calls at once, and a call after a lost answer, belong to the same request."""
    server = GatedServer()
    with open_room_store(tmp_path / "client.sock") as store:
        if closed_before:
            close(server, store, "restored")
        before = len(server.attempts)
        server.fail_after_commit = True  # The answer to the first of the two gets lost.

        async def twice():
            client = server.client(store)
            return await asyncio.gather(
                *(client.execute(Binding(), "ack_board", {"room_id": ROOM, "version": server.version}) for _ in "ab"),
                return_exceptions=True)

        lost, confirmed = asyncio.run(twice())
        assert lost.code == "command_outcome_unknown" and lost.disposition["can_retry"] is True
        assert confirmed == {"version": server.version}
        assert len(set(server.operations()[before:])) == 1, "an open acknowledgement got a second request"


@pytest.mark.parametrize("restart", [False, True], ids=["same Client", "Client restarted"])
def test_a_confirmed_acknowledgement_is_not_sent_again_while_its_result_waits(tmp_path, restart):
    """The Server confirmed it, but the caller's session was gone by then. The next call gets that result.

    Once the result has been returned, the same call may send a new request, and that does no harm.
    """
    server = GatedServer()
    server.revoke_after_commit = True
    with open_room_store(tmp_path / "client.sock") as store:
        assert refused(acknowledge, server, store).code == "command_result_unavailable"
        server.valid_binding, server.revoke_after_commit = True, False
        if not restart:
            assert acknowledge(server, store) == {"version": server.version}
    if restart:
        with open_room_store(tmp_path / "client.sock") as store:
            assert acknowledge(server, store) == {"version": server.version}
    assert len(server.operations()) == 1, "a confirmed acknowledgement was sent again"


STALE = {"restored": "server_restored", "joined again": "membership_changed", "capability lost": "capability_lost"}


@pytest.mark.parametrize("restart", [False, True], ids=["same Client", "Client restarted"])
@pytest.mark.parametrize("ending", STALE)
def test_a_confirmed_acknowledgement_that_no_longer_counts_gives_way(tmp_path, ending, restart):
    """Nobody received its result, and the Server asks for the acknowledgement again (#1071)."""
    server = GatedServer()
    with open_room_store(tmp_path / "client.sock") as store:
        confirm_unseen(server, store)
        server.valid_binding, server.acknowledged, commands = True, False, server.commands
        if ending == "restored":
            server.generation = "generation-2"
        elif ending == "joined again":
            server.membership = "2" * 32
        else:
            server.commands = [kind for kind in commands if kind != "acknowledge_board"]
        # One answer still reports the old result, and it says what to do now.
        first = refused(acknowledge, server, store)
        server.commands = commands
        assert first.code == "command_result_unavailable"
        outcome = first.disposition
        assert (outcome["state"], outcome["reason"], outcome["can_retry"]) == ("confirmed", STALE[ending], False)
        advice = told(first, "teamup_ack_board").lower()
        assert "read the board" in advice and "acknowledge it again" in advice, advice
        assert not [wrong for wrong in ("do not post", "do not resend") if wrong in advice], advice
        assert len(server.operations()) == 1
        if not restart:
            assert_free(server, store)
    if restart:
        with open_room_store(tmp_path / "client.sock") as store:
            assert_free(server, store)


def confirm_unseen(server, store):
    """The Server confirms the acknowledgement, and the session is gone before it gets the result."""
    server.revoke_after_commit = True
    assert refused(acknowledge, server, store).code == "command_result_unavailable"
    server.revoke_after_commit = False


def test_a_session_that_is_gone_still_hears_that_its_acknowledgement_was_confirmed(tmp_path):
    """room-sync.md#command-and-session-contract (#874), also after the Client closed the acknowledgement."""
    server = GatedServer()
    with open_room_store(tmp_path / "client.sock") as store:
        confirm_unseen(server, store)
        server.client(store).invalidate_member("profile", "account", MEMBER)
        for _ in range(2):
            assert refused(acknowledge, server, store).code == "command_result_unavailable"
        assert len(server.operations()) == 1
        # Back in the room, it isn't held up by the closed one.
        server.valid_binding, server.acknowledged = True, False
        assert_free(server, store)


@pytest.fixture(params=["older first", "newer first"])
def numbered(request, monkeypatch):
    """Operation IDs are random, so the store can find either of two acknowledgements first."""
    order = "12" if request.param == "older first" else "21"
    ids = [f"{digit}0000000-0000-4000-8000-000000000000" for digit in order]
    monkeypatch.setattr("teamup_client._room_commands.uuid4", lambda: ids.pop(0))


@pytest.mark.parametrize("closed", [False, True], ids=["newer one open", "both closed"])
def test_an_older_confirmation_never_stands_in_for_a_newer_attempt_without_an_answer(tmp_path, numbered, closed):
    """The session that is gone asks about the newer one, and nobody knows what became of that."""
    server = GatedServer()
    with open_room_store(tmp_path / "client.sock") as store:
        confirm_unseen(server, store)
        server.client(store).invalidate_member("profile", "account", MEMBER)
        server.valid_binding, server.acknowledged, server.fail_before_commit = True, False, True
        assert refused(acknowledge, server, store).code == "command_outcome_unknown"
        assert len(set(server.operations())) == 2
        server.valid_binding = False
        if closed:
            server.client(store).invalidate_member("profile", "account", MEMBER)
        assert refused(acknowledge, server, store).code == "not_found"
        assert len(server.operations()) == 2


def test_an_older_attempt_without_an_answer_does_not_hide_a_newer_confirmation(tmp_path, numbered):
    server = GatedServer()
    with open_room_store(tmp_path / "client.sock") as store:
        close(server, store, "restored")
        confirm_unseen(server, store)
        assert refused(acknowledge, server, store).code == "command_result_unavailable"
        assert len(server.operations()) == 2


@pytest.mark.parametrize("lost_access", ["refused", "no longer in the room"])
def test_without_access_a_new_attempt_gets_the_answer_of_the_server(tmp_path, lost_access):
    server = GatedServer()
    with open_room_store(tmp_path / "client.sock") as store:
        close(server, store, "restored")
        server.deny, server.gone = lost_access == "refused", lost_access != "refused"
        code = "forbidden" if server.deny else "not_found"
        for _ in range(2):
            assert refused(acknowledge, server, store).code == code
        assert not server.acknowledged
        server.deny = server.gone = False
        assert_free(server, store)  # The refusal doesn't stick either, once there is access again.


OTHERS = {
    "send_message": {"client_message_id": PARAMS["client_message_id"], "text": PARAMS["text"]},
    "create_task": {"client_task_id": "task-1", "title": "Survey"},
    "publish_board": {"version": 5, "rules": "Rules", "protocol": "Protocol"},  # Has no key either.
}


@pytest.mark.parametrize("ending", ENDINGS)
@pytest.mark.parametrize("method", OTHERS)
def test_no_other_closed_command_is_sent_again(tmp_path, method, ending):
    """It could happen twice. test_ambiguous_retry_keeps_unknown_when_replay_is_blocked has the message alone."""
    server = GatedServer()
    server.commands.append("publish_board")
    server.acknowledged = True
    with open_room_store(tmp_path / "client.sock") as store:
        closed = close(server, store, ending, method, **OTHERS[method])
        assert told(closed, f"teamup_{method}") == (
            "The room command outcome is unknown. Do not post again. Recovery has ended."
            " Delivery remains unknown. Recovery has ended. Do not resend.")
        sent = len(server.attempts)
        acknowledge(server, store)  # A new acknowledgement in between frees nothing else.
        for _ in range(2):
            again = refused(execute, server, store, method, **OTHERS[method])
            assert (again.code, again.disposition["can_retry"]) == ("command_outcome_unknown", False)
        assert len(server.attempts) == sent + 1, "a closed command was sent again"
