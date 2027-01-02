"""One next step in every answer (#957, step 3): the cases N1 to N7 of docs/modules/joining.md at
2d6494e545ae86350a444d5107dd4dace6e2f7a7, "One next step in every answer".

Every row of "The answers" is produced for real: a real Server behind a relay, a real Client, and
the real adapter an agent talks through, so that teamup-mcp's own rows come from teamup-mcp. The
rows of the DSH plugin are step 4 and are not here.

N1 checks the form of the last line, N2 runs the commands of the lines that have one, N3 looks
for a placeholder, a key, a token or a password in all the answers, and N4 for a path or a
command in the log and in what the Server received. N5 to N7 are about a retired identity.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import select
import shlex
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from teamup_client._config import read_config
from teamup_client._notices import open_store
from teamup_client._upstream import connect
from teamup_client.ipc import ClientError
from teamup_client.main import build_coordinator
from teamup_server.collaboration import Collaboration
from test_adapter_source import CODEX, adapter
from test_codex_wake import CodexDeveloper, FakeCodex
from test_dsh_identity_source import PIN, peer, refusals, with_client
from test_joining_rights_and_removal import PROFILE, Chats, Refused, running
from test_loop import (
    Developer,
    available_port,
    private_data_dir,
    process,
    seed_accounts,
    tcp_is_ready,
    tool,
    wait_for_start,
)
from test_member_origin_approval import (
    ENROLL,
    PROVISION,
    Desk,
    configure,
    install,
    relayed,
)

from tests._env import minimal_env, short_socket_dir
from tests._source import CLIENT_PYTHONPATH

NEXT = "Next step: "
TELL = 'Tell the person: "'
PASSWORD = "a sufficiently long password"


# The rig, and what one answer was made of


@contextmanager
def clients(*names, home_name=None, before_start=None):
    """A Server with one account for each name, and their started Clients behind one relay."""
    with short_socket_dir() as root:
        port = available_port()
        with relayed(port) as relay:
            home = root
            if home_name is not None:
                home = root / home_name
                home.mkdir(mode=0o700)
            people = [Developer(home, name, relay.server_port) for name in names]
            db = private_data_dir(root) / "server.db"
            seed_accounts(db, *people)
            for person in people:
                configure(person, installs=[install("ordinary")])
            with process(
                "teamup_server.main", "server/src", ["--db", db, "--port", port], root / "server.log"
            ) as server:
                wait_for_start(lambda: tcp_is_ready(port), server)
                desks = [Chats(person, relay, port) for person in people]
                if before_start is not None:
                    before_start(*desks)
                for desk in desks:
                    desk.start()
                try:
                    yield desks
                finally:
                    for desk in reversed(desks):
                        desk.stop()


@contextmanager
def old_key_client(home_name=None):
    """A profile with only the old shared ``enrollment_key``, and a Server that takes it."""
    with short_socket_dir() as root:
        port = available_port()
        home = root
        if home_name is not None:
            home = root / home_name
            home.mkdir(mode=0o700)
        dev = Developer(home, "alice", port)
        config = json.loads(dev.config_path.read_text())
        config["installs"] = [install("ordinary")]
        dev.config_path.write_text(json.dumps(config))
        with process(
            "teamup_server.main", "server/src", ["--db", private_data_dir(root) / "server.db", "--port", port],
            root / "server.log", {"TEAMUP_ENROLLMENT_KEYS": json.dumps({"alice": dev.enrollment_key})},
        ) as server:
            wait_for_start(lambda: tcp_is_ready(port), server)
            rig = Desk(dev, None, port)
            with rig.client():
                yield rig


def key_of(desk):
    return json.loads(desk.dev.config_path.read_text())["installs"][0]["binding_key"]


def through_adapter(desk, method, *, chat=None, key=None, source=CODEX, socket_path=None, meta=None, **arguments):
    """What the agent reads when it makes this call through the real adapter."""
    async def run():
        async with adapter(desk, key or key_of(desk), source, socket_path=socket_path) as agent:
            return await agent.call_tool(
                f"teamup_{method}", arguments, meta={**({"threadId": chat} if chat else {}), **(meta or {})}
            )

    answer = asyncio.run(run())
    text = answer.content[0].text
    if not answer.isError:
        return None, text
    code, _, message = text.partition(": ")
    return code, message


def refused(desk, chat, method, **arguments):
    """The refusal of a chat's call, as (code, message)."""
    try:
        desk.tool(chat, method, **arguments)
    except Refused as answer:
        code, _, message = str(answer).partition(": ")
        return code, message
    raise AssertionError("the call was not refused")


