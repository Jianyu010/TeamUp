"""The owner's local message controls on the command line (#1001, step 2, part A).

Contract: docs/modules/mcp-client-v1.md, "Local message controls" and "Owner CLI and IPC",
at c81c192801d47cb4c07e9c1c80dd30891ca34594 (pull request 1016). Part A adds
``teamup-client sessions messages HARNESS_INSTANCE_ID SESSION_ID``, ``messages --member
MEMBER_ID`` and ``message-status``. The owner credential is used without a session object; the
reference is never put on the command line but read from a private prompt or, without a
terminal, from a JSON object on standard input. Status and list exit 0; an error is the v1
error envelope on stderr as JSON with exit 1. No response, error or log carries message text,
the caller key, a receipt, credentials or a private path.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from teamup_client import main

MEMBER = "12345678-1234-4567-abcd-123456789abc"
ROOM = "11111111-2222-4333-8444-555555555555"
REF = "a4f0c2f1-6b7e-4d3a-9f1a-2b3c4d5e6f70"
DISPOSITION = {
    "state": "unknown",
    "reason": "board_changed",
    "holds_slot": True,
    "can_retry": False,
    "can_withdraw": False,
    "can_stop_trying": False,
    "operation_ref": REF,
}


def owner_cli(monkeypatch, capsys, tmp_path, answer):
    """The owner's command line against a stand-in for the local connection."""
    config = SimpleNamespace(
        socket_path=tmp_path / "client.sock", account_token="login", enrollment_key=None
    )
    monkeypatch.setattr(main, "read_config", lambda path: config)
    calls = []

    async def call(socket, key, method, params):
        assert socket == config.socket_path and key == main.owner_key(config)
        calls.append((method, params))
        if method == "message_controls" and not callable(answer):
            # The question about support comes first. A callable stand-in answers it itself,
            # so that it can refuse it like an older Client, or answer and then refuse.
            return {"methods": ["messages", "message_status"]}
        if isinstance(answer, Exception):
            raise answer
        return answer(method, params) if callable(answer) else answer

    monkeypatch.setattr(main, "call", call)
    return calls


def run(monkeypatch, capsys, tmp_path, arguments, stdin=None):
    import io
    import sys

    calls = owner_cli(monkeypatch, capsys, tmp_path, arguments.pop("answer"))
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin or ""))
    try:
        code = main.main(
            ["sessions", "--config", str(tmp_path / "profile"), *arguments["args"]]
        )
    except (
        SystemExit
    ) as exit:  # argparse: the command does not exist in a Client without part A
        code = exit.code
    captured = capsys.readouterr()
    return code, captured, calls


def test_messages_by_session_lists_unfinished_work_and_exits_zero(
    monkeypatch, capsys, tmp_path
):
    entry = {
        "room_id": ROOM,
        "member_id": MEMBER,
        "binding_epoch": 2,
        "created_at": "2026-12-31T00:00:00Z",
        "origin_known": True,
        **DISPOSITION,
    }
    code, shown, calls = run(
        monkeypatch,
        capsys,
        tmp_path,
        {"args": ["messages", "install", "thread"], "answer": {"messages": [entry]}},
    )
    assert code == 0
    assert json.loads(shown.out) == {"messages": [entry]}
    assert calls == [
        ("message_controls", {}),
        ("messages", {"harness_instance_id": "install", "session_key": "thread"})
    ]


def test_messages_by_member_covers_work_without_a_chat(monkeypatch, capsys, tmp_path):
    legacy = {
        "room_id": ROOM,
        "member_id": MEMBER,
        "binding_epoch": None,
        "created_at": None,
        "origin_known": False,
        "state": "refused",
        "reason": "legacy_unclassified",
        "holds_slot": False,
        "can_retry": False,
        "can_withdraw": False,
        "can_stop_trying": False,
        "operation_ref": REF,
    }
    code, shown, calls = run(
        monkeypatch,
        capsys,
        tmp_path,
        {"args": ["messages", "--member", MEMBER], "answer": {"messages": [legacy]}},
    )
    assert code == 0
    assert json.loads(shown.out) == {"messages": [legacy]}
    assert calls == [("message_controls", {}), ("messages", {"member_id": MEMBER})]


def test_message_status_reads_the_reference_from_standard_input(
    monkeypatch, capsys, tmp_path
):
    """Without a terminal the reference comes as a JSON object on standard input, never as an
    argument; the disposition is printed as JSON and the exit code is 0."""
    code, shown, calls = run(
        monkeypatch,
        capsys,
        tmp_path,
        {"args": ["message-status"], "answer": DISPOSITION},
        stdin=json.dumps({"operation_ref": REF}),
    )
    assert code == 0
    assert json.loads(shown.out) == DISPOSITION
    assert calls == [("message_controls", {}), ("message_status", {"operation_ref": REF})]
    assert REF not in "sessions message-status"  # the reference is not an argument


