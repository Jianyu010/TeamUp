"""The second half of D1 to D3 with the real plugin, after the command (#957, step 6).

docs/modules/joining.md, "Setting up DSH, and moving an old setup". The command's own part of D1 to D3 is in
test_dsh_setup_cases.py. Here the command runs first, and DSH then reopens with the real plugin under the fixture
host: after a fresh setup two chats have two members (D1); an old setup with a pinned shared entry keeps the pinned
chat's member and gives a second chat its own (D2); next to a retired pin a second chat still gets its own (D3).

Everything runs against a throwaway profile, Server, Client and DSH home. ``PATH`` holds nothing but a trap and the
place to look is passed in, so the real DSH of this computer is never started.
"""

from __future__ import annotations

import json
import os
import tarfile
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_dsh_chat_identity import (
    NOT_CONNECTED,
    OWN_TOOL,
    PIN,
    assert_member,
    chats,
    role,
)
from test_dsh_chat_identity import profile as _profile_fixture
from test_dsh_chat_identity import world as _world_fixture
from test_dsh_identity_source import peer, tool
from test_dsh_setup_command import command, shared_entry, stand_in_path, write_stand_in

profile = _profile_fixture
world = _world_fixture

posix_only = pytest.mark.skipif(
    os.name != "posix",
    reason="the stand-in that installs the archive is a script with a shebang, which native Windows cannot run",
)

PLUGIN = Path(__file__).resolve().parents[2] / "client/shared/harnesses/dsh-wake-plugin"
# What the new plugin says when a row has no complete connection, and what an installation that
# still has the old files says instead. Only the tail differs, so the update has to bring it back.
NEW_TAIL = "The DeepSeek Harness guide of your TeamUp version shows the one command that connects it."
OLD_TAIL = "Ask the person who set this up to connect it."

INSTALLER = """#!{python}
import json, os, shutil, sys, tarfile
path, arguments = sys.argv[1], sys.argv[2:]
with open({log!r}, "a", encoding="utf-8") as stream:
    stream.write(json.dumps({{"argv": arguments, "path": path, "dsh_home": os.environ.get("DSH_HOME")}}) + "\\n")
target = os.environ.get("STAND_IN_INSTALL_DIR")
if target:  # what `dsh plugin add` does with the archive: its files replace the installed ones
    shutil.rmtree(target)
    os.makedirs(target)
    with tarfile.open(arguments[-1]) as archive:
        for member in archive.getmembers():
            if member.name.startswith("package/") and not member.isdir():
                member.name = member.name[len("package/"):]
                archive.extract(member, target)
"""


@contextmanager
def setup_rig(here, tmp_path, monkeypatch):
    """What the command needs around the throwaway DSH home of the world: the profile folder, an
    empty PATH and the stand-in for DSH's command."""
    (here.dsh_home / "profiles/desktop").mkdir(parents=True, exist_ok=True)
    archive = tmp_path / "teamup-dsh-plugin.zip"
    archive.write_bytes(b"PK\x03\x04 the plugin archive of this test")
    calls = tmp_path / "calls.jsonl"
    cli = write_stand_in(stand_in_path(tmp_path), calls)
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))  # nothing on PATH can be a DSH of this computer
    monkeypatch.setenv("DSH_HOME", str(here.dsh_home))
    yield SimpleNamespace(archive=archive, cli=cli)


def test_d1_after_the_command_two_chats_have_two_members(world, tmp_path, monkeypatch):
    """D1: no TeamUp in DSH. The command writes the connection file; DSH reopens with the
    plugin's row naming no connection, and two new chats register and have two members. No file
    of DSH was edited by hand."""
    setup = command()

    async def scenario(here):
        first, second = chats(2)
        with setup_rig(here, tmp_path, monkeypatch) as r:
            setup(here.dsh.config_path, r.archive, bundled=r.cli)  # the Client is stopped
        assert not (here.dsh_home / "profiles/desktop/cordis.patch.yml").exists()
        with here.dsh.daemon():
            async with here.host(here.unconnected_row()) as host:
                await host.open(first, second)
                members = [await host.register(chat) for chat in (first, second)]
                assert len(set(members)) == 2
                for chat, member in zip((first, second), members, strict=True):
                    await assert_member(host, chat, member)
            assert set(here.dsh.sessions()) == {first, second}

    world(scenario)


