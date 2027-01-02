"""The setup sentence of the shared DSH entry comes from the Client (#957, step 6).

docs/modules/mcp-client-v1.md, "Shared DSH setup hint": a shared DSH entry asks the Client for
``dsh_setup_hint`` with empty params and no session. The Client answers with the complete setup
sentence, records no session and makes no Server request. The adapter keeps the shared pin notice
and puts the hint last, once; a hint that can't be had leaves the original answer intact.

Everything here runs against a throwaway profile, Server and Client. Nothing reads, writes or runs
against the real DSH folder or the real TeamUp profile of this computer.
"""

from __future__ import annotations

import asyncio
import json
import os
import socketserver
import threading
from contextlib import contextmanager
from uuid import uuid4

import pytest
from teamup_client import _joining
from teamup_client._config import owner_key, read_config
from teamup_client._protocol import frame
from teamup_client.ipc import ClientError, call
from test_dsh_identity_source import PIN, peer, tool
from test_loop import (
    available_port,
    client_is_ready,
    private_data_dir,
    process,
    seed_accounts,
    tcp_is_ready,
    wait_for_start,
)
from test_member_origin_approval import _Relay, _RelayServer
from test_wake import InstallDeveloper

REGISTER = {"name": "Reviewer", "description": "Reviews changes."}
UNKNOWN_KEY = "no-such-key"
NEXT, TELL = "Next step: ", 'Tell the person: "'
REFUSED = "This member's binding has been retired"


class _CountingRelay(_Relay):
    """The relay of the other tests, which also keeps every request it forwards."""

    def _record(self):
        self.server.seen.append((self.command, self.path))
        return _Relay._forward(self)

    do_GET = do_POST = do_PATCH = do_PUT = do_DELETE = _record