class Profile:
    """What Run needs of a rig that is a plain profile: its files and its own database."""

    def __init__(self, dev):
        self.dev, self.relay = dev, None

    def sql(self, statement, *values):
        path = self.dev.socket_path.with_name(f"{self.dev.socket_path.name}.notices.sqlite3")
        with closing(sqlite3.connect(path)) as db:
            return db.execute(statement, values).fetchall()


class Run:
    """What one produced answer was made of: the profile, and what may never show in it."""

    def __init__(self, desk, **values):
        self.desk = desk
        self.values = values
        self.profile = desk.dev.config_path.resolve()
        config = json.loads(desk.dev.config_path.read_text())
        self.secrets = {
            config.get("account_token"), config.get("enrollment_key"), PASSWORD,
            *(item["binding_key"] for item in config["installs"]),
            *(item["binding_key"] for item in config.get("bindings", [])),
        } - {None}
        try:
            self.secrets |= {row[0] for row in desk.sql("SELECT member_token FROM sessions")}
        except sqlite3.Error:  # no Client ran for this row
            pass
        self.log = desk.dev.log.read_text(errors="replace") if desk.dev.log.exists() else ""
        self.received = json.dumps(desk.relay.posts) if desk.relay is not None else ""


# The rows of the table, each produced for real


def not_registered():
    with clients("alice") as (desk,):
        chat, _ = desk.joins()
        room = desk.tool(chat, "create_room", name="Review", visibility="public")["room_id"]
        code, message = refused(desk, str(uuid4()), "send_message", room_id=room,
                                client_message_id="m1", text="Text")
        return code, message, Run(desk)


@contextmanager
def unsigned_profile(home_name=None):
    """A profile with no credential at all, a Server with a throwaway account for it, and no
    started Client."""
    with short_socket_dir() as root:
        port = available_port()
        with relayed(port) as relay:
            home = root
            if home_name is not None:
                home = root / home_name
                home.mkdir(mode=0o700)
            dev = Developer(home, "alice", relay.server_port)
            db = private_data_dir(root) / "server.db"
            seed_accounts(db, dev)
            configure(dev, installs=[install("ordinary")])
            config = json.loads(dev.config_path.read_text())
            config.pop("account_token")
            config.pop("enrollment_key", None)
            dev.config_path.write_text(json.dumps(config))
            with process(
                "teamup_server.main", "server/src", ["--db", db, "--port", port], root / "server.log"
            ) as server:
                wait_for_start(lambda: tcp_is_ready(port), server)
                yield Chats(dev, relay, port)


def nobody_is_signed_in():
    # Nobody is signed in, so the owner cannot call: the Client starts without that call.
    with unsigned_profile() as desk, desk.dev.daemon():
        code, message = refused(desk, str(uuid4()), "register", **PROFILE)
        return code, message, Run(desk, command=("login",))


def sign_in_expired_with_the_app():
    """The Console runs and its sign-in has expired: the account changed its password elsewhere,
    which ends every session of the account."""
    with short_socket_dir() as root:
        port = available_port()
        a = Developer(root, "alice", port)
        b = CodexDeveloper(root, "bob", port, FakeCodex(root))
        profile = json.loads(b.config_path.read_text())
        del profile["enrollment_key"]
        b.config_path.write_text(json.dumps(profile))
        database = private_data_dir(root) / "server.db"
        Collaboration(database, {"alice": a.enrollment_key}).create_account("bob", PASSWORD)
        thread = str(uuid4())
        with process(
            "teamup_server.main", "server/src", ["--db", database, "--port", port], root / "server.log"
        ) as server:
            wait_for_start(lambda: tcp_is_ready(port), server)

            async def exercise():
                async with b.signed_in_console(PASSWORD), b.codex_process() as agent:
                    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False) as api:
                        elsewhere = (await api.post(
                            "/v1/auth/login", json={"username": "bob", "password": PASSWORD}
                        )).json()["access_token"]
                        changed = await api.post(
                            "/v1/auth/password", headers={"Authorization": f"Bearer {elsewhere}"},
                            json={"current_password": PASSWORD, "new_password": secrets.token_urlsafe(32)},
                        )
                        assert changed.status_code == 200, changed.text
                    answer = await agent.call_tool("teamup_register", PROFILE, meta={"threadId": thread})
                    text = answer.content[0].text
                    assert answer.isError, text
                    code, _, message = text.partition(": ")
                    return code, message

            code, message = asyncio.run(exercise())
        return code, message, Run(Profile(b))


