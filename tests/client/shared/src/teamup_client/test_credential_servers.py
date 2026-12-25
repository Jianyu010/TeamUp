"""Which Server address a stored member credential may be sent to (#854)."""

import asyncio
import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from uuid import uuid4

import pytest
from teamup_client import _bindings
from teamup_client import main as client_main
from teamup_client._bindings import BindingManager, server_address, server_moved
from teamup_client._config import (
    Binding,
    ClientConfig,
    Install,
    create_original_profile,
    read_config,
)
from teamup_client._connection import SSHSettings
from teamup_client._notices import UNKNOWN_SERVER, binding_scope, open_store
from teamup_client._session_lifecycle import SessionLifecycle
from teamup_client.ipc import ClientError

from tests._env import short_socket_dir

A, B, C = "https://a.example", "https://b.example", "https://c.example"
MEMBER = str(uuid4())
INSTALL = Install("installer", "codex-mac", auto_approve=True)
IDENTITY = (INSTALL.harness_instance_id, str(uuid4()))
REF = {"kind": "codex", "id": IDENTITY[1]}
STATIC = Binding("static-key", "static-credential", "static-mac", "session")


class Server:
    """Answers for one Server and keeps every credential it was given."""

    def __init__(self, **members):
        self.members, self.seen, self.down = members, [], False

    async def request(self, method, path, token=None, *, query=None, body=None, member_auth=True):
        self.seen.append(token)
        self.seen.append((body or {}).get("member_token"))
        if self.down:
            raise ClientError("unavailable", "down")
        if path == "/auth/capabilities":
            return {"owner_id": "owner"}
        if (method, path) == ("POST", "/members"):
            self.members[body["member_token"]] = str(uuid4())
            token = body["member_token"]
        elif path != "/members/me":
            raise ClientError("not_found", path)
        if token not in self.members:
            raise ClientError("not_registered", "unknown")
        return {
            "member_id": self.members[token], "owner_id": "owner", "binding_epoch": 1,
            "wake_connected": True,
        }


class Refusing(Server):
    """The Server that already has a member for the session under another credential."""

    async def request(self, method, path, token=None, **kwargs):
        if (method, path) == ("POST", "/members"):
            raise ClientError("conflict", "bare")
        return await super().request(method, path, token, **kwargs)


def config(address=A, *, bindings=(), installs=(INSTALL,)):
    return SimpleNamespace(
        server_url=address, account_token="account", enrollment_key=None,
        bindings=bindings, installs=installs,
    )


def manager_for(store, server, address=A, **options):
    async def show(*_args):
        pass

    manager = BindingManager(
        config(address, **options), server, store, SimpleNamespace(show=show), {"codex": object()}
    )
    manager.set_lifecycle_callbacks(
        start_session=lambda s: None, stop_session=lambda s: None,
        invalidate_binding=lambda s: None, invalidate_rooms=lambda s, r: None,
        sync_retirement=not_retired,
    )
    return manager


async def not_retired(_session):
    return False


async def confirmed(store, address=A, *, static=False):
    """A session whose credential the Server at ``address`` confirmed."""
    server = Server()
    manager = manager_for(store, server, address, bindings=(STATIC,) if static else ())
    session = (
        manager.sessions[STATIC.harness_instance_id, STATIC.session_key]
        if static else await manager.resolve(IDENTITY, INSTALL, REF)
    )
    server.members[session.binding.member_token] = MEMBER
    await manager.verify_member(session, not_retired)
    return session.binding.member_token


def forget_addresses(store):
    """The store as a Client without the record leaves it."""
    for table in ("credential_servers", "server_addresses", "set_aside_bindings"):
        store._db.execute(f"DROP TABLE {table}")
    store._db.commit()


@pytest.fixture
def scenario(tmp_path):
    def run(body):
        asyncio.run(asyncio.wait_for(body(tmp_path / "client.sock"), 20))

    return run


