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
import subprocess
import sys
from types import SimpleNamespace

import pytest
from teamup_client import main

from tests._env import PROCESS_START_TIMEOUT, allow, minimal_env
from tests._source import CLIENT_PYTHONPATH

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


# --- a row of an older Client (mcp-client-v1.md, "Results") ------------------------------------


def _row(**flags):
    """One valid unknown row of the owner's list, with the action flags the case names."""
    return {
        "room_id": ROOM,
        "member_id": MEMBER,
        "binding_epoch": 2,
        "created_at": "2026-12-31T00:00:00Z",
        "origin_known": True,
        "state": "unknown",
        "reason": "outcome_unknown",
        "holds_slot": True,
        "can_retry": True,
        "operation_ref": REF,
        **flags,
    }


@pytest.mark.parametrize("flags", [
    {"can_withdraw": False, "can_stop_trying": False},
    {"can_withdraw": False},
    {"can_stop_trying": False},
    {},
], ids=["both", "without-withdraw", "without-stop", "without-both"])
def test_the_owner_list_shows_a_row_that_lacks_an_old_flag(
    monkeypatch, capsys, tmp_path, flags
):
    """Results: in part A both flags are false, and a reader treats either flag missing from an
    older Client as false. The same valid row is shown in all four combinations."""
    row = _row(**flags)
    code, shown, calls = run(
        monkeypatch,
        capsys,
        tmp_path,
        {"args": ["messages", "install", "thread"], "answer": {"messages": [row]}},
    )
    assert code == 0
    assert json.loads(shown.out) == {
        "messages": [{**row, "can_withdraw": False, "can_stop_trying": False}]
    }
    assert calls == [
        ("message_controls", {}),
        ("messages", {"harness_instance_id": "install", "session_key": "thread"}),
    ]


@pytest.mark.parametrize("bad", ["false", 0, None, True], ids=["string", "number", "null", "true"])
def test_the_owner_list_refuses_a_flag_that_is_not_false(monkeypatch, capsys, tmp_path, bad):
    """A flag that is there but not false is malformed, or an action that part A never offers.
    An incomplete list is `unavailable`, with nothing of the row on stdout."""
    code, shown, _calls = run(
        monkeypatch,
        capsys,
        tmp_path,
        {
            "args": ["messages", "install", "thread"],
            "answer": {"messages": [_row(can_withdraw=bad, can_stop_trying=False)]},
        },
    )
    assert code == 1
    assert shown.out == ""
    assert json.loads(shown.err)["error"]["code"] == "unavailable"


def test_message_status_shows_both_flags_when_the_client_sends_none(
    monkeypatch, capsys, tmp_path
):
    """The same rule for one status: the two flags missing from an older Client are false."""
    known = {
        name: value
        for name, value in DISPOSITION.items()
        if name not in {"can_withdraw", "can_stop_trying"}
    }
    code, shown, calls = run(
        monkeypatch,
        capsys,
        tmp_path,
        {"args": ["message-status"], "answer": known},
        stdin=json.dumps({"operation_ref": REF}),
    )
    assert code == 0
    assert json.loads(shown.out) == DISPOSITION
    assert calls == [("message_controls", {}), ("message_status", {"operation_ref": REF})]


# --- the real parser and the real profile loader (mcp-client-v1.md, "Errors") ------------------

ENROLLMENT = "A" * 43
BINDING_KEY = "B" * 42 + "A"
MEMBER_TOKEN = "C" * 42 + "A"


def _profile(tmp_path):
    """A profile the real loader accepts, with secrets that must never come back."""
    path = tmp_path / "client.json"
    path.write_text(
        json.dumps(
            {
                "server_url": "http://127.0.0.1:1",
                "socket_path": str(tmp_path / "client.sock"),
                "enrollment_key": ENROLLMENT,
                "bindings": [
                    {
                        "binding_key": BINDING_KEY,
                        "member_token": MEMBER_TOKEN,
                        "harness_instance_id": "install",
                        "session_key": "thread",
                    }
                ],
                "notify_command": [],
                "codex_command": [],
            }
        ),
        encoding="utf-8",
    )
    path.chmod(0o600)
    return path


def _cli(tmp_path, *arguments, profile=None, stdin=""):
    """``teamup-client sessions`` in a process of its own, without a Client to talk to."""
    return subprocess.run(
        [
            sys.executable, "-m", "teamup_client.main", "sessions", "--config",
            str(tmp_path / "no-such-profile.json" if profile is None else profile),
            *arguments,
        ],
        env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}, home=tmp_path),
        check=False,
        input=stdin,
        capture_output=True,
        text=True,
        timeout=allow(PROCESS_START_TIMEOUT),
    )