def client_unreachable():
    with running("alice") as (desk,):
        code, message = through_adapter(
            desk, "register", chat=str(uuid4()), socket_path=desk.dev.socket_path.with_name("missing.sock"),
            **PROFILE,
        )
        return code, message, Run(desk)


def server_unreachable_on_register():
    with clients("alice") as (desk,):
        desk.relay.lost.update({("POST", ENROLL), ("POST", PROVISION)})
        code, message = refused(desk, str(uuid4()), "register", **PROFILE)
        return code, message, Run(desk)


def no_attempt_can_succeed():
    """The Client's own parts over a real upstream that can never open: a managed profile whose
    ``server_socket`` is too long. It runs in process because a running Client can't have that
    profile: it exits at the start. Native Windows has no limit for a socket path, so there the
    cause is the Server's identity: the Workspace was moved to a Server, and this address answers
    as another one."""
    return _no_attempt_can_succeed("identity" if sys.platform == "win32" else "socket")


def _no_attempt_can_succeed(cause):
    """The row's answer, produced for real with this cause."""
    with short_socket_dir() as root:
        port = available_port()
        dev = Developer(root, "alice", port)
        seed_accounts(private_data_dir(root) / "server.db", dev)
        config = json.loads(dev.config_path.read_text())
        config["installs"] = [install("ordinary")]
        if cause == "identity":
            config["workspace_scope"] = {
                "address": f"http://127.0.0.1:{port}/", "state": "state", "rooms": "rooms",
                "server": "server", "spellings": [],
            }
            config["expected_server"] = {
                "server_id": secrets.token_hex(32), "owner_id": "owner", "confirmed": False,
            }
            config["previous_transport"] = {"server_url": f"http://127.0.0.1:{port}"}
        else:
            config["server_socket"] = str(root / ("x" * 140))
            config["managed_ssh"] = {"host": "team", "remote_port": 1}
        dev.config_path.write_text(json.dumps(config))
        chat = str(uuid4())

        async def exercise():
            profile = read_config(dev.config_path)
            # The identity cause needs the address to answer; the socket one can never open.
            async with connect(profile, transport_ready=(lambda: cause == "identity")) as upstream:
                coordinator = build_coordinator(profile, upstream, notices, None, None, {})
                try:
                    await coordinator.execute(config["installs"][0]["binding_key"], "register",
                                              dict(PROFILE), {"kind": "codex", "id": chat})
                except ClientError as error:
                    return error.code, error.message
            raise AssertionError("the call was not refused")

        with open_store(dev.socket_path) as notices:
            if cause == "identity":
                # The address has to answer, as another Server than the one the profile expects.
                with process("teamup_server.main", "server/src",
                             ["--db", private_data_dir(root) / "server.db", "--port", port],
                             root / "server.log") as server:
                    wait_for_start(lambda: tcp_is_ready(port), server)
                    code, message = asyncio.run(exercise())
            else:
                code, message = asyncio.run(exercise())
        return code, message, Run(Desk(dev, None, port), cause=cause)


def unknown_key():
    with clients("alice") as (desk,):
        code, message = through_adapter(desk, "register", chat=str(uuid4()), key="no-such-key", **PROFILE)
        return code, message, Run(desk)


def removed_chat():
    with clients("alice") as (desk,):
        chat, _ = desk.joins()
        desk.remove(chat)
        code, message = refused(desk, chat, "list_rooms")
        return code, message, Run(desk, command=("sessions", "approve"), ids=("ordinary", chat))


def waiting_with_the_old_key():
    with old_key_client() as rig:
        chat = str(uuid4())
        code, message = through_adapter(rig, "register", chat=chat, **PROFILE)
        return code, message, Run(rig, command=("sessions", "approve"), ids=("ordinary", chat))