@pytest.mark.parametrize("static", [False, True])
@pytest.mark.parametrize("earlier_client", [False, True])
def test_another_address_never_gets_the_credential_and_the_first_one_keeps_it(
    scenario, caplog, static, earlier_client
):
    identity = (STATIC.harness_instance_id, STATIC.session_key) if static else IDENTITY
    bindings = (STATIC,) if static else ()

    async def body(path):
        with open_store(path) as store:
            token = await confirmed(store, static=static)
            if earlier_client:
                forget_addresses(store)
        with open_store(path) as store:
            server = Server()
            manager = manager_for(store, server, B, bindings=bindings)
            session = manager.sessions[identity]
            assert session.unbound and session.binding.member_token != token
            assert not session.wake_connected and session.workers == [] and not session.identity_ready.is_set()
            with pytest.raises(ClientError, match="another Server address") as refused:
                await manager.verify_member(session, not_retired)
            assert refused.value.code == "binding_unbound"
            assert ("teamup_register" in refused.value.message) is not static
            assert server.seen == []
            report = SessionLifecycle(manager, server, store).session_report()[0]
            assert report["withheld"] == {"reason": "other_server_address", "belongs_to": [A]}
            assert token not in json.dumps(report)
            assert "1 agent session(s) hold a credential for another" in caplog.text
            assert token not in caplog.text
        # The address it belongs to: nothing was lost, and nothing is asked of anyone.
        with open_store(path) as store:
            server = Server(**{token: MEMBER})
            manager = manager_for(store, server, A, bindings=bindings)
            await manager.verify_member(manager.sessions[identity], not_retired)
            assert manager.sessions[identity].member_id == MEMBER and token in server.seen

    scenario(body)


def test_the_first_start_after_the_upgrade_cuts_no_working_agent_off(scenario):
    async def body(path):
        with open_store(path) as store:
            token = await confirmed(store)
            forget_addresses(store)
        for down in (True, False):  # Also without an answer from the Server.
            with open_store(path) as store:
                server = Server(**{token: MEMBER})
                server.down = down
                session = manager_for(store, server).sessions[IDENTITY]
                assert not session.withheld and not session.unbound
                assert session.binding.member_token == token and session.member_id == MEMBER
        with open_store(path) as store:
            assert manager_for(store, Server(), B).sessions[IDENTITY].withheld

    scenario(body)


def test_an_unconfirmed_earlier_credential_is_assigned_once_or_withheld(scenario):
    async def body(path):
        with open_store(path) as store:
            store.add_session(*IDENTITY, "unconfirmed", "approved")
            # The store knows no other address, so it belongs to the first one used.
            session = manager_for(store, Server(), A).sessions[IDENTITY]
            assert session.binding.member_token == "unconfirmed"
            assert manager_for(store, Server(), B).sessions[IDENTITY].withheld
            # Now another address is known, and nothing says that this one was not used there.
            other = (IDENTITY[0], str(uuid4()))
            store.add_session(*other, "also-unconfirmed", "approved")
            assert manager_for(store, Server(), B).sessions[other].withheld
            assert not manager_for(store, Server(), A).sessions[other].withheld

    scenario(body)


def test_new_sessions_work_beside_records_of_another_address(scenario):
    async def body(path):
        with open_store(path) as store:
            await confirmed(store)
            server = Server()
            manager = manager_for(store, server, B, bindings=(STATIC,))
            session = manager.sessions[STATIC.harness_instance_id, STATIC.session_key]
            await manager.register(session, {"name": "New", "description": "New."})
            assert session.member_id and STATIC.member_token in server.seen
            thread = str(uuid4())
            fresh = await manager.resolve(
                (IDENTITY[0], thread), INSTALL, {"kind": "codex", "id": thread}
            )
            assert not fresh.withheld
            await manager.register(fresh, {"name": "Newer", "description": "New."})
            assert fresh.member_id

    scenario(body)


def test_a_withheld_session_joins_the_new_server_with_a_new_credential(scenario):
    async def body(path):
        with open_store(path) as store:
            token = await confirmed(store)
            server = Server()
            manager = manager_for(store, server, B)
            session = await manager.resolve(IDENTITY, INSTALL, REF)
            await manager.register(session, {"name": "At B", "description": "New."})
            joined = session.binding.member_token
            assert not session.withheld and token not in server.seen
        with open_store(path) as store:
            session = manager_for(store, server, B).sessions[IDENTITY]
            assert session.binding.member_token == joined and not session.withheld
            assert manager_for(store, Server(), A).sessions[IDENTITY].binding.member_token == token

    scenario(body)


def test_a_session_approved_at_another_address_belongs_there(scenario):
    async def body(path):
        with open_store(path) as store:
            pending = Install("installer", IDENTITY[0])
            with pytest.raises(ClientError):
                await manager_for(store, Server(), A, installs=(pending,)).resolve(
                    IDENTITY, pending, REF
                )
            manager = manager_for(store, Server(), B, installs=(pending,))
            manager.decide_session(IDENTITY, "approved")
            assert not manager.sessions[IDENTITY].withheld
            assert manager_for(store, Server(), A).sessions[IDENTITY].withheld

    scenario(body)


def test_a_release_owed_to_another_address_waits_for_it(scenario):
    async def body(path):
        with open_store(path) as store:
            token = await confirmed(store)
            manager_for(store, Server(), A).decide_session(IDENTITY, "rejected")
            server = Server()
            assert await manager_for(store, server, B).release_rejected(IDENTITY) == "pending"
            assert server.seen == [] and len(store.sessions_owing_release()) == 1
            server = Server()
            await manager_for(store, server, A).release_rejected(IDENTITY)
            assert token in server.seen

    scenario(body)


