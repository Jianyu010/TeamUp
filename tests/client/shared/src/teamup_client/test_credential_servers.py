"""Which Server address a stored member credential may be sent to (#854)."""

import asyncio
import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from uuid import uuid4

import pytest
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


def test_what_names_a_managed_ssh_server(tmp_path):
    plain = server_address(ssh_config(tmp_path))
    # The common profile keeps the address earlier Clients gave it.
    assert plain.key == ssh_config(tmp_path).remember_scope
    for same in (
        {"private": False}, {"ssh_port": 22}, {"identity_file": "/key"},
        {"private": False, "ssh_port": 22, "identity_file": "/key"},
    ):
        address = server_address(ssh_config(tmp_path, **same))
        assert address.key == plain.key and address.label == plain.label
        assert ssh_config(tmp_path, **same).remember_scope in address.aliases
    other = server_address(ssh_config(tmp_path, ssh_port=2222, identity_file="/key"))
    assert other.key != plain.key and ":2222" in other.label
    assert "host" in plain.label and "me@" not in plain.label and "/key" not in other.label


@pytest.mark.parametrize("rotated", [False, True])
def test_a_new_ssh_key_withholds_no_agent_of_an_existing_store(scenario, tmp_path, rotated):
    async def body(path):
        old = ssh_config(tmp_path, ssh_port=22, identity_file="/old").remember_scope
        with open_store(path) as store:
            token = "earlier"
            store.add_session(*IDENTITY, token, "approved")
            scope = binding_scope(old, Binding("", token, *IDENTITY))
            store.confirm_binding_member(scope, MEMBER, "owner")
            if rotated:
                token = "rotated"
                store.save_session_member_binding(
                    old, IDENTITY, member_id=MEMBER, member_token=token, scope=scope
                )
            forget_addresses(store)
        for key in ("/old", "/new"):
            with open_store(path) as store:
                server = Server(**{token: MEMBER})
                config = ssh_config(tmp_path, ssh_port=22, identity_file=key)
                manager = BindingManager(config, server, store, None, {})
                session = manager.sessions[IDENTITY]
                assert not session.withheld and session.binding.member_token == token
                assert session.member_id == MEMBER
                assert server_moved(store, config, None)["other_addresses"] == []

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
                manager = manager_for(store, Server(), B)
                manager.reset_unbound_session_for_enroll(manager.sessions[identity])
            target = config(B, bindings=bindings)
            moved = server_moved(store, target, A)
            assert (moved["sessions"], moved["set_aside"]) == (1, 0 if static else 1)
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
            "server": B, "other_addresses": [{"address": A, "label": A}],
        }
        code, output = command("--from", C)
        assert code == 1 and "no records of that Server address" in output.err
        assert withheld()
        code, output = command("--from", A + "/")
        assert code == 0 and json.loads(output.out)["sessions"] == 1
        assert not withheld()
        code, output = command("--restore")
        assert code == 0 and json.loads(output.out) == {"restored": 0}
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


def test_a_released_binding_gives_way_and_can_be_restored(scenario):
    async def body(path):
        with open_store(path) as store:
            token = await confirmed(store)
            store.save_session_member_binding(
                B, IDENTITY, member_id=MEMBER, member_token="released", scope="b", state="unbound",
            )

            def current():
                return manager_for(store, Server(), B).sessions[IDENTITY].binding.member_token

            assert server_moved(store, config(B), A)["set_aside"] == 1
            assert current() == token
            assert store.restore_set_aside() == 1 and current() == "released"
            assert store.restore_set_aside() == 1 and current() == token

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