def waiting_with_a_worker_key():
    with clients("alice") as (desk,):
        desk.sql("INSERT INTO worker_installations VALUES ('ordinary')")
        code, message = refused(desk, str(uuid4()), "register", **PROFILE)
        return code, message, Run(desk)


def own_identity_retired():
    with clients("alice") as (desk,):
        chat, member = desk.joins()
        desk.tool(chat, "retire_identity")
        code, message = refused(desk, chat, "register", **PROFILE)
        return code, message, Run(desk, member=member, chat=chat)


def takeover_of_a_retired_member():
    with clients("alice") as (desk,):
        chat, member = desk.joins()
        desk.tool(chat, "retire_identity")
        code, message = refused(desk, str(uuid4()), "connect_binding", member_id=member)
        return code, message, Run(desk, member=member)


def member_of_another_session():
    with clients("alice") as (desk,):
        _, member = desk.joins()
        code, message = refused(desk, str(uuid4()), "connect_binding", member_id=member)
        return code, message, Run(desk, member=member)


def gave_up_its_member():
    with clients("alice") as (desk,):
        chat, _ = desk.joins()
        desk.tool(chat, "release_binding")
        code, message = refused(desk, chat, "list_rooms")
        return code, message, Run(desk)


def withheld_credential():
    """The chat's member credential was made at one Server address, and the Client now points at
    another: the credential is withheld, and the session starts unbound."""
    with clients("alice") as (desk,):
        chat, _ = desk.joins()
        desk.stop()
        config = json.loads(desk.dev.config_path.read_text())
        config["server_url"] = f"http://127.0.0.1:{desk.server_port}"  # the Server itself, not the relay
        desk.dev.config_path.write_text(json.dumps(config))
        desk.start()
        code, message = refused(desk, chat, "list_rooms")
        return code, message, Run(desk)


def displaced_by_another_session():
    with clients("alice") as (desk,):
        first, member = desk.joins()
        second = str(uuid4())
        refused(desk, second, "list_rooms")  # let in, without a member of its own
        desk.tool(second, "connect_binding", member_id=member, force=True)
        code, message = refused(desk, first, "list_rooms")
        return code, message, Run(desk)


def same_account(desk, other):
    """The second Client signs in with the account of the first one."""
    config = json.loads(desk.dev.config_path.read_text())
    configure(other.dev, account_token=config["account_token"])


def place_held_under_another_credential(home_name=None):
    with clients("alice", "alice2", home_name=home_name, before_start=same_account) as (desk, other):
        chat, _ = desk.joins()
        code, message = refused(other, chat, "register", **PROFILE)
        return code, message, Run(other, command=("sessions", "release"), ids=("ordinary", chat))


def no_chat_id():
    with clients("alice") as (desk,):
        code, message = through_adapter(desk, "register", source=[], **PROFILE)
        return code, message, Run(desk)


def helper_session():
    """A helper of a Codex chat: a thread of its own, and the marker of a subagent in its turn."""
    with clients("alice") as (desk,):
        code, message = through_adapter(desk, "register", chat=str(uuid4()),
                                        meta={"x-codex-turn-metadata": {"subagent_kind": "helper"}}, **PROFILE)
        return code, message, Run(desk)


def board_not_confirmed():
    with clients("alice") as (desk,):
        chat, _ = desk.joins()
        room = desk.tool(chat, "create_room", name="Review", visibility="public")["room_id"]
        other, _ = desk.joins()
        desk.tool(other, "join_room", room_id=room, client_request_id="join-1")
        code, message = refused(desk, other, "send_message", room_id=room, client_message_id="m1", text="Text")
        return code, message, Run(desk, room=room)


def room_not_found():
    with clients("alice") as (desk,):
        chat, _ = desk.joins()
        code, message = refused(desk, chat, "join_room", room_id=str(uuid4()), client_request_id="join-1")
        return code, message, Run(desk)


# What the last line of each row must be


def client_words():
    """The words that start a command of the running Client."""
    python = Path(sys.executable).absolute()
    entry = python.with_name("teamup-client.exe" if os.name == "nt" else "teamup-client")
    return [str(entry)] if entry.is_file() else [str(python), "-m", "teamup_client.main"]


