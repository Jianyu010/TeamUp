"""Joining without a question, step 1 (#983, #957): docs/modules/joining.md at
8e5665278851fac2c93afa8db822b5c02d8a430e, "The rule" and the rows J1 to J7, J9, J11, J12, J15,
J16 and J18 of "Use cases / Joining".

The cases run on the rig of test_member_origin_approval: a real Client behind a relay, a real
Server, and the owner and its sessions on the ways they really take. The profile is signed in and
has no `auto_approve`.
"""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Thread
from uuid import uuid4

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from teamup_client.ipc import ClientError, call
from test_codex_registration import hook
from test_loop import (
    Developer,
    available_port,
    private_data_dir,
    process,
    tcp_is_ready,
    wait_for_start,
)
from test_member_origin_approval import (  # noqa: F401 - desk is a fixture
    ENROLL,
    PROVISION,
    Desk,
    desk,
    install,
)

from tests._env import minimal_env, short_socket_dir
from tests._source import CLIENT_PYTHONPATH, MCP_PYTHONPATH

# Each app the way it really names its chat: the arguments of its teamup-mcp process, the
# environment of its launch, what its call carries, and the prefix its native ID has.
APPS = {
    "codex": (["--identity-source", "codex"], {}, lambda session: {"threadId": session}, ""),
    "claude code": (["--identity-source", "claude-code"],
                    lambda session: {"CLAUDE_CODE_SESSION_ID": session, "CLAUDECODE": "1"}, None, ""),
    # ZCode's native ID matches (sess|session)_..., and explicit DSH mode reads TEAMUP_DSH_SESSION.
    "zcode": (["--zcode"], {}, lambda session: {"session_id": session}, "session_"),
    "dsh": (["--identity-source", "dsh"],
            lambda session: {"DSH_SESSION_ID": session, "TEAMUP_DSH_SESSION": session}, None, ""),
}


def ask_as(desk, session, method, kind, **params):  # noqa: F811
    """A call of the session itself with the key of the ordinary installation, as the app that
    made the session."""
    config = json.loads(desk.dev.config_path.read_text())
    key, = (item["binding_key"] for item in config["installs"] if item["harness_instance_id"] == "ordinary")
    return asyncio.run(call(desk.dev.socket_path, key, method, params, {"kind": kind, "id": session}))


def ask_when_ready(desk, session, method, **params):  # noqa: F811
    """The session's call, tried again while the Client is not answering yet: the socket's file
    is there a moment before the Client answers on it."""
    deadline = time.monotonic() + 15
    while True:
        try:
            return desk.ask(session, method, **params)
        except ClientError as error:
            if error.code != "unavailable" or time.monotonic() > deadline:
                raise
            time.sleep(0.05)


@asynccontextmanager
async def adapter(desk, arguments, env):  # noqa: F811
    """The app's own teamup-mcp process against the Client of the desk."""
    config = json.loads(desk.dev.config_path.read_text())
    key, = (item["binding_key"] for item in config["installs"] if item["harness_instance_id"] == "ordinary")
    server = StdioServerParameters(
        command=sys.executable, args=["-m", "teamup_mcp.main", *arguments],
        env=minimal_env({"PYTHONPATH": MCP_PYTHONPATH, "TEAMUP_SOCKET": str(desk.dev.socket_path),
                         "TEAMUP_BINDING_KEY": key, **env}, home=desk.dev.config_path.parent),
    )
    async with stdio_client(server) as (reader, writer), ClientSession(reader, writer) as session:
        await session.initialize()
        yield session


def alerts(desk):  # noqa: F811
    """The desktop notices the Client asked for, each as [title, *rest]."""
    path = desk.dev.desktop
    return [json.loads(line)[1:] for line in path.read_text().splitlines()] if path.exists() else []


