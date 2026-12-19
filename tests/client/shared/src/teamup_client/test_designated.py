"""Single-host activation, local ownership and explicit opt-in."""

import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import pytest
from teamup_client import _designated, main
from teamup_client._local import LocalError
from teamup_client.communication import ProviderError
from teamup_client.ipc import ClientError, call, profile_binding


class Transport:
    author_id = "BTEAM"

    async def authorize(self):
        pass


def test_explicit_approval_survives_restart_and_owner_grant_rotates():
    async def run(root):
        _designated.provision(
            root,
            provider="slack",
            fields={"workspace": "TT", "room": "CC"},
            author_id="BTEAM",
        )
        socket, key = profile_binding(str(root / "agent.json"))
        session = {"kind": "claude-code", "id": str(uuid4())}

        async def register():
            return await call(
                socket,
                key,
                "register",
                {"name": "Test", "description": "Checks approval"},
                session=session,
            )

        async def serve_once():
            async with main.designated_client(
                root, transport=Transport(), notify_command=()
            ) as active:
                with pytest.raises(ClientError) as error:
                    await register()
                assert error.value.code == "session_pending"
                path, owner = _designated.owner_endpoint(root)
                assert owner == active.owner
                assert owner != key
                await call(
                    path,
                    owner,
                    "decide_session",
                    {
                        "harness_instance_id": "designated",
                        "session_key": session["id"],
                        "state": "approved",
                    },
                )
                return owner, (await register())["member_id"]

        owner, member = await serve_once()
        assert not (root / "owner.json").exists()
        async with main.designated_client(
            root, transport=Transport(), notify_command=()
        ) as active:
            assert owner != active.owner
            assert (await register())["member_id"] == member
            with pytest.raises(ClientError):
                await call(socket, owner, "sessions", {})

    with TemporaryDirectory(dir=None if os.name == "nt" else "/tmp") as directory:
        asyncio.run(run(Path(directory) / "a"))


def test_cli_rejects_wrong_author_and_never_overwrites(tmp_path, monkeypatch, capsys):
    root = tmp_path / "new"
    fields = tmp_path / "fields"
    fields.write_text(
        json.dumps({"room": "CC", "workspace": "TT", "credential": "xoxb-fixture"})
    )
    fields.chmod(0o600)

    async def connect(*args):
        return Transport()

    monkeypatch.setattr(main, "_designated_transport", connect)
    args = [
        "designated-init",
        "--root",
        str(root),
        "--provider",
        "slack",
        "--fields",
        str(fields),
        "--author-id",
    ]
    assert main.main([*args, "other"]) == 1
    assert not root.exists()
    assert main.main([*args, "BTEAM"]) == 0
    original = (root / "profile.json").read_bytes()
    assert main.main([*args, "BTEAM"]) == 1
    assert (root / "profile.json").read_bytes() == original
    assert main.main(["designated-status", "--root", str(root)]) == 0
    captured = capsys.readouterr()
    assert "xoxb-fixture" not in captured.out + captured.err
    assert '"cursor": 0' in captured.out
    status = ["designated-status", "--root", str(root), "--audit-after"]
    assert main.main([*status, "0"]) == 0
    assert json.loads(capsys.readouterr().out)["audit"] == []
    assert main.main([*status, "-1"]) == 1


def test_lock_and_author_check_precede_ipc(tmp_path):
    root = tmp_path / "new"
    _designated.provision(
        root,
        provider="slack",
        fields={"workspace": "TT", "room": "CC"},
        author_id="BTEAM",
    )
    wrong = Transport()
    wrong.author_id = "another"

    async def attempt():
        async with main.designated_client(root, transport=wrong):
            pytest.fail("must not expose an unauthorized Client")

    with _designated.locked_installation(root), pytest.raises(LocalError):
        asyncio.run(attempt())
    with pytest.raises(ProviderError, match="pin_mismatch"):
        asyncio.run(attempt())
    assert not (root / "client.sock").exists()
    assert not (root / "owner.json").exists()