def command_words(command):
    """The words of a command as the shell of the system reads them."""
    if os.name == "nt":
        words = []
        for quoted, bare in re.findall(r"'((?:[^']|'')*)'|(\S+)", command):
            words.append(quoted.replace("''", "'") if quoted or not bare else bare)
        return words[1:] if words[:1] == ["&"] else words
    return shlex.split(command)


def verbatim(text):
    def check(line, run):
        assert line == text, line
    return check


def sentence(prefix, suffix):
    def check(line, run):
        assert line.startswith(prefix) and line.endswith(suffix), line
    return check


def command(prefix, suffix):
    def check(line, run):
        assert line.startswith(prefix) and line.endswith(suffix), line
        words = command_words(line[len(prefix):-len(suffix)])
        first, *rest = run.values["command"]
        expected = client_words() + [first, "--config", str(run.profile), *rest, *run.values.get("ids", ())]
        assert words == expected, (words, expected)
    return check


def server_refusal():
    def check(line, run):
        assert line.startswith('Tell the person: "TeamUp can\'t reach its Server. '), line
        if run.values.get("cause") == "identity":
            assert "another TeamUp Server" in line and "No sign-in data was sent" in line, line
        else:
            assert "Restart the TeamUp Client after correcting the profile" in line, line
        assert str(run.profile) not in line and str(run.desk.dev.socket_path) not in line, line
        for secret in run.secrets:
            assert secret not in line, "a key or a token is in the line"
    return check


COMMANDS = {
    "sign_in": ('Tell the person: "Please stop the TeamUp Client on this computer, then run this and sign in: ',
                '. Then start the Client again the way you started it before, and tell me to go on."'),
    "removed_chat": ('Tell the person: "You removed this chat from TeamUp. To bring it back, run: ', '"'),
    "waiting_with_the_old_key": ('Tell the person: "To let this chat into TeamUp, run: ', '"'),
    "place_held_under_another_credential": (
        'Tell the person: "An old TeamUp connection of this chat is in the way. To end it, run: ', '"'),
}


ROWS = [
    ("not_registered", "not_registered", verbatim(NEXT + "call teamup_register."), not_registered),
    ("sign_in", "unauthorized", command(*COMMANDS["sign_in"]), nobody_is_signed_in),
    ("sign_in_with_the_app", "unauthorized", verbatim(
        'Tell the person: "Please open TeamUp and sign in. Then tell me to go on."'),
     sign_in_expired_with_the_app),
    ("client_unreachable", "unavailable", verbatim(
        'Tell the person: "I can\'t reach TeamUp on this computer. Please open TeamUp, and sign in if it asks. '
        'Then tell me to go on."'), client_unreachable),
    ("server_unreachable_on_register", "unavailable", verbatim(
        NEXT + "wait one minute, then call teamup_register again. Repeating it is safe."),
     server_unreachable_on_register),
    ("no_attempt_can_succeed", "unavailable", server_refusal(), no_attempt_can_succeed),
    ("unknown_key", "unauthorized", verbatim(
        'Tell the person: "The TeamUp entry in this app doesn\'t belong to the TeamUp that is running. '
        'Please set the entry up again with a key from the TeamUp profile on this computer, '
        'and restart this app."'), unknown_key),
    ("removed_chat", "unauthorized", command(*COMMANDS["removed_chat"]), removed_chat),
    ("waiting_with_the_old_key", "session_pending", command(*COMMANDS["waiting_with_the_old_key"]),
     waiting_with_the_old_key),
    ("waiting_with_a_worker_key", "session_pending", verbatim(
        'Tell the person: "This app uses a TeamUp key that is reserved for background workers. '
        'Please give it the key of an ordinary installation."'), waiting_with_a_worker_key),
    ("own_identity_retired", "member_retired", verbatim(
        'Tell the person: "The TeamUp identity of this chat was retired for good. Please open a new chat '
        'and ask it to register in TeamUp. It gets an identity of its own."'), own_identity_retired),
    ("takeover_of_a_retired_member", "member_retired", verbatim(
        NEXT + "call teamup_register. You get an identity of your own."), takeover_of_a_retired_member),
    ("member_of_another_session", "binding_in_use", verbatim(
        NEXT + "call teamup_register. You get an identity of your own."), member_of_another_session),
    ("gave_up_its_member", "binding_unbound", verbatim(NEXT + "call teamup_register."), gave_up_its_member),
    ("withheld_credential", "binding_unbound", verbatim(NEXT + "call teamup_register."), withheld_credential),
    ("displaced_by_another_session", "binding_displaced", verbatim(
        'Tell the person: "Another session took over this chat\'s TeamUp identity. I\'ve stopped. '
        'Please tell me if you want me to take it back."'), displaced_by_another_session),
    ("place_held_under_another_credential", "conflict",
     command(*COMMANDS["place_held_under_another_credential"]), place_held_under_another_credential),
    ("no_chat_id", "invalid_request", verbatim(
        'Tell the person: "This app didn\'t tell TeamUp which chat I am. '
        'Please check the TeamUp entry in this app."'), no_chat_id),
    ("helper_session", "invalid_request", verbatim(
        NEXT + "let the chat that started you make this TeamUp call."), helper_session),
    ("board_not_confirmed", "board_ack_required", verbatim(
        NEXT + "call teamup_get_board for this room, then teamup_ack_board with its version."),
     board_not_confirmed),
    ("room_not_found", "not_found", verbatim(
        'Tell the person: "I can\'t find this room. It may be private. '
        'Please ask its leader to invite me."'), room_not_found),
]