def together(*calls):
    """Run the calls at the same time and return their answers and their errors by index."""
    answers, errors = {}, {}

    def run(index, call):
        try:
            answers[index] = call()
        except ClientError as error:  # the call's own answer, kept for the assertion
            errors[index] = error

    threads = [Thread(target=run, args=(index, call)) for index, call in enumerate(calls)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
        assert not thread.is_alive(), "a call did not finish"
    return answers, errors


def test_a_new_chat_is_a_member_after_one_register_call(desk):  # noqa: F811
    """J1: Signed in, no `auto_approve` in the profile. A new chat calls `teamup_register`: it
    is a member after this one call. No command, no alert."""
    session = str(uuid4())
    with desk.client():
        member = desk.ask(session, "register", name="New chat", description="Joins.")["member_id"]
        assert member
        assert desk.state(session) == "approved"
        assert not [notice for notice in alerts(desk) if session in " ".join(notice)], (
            f"the Client asked for an alert: {alerts(desk)}"
        )


def test_two_new_chats_of_one_installation_are_two_members(desk):  # noqa: F811
    """J3: Two new chats of one installation register at the same time: two members."""
    first, second = str(uuid4()), str(uuid4())
    with desk.client():
        answers, errors = together(
            lambda: desk.ask(first, "register", name="First chat", description="Joins."),
            lambda: desk.ask(second, "register", name="Second chat", description="Joins."),
        )
        assert not errors, {index: error.code for index, error in errors.items()}
        assert answers[0]["member_id"] != answers[1]["member_id"]
        assert {desk.state(first), desk.state(second)} == {"approved"}


def test_two_first_calls_of_one_chat_are_one_session_and_one_member(desk):  # noqa: F811
    """J4: The same new chat makes two first calls at the same time: one session and one
    member."""
    session = str(uuid4())
    with desk.client():
        answers, errors = together(
            lambda: desk.ask(session, "register", name="New chat", description="Joins."),
            lambda: desk.ask(session, "register", name="New chat", description="Joins."),
        )
        assert not errors, {index: error.code for index, error in errors.items()}
        assert answers[0]["member_id"] == answers[1]["member_id"]
        assert desk.sql("SELECT COUNT(*) FROM sessions WHERE session_key = ?", session) == [(1,)]


def test_a_new_chat_takes_over_a_free_member_and_creates_none(desk):  # noqa: F811
    """J5: A new chat first calls `teamup_binding_status`, then takes over a free member of the
    account: it gets that member, and no second one is created."""
    holder = str(uuid4())
    with desk.client():
        member = desk.register(holder, name="Earlier chat")
        desk.ask(holder, "release_binding")
    session = str(uuid4())
    with desk.client():
        status = desk.ask(session, "binding_status")
        free = [row for row in status["account_members"] if row["member_id"] == member]
        assert free and not free[0]["bound"], status["account_members"]
        desk.ask(session, "connect_binding", member_id=member)
        after = desk.ask(session, "binding_status")
        assert after["bound_member"]["member_id"] == member
        assert len(after["account_members"]) == len(status["account_members"])


def test_a_first_call_that_needs_a_member_names_register(desk):  # noqa: F811
    """J6: A new chat first calls `teamup_send_message`: `not_registered`, with the next step
    `teamup_register`; no member is created."""
    session = str(uuid4())
    with desk.client():
        with pytest.raises(ClientError) as refused:
            desk.ask(session, "send_message", room_id=str(uuid4()), client_message_id="first", text="Hello")
        assert refused.value.code == "not_registered", refused.value
        assert "Next step: call teamup_register." in str(refused.value)
        assert desk.enrollments(session) == [], "the Client sent an enrollment for a chat without a member"


def test_a_session_the_owner_rejected_stays_rejected(desk):  # noqa: F811
    """J9: A session was rejected before the update, and calls `teamup_register`: refused. Its
    state is unchanged, also after a restart. Holds today.

    The row is the one an owner decision left, in either version: a first call that today's
    Client answers with `session_pending` and the new one lets in, then the rejection."""
    session = str(uuid4())
    with desk.client():
        with pytest.raises(ClientError):
            desk.ask(session, "list_rooms")  # today the session waits here; after step 1 it is let in
        desk.decide(session, state="rejected")
        with pytest.raises(ClientError) as refused:
            desk.ask(session, "register", name="Rejected chat", description="Joins.")
        assert refused.value.code == "unauthorized", refused.value
        assert desk.state(session) == "rejected"
    with desk.client():
        with pytest.raises(ClientError) as refused:
            desk.ask(session, "register", name="Rejected chat", description="Joins.")
        assert refused.value.code == "unauthorized", refused.value
        assert desk.state(session) == "rejected"


def test_an_unknown_key_is_refused_and_nothing_is_recorded(desk):  # noqa: F811
    """J15: An unknown key: refused, and nothing is recorded. Holds today."""
    session = str(uuid4())
    with desk.client():
        with pytest.raises(ClientError) as refused:
            asyncio.run(call(
                desk.dev.socket_path, "an-unknown-key", "register",
                {"name": "Stranger", "description": "Joins."}, {"kind": "dsh", "id": session},
            ))
        assert desk.sql("SELECT COUNT(*) FROM sessions WHERE session_key = ?", session) == [(0,)]
        assert refused.value.code == "unauthorized", refused.value


def test_each_app_joins_with_its_real_session_reference(desk):  # noqa: F811
    """J2: The same for Codex, Claude Code, ZCode and DSH, each with its real session reference:
    the same, and each chat has its own member."""
    async def scenario():
        members = {}
        for app, (arguments, env, meta, prefix) in APPS.items():
            session = f"{prefix}{uuid4().hex}" if prefix else str(uuid4())
            async with adapter(desk, arguments, env(session) if callable(env) else env) as agent:
                answer = await agent.call_tool(
                    "teamup_register", {"name": f"{app} chat", "description": "Joins."},
                    meta=meta(session) if meta else None,
                )
                assert not answer.isError, f"{app}: {answer.content[0].text}"
                members[app] = answer.structuredContent["member_id"]
        return members

    with desk.client():
        members = asyncio.run(scenario())
    assert len(set(members.values())) == len(APPS), members


def test_without_a_sign_in_nothing_is_recorded_and_the_next_call_joins(desk):  # noqa: F811
    """J11: Nobody is signed in: the sentence about signing in. No session is recorded. After the
    sign-in the next call joins."""
    session = str(uuid4())
    config = json.loads(desk.dev.config_path.read_text())
    account_token = config.pop("account_token")
    config.pop("enrollment_key", None)
    desk.dev.config_path.write_text(json.dumps(config))
    with desk.dev.daemon():  # nobody is signed in, so the owner cannot call
        with pytest.raises(ClientError) as refused:
            ask_when_ready(desk, session, "register", name="New chat", description="Joins.")
        assert refused.value.code == "unauthorized", refused.value
        line = str(refused.value).strip().splitlines()[-1]
        opening = 'Tell the person: "Please stop the TeamUp Client on this computer, then run this and sign in: '
        closing = '. Then start the Client again the way you started it before, and tell me to go on."'
        assert line.startswith(opening) and line.endswith(closing), line
        # The command as the Client writes it: its last three words are the login and the
        # profile, the path in single quotes where the shell of the system needs them.
        words = [quoted or bare for quoted, bare in re.findall(r"'([^']*)'|(\S+)", line[len(opening):-len(closing)])]
        assert words[-3:] == ["login", "--config", str(desk.dev.config_path.resolve())], line
        assert "{" not in line and "}" not in line, f"a placeholder is left in the line: {line}"
        assert desk.sql("SELECT COUNT(*) FROM sessions WHERE session_key = ?", session) == [(0,)]
    config["account_token"] = account_token  # the person signs in
    desk.dev.config_path.write_text(json.dumps(config))
    with desk.client():
        assert desk.ask(session, "register", name="New chat", description="Joins.")["member_id"]


def test_the_registration_hook_makes_a_member_in_the_chosen_folder_only(desk):  # noqa: F811
    """J18: The registration hook runs in the chosen folder: the chat is a member without a
    question. Outside the folder nothing happens."""
    profile = desk.dev.config_path.parent
    chosen, outside = profile / "chosen", profile.parent / "outside"
    chosen.mkdir()
    outside.mkdir()
    in_folder, elsewhere = str(uuid4()), str(uuid4())
    with desk.client():
        asyncio.run(hook(desk.dev, elsewhere, install="ordinary", cwd=outside))
        assert desk.sql("SELECT COUNT(*) FROM sessions WHERE session_key = ?", elsewhere) == [(0,)], (
            "the hook acted outside the chosen folder"
        )
        asyncio.run(hook(desk.dev, in_folder, install="ordinary", cwd=chosen))
        assert desk.state(in_folder) == "approved", "the hook left a question open"
        assert ask_as(desk, in_folder, "binding_status", "codex")["state"] == "bound", (
            "the chat is not a member"
        )


def listed(desk):  # noqa: F811
    """What `teamup-client sessions` prints, by session."""
    result = desk.command()
    assert result.returncode == 0, result.stderr
    return {row["session_key"]: row for row in json.loads(result.stdout)["sessions"]}


def test_a_hook_call_that_comes_late_adds_the_folder_once(desk):  # noqa: F811
    """The folder of a chat that joined by itself (the Lab lead's decision, Loop Lab msg-74974):
    the hook call comes too late, so the chat joined with an unknown folder; the next hook call
    adds it. A second, different folder changes nothing, and neither the state nor a proof
    changes."""
    profile = desk.dev.config_path.parent
    chosen, other = profile / "chosen", profile / "other"
    chosen.mkdir()
    other.mkdir()
    session = str(uuid4())

    async def joins_by_itself():
        async with adapter(desk, ["--identity-source", "codex"], {}) as agent:
            answer = await agent.call_tool(
                "teamup_register", {"name": "Late chat", "description": "Joins."},
                meta={"threadId": session},
            )
        assert not answer.isError, answer.content[0].text

    with desk.client():
        asyncio.run(joins_by_itself())  # the chat is a member before its hook call comes
        row = listed(desk)[session]
        assert row["folder"] is None, row
        assert (row["state"], row["joined_by_itself"], desk.proofs()) == ("approved", True, 0), row
        asyncio.run(hook(desk.dev, session, install="ordinary", cwd=chosen))
        row = listed(desk)[session]
        assert row["folder"] is not None, "the hook call that came late did not add the folder"
        assert Path(row["folder"]).resolve() == chosen.resolve(), row
        assert (row["state"], row["joined_by_itself"], desk.proofs()) == ("approved", True, 0), row
        asyncio.run(hook(desk.dev, session, install="ordinary", cwd=other))
        row = listed(desk)[session]
        assert row["folder"] is not None, "the second hook call took the folder away"
        assert Path(row["folder"]).resolve() == chosen.resolve(), "a known folder was replaced"
        assert (row["state"], row["joined_by_itself"], desk.proofs()) == ("approved", True, 0), row


@pytest.fixture
def key_only():
    """A Client whose profile has only the old shared `enrollment_key`, and a Server that takes it."""
    with short_socket_dir() as root:
        port = available_port()
        dev = Developer(root, "alice", port)
        config = json.loads(dev.config_path.read_text())
        config["installs"] = [install("ordinary")]
        dev.config_path.write_text(json.dumps(config))
        with process(
            "teamup_server.main", "server/src", ["--db", private_data_dir(root) / "server.db", "--port", port],
            root / "server.log", {"TEAMUP_ENROLLMENT_KEYS": json.dumps({"alice": dev.enrollment_key})},
        ) as server:
            wait_for_start(lambda: tcp_is_ready(port), server)
            yield Desk(dev, None, port)


def in_the_usual_shell(command, desk):  # noqa: F811
    """The command as the answer gives it, in the usual shell of the system."""
    env = minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}, home=desk.dev.config_path.parent)
    if sys.platform == "win32":
        return subprocess.run(["powershell", "-NoProfile", "-Command", command], env=env,
                              capture_output=True, text=True, timeout=120, check=False)
    return subprocess.run(["sh", "-c", command], env=env, capture_output=True, text=True, timeout=120, check=False)