def ssh_config(directory, *, private=True, **ssh):
    return ClientConfig(
        "http://127.0.0.1:8765", directory / "client.sock", None, "account", (), None,
        installs=(INSTALL,), server_socket=directory / "server.sock", secure_private=private,
        managed_ssh=SSHSettings("me@host", 8765, **ssh),
    )


SPELLINGS = (
    {}, {"private": False}, {"ssh_port": 22}, {"identity_file": "/key"},
    {"private": False, "ssh_port": 22, "identity_file": "/key"},
)


def test_what_names_a_managed_ssh_server(tmp_path):
    plain = server_address(ssh_config(tmp_path))
    for settings in SPELLINGS:
        address = server_address(ssh_config(tmp_path, **settings))
        # The records' key is the one earlier Clients use with the same settings.
        assert address.key == ssh_config(tmp_path, **settings).remember_scope
        assert (address.server, address.label) == (plain.server, plain.label)
        assert {address.key, *address.spellings} >= {plain.key}
        assert address.key not in address.spellings
    other = server_address(ssh_config(tmp_path, ssh_port=2222, identity_file="/key"))
    assert other.server != plain.server and ":2222" in other.label
    assert "host" in plain.label and "me@" not in plain.label and "/key" not in other.label


@pytest.mark.parametrize("rebound", [False, True])
@pytest.mark.parametrize("settings", SPELLINGS)
def test_records_under_the_settings_in_use_count_alone(scenario, tmp_path, settings, rebound):
    """The Client loads what an earlier Client with the same settings recorded."""

    async def body(path):
        # The plain spelling holds newer-looking records of its own.
        plain, now = ssh_config(tmp_path), ssh_config(tmp_path, **settings)
        with open_store(path) as store:
            store.add_session(*IDENTITY, "own", "approved")
            for used, token in ((plain, "plain"), (now, "now" if rebound else None)):
                scope = binding_scope(used.remember_scope, Binding("", "own", *IDENTITY))
                store.confirm_binding_member(scope, MEMBER, "owner")
                if token:
                    store.save_session_member_binding(
                        used.remember_scope, IDENTITY, member_id=MEMBER, member_token=token,
                        scope=scope,
                    )
            forget_addresses(store)
        token = "now" if rebound else "own" if settings else "plain"
        for _ in range(2):
            with open_store(path) as store:
                session = BindingManager(now, Server(), store, None, {}).sessions[IDENTITY]
                assert (session.binding.member_token, session.scope) == (token, scope)
                assert not session.withheld and session.member_id == MEMBER

    scenario(body)


def test_changed_ssh_settings_withhold_no_agent(scenario, tmp_path):
    async def body(path):
        with open_store(path) as store:
            store.add_session(*IDENTITY, "own", "approved")
            store.confirm_binding_member(
                binding_scope(ssh_config(tmp_path).remember_scope, Binding("", "own", *IDENTITY)),
                MEMBER, "owner",
            )
            forget_addresses(store)
        # The first change comes with the upgrade. Later ones may name any other key file.
        for settings in ({"identity_file": "/1"}, {"identity_file": "/2", "ssh_port": 22}, {}):
            with open_store(path) as store:
                config = ssh_config(tmp_path, **settings)
                session = BindingManager(config, Server(), store, None, {}).sessions[IDENTITY]
                assert not session.withheld and session.binding.member_token == "own"
                if "ssh_port" not in settings and settings:
                    # Known only under this key file, which no later settings name.
                    store.add_session(
                        IDENTITY[0], "new", "new", "approved", server_url=config.remember_scope
                    )
                assert not BindingManager(config, Server(), store, None, {}).sessions[
                    IDENTITY[0], "new"
                ].withheld
                store.save_session_member_binding(
                    config.remember_scope, IDENTITY, member_id=MEMBER, member_token="rebound",
                    scope="scope",
                )
        with open_store(path) as store:
            config = ssh_config(tmp_path, identity_file="/3")
            assert not BindingManager(config, Server(), store, None, {}).sessions[IDENTITY].withheld
            # A credential that replaced the session's own one is brought by the owner.
            assert server_moved(store, config, ssh_config(tmp_path).remember_scope)["sessions"] == 2
            session = BindingManager(config, Server(), store, None, {}).sessions[IDENTITY]
            assert session.binding.member_token == "rebound"
            other = ssh_config(tmp_path, ssh_port=2222)
            assert BindingManager(other, Server(), store, None, {}).sessions[IDENTITY].withheld

    scenario(body)