@pytest.mark.parametrize("retired", [False, True], ids=["the pinned chat is live", "the pinned identity is retired"])
def test_d2_d3_after_the_command_the_pinned_chat_keeps_what_it_had(world, tmp_path, monkeypatch, retired):
    """D2 and D3: an old setup whose shared entry pins one chat, which already has a member. The
    command takes that chat's installation; DSH reopens with the real plugin and the leftover
    entry. The pinned chat keeps its old member, or still hears that its identity is retired, and
    a second chat gets a member of its own."""
    setup = command()

    async def scenario(here):
        pinned, second = chats(2)
        with setup_rig(here, tmp_path, monkeypatch) as r:
            (here.dsh_home / "profiles/desktop/cordis.patch.yml").write_text(shared_entry(pinned), encoding="utf-8")
            with here.dsh.daemon():  # the old setup: the shared entry answers every chat as the pinned one
                async with peer(here.dsh, {PIN: pinned}, source=None) as shared:
                    old = (await tool(shared, "register", **role(pinned)))["member_id"]
                    if retired:
                        await tool(shared, "retire_identity")
            setup(here.dsh.config_path, r.archive, bundled=r.cli)  # the Client is stopped now
            with here.dsh.daemon():
                async with here.host(here.unconnected_row(), shared=here.shared_entry(pinned)) as host:
                    await host.open(pinned, second)
                    if retired:
                        text = await host.call(pinned, "register", error="member_retired", **role(pinned))
                        assert "This is about this chat only" in text, text
                    else:
                        assert await host.register(pinned) == old
                        await assert_member(host, pinned, old)
                    own = await host.register(second)
                    assert own != old
                    await assert_member(host, second, own)
                assert set(here.dsh.sessions()) == {pinned, second}

    world(scenario)


def pack_plugin(target):
    """The plugin of this checkout as the archive the command hands to ``dsh plugin add``."""
    with tarfile.open(target, "w:gz") as archive:
        for name in ("package.json", "index.js", "queue.js", "cordis.patch.yml"):
            archive.add(PLUGIN / name, arcname=f"package/{name}")
    return target


def installing_stand_in(tmp_path, log):
    path = tmp_path / "DeepSeek Harness" / "bin" / "dsh"
    path.parent.mkdir(parents=True, exist_ok=True)
    import sys

    path.write_text(INSTALLER.format(python=sys.executable, log=str(log)), encoding="utf-8")
    path.chmod(0o755)
    return path


@posix_only
def test_an_installed_0_1_4_becomes_the_new_plugin_through_the_command(world, tmp_path, monkeypatch, profile):
    """An installation that reports 0.1.4 and still has the old wording for a row without a
    connection gets the plugin of this TeamUp version through dsh-setup: the version of the
    archive, the archive's files, and the new answers really there. The chat's own tools work
    through the connection file, and a leftover entry sends it to them."""
    setup = command()
    installed = Path(profile.host).parent.parent / "bundle/node_modules/teamup-dsh-wake"
    manifest = json.loads((installed / "package.json").read_text(encoding="utf-8"))
    manifest["version"] = "0.1.4"
    (installed / "package.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    script = (installed / "index.js").read_text(encoding="utf-8")
    assert script.count(NEW_TAIL) == 1, "the wording of the new plugin is not where the test expects it"
    (installed / "index.js").write_text(script.replace(NEW_TAIL, OLD_TAIL), encoding="utf-8")
    version = json.loads((PLUGIN / "package.json").read_text(encoding="utf-8"))["version"]
    assert version != "0.1.4", "the plugin of this version still reports 0.1.4, so an update would not install it"

    async def scenario(here):
        chat, other = chats(2)
        with setup_rig(here, tmp_path, monkeypatch):
            pass
        # The row holds half a connection and there is no file: the plugin refuses a shared entry
        # with its line for a missing connection, in the wording of the installed files.
        half = {**here.unconnected_row(), "TEAMUP_SOCKET": str(here.dsh.socket_path),
                "env": {"TEAMUP_SOCKET": str(here.dsh.socket_path)}}
        with here.dsh.daemon():  # before: the old wording answers
            async with here.host(half, shared=here.shared_entry(None)) as host:
                await host.ask("chat", chat=chat)
                line = await host.refused(chat, "register", **role(chat))
                assert line == NOT_CONNECTED.replace(NEW_TAIL, OLD_TAIL), line

        (here.dsh_home / "profiles/desktop").mkdir(parents=True, exist_ok=True)
        archive = pack_plugin(tmp_path / "teamup-dsh-wake.tgz")
        cli = installing_stand_in(tmp_path, tmp_path / "calls.jsonl")
        monkeypatch.setenv("STAND_IN_INSTALL_DIR", str(installed))
        setup(here.dsh.config_path, archive, bundled=cli)  # the Client is stopped

        assert json.loads((installed / "package.json").read_text(encoding="utf-8"))["version"] == version
        assert (installed / "index.js").read_text(encoding="utf-8") == (PLUGIN / "index.js").read_text(encoding="utf-8")
        with here.dsh.daemon():  # after: the connection file of the command, and the new answers
            async with here.host(half, shared=here.shared_entry(chat, name="company_chat")) as host:
                await host.open(chat, other)
                assert await host.register(chat)
                assert await host.register(other)
                name = (await host.ask("own_tools", chat=other))["teamup_register"]
                line = await host.refused(other, "register", entry="company_chat", **role(other))
                assert line == OWN_TOOL.format(name), line

    world(scenario)