def test_with_auto_approve_false_the_chat_joins_and_one_warning_names_the_remove_command(desk):  # noqa: F811
    """J7: `auto_approve: false` in the profile: the chat joins; one warning at the start of the
    Client names the command to remove a chat.

    The warning shows the command with its placeholders: no path of the profile is in the log.
    """
    config = json.loads(desk.dev.config_path.read_text())
    config["installs"][0]["auto_approve"] = False
    desk.dev.config_path.write_text(json.dumps(config))
    session = str(uuid4())
    with desk.client():
        assert desk.ask(session, "register", name="New chat", description="Joins.")["member_id"]
        log = desk.dev.log.read_text(errors="replace")
        warnings = [line for line in log.splitlines() if "auto_approve" in line]
        assert len(warnings) == 1, f"the warning must come once per start: {warnings}"
        assert ("teamup-client sessions --config PATH reject HARNESS_INSTANCE_ID SESSION_ID"
                in warnings[0]), warnings[0]
        assert str(desk.dev.config_path) not in log, "a path of the profile is in the log"
    with desk.client():  # a second start: one more warning, no more
        assert desk.ask(session, "list_rooms")["rooms"] == []
        warnings = [line for line in desk.dev.log.read_text(errors="replace").splitlines()
                    if "auto_approve" in line]
        assert len(warnings) == 2, f"the warning must come once per start: {warnings}"