def test_a_move_brings_a_connection_in_progress_to_other_ssh_settings(scenario, tmp_path):
    async def body(path):
        before, now = ssh_config(tmp_path), ssh_config(tmp_path, identity_file="/1")
        with open_store(path) as store:
            store.add_session(*IDENTITY, "own", "approved", server_url=before.remember_scope)
            store.start_bind(before.remember_scope, IDENTITY, MEMBER, "candidate")
            assert not BindingManager(now, Server(), store, None, {}).sessions[IDENTITY].withheld
            assert server_moved(store, now, before.remember_scope)["sessions"] == 1
            assert store.pending_bind(now.remember_scope, IDENTITY) == (MEMBER, "candidate")

    scenario(body)


@pytest.mark.parametrize("address", [A, B])
def test_a_start_and_a_move_load_retired_sessions_once(scenario, address):
    async def body(path):
        def run(sessions):
            with open_store(path.with_name(f"{sessions}.sock")) as store:
                for number in range(sessions):
                    identity = IDENTITY[0], str(number)
                    store.add_session(*identity, str(number), "approved", server_url=A)
                    store.retire_session(
                        A, identity, "scope", "codex",
                        {"member_id": MEMBER, "role_description": "R"},
                    )
                statements = []
                store._db.set_trace_callback(statements.append)
                manager_for(store, Server(), address)
                if address == B:
                    assert server_moved(store, config(B), A)["sessions"] == sessions
                return len(statements), sum("FROM retired_sessions AS" in s for s in statements)

        (few, loads), (many, more_loads) = run(10), run(30)
        assert loads == more_loads <= 3
        assert many - few <= 20 * 25  # A fixed number for each session.

    scenario(body)


@pytest.mark.parametrize("static", [False, True])
@pytest.mark.parametrize("earlier_client", [False, True])
def test_a_moved_server_keeps_members_at_both_addresses(scenario, static, earlier_client):
    bindings = (STATIC,) if static else ()
    identity = (STATIC.harness_instance_id, STATIC.session_key) if static else IDENTITY

    async def body(path):
        with open_store(path) as store:
            token = await confirmed(store, static=static)
            store.set_wake(*identity, ["room"], [], server_url=A, member_id=MEMBER)
            if earlier_client:
                forget_addresses(store)
        with open_store(path) as store:
            if not static:
                # The agent tried to join first; that attempt must not hide the member.
                manager = manager_for(store, Refusing(), B)
                with pytest.raises(ClientError, match="server-moved"):
                    await manager.register(
                        manager.sessions[identity], {"name": "Again", "description": "Again."}
                    )
            target = config(B, bindings=bindings)
            moved = server_moved(store, target, A)
            assert (moved["sessions"], moved["set_aside"]) == (1, 0)
            assert server_moved(store, target, A)["sessions"] == 0  # Repeatable.
            for address in (B, A):
                server = Server(**{token: MEMBER})
                manager = manager_for(store, server, address, bindings=bindings)
                session = manager.sessions[identity]
                await manager.verify_member(session, not_retired)
                assert session.member_id == MEMBER and token in server.seen
                assert session.scope == binding_scope(A, session.binding)
                assert store.wake(*identity, server_url=address, member_id=MEMBER)["rooms"] == ["room"]
            assert manager_for(store, Server(), C, bindings=bindings).sessions[identity].withheld

    scenario(body)


@pytest.mark.parametrize("static", [False, True])
def test_a_rotated_credential_moves_with_its_binding(scenario, static):
    bindings = (STATIC,) if static else ()
    identity = (STATIC.harness_instance_id, STATIC.session_key) if static else IDENTITY
    record = "static:" + binding_scope(A, STATIC) if static else A

    async def body(path):
        with open_store(path) as store:
            await confirmed(store, static=static)
            store.save_session_member_binding(
                record, identity, member_id=MEMBER, member_token="rotated", scope="scope",
                binding_epoch=3,
            )
            assert manager_for(store, Server(), B, bindings=bindings).sessions[identity].withheld
            server_moved(store, config(B, bindings=bindings), A)
            session = manager_for(store, Server(), B, bindings=bindings).sessions[identity]
            assert (session.binding.member_token, session.binding_epoch) == ("rotated", 3)

    scenario(body)


def test_an_interrupted_move_changes_nothing(scenario):
    async def body(path):
        with open_store(path) as store:
            await confirmed(store)
            before = list(store._db.iterdump())
            store._db.execute(
                "CREATE TEMP TRIGGER stop BEFORE INSERT ON member_canonical_scopes "
                "BEGIN SELECT RAISE(ABORT, 'stopped'); END"
            )
            with pytest.raises(sqlite3.Error):
                server_moved(store, config(B), A)
        with open_store(path) as store:
            assert list(store._db.iterdump()) == before
            assert manager_for(store, Server(), B).sessions[IDENTITY].withheld

    scenario(body)


