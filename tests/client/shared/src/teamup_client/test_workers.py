"""Policy and identity rejection tests for the optional local worker supervisor."""

import asyncio
import json
import os
import sqlite3
import time
from contextlib import closing
from types import SimpleNamespace
from uuid import uuid4

import pytest
from teamup_client import _worker_policy
from teamup_client._config import Binding, ConfigError, Install
from teamup_client._worker_approval import Approvals
from teamup_client._worker_policy import Policy, remote_memberships
from teamup_client._worker_sharing import Sharing
from teamup_client._workers import _binding
from teamup_client.ipc import ClientError, require_worker_account

posix_policy = pytest.mark.skipif(os.name != "posix", reason="requires a loadable POSIX worker policy")


@pytest.fixture
def grant(tmp_path):
    config = SimpleNamespace(
        socket_path=tmp_path / "client.sock", account_token="private",
        bindings=[Binding("lead-key", "member-token", "desktop", "main", harness="codex")],
        installs=[Install("install-key", "workers")],
    )
    home = tmp_path / "worker"
    workspace = tmp_path / "workspace"
    home.mkdir(mode=0o700)
    workspace.mkdir()
    cli = tmp_path / "program"
    cli.touch(mode=0o700)
    path = tmp_path / "policy.json"
    path.touch(mode=0o600)
    spec = {
        "lead": {"member_id": str(uuid4()), "session_key": "main", "harness": "codex",
                 "harness_instance_id": "desktop", "binding_epoch": 1},
        "install": "workers", "room_id": str(uuid4()), "workspace": str(workspace),
        "harnesses": {"codex": {"home": str(home), "executable": str(cli)}},
        "expires_at": int(time.time()) + 100, "quota": 1, "invite": False,
    }
    path.write_text(json.dumps(spec))
    return config, path, spec


def test_non_posix_refuses_worker_policies(grant, monkeypatch):
    config, path, spec = grant
    original = path.read_bytes()
    output = path.with_name("new-grant.json")
    args = SimpleNamespace(room=spec["room_id"], hours=1, quota=1, max_followups=1, output=output)
    if os.name == "posix":
        # Use a known valid policy as a control. Change only this module's
        # platform view, leaving pathlib, asyncio and the rest of the process alone.
        Policy(config, path).check()
        monkeypatch.setattr(_worker_policy, "os", SimpleNamespace(name="nt"))
    with pytest.raises(ConfigError, match="POSIX host"):
        Policy(config, path)
    with pytest.raises(ConfigError, match="POSIX host"):
        asyncio.run(_worker_policy.authorize_workers(args, {}))
    assert path.read_bytes() == original and not output.exists()


@posix_policy
def test_policy_is_private_and_revocable(grant):
    config, path, spec = grant
    policy = Policy(config, path)
    policy.check()
    path.write_text(json.dumps({**spec, "quota": 2}))
    with pytest.raises(ValueError):
        policy.check()
    path.chmod(0o644)
    with pytest.raises(ConfigError):
        Policy(config, path)
    path.chmod(0o600)
    alias = path.with_suffix(".link")
    alias.symlink_to(path)
    with pytest.raises(ConfigError):
        Policy(config, alias)
    config.installs = [Install("install-key", "workers", auto_approve=True)]
    with pytest.raises(ConfigError):
        Policy(config, path)


@posix_policy
@pytest.mark.parametrize("field,value", [
    ("expires_at", 1), ("quota", True), ("quota", 0), ("invite", "false"),
    ("room_id", ""), ("install", "desktop"), ("extra", {}), ("harnesses", {}),
    ("max_followups", -1), ("max_followups", True), ("max_followups", None),
    ("workspace", "."), ("harnesses", {"shell": {}}),
])
def test_malformed_grants_are_rejected(grant, field, value):
    config, path, spec = grant
    Policy(config, path).check()
    path.write_text(json.dumps({**spec, field: value}))
    with pytest.raises(ConfigError):
        Policy(config, path)


def test_worker_account_requires_a_fresh_unambiguous_server_listing():
    receiver, lead = str(uuid4()), str(uuid4())
    host = {"member_id": receiver, "owner_username": "same-label"}
    peer = {"member_id": lead, "owner_username": "same-label"}
    status = {"state": "bound", "bound_member": host, "account_members_status": "ready",
              "account_members": [host, peer]}
    require_worker_account(status, lead)
    for invalid in ({"state": "displaced"}, {"account_members_status": "sign_in_required"},
                    {"bound_member": None}, {"account_members_status": None}):
        with pytest.raises(ClientError) as denied:
            require_worker_account({**status, **invalid}, lead)
        assert denied.value.code == "unauthorized"
    for listing in (None, {}, [], [host], [peer], [host, peer, peer],
                    [host, {"owner_username": "same-label"}], [host, peer, None]):
        with pytest.raises(ClientError):
            require_worker_account({**status, "account_members": listing}, lead)


