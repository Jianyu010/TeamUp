"""The owner's approval at a terminal while an older Client is still running (#1171, F4).

Contract: docs/modules/member-origin.md. After an update the command can be newer than the Client that
runs. That Client doesn't know ``owner_decision`` and refuses the approval before it writes anything. The
command then explains that no proof can be recorded and asks a new question. Only a yes to that one sends
the ordinary approval. After a lost reply, or any other error, nothing is sent again.

The older Client is the real v0.5.3, and the terminal is real. A tap on the Client's socket shows what the
command sends. It can lose an answer, and it can give one that no Client here would give.
"""

from contextlib import contextmanager

import pytest
from test_adapter_source import older_client, posix_socket, release, tapped  # noqa: F401 - release is a fixture
from test_member_origin_approval import (
    NOT_YES,
    configure,
    desk,  # noqa: F401 - a fixture
    posix_terminal,
)
from test_member_origin_rows_and_owner import talk
from test_worker_memory import make_unreadable


@contextmanager
def through(desk, tap):  # noqa: F811
    """The owner's command reaches the Client through the tap."""
    own = desk.dev.config_path.read_text()
    configure(desk.dev, socket_path=str(tap.path))
    try:
        yield
    finally:
        desk.dev.config_path.write_text(own)


def approve(desk, tap, session, *steps):  # noqa: F811
    with through(desk, tap):
        return talk(desk, "approve", "ordinary", session, steps=list(steps))


def sent(tap):
    """Whether each approval asked for a proof, in order."""
    requests = [request["params"] for request in tap.seen if request["method"] == "decide_session"]
    assert all(params["state"] == "approved" for params in requests)
    return [params.get("owner_decision", "not named") for params in requests]


def nothing():
    pass


PROOF, NO_PROOF = True, "not named"


@posix_terminal
@posix_socket
def test_a_second_yes_approves_without_a_proof(desk, release):  # noqa: F811
    with older_client(desk, release), tapped(desk) as tap:
        session = desk.knock(waits=True)

        def still_undecided():
            assert (sent(tap), desk.state(session)) == ([PROOF], "pending")

        parts = approve(desk, tap, session, (session, nothing, "yes\n"), ("proof", still_undecided, "yes\n"))
        assert len(parts) == 3, f"two questions are enough: {parts}"
        assert "older" in parts[1].lower(), f"the owner hears why there is a second question: {parts}"
        assert sent(tap) == [PROOF, NO_PROOF]
        assert (desk.state(session), desk.proofs()) == ("approved", 0)
        desk.register(session)
        assert desk.kind(session) == "unknown"
    with desk.client():  # Today's Client finds an ordinary approval, and no proof.
        assert (desk.state(session), desk.proofs()) == ("approved", 0)
        assert desk.ask(session, "binding_status")["bound_member"]


@posix_terminal
@posix_socket
@NOT_YES
def test_without_a_second_yes_nothing_is_approved(desk, release, answer):  # noqa: F811
    with older_client(desk, release), tapped(desk) as tap:
        session = desk.knock(waits=True)
        parts = approve(desk, tap, session, (session, nothing, "yes\n"), ("proof", nothing, answer))
        assert len(parts) == 3, f"no third question: {parts}"
        assert (sent(tap), desk.state(session)) == ([PROOF], "pending")


@posix_terminal
@posix_socket
@NOT_YES
def test_without_a_first_yes_there_is_no_second_question(desk, release, answer):  # noqa: F811
    with older_client(desk, release), tapped(desk) as tap:
        session = desk.knock(waits=True)
        parts = approve(desk, tap, session, (session, nothing, answer))
        assert len(parts) == 2, parts
        assert (sent(tap), desk.state(session)) == ([], "pending")


@posix_terminal
@posix_socket
def test_a_lost_refusal_is_not_followed_by_a_second_question(desk, release):  # noqa: F811
    """Without the answer the command can't know whether anything was written."""
    with older_client(desk, release), tapped(desk) as tap:
        session = desk.knock(waits=True)
        tap.lost.add("decide_session")
        parts = approve(desk, tap, session, (session, nothing, "yes\n"))
        assert len(parts) == 2, parts
        assert "again" in parts[1], parts
        assert (sent(tap), desk.state(session)) == ([PROOF], "pending")


@posix_terminal
@posix_socket
def test_an_approval_without_a_proof_whose_answer_is_lost_is_sent_once(desk, release):  # noqa: F811
    with older_client(desk, release), tapped(desk) as tap:
        session = desk.knock(waits=True)
        parts = approve(desk, tap, session, (session, nothing, "yes\n"),
                        ("proof", lambda: tap.lost.add("decide_session"), "yes\n"))
        assert len(parts) == 3, f"no third question: {parts}"
        assert "again" in parts[2], f"the owner is asked to check and run the command again: {parts}"
        assert (sent(tap), desk.state(session)) == ([PROOF, NO_PROOF], "approved")


@posix_terminal
@posix_socket
@pytest.mark.parametrize("code", ["unavailable", "conflict", "not_found", "unauthorized"])
def test_any_other_refusal_ends_the_command(desk, code):  # noqa: F811
    """Only a Client that doesn't know the field is asked a second time."""
    session = desk.waiting()
    with desk.client(), tapped(desk) as tap:
        tap.answers["decide_session"] = {"error": {"code": code, "message": f"Refused as {code}."}}
        parts = approve(desk, tap, session, (session, nothing, "yes\n"))
        assert len(parts) == 2, f"no second question: {parts}"
        assert f"Refused as {code}." in parts[1]
        assert (sent(tap), desk.state(session)) == ([PROOF], "pending")


@posix_terminal
@posix_socket
def test_a_refused_approval_without_a_proof_is_not_asked_about_again(desk):  # noqa: F811
    """The owner has already agreed to an approval without a proof, so there is nothing more to ask."""
    session = desk.waiting()
    with desk.client(), tapped(desk) as tap:
        make_unreadable(desk, "memory")
        tap.answers["decide_session"] = {"error": {"code": "invalid_request", "message": "Refused."}}
        parts = approve(desk, tap, session, (session, nothing, "yes\n"))
        assert len(parts) == 2, f"no second question: {parts}"
        assert (sent(tap), desk.state(session)) == ([NO_PROOF], "pending")


@posix_socket
def test_a_script_approves_at_an_older_client_as_before(desk, release):  # noqa: F811
    with older_client(desk, release), tapped(desk) as tap:
        session = desk.knock(waits=True)
        with through(desk, tap):
            done = desk.command("approve", "ordinary", session)
        assert done.returncode == 0, done.stderr
        assert (sent(tap), desk.state(session)) == ([NO_PROOF], "approved")