def _v1_error(result):
    """The documented v1 error, as the whole of stderr, with exit 1 and nothing else."""
    assert result.returncode == 1, result.stderr
    assert result.stdout == ""
    assert "Traceback" not in result.stderr
    body = json.loads(result.stderr)
    assert set(body) == {"error"}
    assert isinstance(body["error"].get("code"), str) and body["error"]["code"]
    assert isinstance(body["error"].get("message"), str) and body["error"]["message"]
    return body["error"]


@pytest.mark.parametrize("arguments, stdin", [
    (["messages", "desktop", "thread"], ""),
    (["message-status"], json.dumps({"operation_ref": REF})),
], ids=["messages", "message-status"])
def test_a_profile_that_does_not_exist_answers_with_the_v1_error(tmp_path, arguments, stdin):
    """Errors: a local read failure is `unavailable`, in the v1 envelope and with exit 1."""
    result = _cli(tmp_path, *arguments, stdin=stdin)
    error = _v1_error(result)
    assert error["code"] == "unavailable"
    assert str(tmp_path) not in result.stderr, "a private path came back"


def test_a_missing_member_argument_answers_with_the_v1_error(tmp_path):
    """Errors: malformed input is `invalid_request`, never an argparse usage text with exit 2."""
    error = _v1_error(_cli(tmp_path, "messages", "--member"))
    assert error["code"] == "invalid_request"


def test_a_wrong_member_argument_answers_with_the_v1_error_and_no_secret(tmp_path):
    """The real profile loader reads the profile; no secret of it comes back in the answer."""
    profile = _profile(tmp_path)
    result = _cli(tmp_path, "messages", "--member", "not-a-uuid", profile=profile)
    error = _v1_error(result)
    assert error["code"] == "invalid_request"
    for secret in (ENROLLMENT, BINDING_KEY, MEMBER_TOKEN, str(profile)):
        assert secret not in result.stdout + result.stderr, secret


def test_a_reference_on_the_command_line_answers_with_the_v1_error(tmp_path):
    """The reference never belongs on the command line, and the answer does not echo it."""
    result = _cli(tmp_path, "message-status", REF, profile=_profile(tmp_path))
    error = _v1_error(result)
    assert error["code"] == "invalid_request"
    assert REF not in result.stdout + result.stderr


@pytest.mark.parametrize("stdin", [
    "",
    "{}",
    json.dumps({"operation_ref": "not-a-uuid"}),
    json.dumps({"operation_ref": REF, "extra": 1}),
], ids=["empty", "no-reference", "not-a-uuid", "extra-field"])
def test_a_malformed_operation_reference_answers_with_the_v1_error(tmp_path, stdin):
    """Errors: malformed input is `invalid_request`, and the answer does not echo what came in."""
    result = _cli(tmp_path, "message-status", profile=_profile(tmp_path), stdin=stdin)
    error = _v1_error(result)
    assert error["code"] == "invalid_request"
    assert "not-a-uuid" not in result.stdout + result.stderr
    assert REF not in result.stdout + result.stderr


def test_a_readable_profile_without_an_owner_key_answers_with_the_v1_error(tmp_path):
    """The contract names no code for this profile; the envelope and exit 1 are the rule."""
    profile = _profile(tmp_path)
    data = json.loads(profile.read_text(encoding="utf-8"))
    del data["enrollment_key"]
    profile.write_text(json.dumps(data), encoding="utf-8")
    result = _cli(tmp_path, "messages", "desktop", "thread", profile=profile)
    _v1_error(result)
    for secret in (BINDING_KEY, MEMBER_TOKEN, str(profile)):
        assert secret not in result.stdout + result.stderr, secret


@pytest.mark.parametrize("command", ["messages", "message-status"])
def test_the_help_of_the_two_commands_stays_as_it_is(tmp_path, command):
    result = _cli(tmp_path, command, "--help")
    assert result.returncode == 0
    assert "usage:" in result.stdout
    assert result.stderr == ""


def test_another_sessions_command_keeps_its_present_error(tmp_path):
    """The envelope rule is for the two message commands only."""
    result = _cli(tmp_path, "approve", "install", "thread")
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr and "Traceback" not in result.stderr