def test_identity_needs_member_session_harness_and_current_epoch():
    status = {
        "state": "bound",
        "session": {"harness_instance_id": "workers", "session_key": "native", "harness": "dsh"},
        "bound_member": {"member_id": "child", "binding_epoch": 3, "bound_harness": "workers",
                         "bound_session_key": "native"},
    }
    expected = ["workers", "native", "dsh", "child", 3]
    assert _binding(status, *expected) == 3
    for index in range(len(expected)):
        changed = expected.copy()
        changed[index] = 4 if index == 4 else "sibling"
        with pytest.raises(ValueError):
            _binding(status, *changed)
    status["bound_member"]["binding_epoch"] = None
    with pytest.raises(ValueError):
        _binding(status, *expected)


def test_remote_memberships_need_two_distinct_current_members():
    sender, target = str(uuid4()), str(uuid4())
    first, second = uuid4().hex, uuid4().hex
    rows = [{"member_id": sender, "membership_id": first}, {"member_id": target, "membership_id": second}]
    assert remote_memberships({"members": rows}, sender, target) == {
        "member_id": sender, "membership_id": first, "receiver_membership_id": second,
    }
    with pytest.raises(ValueError):
        remote_memberships({"members": rows}, sender, sender)
    for invalid in (rows[:1], rows[1:], rows + rows, [rows[0], {"member_id": target}]):
        with pytest.raises(ValueError):
            remote_memberships({"members": invalid}, sender, target)


@posix_policy
def test_remote_grant_pins_exact_receiver_and_both_memberships(grant):
    config, path, spec = grant
    local = Policy(config, path)
    receiver = spec.pop("lead")
    sender = str(uuid4())
    target = receiver["member_id"]
    rows = [
        {"member_id": sender, "membership_id": uuid4().hex},
        {"member_id": target, "membership_id": uuid4().hex},
    ]
    pinned = remote_memberships({"members": rows}, sender, target)
    spec.update(receiver=receiver, remote_lead=pinned)
    path.write_text(json.dumps(spec))
    policy = Policy(config, path)
    assert local.prefix("codex") == "[spawn:codex] " and local.max_followups is None
    assert policy.prefix("codex") == f"[spawn:codex@{target}] "
    assert policy.lead_id == sender and policy.max_followups == 8
    for key in ("membership_id", "receiver_membership_id"):
        path.write_text(json.dumps({**spec, "remote_lead": {**pinned, key: None}}))
        with pytest.raises(ConfigError):
            Policy(config, path)
    for index in (0, 1):
        changed = rows.copy()
        changed[index] = {**changed[index], "membership_id": uuid4().hex}
        assert remote_memberships({"members": changed}, sender, target) != policy.remote
    for invalid in ({**spec, "lead": receiver}, {**spec, "remote_lead": None},
                    {**spec, "remote_lead": {**pinned, "member_id": target}}):
        path.write_text(json.dumps(invalid))
        with pytest.raises(ConfigError):
            Policy(config, path)


@posix_policy
def test_interactive_policy_cannot_be_a_silent_grant(grant):
    config, path, spec = grant
    receiver = spec.pop("lead")
    spec.update(receiver=receiver, ask_membership_id=uuid4().hex)
    path.write_text(json.dumps(spec))
    policy = Policy(config, path)
    assert policy.prefix("codex") == f"[ask:codex@{receiver['member_id']}] "
    assert policy.max_followups == 8 and policy.remote is None
    for changes in ({"lead": receiver}, {"ask_membership_id": None}, {"remote_lead": {}},
                    {"receiver": {**receiver, "harness": None}}):
        path.write_text(json.dumps({**spec, **changes}))
        with pytest.raises(ConfigError):
            Policy(config, path)