def test_the_owner_command_names_addresses_and_refuses_unknown_ones(capsys):
    with short_socket_dir() as directory:
        path = directory / "client.json"
        path.touch(mode=0o600)
        path.write_text(json.dumps({
            "server_url": B, "socket_path": str(directory / "client.sock"), "bindings": [],
        }))
        with open_store(directory / "client.sock") as store:
            asyncio.run(confirmed(store))

        def command(*arguments):
            code = client_main.main(["server-moved", "--config", str(path), *arguments])
            return code, capsys.readouterr()

        def withheld():
            with open_store(directory / "client.sock") as store:
                return manager_for(store, Server(), B).sessions[IDENTITY].withheld

        code, output = command()
        assert code == 0 and json.loads(output.out) == {
            "server": B, "other_addresses": [{"address": A, "label": A}], "set_aside": [],
        }
        code, output = command("--from", C)
        assert code == 1 and "no records of that Server address" in output.err
        assert withheld()
        code, output = command("--from", A + "/")
        assert code == 0 and json.loads(output.out)["sessions"] == 1
        assert not withheld()
        with closing(sqlite3.connect(directory / "client.sock.notices.sqlite3")) as db:
            token = db.execute("SELECT member_token FROM sessions").fetchone()[0]
        assert token not in output.out + output.err


@pytest.mark.parametrize("released", [False, True])
def test_a_move_never_replaces_or_loses_a_member_that_works_at_the_target(scenario, released):
    """Approved at A, registered only at B: the move has nothing better to offer."""

    async def body(path):
        with open_store(path) as store:
            if released:
                await confirmed(store)
                store.save_session_member_binding(
                    A, IDENTITY, member_id=MEMBER, member_token="spent", scope="spent",
                    state="unbound",
                )
            else:
                await manager_for(store, Server(), A).resolve(IDENTITY, INSTALL, REF)
            store.set_wake(*IDENTITY, ["a"], [], server_url=A, member_id=MEMBER)
            server = Server()
            manager = manager_for(store, server, B)
            session = manager.sessions[IDENTITY]
            await manager.register(session, {"name": "At B", "description": "New."})
            store.set_wake(*IDENTITY, ["b"], [], server_url=B, member_id=MEMBER)
            working = session.binding.member_token
            moved = server_moved(store, config(B), A)
            assert (moved["sessions"], moved["set_aside"]) == (0, 0)
            assert store.wake(*IDENTITY, server_url=B, member_id=MEMBER)["rooms"] == ["b"]
        with open_store(path) as store:
            manager = manager_for(store, server, B)
            assert manager.sessions[IDENTITY].binding.member_token == working
            await manager.verify_member(manager.sessions[IDENTITY], not_retired)

    scenario(body)


def retire(store, address):
    profile = {"member_id": MEMBER, "role_description": "Retired"}
    store.retire_session(address, IDENTITY, "retired-scope", "codex", profile)


@pytest.mark.parametrize("joined", [False, True])
def test_a_retirement_moves_unless_a_member_works_at_the_target(scenario, joined):
    async def body(path):
        with open_store(path) as store:
            await confirmed(store)
            retire(store, A)
            if joined:
                manager = manager_for(store, Server(), B)
                await manager.register(
                    manager.sessions[IDENTITY], {"name": "At B", "description": "New."}
                )
            server_moved(store, config(B), A)
            manager = manager_for(store, Server(), B)
            assert (IDENTITY in manager.sessions) is joined
            assert (IDENTITY in manager.retired) is not joined

    scenario(body)


@pytest.mark.parametrize(("ours", "ours_known", "theirs", "theirs_known", "replaced"), [
    # A binding that ended gives way to a member that works at the other address.
    ("unbound", True, "bound", True, True),
    ("displaced", True, "bound", True, True),
    ("displaced", True, "bound", False, False),
    ("displaced", True, "displaced", True, False),
    # One that no Server confirmed may still be the one that the Server holds: its answer
    # was lost. It would then be the only way back to its member, so it never gives way.
    ("bound", False, "bound", True, False),
    ("bound", False, "bound", False, False),
    ("bound", False, "unbound", True, False),
    ("bound", True, "bound", True, False),
])
def test_what_a_move_replaces(scenario, ours, ours_known, theirs, theirs_known, replaced):
    async def body(path):
        with open_store(path) as store:
            store.add_session(*IDENTITY, "own", "approved", server_url=A)
            for address, token, state, known in (
                (A, "theirs", theirs, theirs_known), (B, "ours", ours, ours_known),
            ):
                store.save_session_member_binding(
                    address, IDENTITY, member_id=MEMBER if known else None, member_token=token,
                    scope=token, state=state,
                )
            assert server_moved(store, config(B), A)["set_aside"] == replaced
            token = store.session_member_binding(B, IDENTITY)["member_token"]
            assert token == ("theirs" if replaced else "ours")
            if replaced:
                session = manager_for(store, Server(), B).sessions[IDENTITY]
                assert not session.withheld and session.binding.member_token == "theirs"
            answer = server_moved(store, config(B), None)
            assert answer["set_aside"] == ([{
                "harness_instance_id": IDENTITY[0], "session_id": IDENTITY[1],
                "member_id": MEMBER if ours_known else None, "state": ours,
            }] if replaced else [])
            assert '"ours"' not in json.dumps(answer)
            # A credential that was brought here and ended here does not come back.
            store.save_session_member_binding(
                B, IDENTITY, member_id=MEMBER, member_token=token, scope=token, state="displaced",
            )
            if replaced:
                assert server_moved(store, config(B), A)["sessions"] == 0

    scenario(body)