def test_a_profile_with_only_the_enrollment_key_waits_and_names_a_command_that_works(key_only):
    """J12: A profile with only `enrollment_key`: `session_pending`, with a command that works
    as it stands. The test takes the command out of the answer and runs it unchanged; after
    that the chat joins."""
    session = str(uuid4())
    with key_only.client():
        with pytest.raises(ClientError) as refused:
            key_only.ask(session, "register", name="New chat", description="Joins.")
        assert refused.value.code == "session_pending", refused.value
        line = str(refused.value).strip().splitlines()[-1]
        opening = 'Tell the person: "To let this chat into TeamUp, run: '
        assert line.startswith(opening) and line.endswith('"'), line
        command = line[len(opening):-1]
        assert command.endswith(f" approve ordinary {session}"), command
        assert "{" not in command and "}" not in command and "<" not in command, command
        result = in_the_usual_shell(command, key_only)
        assert result.returncode == 0, f"the command of the answer did not run: {result.stderr}"
        assert key_only.ask(session, "register", name="New chat", description="Joins.")["member_id"]


def test_another_refusal_keeps_the_text_it_has(desk):  # noqa: F811
    """G1 finishes only `not_registered`, `unavailable` on `register` and the helper refusal. A
    refusal about the Board keeps the text it has on lane D, word for word, so the candidate
    changes nothing else. Lane H, which finishes that refusal too, replaces this case."""
    session = str(uuid4())
    with desk.client():
        try:
            desk.register(session)  # With G1 the chat joins by itself.
        except ClientError as error:  # Without it the chat waits for the owner.
            assert error.code == "session_pending", error
            desk.decide(session)
            desk.register(session)
        room = desk.ask(session, "create_room", name="Review", visibility="public")["room_id"]
        with pytest.raises(ClientError) as refused:
            desk.ask(session, "ack_board", room_id=room, version=1)
        assert refused.value.code == "board_read_required", refused.value
        assert str(refused.value) == "Read the current board before acknowledging it"


def test_a_register_the_server_cannot_answer_names_the_repeat_and_the_repeat_gives_one_member(desk):  # noqa: F811
    """J16: The Server can't be reached at the first `teamup_register`: `unavailable` with its
    next step. The repeat gives one member."""
    session = str(uuid4())
    with desk.client():
        desk.relay.lost.update({("POST", ENROLL), ("POST", PROVISION)})
        with pytest.raises(ClientError) as refused:
            desk.ask(session, "register", name="New chat", description="Joins.")
        assert refused.value.code == "unavailable", refused.value
        assert str(refused.value).strip().splitlines()[-1] == (
            "Next step: wait one minute, then call teamup_register again. Repeating it is safe."
        ), str(refused.value)
        desk.relay.lost.clear()
        first = desk.ask(session, "register", name="New chat", description="Joins.")["member_id"]
        assert desk.ask(session, "register", name="New chat", description="Joins.")["member_id"] == first