def last_line(message):
    """The one line of the form at the end of an answer, with nothing after it."""
    lines = message.splitlines()
    assert lines and lines[-1].startswith((NEXT, TELL)), message
    assert sum(1 for each in lines if each.startswith((NEXT, TELL))) == 1, message
    if lines[-1].startswith(TELL):
        assert lines[-1].endswith('"'), lines[-1]  # a command inside may quote with " itself
    return lines[-1]


@pytest.mark.parametrize(("name", "code", "check", "produce"), ROWS, ids=[row[0] for row in ROWS])
def test_every_row_ends_with_exactly_one_line_in_the_form(name, code, check, produce):
    """N1: every row of the table, produced for real: the same code as before, and exactly one
    last line in the form of the contract."""
    answer, message, run = produce()
    assert answer == code, message
    check(last_line(message), run)


def test_a_withheld_credential_names_the_reason_and_ends_with_one_line():
    """N1: a credential that belongs to another Server address isn't sent to this one. The answer
    names the reason and the way on, and ends with exactly one line in the form."""
    code, message, _run = withheld_credential()
    assert code == "binding_unbound", message
    assert "another Server address" in message and "server-moved" in message, message
    assert last_line(message) == NEXT + "call teamup_register.", message


# N2: the commands of the lines that have one


def run_in_the_usual_shell(command, home):
    """The command as the answer gives it, in the usual shell of the system."""
    env = minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}, home=home)
    if os.name == "nt":
        return subprocess.run(["powershell", "-NoProfile", "-Command", command], env=env,
                              capture_output=True, text=True, timeout=120, check=False)
    return subprocess.run(["sh", "-c", command], env=env, capture_output=True, text=True, timeout=120, check=False)


def the_command(message, name):
    """The command of a line, taken out of the answer as it stands."""
    prefix, suffix = COMMANDS[name]
    line = last_line(message)
    assert line.startswith(prefix) and line.endswith(suffix), line
    return line[len(prefix):-len(suffix)]


def odd_profile(run):
    path = str(run.profile)
    assert " " in path and "'" in path, path


def test_the_approve_command_of_a_waiting_chat_runs_unchanged_and_lets_it_in():
    """N2: the command of the line, with a space and an apostrophe in the path of the profile.
    It runs unchanged in the usual shell and does what it says."""
    with old_key_client(home_name="it's alice") as rig:
        chat = str(uuid4())
        code, message = through_adapter(rig, "register", chat=chat, **PROFILE)
        assert code == "session_pending", message
        odd_profile(Run(rig, command=("sessions", "approve"), ids=("ordinary", chat)))
        done = run_in_the_usual_shell(the_command(message, "waiting_with_the_old_key"),
                                      rig.dev.config_path.parent)
        assert done.returncode == 0, done.stderr
        answer, text = through_adapter(rig, "register", chat=chat, **PROFILE)
        assert answer is None and "member_id" in text, text