def test_a_move_keeps_the_grants_that_a_member_has_at_the_target(scenario):
    async def body(path):
        with open_store(path) as store:
            await confirmed(store)
            store.set_wake(*IDENTITY, ["a"], [], server_url=A, member_id=MEMBER)
            store.mark_owner_wake_change(A, MEMBER, "scope")
            store.set_wake(*IDENTITY, [], [], server_url=B, member_id=MEMBER)
            server_moved(store, config(B), A)
            assert store.wake(*IDENTITY, server_url=B, member_id=MEMBER)["rooms"] == []
            marks = store._db.execute("SELECT server_url FROM member_wake_owner_marks").fetchall()
            assert marks == [(A,)]  # Never a part of one set beside a part of the other.

    scenario(body)


def test_only_credentials_without_an_address_are_of_an_unknown_one(scenario):
    async def body(path):
        with open_store(path) as store:
            await confirmed(store)
            retired = str(uuid4()), str(uuid4())
            store.retire_session(
                A, retired, "retired", "codex", {"member_id": MEMBER, "role_description": "R"}
            )
            other = (IDENTITY[0], "other")
            store.add_session(*other, "elsewhere", "approved")
            store.confirm_binding_member(
                binding_scope(C, Binding("", "elsewhere", *other)), MEMBER, "owner"
            )
            store._db.execute("DELETE FROM member_canonical_scopes")
            forget_addresses(store)
        with open_store(path) as store:
            assert all(s.withheld for s in manager_for(store, Server(), B).sessions.values())
            assert server_moved(store, config(B), "unknown")["sessions"] == 1
            sessions = manager_for(store, Server(), B).sessions
            assert sessions[IDENTITY].withheld and not sessions[other].withheld

    scenario(body)


def test_a_refused_new_credential_does_not_settle_what_another_address_holds(
    scenario, monkeypatch
):
    monkeypatch.setattr(_bindings, "REJECTED_RELEASE_QUIET_SECONDS", 0)

    async def body(path):
        with open_store(path) as store:
            token = await confirmed(store)
            server = Server()
            manager = manager_for(store, server, B)
            manager.reset_unbound_session_for_enroll(manager.sessions[IDENTITY])
            manager.decide_session(IDENTITY, "rejected")
            for _ in range(3):
                assert await manager.release_rejected(IDENTITY) == "pending"
            assert token not in server.seen
            assert len(store.sessions_owing_release()) == 1

    scenario(body)


@pytest.mark.parametrize("failure", ["conflict", "unavailable"])
def test_a_failed_registration_leaves_the_session_withheld(scenario, caplog, failure):
    class Failing(Server):
        fail = True

        async def request(self, method, path, token=None, **kwargs):
            answer = None
            if (method, path) != ("POST", "/members") or failure == "unavailable":
                answer = await super().request(method, path, token, **kwargs)
            if (method, path) == ("POST", "/members") and self.fail:
                raise ClientError(failure, "bare")
            return answer

    async def body(path):
        with open_store(path) as store:
            await confirmed(store)
            server = Failing()
            manager = manager_for(store, server, B)
            session = manager.sessions[IDENTITY]
            params = {"name": "At B", "description": "New."}
            with pytest.raises(ClientError) as failed:
                await manager.register(session, params)
            assert failed.value.code == failure
            assert ("server-moved" in failed.value.message) is (failure == "conflict")
            caplog.clear()
            for after in (manager, manager_for(store, server, B)):
                session = after.sessions[IDENTITY]
                assert session.withheld and session.unbound and not session.wake_connected
                with pytest.raises(ClientError, match="another Server address"):
                    await after.verify_member(session, not_retired)
            assert "1 agent session(s)" in caplog.text
            if failure == "unavailable":
                # The answer was lost: the same credential finds the member it made.
                server.fail = False
                made = next(iter(server.members))
                await after.register(session, params)
                assert session.binding.member_token == made and not session.withheld

    scenario(body)