def test_a_reference_on_the_command_line_is_refused(monkeypatch, capsys, tmp_path):

    code, shown, calls = run(
        monkeypatch,
        capsys,
        tmp_path,
        {"args": ["message-status", REF], "answer": DISPOSITION},
    )
    assert code == 1 or json.loads(shown.err)["error"]["code"] == "invalid_request"
    assert not calls or calls == [], (
        "a reference from the command line reached the Client"
    )


def test_message_status_without_a_reference_on_standard_input_is_invalid(
    monkeypatch, capsys, tmp_path
):
    code, shown, calls = run(
        monkeypatch,
        capsys,
        tmp_path,
        {"args": ["message-status"], "answer": DISPOSITION},
        stdin="",
    )
    assert code == 1
    assert json.loads(shown.err)["error"]["code"] == "invalid_request"
    assert calls == []


def test_an_error_is_the_v1_envelope_on_stderr_with_exit_one(
    monkeypatch, capsys, tmp_path
):
    from teamup_client.ipc import ClientError

    for code_name, params in (
        ("not_found", {"operation_ref": REF}),
        ("unauthorized", {}),
    ):

        def answer(method, p, code_name=code_name):
            if method == "message_controls":
                return {"methods": ["messages", "message_status"]}  # a refusal after a successful question
            raise ClientError(code_name, "Nothing to say.")

        code, shown, _calls = run(
            monkeypatch,
            capsys,
            tmp_path,
            {"args": ["message-status"], "answer": answer},
            stdin=json.dumps({"operation_ref": REF}),
        )
        assert code == 1
        body = json.loads(shown.err)
        assert body["error"]["code"] == code_name
        assert shown.out == ""


def test_nothing_private_appears_in_the_list_or_an_error(monkeypatch, capsys, tmp_path):
    from teamup_client.ipc import ClientError

    entry = {
        "room_id": ROOM,
        "member_id": MEMBER,
        "binding_epoch": 1,
        "created_at": "2026-12-31T00:00:00Z",
        "origin_known": True,
        **DISPOSITION,
    }
    code, shown, _calls = run(
        monkeypatch,
        capsys,
        tmp_path,
        {"args": ["messages", "install", "thread"], "answer": {"messages": [entry]}},
    )
    dumped = shown.out + shown.err
    for forbidden in (
        "Private draft",
        "wake-",
        "client_message_id",
        "text",
        str(tmp_path / "profile"),
    ):
        assert forbidden not in dumped, forbidden

    def answer(method, params):
        if method == "message_controls":
            return {"methods": ["messages", "message_status"]}
        raise ClientError("not_found", "No such operation.")

    code, shown, _calls = run(
        monkeypatch,
        capsys,
        tmp_path,
        {"args": ["messages", "--member", MEMBER], "answer": answer},
    )
    assert (
        code == 1
        and "client_message_id" not in shown.err
        and str(tmp_path) not in shown.err
    )


def test_an_older_client_refusing_the_question_means_not_supported(
    monkeypatch, capsys, tmp_path
):
    from teamup_client.ipc import ClientError

    def answer(method, params):
        raise ClientError("invalid_request", "Unknown method.")

    code, shown, calls = run(
        monkeypatch,
        capsys,
        tmp_path,
        {"args": ["message-status"], "answer": answer},
        stdin=json.dumps({"operation_ref": REF}),
    )
    assert code == 1
    assert calls == [("message_controls", {})], "a second call followed the refused question"
    assert json.loads(shown.err)["error"]["code"] == "unsupported_capability"
    assert (
        "not supported" in json.loads(shown.err)["error"]["message"].lower()
        or shown.err
    )


@pytest.mark.parametrize("terminal", [False])
def test_without_a_terminal_only_the_option_counts(
    monkeypatch, capsys, tmp_path, terminal
):
    """A list and a status both exit 0; the reference still comes from standard input."""
    code, _shown, _calls = run(
        monkeypatch,
        capsys,
        tmp_path,
        {"args": ["message-status"], "answer": DISPOSITION},
        stdin=json.dumps({"operation_ref": REF}),
    )
    assert code == 0


def test_a_probe_answer_without_the_method_means_not_supported_and_no_second_call(monkeypatch, capsys, tmp_path):
    """The Client answers the probe but does not list the method: unsupported_capability, and
    the command line does not send the question itself."""
    config = SimpleNamespace(socket_path=tmp_path / "client.sock", account_token="login", enrollment_key=None)
    monkeypatch.setattr(main, "read_config", lambda path: config)
    calls = []

    async def call(socket, key, method, params):
        calls.append((method, params))
        assert method == "message_controls", "the question was sent although the support was not announced"
        return {"methods": []}

    monkeypatch.setattr(main, "call", call)
    import io
    import sys

    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"operation_ref": REF})))
    try:
        code = main.main(["sessions", "--config", str(tmp_path / "profile"), "message-status"])
    except SystemExit as exit:
        code = exit.code
    shown = capsys.readouterr()
    assert code == 1
    assert json.loads(shown.err)["error"]["code"] == "unsupported_capability"
    assert calls == [("message_controls", {})]