@contextmanager
def relayed_counting(upstream):
    with _RelayServer(("127.0.0.1", 0), _CountingRelay) as relay:
        relay.upstream, relay.posts, relay.answers = upstream, [], {}
        relay.lost, relay.held, relay.edits = set(), {}, {}
        relay.seen = []
        thread = threading.Thread(target=relay.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            yield relay
        finally:
            relay.shutdown()
            thread.join(5)


@contextmanager
def client_behind_a_relay(directory, *, allow_stop_for_update=False):
    """A Server behind a relay that keeps every request, and a started Client for it. A Client the
    app can stop for an update is started the way the app starts it."""
    port = available_port()
    with relayed_counting(port) as relay:
        developer = InstallDeveloper(directory, "alice", relay.server_port)
        seed_accounts(private_data_dir(directory) / "server.db", developer)
        with process(
            "teamup_server.main", "server/src",
            ["--db", private_data_dir(directory) / "server.db", "--port", port],
            directory / "server.log",
        ) as server:
            wait_for_start(lambda: tcp_is_ready(port), server)
            arguments = ["serve", "--config", developer.config_path]
            if allow_stop_for_update:
                arguments.append("--allow-stop-for-update")
            with process(
                "teamup_client.main", "client/shared/src", arguments, developer.log,
                home=developer.config_path.parent,
            ) as client:
                wait_for_start(lambda: client_is_ready(developer.socket_path, client), client)
                yield developer, relay


def last_line(text):
    """The one line of the form at the end of an answer, with nothing after it."""
    lines = text.splitlines()
    assert lines and lines[-1].startswith((NEXT, TELL)), text
    assert sum(1 for line in lines if line.startswith((NEXT, TELL))) == 1, text
    return lines[-1]


# joining.md, "DSH", word for word: the order the person has to follow is part of the sentence.
# TeamUp has to be stopped before the command runs, and started again before DSH reopens. Only
# Settings → Prepare for Update ends the Client of the Mac app, so that is what its sentence says.
WITH_THE_APP = (
    'Tell the person: "All chats in DeepSeek Harness still share one TeamUp identity. To give each chat its own, '
    'please choose Settings → Prepare for Update in TeamUp and wait for it to quit, then run this once: {command}. '
    'Then open TeamUp again, quit DeepSeek Harness completely and open it again."'
)
WITHOUT_THE_APP = (
    'Tell the person: "All chats in DeepSeek Harness still share one TeamUp identity. To give each chat its own, '
    'please stop the TeamUp Client on this computer, then run this once: {command}. Then start the Client again the '
    'way you started it before, quit DeepSeek Harness completely and open it again."'
)


def assert_setup_sentence(line, command, *, app):
    """The sentence of joining.md, word for word, in the order of the contract: stop TeamUp, run
    the command, start TeamUp again, reopen DSH. A Client the app can stop says so in the app's
    words; any other says how it was started."""
    assert line == (WITH_THE_APP if app else WITHOUT_THE_APP).format(command=command), line


def original_answer(chat):
    """The answer a retired pinned identity gets through the shared entry, without any hint."""
    return (
        f"member_retired: This MCP entry pins DSH chat {chat} with TEAMUP_DSH_SESSION. "
        "Every chat that uses this entry is answered as that chat. The pin is the cause. "
        "The pinned identity was retired and cannot be reused. Reloading MCP changes nothing. "
        "Use one teamup-mcp process per chat from TeamUp's DSH plugin."
    )


@pytest.mark.parametrize("app", [False, True], ids=["a Client without the app", "a Client the app can stop"])
def test_the_hint_call_records_no_session_and_sends_nothing(socket_dir, app):
    """The call itself, on a Client that is otherwise idle: the answer is the complete sentence of
    this kind of Client, with the profile path as the system stores it. Nothing is recorded and
    nothing is sent, for a known key and for an unknown one. Extra params or a session are
    refused, and so is the owner's key."""
    with client_behind_a_relay(socket_dir, allow_stop_for_update=app) as (developer, relay):
        profile = developer.config_path.resolve()
        command = _joining._command(profile, "dsh-setup")
        assert str(profile) in command, command

        sessions = developer.sessions()

        def ask(key, params=None, session=None):
            before = list(relay.seen)
            try:
                answer = asyncio.run(call(developer.socket_path, key, "dsh_setup_hint", params or {}, session))
            except ClientError as error:
                answer = error
            # The idle Client's own presence heartbeat is the only request that may fall into this
            # short window; the call itself sends nothing. (Reading the sessions would send a
            # request of its own, so it is done once before and once after.)
            new = [request for request in relay.seen[len(before):]
                   if request != ("POST", "/v1/presence/heartbeat")]
            assert new == [], new
            return answer

        answer = ask(developer.install_key)
        assert set(answer) == {"hint"}, answer
        assert_setup_sentence(answer["hint"], command, app=app)

        for key in (UNKNOWN_KEY, owner_key(read_config(developer.config_path))):
            refused = ask(key)
            assert isinstance(refused, ClientError) and refused.code == "unauthorized", refused
            for word in (str(profile), str(developer.socket_path), "dsh-setup"):
                assert word not in refused.message, (word, refused.message)

        for params, session in (({"extra": 1}, None), ({}, {"kind": "dsh", "id": str(uuid4())})):
            refused = ask(developer.install_key, params, session)
            assert isinstance(refused, ClientError) and refused.code == "invalid_request", refused

        assert developer.sessions() == sessions, "a call recorded a session"


def test_the_shared_entry_keeps_its_answer_and_puts_the_hint_last(socket_dir):
    """A retired pinned chat through the shared entry: the code and the explanation of the pin
    stay, and the hint is the one last line. An unknown key gets its usual answer, without a hint
    and without a path, and no session is recorded for it."""
    chat = str(uuid4())
    with client_behind_a_relay(socket_dir) as (developer, relay):
        async def scenario():
            async with peer(developer, {PIN: chat}) as session:
                await tool(session, "register", **REGISTER)
                await tool(session, "retire_identity")

            async with peer(developer, {PIN: chat}, source=None) as shared:
                result = await shared.call_tool("teamup_register", REGISTER)
            assert result.isError
            text = result.content[0].text
            assert text.startswith(original_answer(chat) + "\n"), text
            profile = developer.config_path.resolve()
            assert_setup_sentence(last_line(text), _joining._command(profile, "dsh-setup"), app=False)

            sessions = developer.sessions()
            async with developer.agent({"TEAMUP_BINDING_KEY": UNKNOWN_KEY, PIN: chat}, identity_source=None) as shared:
                result = await shared.call_tool("teamup_register", REGISTER)
            assert result.isError
            text = result.content[0].text
            assert text.startswith("unauthorized: "), text
            assert last_line(text) == (
                'Tell the person: "The TeamUp entry in this app doesn\'t belong to the TeamUp that is running. '
                'Please set the entry up again with a key from the TeamUp profile on this computer, '
                'and restart this app."'
            ), text
            for word in (str(profile), str(developer.socket_path), chat, "dsh-setup"):
                assert word not in text, (word, text)
            assert developer.sessions() == sessions, "the call recorded a session"

        asyncio.run(scenario())


posix_only = pytest.mark.skipif(
    os.name != "posix", reason="the stand-in listens on the Client's Unix socket, which native Windows has not"
)

SENTENCE = WITHOUT_THE_APP.format(command="/opt/teamup-client dsh-setup --config '/tmp/it''s alice/client.json'")


@contextmanager
def stand_in_client(directory, hint, sentence=""):
    """A profile whose Client is a stand-in on its own socket; no Server, no real Client.

    The classes are defined here, not at import: native Windows has no Unix socket server, and
    the module has to import there so that pytest can skip these cases.
    """

    class _StandIn(socketserver.ThreadingUnixStreamServer):
        daemon_threads = True

    class _StandInHandler(socketserver.StreamRequestHandler):
        """A Client that refuses every call as a retired identity, and answers the hint as told."""

        def handle(self):
            for line in self.rfile:
                if not line.strip():
                    continue
                request = json.loads(line)
                self.server.calls.append(request["method"])
                if request["method"] == "dsh_setup_hint":
                    self.server.hint_requests.append(request)
                    if self.server.hint == "works":
                        self.wfile.write(frame({"result": {"hint": self.server.sentence}}))
                    elif self.server.hint == "an older Client":
                        self.wfile.write(frame({"error": {
                            "code": "invalid_request", "message": "Invalid method or parameters"}}))
                    elif self.server.hint == "an error":
                        self.wfile.write(frame({"error": {
                            "code": "unavailable", "message": "TeamUp Client is unavailable"}}))
                    # "no answer": the Client says nothing at all.
                    continue
                self.wfile.write(frame({"error": {"code": "member_retired", "message": REFUSED}}))

    developer = InstallDeveloper(directory, "alice", available_port())
    path = str(developer.socket_path)
    if os.path.exists(path):
        os.unlink(path)
    server = _StandIn(path, _StandInHandler)
    os.chmod(path, 0o600)  # what the Client's own endpoint has, and what a caller requires
    server.hint, server.sentence, server.calls, server.hint_requests = hint, sentence, [], []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield developer, server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


@posix_only
def test_the_hint_is_the_last_line_once(socket_dir):
    """The answer of the shared entry is its own, and the hint of the Client stands behind it as
    the one last line. The adapter asks once, with empty params and no session, and never repeats
    the original call."""
    chat = str(uuid4())
    with stand_in_client(socket_dir, "works", SENTENCE) as (developer, server):
        async def scenario():
            async with peer(developer, {PIN: chat}, source=None) as shared:
                result = await shared.call_tool("teamup_register", REGISTER)
            assert result.isError
            text = result.content[0].text
            assert text.startswith(original_answer(chat) + "\n"), text
            assert last_line(text) == SENTENCE, text
            assert server.calls.count("register") == 1, server.calls
            assert server.calls.count("dsh_setup_hint") == 1, server.calls
            [request] = server.hint_requests
            assert request["params"] == {} and "session" not in request, request

        asyncio.run(scenario())


@posix_only
@pytest.mark.parametrize("failure", ["an older Client", "no answer", "an error"])
def test_a_hint_that_cannot_be_had_leaves_the_original_answer(socket_dir, failure):
    """An older Client that refuses the unknown method, a Client that doesn't answer, and one
    that answers with an error: the answer stays exactly as it is today, and the adapter doesn't
    repeat the original call to get a hint."""
    chat = str(uuid4())
    with stand_in_client(socket_dir, failure) as (developer, server):
        async def scenario():
            async with peer(developer, {PIN: chat}, source=None) as shared:
                result = await shared.call_tool("teamup_register", REGISTER)
            assert result.isError
            text = result.content[0].text
            assert text == original_answer(chat), text
            assert "dsh-setup" not in text, text
            assert server.calls.count("register") == 1, server.calls
            assert server.calls.count("dsh_setup_hint") == 1, server.calls

        asyncio.run(scenario())