def test_leader_sharing_requires_a_live_decision_and_publication(grant):
    config, path, spec = grant
    spec.update(receiver=spec.pop("lead"), on_join=str(uuid4()))
    path.write_text(json.dumps(spec))
    if os.name == "posix":
        policy = Policy(config, path)
    else:
        # Exercise the same in-memory approval and publication logic without
        # loading a host policy or starting the POSIX supervisor.
        def check():
            assert json.loads(path.read_bytes()) == spec

        policy = SimpleNamespace(
            digest=str(uuid4()), room=spec["room_id"], controller=spec["receiver"],
            workspace=spec["workspace"], harnesses=spec["harnesses"], quota=spec["quota"],
            max_followups=8, invite=spec["invite"], expires=spec["expires_at"], check=check,
        )
    leader = str(uuid4())
    room = {"leadership": {"leader": {"member_id": leader}, "leadership_epoch": 1},
            "current_board_version": 1}
    receiver = {"member_id": policy.controller["member_id"], "membership_id": uuid4().hex,
                "acked_board_version": 1}
    peer = {"member_id": leader, "membership_id": uuid4().hex, "leadership_role": "leader",
            "owner_username": "alice"}
    roster = {"members": [receiver, peer]}
    sent = []

    async def publish(record, remaining, lease):
        sent.append((record, remaining, lease))

    async def offline(*args):
        raise ClientError("unavailable", "Offline")

    async def run(db):
        db.execute("CREATE TABLE launches(grant_id TEXT)")
        approvals = Approvals(policy, db)
        sharing = Sharing(approvals, publish)
        sharing.scanned.set()
        scope = sharing.scope(room, roster)
        start = sharing.begin(scope, roster, True)
        with pytest.raises(ClientError):
            sharing.begin(scope, roster, False)
        with pytest.raises(ClientError):
            await sharing.choose({**scope, "leadership_epoch": 2}, start["challenge"], ["codex"])
        with pytest.raises(ClientError):
            await sharing.choose(scope, start["challenge"], ["codex"])
        for answer in (["dsh"], ["codex", "codex"]):
            challenge = sharing.begin(scope, roster, False)["challenge"]
            with pytest.raises(ClientError):
                await sharing.choose(scope, challenge, answer)
        assert not sent and not sharing.consent()

        async def select(agent, value):
            token = agent.begin(scope, roster, False)["challenge"]
            return await agent.choose(scope, token, value)

        sharing.publish = offline
        with pytest.raises(ClientError):
            await select(sharing, ["codex"])
        assert not Sharing(approvals, publish).consent()
        sharing.publish = publish
        await select(sharing, ["codex"])
        old = sharing.consent()
        assert old and len(sent) == 1 and sent[0][1:] == (1, 60)
        restarted = Sharing(approvals, publish)
        assert restarted.consent() == old and restarted.begin(scope, roster, True) == {"state": "unchanged"}
        await select(restarted, None)
        assert restarted.consent() == old
        for change in ({"leadership_epoch": 2}, {"leader_membership_id": uuid4().hex},
                       {"receiver_membership_id": uuid4().hex}):
            with pytest.raises(ClientError):
                restarted.validate({**scope, **change}, old)
        db.execute("INSERT INTO launches VALUES (?)", (policy.digest,))
        assert not restarted.begin(scope, roster, False)["harnesses"]
        with pytest.raises(ClientError):
            await restarted.choose(scope, restarted.prompt[0], ["codex"])
        await select(restarted, [])
        assert sent[-1][1:] == (0, 0) and not Sharing(approvals, publish).consent()
        with pytest.raises(ClientError):
            restarted.validate(scope, old)

    with closing(sqlite3.connect(":memory:", autocommit=True)) as db:
        asyncio.run(run(db))


@posix_policy
def test_prompt_expiry_replay_and_proof_rotation(grant):
    config, path, _ = grant
    policy = Policy(config, path)
    requester, key = str(uuid4()), str(uuid4())
    task = {"task_id": key, "creator_member_id": requester}
    roster = {"members": [{"member_id": requester, "membership_id": uuid4().hex}]}
    proof = config.socket_path.with_name("client.sock.worker-prompts")
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE launches(grant_id TEXT)")
        old, new = Approvals(policy, db), Approvals(policy, db)
        with old.published(config.socket_path):
            assert proof.read_text() == old.proof
            assert proof.stat().st_mode & 0o077 == 0
            old.observe(task, "codex", roster)
            item = asyncio.run(old.begin(key))
            item.until = time.monotonic() - 1
            params = {"challenge": item.challenge, "decision": "allow"}
            with pytest.raises(ClientError):
                old.consume(key, params)
            assert key not in old.pending and old.remaining() == 1
        assert not proof.exists()
        with new.published(config.socket_path):
            assert old.proof != proof.read_text() == new.proof
            new.observe(task, "codex", roster)
            replacement = asyncio.run(new.begin(key))
            with pytest.raises(ClientError):
                new.consume(key, params)
            params["challenge"] = replacement.challenge
            assert new.consume(key, params) is replacement
            with pytest.raises(ClientError):
                new.consume(key, params)
        proof.touch(mode=0o600)
        proof.write_text("unrelated file")
        with pytest.raises(ValueError), new.published(config.socket_path):
            pytest.fail("unexpected overwrite")
        assert proof.read_text() == "unrelated file"