@pytest.mark.parametrize("static", [False, True])
def test_a_store_that_names_no_address(scenario, static):
    """Clients like v0.3.2 kept only the digest of an address and a credential."""
    identity = (STATIC.harness_instance_id, STATIC.session_key) if static else IDENTITY
    options = {"bindings": (STATIC,) if static else ()}

    async def body(path):
        def old_store(name):
            return open_store(path.with_name(name))

        async def fill(store):
            token = await confirmed(store, static=static)
            store._db.execute("DELETE FROM member_canonical_scopes")
            forget_addresses(store)
            return token

        with old_store("moved.sock") as store:
            token = await fill(store)
        with old_store("moved.sock") as store:
            server = Server()
            manager = manager_for(store, server, B, **options)
            assert manager.sessions[identity].withheld and server.seen == []
            listed = server_moved(store, config(B, **options), None)["other_addresses"]
            assert [row["address"] for row in listed] == [UNKNOWN_SERVER]
            # Only what was there before is unknown: a new session is not.
            fresh = str(uuid4())
            session = await manager.resolve(
                (IDENTITY[0], fresh), INSTALL, {"kind": "codex", "id": fresh}
            )
            assert not session.withheld
            assert manager_for(store, Server(), B, **options).sessions[identity].withheld
            # Its real address is recognized, by a start and by the owner's command.
            restored = manager_for(store, Server(), A, **options).sessions[identity]
            assert restored.binding.member_token == token
            assert server_moved(store, config(C, **options), A)["sessions"] == 1
            assert server_moved(store, config(B, **options), "unknown")["sessions"] == 1
            for address in (B, C):
                session = manager_for(store, Server(), address, **options).sessions[identity]
                assert session.binding.member_token == token
        with old_store("same.sock") as store:
            token = await fill(store)
            store.add_session(IDENTITY[0], "never-registered", "never", "approved")
        with old_store("same.sock") as store:
            sessions = manager_for(store, Server(), A, **options).sessions
            assert not any(session.withheld for session in sessions.values())
            assert sessions[identity].binding.member_token == token

    scenario(body)


def test_static_records_are_not_addresses(scenario):
    async def body(path):
        with open_store(path) as store:
            await confirmed(store, static=True)
            store.save_session_member_binding(
                "static:" + binding_scope(A, STATIC),
                (STATIC.harness_instance_id, STATIC.session_key),
                member_id=MEMBER, member_token="rotated", scope="scope",
            )
            listed = server_moved(store, config(B, bindings=(STATIC,)), None)["other_addresses"]
            assert listed == [{"address": A, "label": A}]

    scenario(body)


def test_a_profile_set_up_again_at_the_same_path_withholds_the_old_sessions():
    with short_socket_dir() as directory:
        path = directory / "client.json"
        create_original_profile(path, A)
        socket_path = read_config(path, load_trust=False).socket_path
        socket_path.parent.mkdir(mode=0o700, exist_ok=True)
        with open_store(socket_path) as store:
            token = asyncio.run(confirmed(store))
        path.unlink()
        create_original_profile(path, B)
        again = read_config(path, load_trust=False)
        assert again.socket_path == socket_path  # The old directory is inherited.

        async def start():
            with open_store(socket_path) as store:
                server = Server()
                manager = manager_for(store, server, again.server_url)
                session = manager.sessions[IDENTITY]
                assert session.unbound and session.binding.member_token != token
                with pytest.raises(ClientError, match="another Server address") as refused:
                    await manager.verify_member(session, not_retired)
                assert refused.value.code == "binding_unbound"
                assert "server-moved" in refused.value.message and server.seen == []

        asyncio.run(start())


@pytest.mark.parametrize("record", ["pending", "retired", "member"])
def test_each_kind_of_record_at_the_target_of_a_move_stands_alone(scenario, record):
    async def body(path):
        with open_store(path) as store:
            store.add_session(*IDENTITY, "own", "approved")
            store.save_session_member_binding(
                A, IDENTITY, member_id=MEMBER, member_token="theirs", scope="theirs",
            )
            if record == "pending":
                store.start_bind(B, IDENTITY, MEMBER, "candidate")
            elif record == "retired":
                retire(store, B)
            else:
                store.confirm_binding_member(
                    binding_scope(B, Binding("", "own", *IDENTITY)), MEMBER, "owner"
                )
            assert server_moved(store, config(B), A)["sessions"] == 0
            assert store.session_member_binding(B, IDENTITY) is None

    scenario(body)