def test_shutdown_keeps_lock_until_cancelled_ipc_write_finishes(monkeypatch):
    """A cancelled IPC handler cannot leave a writer behind the profile lock."""
    from secrets import token_urlsafe
    from threading import Event

    async def run(root):
        _designated.provision(
            root,
            provider="slack",
            fields={"workspace": "TT", "room": "CC"},
            author_id="BTEAM",
            auto_approve=True,
        )
        loop = asyncio.get_running_loop()
        entered, draining, ready = asyncio.Event(), asyncio.Event(), asyncio.Event()
        release = Event()
        committed = Event()
        original_close = main.LocalAuthorityUpstream.close

        async def observed_close(upstream):
            draining.set()
            await original_close(upstream)

        monkeypatch.setattr(main.LocalAuthorityUpstream, "close", observed_close)

        async def serve():
            async with main.designated_client(
                root,
                transport=Transport(),
                notify_command=(),
            ) as active:
                enroll = active.core.enroll

                def gated_enroll(*args, **kwargs):
                    loop.call_soon_threadsafe(entered.set)
                    assert release.wait(timeout=10)
                    result = enroll(*args, **kwargs)
                    committed.set()
                    return result

                monkeypatch.setattr(active.core, "enroll", gated_enroll)
                ready.set()
                await asyncio.Event().wait()

        server = asyncio.create_task(serve())
        async with asyncio.timeout(15):
            await ready.wait()
            socket, key = profile_binding(str(root / "agent.json"))
            client = asyncio.create_task(
                call(
                    socket,
                    key,
                    "register",
                    {"name": "Test", "description": "Lock lifetime"},
                    session={"kind": "claude-code", "id": str(uuid4())},
                )
            )
            try:
                await entered.wait()
                server.cancel()
                await draining.wait()
                server.cancel()
                await asyncio.sleep(0)
                assert not server.done()
                assert not committed.is_set()
                with pytest.raises(LocalError), _designated.locked_installation(root):
                    pytest.fail("a second authority acquired the writer lock")
            finally:
                release.set()
                await asyncio.gather(client, server, return_exceptions=True)
            assert server.cancelled()
            assert committed.is_set()
            with _designated.locked_installation(root) as reopened:
                account = reopened.config(
                    renewal_secret=token_urlsafe(32)
                ).account_token
                assert [
                    m["name"]
                    for m in reopened.core.list_account_members(account)["members"]
                ] == ["Test"]

    with TemporaryDirectory(dir=None if os.name == "nt" else "/tmp") as directory:
        asyncio.run(run(Path(directory) / "a"))


@pytest.mark.skipif(os.name == "nt", reason="Windows uses owner-managed ACLs")
def test_provision_checks_actual_directory_mode_before_creating_secrets(tmp_path, monkeypatch):
    root = tmp_path / "unprotected"
    mkdir = Path.mkdir

    def insecure_mkdir(path, *args, **kwargs):
        mkdir(path, *args, **kwargs)
        if path == root:
            path.chmod(0o755)

    monkeypatch.setattr(Path, "mkdir", insecure_mkdir)
    with pytest.raises(LocalError, match="private"):
        _designated.provision(
            root,
            provider="slack",
            fields={"workspace": "TT", "room": "CC"},
            author_id="BTEAM",
        )
    assert list(root.iterdir()) == []


@pytest.mark.skipif(os.name == "nt", reason="Windows uses owner-managed ACLs")
def test_serve_rejects_nonprivate_profile_directory(tmp_path):
    root = tmp_path / "installation"
    _designated.provision(
        root,
        provider="slack",
        fields={"workspace": "TT", "room": "CC"},
        author_id="BTEAM",
    )
    assert root.stat().st_mode & 0o777 == 0o700
    for name in ("profile.json", "agent.json", "pin.json", "authority.sqlite3"):
        assert (root / name).stat().st_mode & 0o777 == 0o600
    root.chmod(0o750)

    async def serve():
        async with main.designated_client(root, transport=Transport()):
            pytest.fail("a nonprivate installation must not serve requests")

    with pytest.raises(LocalError, match="private"):
        asyncio.run(serve())
    assert not (root / "client.sock").exists()
    assert not (root / "owner.json").exists()