def test_the_approve_command_of_a_removed_chat_runs_unchanged_and_brings_it_back():
    """N2: the same for the command that brings a removed chat back."""
    with clients("alice", home_name="it's alice") as (desk,):
        chat, _ = desk.joins()
        desk.remove(chat)
        code, message = refused(desk, chat, "list_rooms")
        assert code == "unauthorized", message
        odd_profile(Run(desk, command=("sessions", "approve"), ids=("ordinary", chat)))
        done = run_in_the_usual_shell(the_command(message, "removed_chat"), desk.dev.config_path.parent)
        assert done.returncode == 0, done.stderr
        assert desk.tool(chat, "register", **PROFILE)["member_id"]


def at_terminal(command, answers, home):
    """The command in the usual shell at a terminal; each answer is typed when its question shows."""
    env = minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}, home=home)
    owner_side, command_side = os.openpty()
    try:
        child = subprocess.Popen(["sh", "-c", command], env=env, stdin=command_side, stdout=command_side,
                                 stderr=command_side)
    finally:
        os.close(command_side)
    output, pending, deadline = b"", list(answers), time.monotonic() + 60
    try:
        while time.monotonic() < deadline and child.poll() is None:
            if select.select([owner_side], [], [], 0.2)[0]:
                try:
                    chunk = os.read(owner_side, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                output += chunk
            if pending and pending[0][0] in output.decode(errors="replace").lower():
                os.write(owner_side, (pending.pop(0)[1] + "\n").encode())
                output = b""  # the next question is looked for in what follows this answer
        code = child.wait(timeout=max(1, deadline - time.monotonic()))
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)
        os.close(owner_side)
    return code, output.decode(errors="replace")


def test_the_sign_in_command_without_a_terminal_ends_at_once_and_names_the_username():
    """N2: where no terminal answers, the command doesn't wait for input: it ends with code 2
    and names --username."""
    with unsigned_profile("it's alice") as desk:
        with desk.dev.daemon():  # nobody is signed in, so the owner cannot call
            code, message = refused(desk, str(uuid4()), "register", **PROFILE)
            assert code == "unauthorized", message
            odd_profile(Run(desk, command=("login",)))
            command = the_command(message, "sign_in")
        # The Client has stopped with that block: the person runs the command.
        env = minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}, home=desk.dev.config_path.parent)
        if os.name == "nt":
            # PowerShell passes on the exit code of the last native command only when asked for it.
            shell = ["powershell", "-NoProfile", "-Command", f"{command}; exit $LASTEXITCODE"]
        else:
            shell = ["sh", "-c", command]
        done = subprocess.run(shell, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=120, check=False)
        assert done.returncode == 2, (done.returncode, done.stdout, done.stderr)
        assert "--username" in done.stderr, done.stderr
        assert "account_token" not in json.loads(desk.dev.config_path.read_text())


posix_terminal = pytest.mark.skipif(
    os.name != "posix", reason="the sign-in command is answered at a pseudo-terminal, which Windows has no equivalent for"
)


@posix_terminal
def test_the_sign_in_command_at_a_terminal_signs_in_and_the_chat_works_after_a_restart():
    """N2: stop the Client, run the command of the line at a terminal with a throwaway account,
    start the Client again: the chat's call then works."""
    with unsigned_profile("it's alice") as desk:
        with desk.dev.daemon():
            chat = str(uuid4())
            code, message = refused(desk, chat, "register", **PROFILE)
            assert code == "unauthorized", message
            odd_profile(Run(desk, command=("login",)))
            command = the_command(message, "sign_in")
        # The person stops the Client: it has ended with that block.
        done, text = at_terminal(command, [("username", "alice"), ("password", PASSWORD)],
                                 desk.dev.config_path.parent)
        assert done == 0, text
        assert "TeamUp login saved." in text, text
        with desk.client():  # and starts it again the way it was started before
            assert desk.tool(chat, "register", **PROFILE)["member_id"]


def test_the_release_command_runs_unchanged_and_ends_the_old_connection():
    """N2: the same for the command that ends an old connection of the chat."""
    with clients("alice", "alice2", home_name="it's alice", before_start=same_account) as (desk, other):
        chat, _ = desk.joins()
        code, message = refused(other, chat, "register", **PROFILE)
        assert code == "conflict", message
        odd_profile(Run(other, command=("sessions", "release"), ids=("ordinary", chat)))
        done = run_in_the_usual_shell(the_command(message, "place_held_under_another_credential"),
                                      other.dev.config_path.parent)
        assert done.returncode == 0, done.stderr
        assert other.tool(chat, "register", **PROFILE)["member_id"]


