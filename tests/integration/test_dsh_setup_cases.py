"""D1 to D3 of #957 step 6: what the command itself does for a DSH setup.

docs/modules/joining.md, "Setting up DSH, and moving an old setup". These are the halves of D1 to D3 that belong to
the command: the connection file and the plugin add for a DSH home that has no TeamUp (D1), and for an old setup
with a pinned shared entry the sentence with the real command, then the command, then a restart after which the
pinned chat still has what it had (D2, D3). The command takes the installation that holds the pinned chat's
sessions, also when another ordinary installation has DSH chats of its own. The other half, two chats with two
members and a second chat with an identity of its own, needs the plugin of the other task and is tested on the
joint head.

Everything runs against a throwaway profile, Server, Client and DSH home. ``PATH`` holds nothing but a trap and
the place to look is passed in, so the real DSH of this computer is never started.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from teamup_client import _joining
from test_dsh_identity_source import PIN, peer, tool
from test_dsh_setup_command import (
    calls_of,
    command,
    connection_of,
    dsh_local,
    shared_entry,
    stand_in_path,
    write_stand_in,
)
from test_dsh_setup_hint import (
    assert_setup_sentence,
    last_line,
    original_answer,
    relayed_counting,
)
from test_loop import (
    available_port,
    private_data_dir,
    process,
    seed_accounts,
    tcp_is_ready,
    wait_for_start,
)
from test_member_origin_approval import configure, install
from test_wake import InstallDeveloper

REGISTER = {"name": "Reviewer", "description": "Reviews changes."}


@contextmanager
def desk(socket_dir, tmp_path, monkeypatch, *, patch=None):
    """A throwaway Server behind a relay, profile, DSH home and stand-in. The Client is started and
    stopped by the case, because the command needs it stopped."""
    port = available_port()
    with relayed_counting(port) as relay:
        developer = InstallDeveloper(socket_dir, "alice", relay.server_port)
        database = private_data_dir(socket_dir) / "server.db"
        seed_accounts(database, developer)
        home = tmp_path / "dsh-home"
        (home / "profiles/desktop").mkdir(parents=True)
        patch_path = home / "profiles/desktop/cordis.patch.yml"
        if patch is not None:
            patch_path.write_text(patch, encoding="utf-8")
        archive = tmp_path / "teamup-dsh-plugin.zip"
        archive.write_bytes(b"PK\x03\x04 the plugin archive of this test")
        calls = tmp_path / "calls.jsonl"
        cli = write_stand_in(stand_in_path(tmp_path), calls)
        empty = tmp_path / "empty-bin"
        empty.mkdir()
        monkeypatch.setenv("PATH", str(empty))  # nothing on PATH can be a DSH of this computer
        monkeypatch.setenv("DSH_HOME", str(home))
        with process(
            "teamup_server.main", "server/src", ["--db", database, "--port", port], socket_dir / "server.log"
        ) as server:
            wait_for_start(lambda: tcp_is_ready(port), server)
            yield SimpleNamespace(
                dev=developer, profile=developer.config_path, relay=relay, home=home, patch_path=patch_path,
                archive=archive, cli=cli, calls_path=calls,
            )


@contextmanager
def client_of(rig):
    with rig.dev.daemon():
        yield


def chat_entry(developer, key, chat):
    """The entry of one chat, through the installation with this key."""
    return developer.agent({"TEAMUP_BINDING_KEY": key, PIN: chat}, identity_source="dsh")


def files_of(home):
    return sorted(str(path.relative_to(home)) for path in home.rglob("*") if path.is_file())


def test_d1_a_dsh_home_without_teamup_gets_the_connection_file_and_the_plugin(socket_dir, tmp_path, monkeypatch):
    """D1, the command's part: no TeamUp in DSH at all. The command writes the connection file
    with the socket and the key of a new dsh-local installation and adds the plugin once. No file
    of DSH is edited by hand: the connection file is the only one that appears."""
    setup = command()
    with desk(socket_dir, tmp_path, monkeypatch, patch=None) as r:
        before = files_of(r.home)
        setup(r.dev.config_path, r.archive, bundled=r.cli)
        [entry] = dsh_local(r)
        assert connection_of(r) == {"socket_path": str(r.dev.socket_path), "binding_key": entry["binding_key"]}
        assert [call["argv"] for call in calls_of(r)] == [
            ["plugin", "--profile", "desktop", "add", str(r.archive.absolute())]
        ]
        assert files_of(r.home) == sorted([*before, "teamup-connection.json"])
        assert not r.patch_path.exists()


@pytest.mark.parametrize("second", [False, True], ids=["one installation", "two installations"])
@pytest.mark.parametrize("retired", [False, True], ids=["the pinned chat is live", "the pinned identity is retired"])
def test_d2_d3_the_pinned_chat_keeps_what_it_had_across_the_command_and_a_restart(
    socket_dir, tmp_path, monkeypatch, second, retired
):
    """D2 and D3, the command's part: the shared entry names the command with its real path. The
    command then takes the installation that holds the pinned chat's sessions, also when another
    ordinary installation has a DSH chat that joined earlier, and creates no dsh-local. After the
    restart the pinned chat still has its old member, or still hears that its identity is retired,
    and the other installation's chat keeps its member too."""
    setup = command()
    chat, other = str(uuid4()), str(uuid4())
    with desk(socket_dir, tmp_path, monkeypatch, patch=shared_entry(chat)) as r:
        profile = r.dev.config_path.resolve()
        sentence = _joining._command(profile, "dsh-setup")
        pinned_key = r.dev.install_key  # the installation of the shared entry
        other_key = None
        if second:
            added = install("dsh-other")
            configure(r.dev, installs=[
                {"harness_instance_id": "claude-code@mac", "binding_key": pinned_key}, added,
            ])
            other_key = added["binding_key"]
        with client_of(r):
            async def before():
                other_member = None
                if other_key is not None:  # the other installation's chat joins first
                    async with chat_entry(r.dev, other_key, other) as session:
                        other_member = (await tool(session, "register", **REGISTER))["member_id"]
                async with chat_entry(r.dev, pinned_key, chat) as session:
                    member = (await tool(session, "register", **REGISTER))["member_id"]
                    if retired:
                        await tool(session, "retire_identity")
                async with peer(r.dev, {PIN: chat}, source=None) as shared:
                    result = await shared.call_tool("teamup_register", REGISTER)
                return member, other_member, result

            member, other_member, result = asyncio.run(before())
            if retired:
                assert result.isError, result.content[0].text
                text = result.content[0].text
                assert text.startswith(original_answer(chat) + "\n"), text
                assert_setup_sentence(last_line(text), sentence, app=False)
            else:
                assert not result.isError, result.content[0].text
                assert member in result.content[0].text
                assert_setup_sentence(last_line(result.content[-1].text), sentence, app=False)
        patch_before = r.patch_path.read_bytes()

        setup(r.dev.config_path, r.archive, bundled=r.cli)  # the Client is stopped now
        assert connection_of(r) == {"socket_path": str(r.dev.socket_path), "binding_key": pinned_key}
        assert dsh_local(r) == [], "a second installation was created"
        assert [call["argv"] for call in calls_of(r)] == [
            ["plugin", "--profile", "desktop", "add", str(r.archive.absolute())]
        ]
        assert r.patch_path.read_bytes() == patch_before

        with client_of(r):
            async def after():
                async with chat_entry(r.dev, pinned_key, chat) as session:
                    if retired:
                        # A new adapter process offers a retired chat its joining tools only.
                        result = await session.call_tool("teamup_register", REGISTER)
                        assert result.isError, result.content[0].text
                        assert result.content[0].text.startswith("member_retired: "), result.content[0].text
                    else:
                        assert (await tool(session, "register", **REGISTER))["member_id"] == member
                if other_key is not None:
                    async with chat_entry(r.dev, other_key, other) as session:
                        assert (await tool(session, "register", **REGISTER))["member_id"] == other_member

            asyncio.run(after())