def test_a_session_that_never_registered_keeps_its_credential_with_a_new_key_file(
    scenario, tmp_path
):
    async def body(path):
        with open_store(path) as store:
            store.add_session(*IDENTITY, "own", "approved")
            store.set_wake(
                *IDENTITY, [], [], server_url=ssh_config(tmp_path).remember_scope,
                member_id=str(uuid4()),
            )
            manager = BindingManager(
                ssh_config(tmp_path, identity_file="/key"), Server(), store, None, {}
            )
            session = manager.sessions[IDENTITY]
            assert not session.withheld and session.binding.member_token == "own"

    scenario(body)


@pytest.mark.parametrize("ended", ["here", "there"])
def test_a_move_does_not_bring_back_what_ended(scenario, ended):
    async def body(path):
        with open_store(path) as store:
            store.add_session(*IDENTITY, "own", "approved", server_url=A)
            store.save_session_member_binding(
                A, IDENTITY, member_id=MEMBER, member_token="same", scope="same",
            )
            if ended == "here":  # An earlier Client had used it here until it was displaced.
                ours = {"member_id": MEMBER, "member_token": "same", "state": "displaced"}
            else:  # The member was retired there while the session tried to join here.
                retire(store, A)
                ours = {"member_id": None, "member_token": "joining", "state": "bound"}
            store.save_session_member_binding(B, IDENTITY, scope="ours", **ours)
            moved = server_moved(store, config(B), A)
            assert (moved["sessions"], moved["set_aside"]) == (0, 0)
            assert store.session_member_binding(B, IDENTITY)["state"] == ours["state"]

    scenario(body)


def test_a_credential_that_a_move_brought_once_does_not_come_back(scenario):
    async def body(path):
        with open_store(path) as store:
            store.add_session(*IDENTITY, "own", "approved", server_url=A)
            row = {"member_id": MEMBER, "scope": "scope"}
            store.save_session_member_binding(A, IDENTITY, member_token="theirs", **row)
            assert server_moved(store, config(B), A)["sessions"] == 1
            store.save_session_member_binding(
                B, IDENTITY, member_token="later", state="unbound", **row
            )
            assert server_moved(store, config(B), A)["sessions"] == 0

    scenario(body)


@pytest.mark.parametrize("known", [False, True])
def test_the_sessions_own_unanswered_credential_gives_way_only_to_a_member(scenario, known):
    """The Server at B may hold it. A member confirmed at A shows that it does not."""

    async def body(path):
        with open_store(path) as store:
            store.add_session(*IDENTITY, "own", "approved", server_url=B)
            store.save_session_member_binding(
                A, IDENTITY, member_id=MEMBER if known else None, member_token="theirs",
                scope="scope",
            )
            assert server_moved(store, config(B), A)["sessions"] == known
            session = manager_for(store, Server(), B).sessions[IDENTITY]
            assert not session.withheld
            assert session.binding.member_token == ("theirs" if known else "own")

    scenario(body)


def test_a_binding_that_names_no_member_moves_with_the_members_records(scenario):
    """A registration leaves the member out of the saved binding; its scope names it."""

    async def body(path):
        with open_store(path) as store:
            store.add_session(*IDENTITY, "own", "approved", server_url=A)
            store.save_session_member_binding(
                A, IDENTITY, member_id=None, member_token="again", scope="again",
            )
            store.confirm_binding_member("again", MEMBER, "owner")
            store.canonical_member_scope(A, MEMBER, "again")
            store.set_wake(*IDENTITY, ["r"], [], server_url=A, member_id=MEMBER)
            server_moved(store, config(B), A)
            assert store.wake(*IDENTITY, server_url=B, member_id=MEMBER)["rooms"] == ["r"]
            assert store.canonical_member_scope(B, MEMBER, "other") == "again"

    scenario(body)


@pytest.mark.parametrize("record", ["pending", "own", "again"])
def test_a_move_brings_an_unanswered_credential_to_an_empty_place(scenario, record):
    """The Server may hold what it never answered, here as at the earlier address."""

    async def body(path):
        with open_store(path) as store:
            store.add_session(*IDENTITY, "own", "approved", server_url=A)
            if record == "pending":
                store.start_bind(A, IDENTITY, MEMBER, "candidate")
            elif record == "again":
                store.save_session_member_binding(
                    A, IDENTITY, member_id=None, member_token="again", scope="again",
                )
            assert server_moved(store, config(B), A)["sessions"] == 1
            session = manager_for(store, Server(), B).sessions[IDENTITY]
            assert not session.withheld
            assert session.binding.member_token == ("again" if record == "again" else "own")
            assert session.pending_bind == (
                (MEMBER, "candidate") if record == "pending" else None
            )

    scenario(body)