# N3 and N4: all the answers together


def test_no_answer_holds_a_placeholder_a_key_a_token_or_a_password():
    """N3: all these answers together."""
    for name, _code, _check, produce in ROWS:
        _answer, message, run = produce()
        assert "{" not in message and "}" not in message, name
        assert not re.search(r"<[^<>]+>", message), (name, message)
        for secret in run.secrets:
            assert secret not in message, (name, "a key, a token or a password is in the answer")


def test_an_unknown_key_gets_no_path_no_installation_and_no_session_id():
    """N3 for the unknown key (Loop Lab msg-75161): the same on teamup_register and on
    teamup_binding_status."""
    with clients("alice") as (desk,):
        chat, secrets = str(uuid4()), Run(desk).secrets
        for method, arguments in (("register", PROFILE), ("binding_status", {})):
            code, message = through_adapter(desk, method, chat=chat, key="no-such-key", **arguments)
            assert code == "unauthorized", (method, message)
            for word in (str(desk.dev.config_path.resolve()), str(desk.dev.socket_path), "ordinary", chat):
                assert word not in message, (method, word, message)
            for secret in secrets:
                assert secret not in message, (method, "a key or a token is in the answer")


def test_the_log_and_what_the_server_received_hold_no_path_and_no_command():
    """N4: the same runs' log, and what the Server received. Holds today."""
    for name, _code, _check, produce in ROWS:
        _answer, _message, run = produce()
        for text in (run.log, run.received):
            for word in (str(run.profile), *client_words(), "sessions --config", "login --config"):
                assert word not in text, (name, word)


# N5 to N7: a retired identity


def test_a_retired_identity_says_that_only_this_chat_is_meant():
    """N5: a chat's own identity was retired; it calls teamup_register: it hears that only this
    chat is meant, and the one sentence for the person."""
    code, message, _run = own_identity_retired()
    assert code == "member_retired", message
    assert "This is about this chat only" in message, message
    assert last_line(message) == (
        'Tell the person: "The TeamUp identity of this chat was retired for good. Please open a new chat '
        'and ask it to register in TeamUp. It gets an identity of its own."'
    ), message


def test_next_to_a_retired_identity_a_new_chat_joins():
    """N6: next to it, a new chat registers: it joins, and member_retired doesn't appear."""
    with clients("alice") as (desk,):
        retired, _ = desk.joins()
        desk.tool(retired, "retire_identity")
        chat, member = desk.joins()
        assert member
        for method in ("list_rooms", "binding_status"):
            try:
                desk.tool(chat, method)
            except Refused as answer:
                assert not str(answer).startswith("member_retired"), answer


def test_taking_over_a_retired_member_names_the_other_member_and_register_works():
    """N7: a new chat tries to take over the retired member: it hears that the other member is
    meant, and the next step teamup_register, which works."""
    with clients("alice") as (desk,):
        retired, member = desk.joins()
        desk.tool(retired, "retire_identity")
        chat = str(uuid4())
        code, message = refused(desk, chat, "connect_binding", member_id=member)
        assert code == "member_retired", message
        assert "This is about the member you named, not about you" in message, message
        assert last_line(message) == NEXT + "call teamup_register. You get an identity of your own.", message
        own = desk.tool(chat, "register", **PROFILE)["member_id"]
        assert own and own != member


# The Lab lead's condition 2 (Loop Lab msg-75172): a retired shared pin


def test_a_retired_shared_pin_gets_no_line_about_a_new_chat(socket_dir):
    """With a retired shared pin the specific text replaces the general line: the answer holds
    no "open a new chat", and no second next step next to the specific one."""
    chat = str(uuid4())

    async def scenario(developer):
        async with peer(developer, {PIN: chat}, source=None) as shared:
            await tool(shared, "register", **PROFILE)
            await tool(shared, "retire_identity")
            for name, text in (await refusals(shared)).items():
                assert "open a new chat" not in text.lower(), (name, text)
                lines = [each for each in text.splitlines() if each.startswith((NEXT, TELL))]
                assert len(lines) <= 1, (name, text)

    with_client(socket_dir, scenario)
