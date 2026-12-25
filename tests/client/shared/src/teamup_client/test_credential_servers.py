"""Which Server address a stored member credential may be sent to (#854)."""

import asyncio
import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from uuid import uuid4

import pytest
from teamup_client import main as client_main
from teamup_client._bindings import BindingManager, move_server, server_addresses
from teamup_client._config import Binding, Install
from teamup_client._connection import SSHSettings
from teamup_client._notices import binding_scope, open_store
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
    store._db.execute("DROP TABLE credential_servers")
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
            assert session.workers == [] and not session.identity_ready.is_set()
            with pytest.raises(ClientError, match="another Server address") as refused:
                await manager.verify_member(session, not_retired)
            assert refused.value.code == "binding_unbound"
            assert ("teamup_register" in refused.value.message) is not static
            assert server.seen == []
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


def test_public_only_managed_ssh_is_the_same_address(tmp_path):
    from teamup_client._config import ClientConfig

    def ssh(**changes):
        fields = {
            "server_url": "http://127.0.0.1:8765", "socket_path": tmp_path / "client.sock",
            "enrollment_key": None, "account_token": None, "bindings": (), "tls": None,
            "server_socket": tmp_path / "server.sock", "managed_ssh": SSHSettings("host", 8765),
        }
        return server_addresses(ClientConfig(**fields | changes))

    private, public = ssh(), ssh(secure_private=False)
    assert private[1] != public[1]
    assert private[2] == (public[1],) and public[2] == (private[1],)
    assert ssh(managed_ssh=SSHSettings("other", 8765))[1] not in {private[1], public[1]}
    binding = Binding("", "credential", *IDENTITY)
    with open_store(tmp_path / "client.sock") as store:
        assert store.use_credential(binding, private[1], aliases=private[2]) == "credential"
        assert store.use_credential(binding, public[1], aliases=public[2]) == "credential"
        assert store.use_credential(binding, "elsewhere") is None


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
                manager = manager_for(store, Server(), B)
                manager.reset_unbound_session_for_enroll(manager.sessions[identity])
            assert move_server(store, config(B, bindings=bindings), A) == 1
            assert move_server(store, config(B, bindings=bindings), A) == 1  # Repeatable.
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
            move_server(store, config(B, bindings=bindings), A)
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
                move_server(store, config(B), A)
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
        assert code == 0 and json.loads(output.out) == {"server": B, "other_addresses": [A]}
        code, output = command("--from", C)
        assert code == 1 and "no records of that Server address" in output.err
        assert withheld()
        code, output = command("--from", A + "/")
        assert code == 0 and json.loads(output.out)["sessions"] == 1
        assert not withheld()
        with closing(sqlite3.connect(directory / "client.sock.notices.sqlite3")) as db:
            token = db.execute("SELECT member_token FROM sessions").fetchone()[0]
        assert token not in output.out + output.err
