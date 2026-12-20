"""Ordered authenticated history fixtures. No provider connections or real identities."""

import secrets
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from teamup_client.fold import Fold, Row
from teamup_client.ipc import ClientError
from teamup_core import Collaboration, CollaborationError, FoldProjection, envelope

SNAPSHOT = 100_000_000_000


def replica(path, account="A", room="channel", settle=0, timer=lambda: 0):
    path.mkdir(exist_ok=True)
    return Fold(
        path,
        "example",
        "tenant",
        room,
        account,
        verified_order=True,
        immutable=True,
        settle=settle,
        timer=timer,
    )


def op(n, kind, key="one", prev=None, **args):
    return {
        "op_id": str(UUID(int=n)),
        "kind": kind,
        "args": args,
        "member_key": key,
        "prev": prev,
    }


def row(pos, operation, account="A", seconds=None):
    return Row(
        pos,
        (pos if seconds is None else seconds) * 1_000_000,
        account,
        envelope.encode(operation),
    )


def genesis(private=False):
    return op(
        1, "create_room", name="Demo", visibility="private" if private else "public"
    )


def commit(f, history, readers=("A",), status="ready"):
    f.refresh(
        history,
        started=f._timer(),
        snapshot_us=SNAPSHOT,
        history_through_us=SNAPSHOT,
        readers=readers,
    )
    assert (
        f.refresh(
            history,
            started=f._timer(),
            snapshot_us=SNAPSHOT,
            history_through_us=SNAPSHOT,
            readers=readers,
        )
        == status
    )
    return f.read(snapshot_us=SNAPSHOT, readers=readers)


def result(f, operation, readers=("A",)):
    return f._prepare(operation, snapshot_us=SNAPSHOT, readers=readers)["result"]


def test_genesis(tmp_path):
    f = replica(tmp_path)
    g = genesis()
    data = commit(f, [row(1, g)])
    assert data["roster"] == {f.member_id("A", "one"): "A"}
    assert result(f, g)["room_id"] == data["room"]


def test_native_refused(tmp_path):
    native = tmp_path / "native.db"
    Collaboration(native, {})
    with closing(sqlite3.connect(native)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE")
        with pytest.raises(ValueError):
            FoldProjection(db, ("example", "tenant", "channel"))


def start(tmp_path, private=False):
    f = replica(tmp_path)
    g = genesis(private)
    rows = [row(1, g)]
    commit(f, rows)
    return f, rows, result(f, g)["membership_id"]


def publish(n, mid, version=1):
    return op(
        n,
        "publish_board",
        membership_id=mid,
        expected_leadership_epoch=1,
        version=version,
        rules="rules",
        protocol="protocol",
    )


def snapshot(f):
    with closing(sqlite3.connect(f._path)) as db:
        return {
            name: db.execute(f"SELECT * FROM {name} ORDER BY rowid").fetchall()
            for name in (
                "rooms",
                "room_members",
                "room_leadership",
                "room_invitations",
                "room_shares",
                "messages",
                "tasks",
                "fold_receipts",
                "fold_outbox",
                "fold_rows",
            )
        }


def replay(path, f, history, readers=("A",)):
    cold = replica(path / "cold")
    assert commit(cold, history, readers) == f.read(
        snapshot_us=SNAPSHOT, readers=readers
    )
    assert snapshot(cold) == snapshot(f)
    from test_core_determinism import logical_digest

    a, b = logical_digest(cold._path), logical_digest(f._path)
    # Only one replica may have an injected contradictory Native heartbeat.
    a.pop("leadership_heartbeats")
    b.pop("leadership_heartbeats")
    assert a == b


def test_handoff_reason_persists_and_old_receipts_load(tmp_path):
    import json

    f, h, mid = start(tmp_path)
    stale = op(
        2,
        "handoff_leadership",
        membership_id=mid,
        leadership_epoch=2,
        mode="auto",
    )
    h.append(row(2, stale))
    commit(f, h)
    receipt = f._prepare(stale, snapshot_us=SNAPSHOT, readers={"A"})
    assert receipt == {"error": "conflict", "reason": "stale_epoch"}
    assert f._prepare(stale, snapshot_us=SNAPSHOT, readers={"A"}) == receipt
    with closing(sqlite3.connect(f._path)) as db, db:
        db.execute(
            "UPDATE fold_receipts SET result=? WHERE op=?",
            (json.dumps({"error": "conflict"}), stale["op_id"]),
        )
    assert f._prepare(stale, snapshot_us=SNAPSHOT, readers={"A"}) == {
        "error": "conflict"
    }


def _native_handoff_refusal(tmp_path, reason):
    from datetime import timedelta

    tmp_path.mkdir(parents=True, exist_ok=True)
    now = [datetime(2026, 1, 1, tzinfo=UTC)]
    db = Collaboration(tmp_path / "native.db", {}, clock=lambda: now[0])
    password = secrets.token_urlsafe(32)
    db.create_account("alice", password)
    alice = db.login("alice", password)["access_token"]
    db.create_account("bob", password)
    bob = db.login("bob", password)["access_token"]
    leader, peer = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    db.enroll(
        alice, harness_instance_id="demo", session_key="leader",
        member_token=leader, name="Leader", description="Contract leader",
    )
    peer_id = db.enroll(
        bob, harness_instance_id="demo", session_key="peer",
        member_token=peer, name="Peer", description="Contract peer",
    )["member_id"]
    room = db.create_room(leader, "Demo", None, None, visibility="public")["room_id"]
    db.read_board(leader, room)
    db.confirm_board(leader, room, 1)
    db.record_leadership_heartbeat(leader, {"state": "ready", "rooms": None})
    db.join_room(peer, room)
    if reason == "stale_epoch":
        call = {"leadership_epoch": 2, "mode": "auto"}
    elif reason == "not_a_member":
        call = {
            "leadership_epoch": 1,
            "mode": "choose",
            "member_id": str(uuid4()),
            "membership_id": "0" * 32,
        }
    elif reason == "successor_unavailable":
        call = {
            "leadership_epoch": 1,
            "mode": "choose",
            "member_id": peer_id,
            "membership_id": db.list_rooms(peer, include_membership=True)[0][
                "membership_id"
            ],
        }
    else:
        pending = db.handoff_room_leadership(leader, room, 1, "defer", leave=True)
        if reason == "defer_pending":
            call = {
                "leadership_epoch": pending["leadership_epoch"],
                "mode": "defer",
                "leave": False,
            }
        else:
            now[0] += timedelta(seconds=121)
            call = {"leadership_epoch": pending["leadership_epoch"], "mode": "auto"}
    with pytest.raises(CollaborationError) as failure:
        db.handoff_room_leadership(leader, room, **call)
    return failure.value.code, failure.value.reason


def _fold_handoff_refusal(tmp_path, reason):
    f, h, mid = start(tmp_path)
    join = op(2, "join_room", key="two", membership_revision=0)
    h.append(row(2, join, account="B"))
    commit(f, h)
    peer = replica(tmp_path / "peer", account="B")
    commit(peer, h, readers=("B",))
    target_membership = result(peer, join)["membership_id"]
    if reason == "stale_epoch":
        bad = op(
            3, "handoff_leadership", membership_id=mid,
            leadership_epoch=2, mode="auto",
        )
    elif reason == "not_a_member":
        bad = op(
            3, "handoff_leadership", membership_id=mid, leadership_epoch=1,
            mode="choose", target_member_id=str(uuid4()),
            target_membership_id="0" * 32,
        )
    elif reason == "successor_unavailable":
        bad = op(
            3, "handoff_leadership", membership_id=mid, leadership_epoch=1,
            mode="choose", target_member_id=f.member_id("B", "two"),
            target_membership_id=target_membership,
        )
    else:
        deferred = op(
            3, "handoff_leadership", membership_id=mid,
            leadership_epoch=1, mode="defer", leave=True,
        )
        h.append(row(3, deferred, seconds=2))
        commit(f, h)
        if reason == "defer_pending":
            bad = op(
                4, "handoff_leadership", membership_id=mid,
                leadership_epoch=2, mode="defer", leave=False,
            )
            h.append(row(4, bad, seconds=3))
        else:
            bad = op(
                4, "handoff_leadership", membership_id=mid,
                leadership_epoch=2, mode="auto",
            )
            h.append(row(4, bad, seconds=123))
    if reason in {"stale_epoch", "not_a_member", "successor_unavailable"}:
        h.append(row(3, bad, seconds=2))
    commit(f, h)
    receipt = f._prepare(bad, snapshot_us=SNAPSHOT, readers={"A"})
    replay(tmp_path, f, h)
    return receipt["error"], receipt.get("reason")


@pytest.mark.parametrize(
    "reason",
    [
        "stale_epoch",
        "not_a_member",
        "successor_unavailable",
        "defer_pending",
        "deadline_expired",
    ],
)
def test_native_and_fold_handoff_refusal_reasons_match(tmp_path, reason):
    native = _native_handoff_refusal(tmp_path / "native", reason)
    fold = _fold_handoff_refusal(tmp_path / "fold", reason)
    assert native == fold == ("conflict", reason)


@pytest.mark.parametrize("age", [44, 45, 46])
def test_choose(tmp_path, age):
    f, h, mid = start(tmp_path)
    b = replica(tmp_path / "b")
    join = op(2, "join_room", key="two", membership_revision=0)
    h.append(row(2, join))
    commit(b, h)
    target = result(b, join)["membership_id"]
    commit(f, h)
    if age > 45:
        # Simulate a fresh Native heartbeat contradicting stale ordered activity.
        with closing(sqlite3.connect(f._path)) as db, db:
            db.execute(
                "INSERT INTO leadership_heartbeats(member_id,observed_at) VALUES(?,?)",
                (f.member_id("A", "two"), (age + 2) * 1000000),
            )
    choice = op(
        3,
        "handoff_leadership",
        membership_id=mid,
        leadership_epoch=1,
        mode="choose",
        target_member_id=f.member_id("A", "two"),
        target_membership_id=target,
    )
    loser = {**choice, "op_id": str(UUID(int=4))}
    h.extend([row(3, choice, seconds=2 + age), row(4, loser, seconds=2 + age)])
    commit(f, h)
    receipt = f._prepare(choice, snapshot_us=SNAPSHOT, readers={"A"})
    assert ("result" in receipt) == native_eligible(tmp_path, age) == (age < 45), (
        receipt
    )
    if age >= 45:
        assert receipt["reason"] == "successor_unavailable"
    assert "error" in f._prepare(loser, snapshot_us=SNAPSHOT, readers={"A"})
    replay(tmp_path, f, h)


def test_private_invitation(tmp_path):
    f, h, mid = start(tmp_path, True)
    invite = op(
        2,
        "invite",
        membership_id=mid,
        member_id=f.member_id("B", "one"),
        client_request_id="i",
    )
    h.append(row(2, invite))
    commit(f, h)
    inv = result(f, invite)["invitation_id"]
    wrong = op(
        3, "accept_invitation", key="two", membership_revision=0, invitation_id=inv
    )
    accept = op(4, "accept_invitation", membership_revision=0, invitation_id=inv)
    h.extend([row(3, wrong, "B"), row(4, accept, "B")])
    data = commit(f, h, "AB")
    assert f.member_id("B", "two") not in data["roster"]
    assert f.member_id("B", "one") in data["roster"], snapshot(f)["fold_receipts"]
    replay(tmp_path, f, h, "AB")


def share(n, account=None):
    args = {"token_hash": f"{n:064x}"}
    if account:
        args["restricted_account"] = account
    return op(n, "create_share", **args)


def claim(n, sid, account="B", key="one", mediator="one"):
    return op(
        n,
        "redeem_share",
        key=mediator,
        share_id=sid,
        redeemer_account=account,
        redeemer_member_key=key,
    )


def test_mediated(tmp_path):
    f, h, _mid = start(tmp_path, True)
    create = share(2, "B")
    h.append(row(2, create))
    commit(f, h)
    sid = result(f, create)["share_id"]
    wrong, win, lose = (
        claim(3, sid, "C"),
        claim(4, sid),
        claim(5, sid, key="two", mediator="two"),
    )
    h.extend([row(3, wrong), row(4, win), row(5, lose)])
    data = commit(f, h)
    assert data["admissions"] == {"B": f.member_id("B", "one")}
    assert (
        f._prepare(wrong, snapshot_us=SNAPSHOT, readers="A")
        == f._prepare(lose, snapshot_us=SNAPSHOT, readers="A")
        == {"error": "forbidden"}
    )
    assert result(f, win)["room_id"] == data["room"]
    assert replica(tmp_path).read(snapshot_us=SNAPSHOT, readers="A") == data
    h.append(Row(6, 6000000, "B", membership="join"))
    assert not commit(f, h, "AB")["admissions"]
    replay(tmp_path, f, h, "AB")


def test_publish(tmp_path):
    f, h, mid = start(tmp_path)
    win, lose = publish(2, mid), publish(3, mid)
    h.extend([row(2, win), row(3, lose)])
    commit(f, h)
    assert "result" in f._prepare(win, snapshot_us=SNAPSHOT, readers="A"), f._prepare(
        win, snapshot_us=SNAPSHOT, readers="A"
    )
    assert replica(tmp_path)._prepare(lose, snapshot_us=SNAPSHOT, readers="A") == {
        "error": "conflict"
    }
    replay(tmp_path, f, h)


def test_pin_noise_scope_and_prefix(tmp_path):
    f = replica(tmp_path)
    g = genesis()
    v2 = replace(row(2, g), text="teamup-op v2 x")
    other = op(1, "join_room", membership_revision=0)
    h = [
        Row(0, 0, None, "hi"),
        row(1, g),
        v2,
        replace(row(3, other, "B"), thread=True),
        row(4, other, None),
        Row(5, 5, "A", "teamup-op v1 ?"),
        row(6, other, "B"),
        row(7, g),
    ]
    assert len(commit(f, h)["roster"]) == 2
    assert len(snapshot(f)["fold_receipts"]) == 2
    replay(tmp_path, f, h)
    b = replica(tmp_path, "B")
    commit(b, h)
    assert result(f, g)["membership_id"] != result(b, other)["membership_id"]
    for field, value in (
        ("args", {"name": "new"}),
        ("prev", str(UUID(int=3))),
        ("kind", "join_room"),
    ):
        assert f._prepare({**g, field: value}, snapshot_us=SNAPSHOT, readers="A") == {
            "error": "idempotency_conflict"
        }
    elsewhere = replica(tmp_path, room="elsewhere")
    commit(elsewhere, [row(1, g)])
    assert result(elsewhere, g)["room_id"] != result(f, g)["room_id"]
    for name, head in [("incomplete", row(1, other)), ("unsupported_version", v2)]:
        broken = replica(tmp_path, room=name)
        commit(broken, [head], status=name)
        assert broken._prepare(g, snapshot_us=SNAPSHOT, readers="A") == {"error": name}


def test_reorder_and_finality(tmp_path):
    t = [0]

    def open_fold():
        return replica(tmp_path, settle=10, timer=lambda: t[0])

    f = open_fold()
    g = genesis()
    h = [row(1, g)]
    assert f._prepare(g, snapshot_us=SNAPSHOT, readers="A")["wire"] == h[0].text
    f.refresh(
        h,
        started=f._timer(),
        snapshot_us=SNAPSHOT,
        history_through_us=SNAPSHOT,
        readers="A",
    )
    t[0] = 9
    f.refresh(
        h,
        started=f._timer(),
        snapshot_us=SNAPSHOT,
        history_through_us=SNAPSHOT,
        readers="A",
    )
    t[0] = 12
    assert f._prepare(g, snapshot_us=SNAPSHOT, readers="A") == {
        "error": "outcome_unknown"
    }
    f = open_fold()
    f.refresh(
        h,
        started=f._timer(),
        snapshot_us=SNAPSHOT,
        history_through_us=SNAPSHOT,
        readers="A",
    )
    assert f.read(snapshot_us=SNAPSHOT, readers="A")["cursor"] == 0
    t[0] = 22
    f.refresh(
        h,
        started=f._timer(),
        snapshot_us=SNAPSHOT,
        history_through_us=SNAPSHOT,
        readers="A",
    )
    mid = result(f, g)["membership_id"]
    loser, win = publish(3, mid), publish(2, mid)
    assert "wire" in f._prepare(loser, snapshot_us=SNAPSHOT, readers="A")
    assert f._prepare(win, snapshot_us=SNAPSHOT, readers="A") == {"error": "pending"}
    assert "wire" in f._prepare(
        op(2, "join_room", key="two", membership_revision=0),
        snapshot_us=SNAPSHOT,
        readers="A",
    )
    f.refresh(
        h + [row(3, loser)],
        started=f._timer(),
        snapshot_us=SNAPSHOT,
        history_through_us=SNAPSHOT,
        readers="A",
    )
    t[0] = 32
    h.extend([row(2, win), row(3, loser)])
    f.refresh(
        h,
        started=f._timer(),
        snapshot_us=SNAPSHOT,
        history_through_us=SNAPSHOT,
        readers="A",
    )
    assert f._prepare(loser, snapshot_us=SNAPSHOT, readers="A") == {
        "error": "outcome_unknown"
    }
    for n in range(4, 7):
        t[0] += 5
        h.append(Row(n, n, "A", "chat"))
        f.refresh(
            h,
            started=f._timer(),
            snapshot_us=SNAPSHOT,
            history_through_us=SNAPSHOT,
            readers="A",
        )
    assert result(f, win)["version"] == 2
    assert open_fold()._prepare(loser, snapshot_us=SNAPSHOT, readers="A") == {
        "error": "conflict"
    }
    assert (
        f.refresh(
            h + [h[-2]],
            started=f._timer(),
            snapshot_us=SNAPSHOT,
            history_through_us=SNAPSHOT,
            readers="A",
        )
        == "catching_up"
    )
    assert f._prepare(publish(9, mid, 2), snapshot_us=SNAPSHOT, readers="A") == {
        "error": "catching_up"
    }
    assert (
        f.refresh(
            h,
            started=f._timer(),
            snapshot_us=SNAPSHOT,
            history_through_us=SNAPSHOT,
            readers="A",
        )
        == "ready"
    )


def test_gap_loss_and_actor_scoping(tmp_path):
    f, h, mid = start(tmp_path)
    sibling = op(2, "join_room", key="two", membership_revision=0)
    lost = op(2, "acknowledge_board", membership_id=mid, version=1)
    dependent = {**publish(3, mid), "prev": lost["op_id"]}
    h.extend([row(2, sibling), row(3, lost), row(4, dependent)])
    assert (
        f.refresh(
            h[:2],
            started=f._timer(),
            snapshot_us=SNAPSHOT,
            history_through_us=SNAPSHOT,
            readers="A",
            gap=True,
        )
        == "catching_up"
    )
    assert (
        f.refresh(
            h[:2],
            started=f._timer(),
            snapshot_us=SNAPSHOT,
            history_through_us=SNAPSHOT,
            readers="A",
            gap=True,
        )
        == "catching_up"
    )
    assert f.read(snapshot_us=SNAPSHOT, readers="A")["cursor"] == 2
    commit(f, h)
    truncated = h[:2] + h[3:] + [row(5, op(5, "join_room", membership_revision=0), "B")]
    assert (
        f.refresh(
            truncated,
            started=f._timer(),
            snapshot_us=SNAPSHOT,
            history_through_us=SNAPSHOT,
            readers="A",
        )
        == "diverged"
    )
    cold = replica(tmp_path / "cold")
    data = commit(cold, truncated)
    assert data["incomplete"] == [f.member_id("A", "one")]
    assert f.member_id("B", "one") in data["roster"]
    assert cold._prepare(publish(6, mid), snapshot_us=SNAPSHOT, readers="A") == {
        "error": "incomplete"
    }
    assert f._prepare(publish(6, mid), snapshot_us=SNAPSHOT, readers="A") == {
        "error": "diverged"
    }


def test_private_acl_and_edit(tmp_path):
    f, h, mid = start(tmp_path, True)
    assert f.read(snapshot_us=SNAPSHOT, readers="AX") == {
        "status": "forbidden",
        "notice": "unknown_reader",
    }
    assert f._prepare(publish(4, mid), snapshot_us=SNAPSHOT, readers="A") == {
        "error": "forbidden"
    }
    public, h, mid = start(tmp_path / "public")
    h.append(row(2, publish(2, mid)))
    commit(public, h, "AX")
    h[-1] = replace(h[-1], edited=True, text="erased")
    for other in (public, replica(tmp_path / "cold")):
        data = commit(other, h, "AX", "diverged")
        assert data["notice"] == "A"
        assert other._prepare(
            op(3, "join_room", key="two", membership_revision=0),
            snapshot_us=SNAPSHOT,
            readers="A",
        ) == {"error": "diverged"}


@pytest.mark.parametrize(
    "kind,bad",
    [
        (
            "handoff_leadership",
            {"leadership_epoch": 1, "mode": "auto", "target_member_id": None},
        ),
        ("handoff_leadership", {"leadership_epoch": 1, "mode": "choose"}),
        (
            "publish_board",
            {
                "version": True,
                "rules": "r",
                "protocol": "p",
                "expected_leadership_epoch": 1,
            },
        ),
        (
            "create_task",
            {
                "title": "t",
                "expected_board_version": 1,
                "client_task_id": "id",
                "assignment": {"eta": "t"},
            },
        ),
        (
            "send_message",
            {"expected_board_version": 1, "text": " ", "client_message_id": "c"},
        ),
        ("acknowledge_board", {"version": 1, "extra": "x"}),
    ],
)
def test_gateway_parity(tmp_path, kind, bad):
    from pydantic import ValidationError
    from teamup_server.gateway import _ROOM_COMMAND_PARAMETERS

    f, h, mid = start(tmp_path)
    invalid = op(2, kind, membership_id=mid, **bad)
    with pytest.raises(ValidationError):
        _ROOM_COMMAND_PARAMETERS[kind].model_validate(invalid["args"])
    assert f._prepare(invalid, snapshot_us=SNAPSHOT, readers="A") == {
        "error": "invalid_request"
    }
    h.extend([row(2, invalid), row(3, publish(3, mid))])
    commit(f, h)
    assert f._prepare(invalid, snapshot_us=SNAPSHOT, readers="A") == {
        "error": "invalid_request"
    }
    assert result(f, publish(3, mid))["version"] == 2
    replay(tmp_path, f, h)


def test_crash_and_race(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    f, h, mid = start(tmp_path)
    before = snapshot(f)
    invalid = op(2, "publish_board", membership_id=mid)
    h.extend([row(2, invalid), row(3, publish(3, mid))])
    f.refresh(
        h,
        started=f._timer(),
        snapshot_us=SNAPSHOT,
        history_through_us=SNAPSHOT,
        readers="A",
    )

    def crash(*_):
        raise RuntimeError("crash")

    with monkeypatch.context() as patch:
        patch.setattr(f, "_save", crash)
        with pytest.raises(RuntimeError, match="crash"):
            f.refresh(
                h,
                started=f._timer(),
                snapshot_us=SNAPSHOT,
                history_through_us=SNAPSHOT,
                readers="A",
            )
    assert snapshot(f) == before
    peers = [replica(tmp_path) for _ in range(2)]
    for peer in peers:
        peer.refresh(
            h,
            started=peer._timer(),
            snapshot_us=SNAPSHOT,
            history_through_us=SNAPSHOT,
            readers="A",
        )
    with ThreadPoolExecutor(2) as pool:
        statuses = list(
            pool.map(
                lambda p: p.refresh(
                    h,
                    started=p._timer(),
                    snapshot_us=SNAPSHOT,
                    history_through_us=SNAPSHOT,
                    readers="A",
                    expected_cursor=1,
                ),
                peers,
            )
        )
    assert sorted(statuses) == ["ready", "reread"]
    assert len(snapshot(f)["fold_receipts"]) == 3
    replay(tmp_path, f, h)
    effects = f.outbox(snapshot_us=SNAPSHOT, readers="A")
    assert effects
    for member, operation, _ in effects:
        f.outbox(snapshot_us=SNAPSHOT, readers="A", delivered=(member, operation))
    commit(replica(tmp_path), h)
    assert not f.outbox(snapshot_us=SNAPSHOT, readers="A")


def test_capabilities_and_size(tmp_path):
    for verified, immutable in [(False, True), (True, False)]:
        with pytest.raises(ClientError) as err:
            Fold(
                tmp_path,
                "feishu",
                "tenant",
                "chat",
                "A",
                verified_order=verified,
                immutable=immutable,
                settle=1,
            )
        assert err.value.code == "unsupported_capability"
    assert not list(tmp_path.iterdir())
    f = replica(tmp_path)
    with pytest.raises(envelope.EnvelopeError) as exc:
        f._prepare(
            op(1, "create_room", name="a" * 40000), snapshot_us=SNAPSHOT, readers="A"
        )
    assert exc.value.code == "too_large"
    assert "wire" in f._prepare(genesis(), snapshot_us=SNAPSHOT, readers="A")


def membership(f, account, key):
    with closing(sqlite3.connect(f._path)) as db:
        return db.execute(
            "SELECT membership_id FROM room_members WHERE member_id=?",
            (f.member_id(account, key),),
        ).fetchone()[0]


def remove(f, n, mid, key):
    return op(
        n,
        "remove_member",
        membership_id=mid,
        expected_leadership_epoch=1,
        target_member_id=f.member_id("B", key),
        target_membership_id=membership(f, "B", key),
    )


@pytest.mark.parametrize("voluntary", [False, True])
def test_departure_fences(tmp_path, voluntary):
    f, h, mid = start(tmp_path, True)
    h.extend([row(2, share(2)), row(3, share(3))])
    commit(f, h)
    first, old = [result(f, share(n))["share_id"] for n in (2, 3)]
    h.extend([row(4, claim(4, first)), Row(5, 5000000, "B", membership="join")])
    commit(f, h, "AB")
    b = replica(tmp_path, "B")
    assert f._path != b._path
    commit(b, h, "AB")
    if voluntary:
        h.append(
            row(6, op(6, "leave_room", membership_id=membership(f, "B", "one")), "B")
        )
    else:
        h.append(row(6, remove(f, 6, mid, "one")))
    h.extend([Row(7, 7000000, "A", "chat"), Row(8, 8000000, "C", membership="leave")])
    assert commit(f, h, "AB")["revoking"] == ["B"]
    assert commit(b, h, "AB")["status"] == "forbidden"
    assert f._prepare(publish(10, mid), snapshot_us=SNAPSHOT, readers="A") == {
        "error": "revoking"
    }
    h.extend(
        [
            Row(9, 9000000, "B", membership="kick"),
            row(10, claim(10, old)),
            row(11, claim(11, old, key="two")),
        ]
    )
    data = commit(f, h)
    assert not data["revoking"]
    assert f.member_id("B", "one") not in data["roster"]
    assert (f.member_id("B", "two") in data["roster"]) == voluntary
    replay(tmp_path, f, h)


def test_pending_removal_and_revoke(tmp_path):
    f, h, mid = start(tmp_path, True)
    h.extend([row(n, share(n)) for n in (2, 3, 4)])
    commit(f, h)
    one, two, three = [result(f, share(n))["share_id"] for n in (2, 3, 4)]
    h.extend(
        [
            row(5, claim(5, one)),
            Row(6, 6000000, "B", membership="join"),
            row(7, claim(7, two, key="two")),
            row(8, op(8, "revoke_share", share_id=three)),
            row(9, claim(9, three, "C")),
        ]
    )
    data = commit(f, h, "AB")
    assert len(data["roster"]) == 3
    assert not data["admissions"]
    h.append(row(10, remove(f, 10, mid, "one")))
    assert not commit(f, h, "AB")["revoking"]
    h.append(row(11, remove(f, 11, mid, "two")))
    assert commit(f, h, "AB")["revoking"] == ["B"]
    replay(tmp_path, f, h, "AB")


def test_member_scope_and_rejection(tmp_path):
    f, h, mid = start(tmp_path)
    stolen = publish(2, mid)
    h.append(row(2, stolen, "B"))
    h.append(row(3, op(3, "join_room", membership_revision=0), "B"))
    h.append(row(4, stolen, "B"))
    h.append(row(5, publish(2, mid)))
    b = replica(tmp_path, "B")
    commit(b, h)
    assert "error" in b._prepare(stolen, snapshot_us=SNAPSHOT, readers="B")
    commit(f, h)
    assert result(f, stolen)["version"] == 2
    assert len(snapshot(f)["fold_receipts"]) == 4
    replay(tmp_path, f, h)


@pytest.mark.parametrize("reason", ["revoked", "expired"])
def test_invitation_clock(tmp_path, reason):
    f, h, mid = start(tmp_path, True)
    invite = op(
        2,
        "invite",
        membership_id=mid,
        member_id=f.member_id("B", "one"),
        client_request_id="invite",
    )
    h.append(row(2, invite, seconds=10))
    commit(f, h)
    inv = result(f, invite)["invitation_id"]
    assert (
        replica(tmp_path).read(snapshot_us=SNAPSHOT, readers="A")["clock"] == 10_000_000
    )
    if reason == "revoked":
        h.append(
            row(3, op(3, "revoke_invitation", invitation_id=inv, membership_id=mid))
        )
    else:
        h.append(
            row(
                3,
                op(3, "confirm_room_leadership", membership_id=mid, leadership_epoch=1),
                seconds=90000,
            )
        )
    h.append(
        row(
            4, op(4, "accept_invitation", membership_revision=0, invitation_id=inv), "B"
        )
    )
    data = commit(f, h)
    assert data["clock"] == (10 if reason == "revoked" else 90000) * 1000000
    assert f.member_id("B", "one") not in data["roster"]
    replay(tmp_path, f, h)


def test_acknowledgement_and_message(tmp_path):
    f, h, mid = start(tmp_path)
    bad = op(2, "acknowledge_board", membership_id=mid, version=2)
    good = op(3, "acknowledge_board", membership_id=mid, version=1)
    assert f._prepare(good, snapshot_us=SNAPSHOT, readers="A") == {
        "error": "board_read_required"
    }
    before = snapshot(f)["room_members"]
    h.append(row(2, bad))
    commit(f, h)
    assert f._prepare(bad, snapshot_us=SNAPSHOT, readers="A") == {"error": "conflict"}
    assert snapshot(f)["room_members"] == before
    assert "wire" in f._prepare(good, snapshot_us=SNAPSHOT, readers="A", read_version=1)
    send = op(
        4,
        "send_message",
        membership_id=mid,
        expected_board_version=1,
        text="hello",
        client_message_id="s",
    )
    h.extend([row(3, good), row(4, send), row(5, send)])
    commit(f, h)
    assert result(f, send)["message_id"]
    assert len(snapshot(f)["messages"]) == 1
    replay(tmp_path, f, h)


def test_no_secret_minting(tmp_path, monkeypatch):
    from teamup_core import _room_changes, collaboration

    def forbidden(*_):
        raise AssertionError("no credential minting in fold")

    for module in (collaboration, _room_changes):
        monkeypatch.setattr(module, "token_bytes", forbidden)
    f, h, mid = start(tmp_path, True)
    h.extend(
        [
            row(2, share(2)),
            row(
                3,
                op(
                    3,
                    "invite",
                    membership_id=mid,
                    member_id=f.member_id("B", "one"),
                    client_request_id="i",
                ),
            ),
        ]
    )
    commit(f, h)
    assert result(f, share(2))["share_id"]
    replay(tmp_path, f, h)


def test_existing_history_transport(tmp_path):
    import asyncio

    from backend_parity.test_ordering import Pages, boundary, page_rows

    async def history(provider):
        wire = envelope.encode(genesis())
        rows = page_rows(
            provider, [("2.000001", "A", wire), ("1.000001", "A", "hello")]
        )
        pages = Pages(provider, [(rows, False)])
        async with boundary(provider, pages.http) as transport:
            await transport.room.authorize()
            return await transport.room.read_changes(None)

    page = asyncio.run(history("slack"))
    assert page.order == "contract_newest_first"
    rows = [
        Row(c.ordered_at, c.ordered_at, c.author, c.text)
        for c in reversed(page.changes)
    ]
    f = replica(tmp_path)
    assert commit(f, rows)["room"]
    replay(tmp_path, f, rows)
    none = asyncio.run(history("feishu"))
    assert none.order == "none"
    with pytest.raises(ClientError, match="ordered"):
        Fold(
            tmp_path,
            "feishu",
            "tenant",
            "chat",
            "A",
            verified_order=none.order,
            immutable=True,
            settle=1,
        )


def test_late_revoke_and_remove_before_add(tmp_path):
    f, h, mid = start(tmp_path, True)
    h.extend([row(2, share(2)), row(3, share(3))])
    commit(f, h)
    one, two = [result(f, share(n))["share_id"] for n in (2, 3)]
    late = row(5, claim(5, one))
    f.refresh(
        h + [late],
        started=f._timer(),
        snapshot_us=SNAPSHOT,
        history_through_us=SNAPSHOT,
        readers="A",
    )
    assert not f.read(snapshot_us=SNAPSHOT, readers="A")["admissions"]
    h.extend([row(4, op(4, "revoke_share", share_id=one)), late])
    assert not commit(f, h)["admissions"]
    h.append(row(6, claim(6, two)))
    assert commit(f, h)["admissions"]
    h.append(row(7, remove(f, 7, mid, "one")))
    restarted = replica(tmp_path)
    data = commit(restarted, h)
    assert not data["admissions"] and data["revoking"] == ["B"]
    assert not replica(tmp_path).read(snapshot_us=SNAPSHOT, readers="A")["admissions"]
    replay(tmp_path, restarted, h)


def test_issuer_leaves(tmp_path):
    f, h, mid = start(tmp_path, True)
    h.extend([row(2, share(2)), row(3, op(3, "leave_room", membership_id=mid))])
    commit(f, h)
    with closing(sqlite3.connect(f._path)) as db:
        assert db.execute("SELECT revoked FROM room_shares").fetchall() == [(1,)]
    replay(tmp_path, f, h)


def test_archived_ack(tmp_path):
    f, h, mid = start(tmp_path)
    with closing(sqlite3.connect(f._path)) as db, db:
        db.execute("UPDATE rooms SET archived_at='2026-12-01T00:00:00Z'")
    ack = op(2, "acknowledge_board", membership_id=mid, version=1)
    commit(f, [*h, row(2, ack)])
    assert f._prepare(ack, snapshot_us=SNAPSHOT, readers="A") == {
        "error": "room_archived"
    }


def test_corrupt_or_wrong_role(tmp_path):
    f, _h, _ = start(tmp_path)
    with pytest.raises(ValueError, match="Fold database"):
        Collaboration(f._path, {})
    with closing(sqlite3.connect(f._path)) as db, db:
        db.execute("PRAGMA user_version=18")
    with pytest.raises(ValueError, match="compatible"):
        replica(tmp_path)


def test_no_actor_without_matching_account(tmp_path):
    f, h, _ = start(tmp_path)
    bogus = op(2, "join_room", membership_revision=0)
    h.extend([row(2, bogus, None), row(3, bogus, "B")])
    data = commit(f, h)
    assert len(data["roster"]) == 2
    assert len(snapshot(f)["fold_receipts"]) == 2
    replay(tmp_path, f, h)


def native_eligible(tmp_path, age):
    import secrets
    from datetime import UTC, datetime, timedelta

    now = datetime(2026, 1, 1, tzinfo=UTC)
    db = Collaboration(tmp_path / "native.db", {}, clock=lambda: now)
    password = secrets.token_urlsafe(32)
    db.create_account("alice", password)
    account = db.login("alice", password)["access_token"]
    lead, peer = [secrets.token_urlsafe(32) for _ in range(2)]
    for name, token in (("leader", lead), ("peer", peer)):
        db.enroll(
            account,
            harness_instance_id="demo",
            session_key=name,
            member_token=token,
            name=name,
            description="Contract peer",
        )
    room = db.create_room(lead, "Demo", None, None)["room_id"]
    db.join_room(peer, room)
    assert not db.room_leadership_candidates(lead, room)["candidates"]
    db.record_leadership_heartbeat(peer)
    now += timedelta(seconds=age)
    return bool(db.room_leadership_candidates(lead, room)["candidates"])


def test_pending_actor_cannot_post_and_other_account_cannot_open(tmp_path):
    f, h, _ = start(tmp_path, True)
    h.append(row(2, share(2)))
    commit(f, h)
    h.append(row(3, claim(3, result(f, share(2))["share_id"])))
    commit(f, h)
    ack = op(4, "acknowledge_board", membership_id=membership(f, "B", "one"), version=1)
    h.extend([row(4, ack, "B"), Row(5, 5000000, "B", membership="join")])
    b = replica(tmp_path, "B")
    commit(b, h, "AB")
    assert b._prepare(ack, snapshot_us=SNAPSHOT, readers="AB") == {"error": "forbidden"}
    b._path = f._path
    with pytest.raises(ValueError, match="reader"):
        b.read(snapshot_us=SNAPSHOT, readers="AB")


@pytest.mark.parametrize("gap", [True, False])
def test_lagged_acl(tmp_path, gap):
    f, h, mid = start(tmp_path, True)
    h.append(row(2, share(2)))
    commit(f, h)
    h.append(row(3, claim(3, result(f, share(2))["share_id"])))
    h.append(Row(4, 4_000_000, "B", membership="join"))
    f.refresh(
        h,
        started=f._timer(),
        history_through_us=4000000,
        readers="AB",
        gap=gap,
        snapshot_us=4_000_000,
    )
    assert f.read(snapshot_us=SNAPSHOT, readers="AB") == {
        "status": "catching_up",
        "notice": None,
    }
    assert f._prepare(publish(6, mid), snapshot_us=SNAPSHOT, readers="AB") == {
        "error": "catching_up"
    }
    assert not f.outbox(snapshot_us=SNAPSHOT, readers="AB")
    h.append(Row(5, 5_000_000, "A", "chat"))
    assert (
        f.refresh(
            h,
            started=f._timer(),
            history_through_us=5000000,
            readers="AB",
            snapshot_us=5_000_000,
        )
        == "ready"
    )
    assert (
        f.read(snapshot_us=SNAPSHOT, readers="AB")["roster"][f.member_id("B", "one")]
        == "B"
    )


def test_unexplained_reader_at_fixed_cutoff(tmp_path):
    f, h, _ = start(tmp_path, True)
    h.append(row(2, share(2)))
    commit(f, h)
    sid = result(f, share(2))["share_id"]
    h.extend([row(3, claim(3, sid, "B")), row(4, claim(4, sid, "C"))])
    f.refresh(
        h,
        started=f._timer(),
        history_through_us=4000000,
        readers="ABC",
        snapshot_us=4_000_000,
    )
    assert f.read(snapshot_us=SNAPSHOT, readers="ABC")["status"] == "catching_up"
    h.append(Row(5, 5_000_000, "A", "chat"))
    assert (
        f.refresh(
            h,
            started=f._timer(),
            history_through_us=5000000,
            readers="ABC",
            snapshot_us=5_000_000,
        )
        == "diverged"
    )
    assert f.read(snapshot_us=SNAPSHOT, readers="ABC") == {
        "status": "forbidden",
        "notice": "unknown_reader",
    }


def test_admission_between_fetches(tmp_path):
    f, h, _ = start(tmp_path, True)
    h.append(row(2, share(2)))
    commit(f, h)
    sid = result(f, share(2))["share_id"]
    with pytest.raises(TypeError, match="snapshot_us"):
        f.refresh(h, started=f._timer(), readers="AB", history_through_us=2_000_000)
    with pytest.raises(TypeError, match="snapshot_us"):
        f.read(readers="AB")
    f.refresh(
        h,
        started=f._timer(),
        readers="AB",
        history_through_us=2_000_000,
        snapshot_us=4_000_000,
    )
    assert f.read(readers="AB", snapshot_us=4_000_000) == {
        "status": "catching_up",
        "notice": None,
    }
    h.extend([row(3, claim(3, sid)), Row(4, 4_000_000, "B", membership="join")])
    for n in (5, 6):
        h.append(Row(n, n * 1000000, "A", "chat"))
        f.refresh(
            h,
            started=f._timer(),
            readers="AB",
            snapshot_us=n * 1000000,
            history_through_us=n * 1000000,
        )
    assert f.read(readers="AB", snapshot_us=6_000_000)["status"] == "ready"


def test_empty_credentials_never_resolve(tmp_path):
    from teamup_core import CollaborationError

    path = tmp_path / "native.db"
    db = Collaboration(path, {})
    with closing(sqlite3.connect(path)) as con, con:
        con.execute(
            "INSERT INTO accounts(owner_id,username,password_digest) VALUES('member','alice','')"
        )
    for call in (
        lambda: db.login("alice", "test password for fixture"),
        lambda: db.create_room("", "demo", None, None),
        lambda: db.read_board("", str(UUID(int=1))),
        lambda: db.list_rooms(""),
        lambda: db.get_member(""),
    ):
        with pytest.raises(CollaborationError, match="unauthorized"):
            call()


def test_bounded_refresh_matches_a_full_walk(tmp_path):
    f, h, _mid = start(tmp_path)
    h.append(row(2, op(2, "join_room", key="two", membership_revision=0), account="B"))
    commit(f, h)
    anchor = f.anchor()
    assert anchor is not None
    h.append(row(3, op(3, "join_room", key="three", membership_revision=0), account="B"))
    bounded = [r for r in h if r.position >= anchor]
    for _ in range(2):
        status = f.refresh(
            bounded,
            readers=("A",),
            snapshot_us=SNAPSHOT,
            history_through_us=SNAPSHOT,
            started=0,
            full=False,
        )
    assert status == "ready"
    assert f.anchor() == h[-1].position
    cold = replica(tmp_path / "cold")
    commit(cold, h)
    assert snapshot(f) == snapshot(cold)


def test_bounded_refresh_asks_for_a_full_walk(tmp_path):
    f, h, _mid = start(tmp_path)
    h.append(row(2, op(2, "join_room", key="two", membership_revision=0), account="B"))
    commit(f, h)
    anchor = f.anchor()
    h.append(row(3, op(3, "join_room", key="three", membership_revision=0), account="B"))
    bounded = [r for r in h if r.position >= anchor]
    missing = [
        f.refresh(
            bounded[1:],
            readers=("A",),
            snapshot_us=SNAPSHOT,
            history_through_us=SNAPSHOT,
            started=0,
            full=False,
        ),
        f.refresh(
            [replace(bounded[0], text="changed"), *bounded[1:]],
            readers=("A",),
            snapshot_us=SNAPSHOT,
            history_through_us=SNAPSHOT,
            started=0,
            full=False,
        ),
    ]
    assert missing == ["full_walk", "full_walk"]
    assert f.refresh(
        bounded[1:],
        readers=("A",),
        snapshot_us=SNAPSHOT,
        history_through_us=SNAPSHOT,
        started=0,
        full=True,
    ) == "diverged"


def test_bounded_walk_page_count(tmp_path):
    import asyncio

    from teamup_client._fold_writes import PublicRoom
    from teamup_client.communication import Change, FoldEvidence, Page

    evidence = FoldEvidence(
        tenant="T", user="A", channel="C",
        single_workspace=True, unique_order=True, full_history=True,
        editing_disabled=True, deletion_restricted=True,
    )

    class Provider:
        def __init__(self, changes):
            self.changes = changes
            self.calls = 0

        def fold_evidence(self):
            return evidence

        async def read_changes(self, cursor):
            self.calls += 1
            end = len(self.changes) if cursor is None else int(cursor)
            start = max(0, end - 100)
            page = list(reversed(self.changes[start:end]))
            return Page(
                tuple(page), str(start) if start > 0 else None,
                order="contract_newest_first",
            )

    def change(position):
        return Change(
            event_id=position, kind="message", conversation="C",
            text=f"chat {position}", sender_user="A", sender_team="T",
            ordered_at=position,
        )

    async def run(k):
        changes = [change(1)]
        changes.extend(change(position) for position in range(2, 101))
        provider = Provider(changes)
        directory = tmp_path / f"k{k}"
        directory.mkdir()
        room = PublicRoom(provider, directory, evidence)
        await room._walk()
        for _ in range(2):
            await room._walk()
        provider.calls = 0
        changes.extend(
            change(position) for position in range(101, 101 + k)
        )
        await room._walk()
        return provider.calls

    assert asyncio.run(run(99)) == 1
    assert asyncio.run(run(100)) == 2


def test_first_observation_key_restarts_on_a_late_row(tmp_path):
    f, h, _mid = start(tmp_path)
    f._settle = 10
    clock = [0]
    f._timer = lambda: clock[0]
    h.extend(
        [
            row(2, op(2, "join_room", key="two", membership_revision=0)),
            row(4, op(4, "join_room", key="four", membership_revision=0)),
        ]
    )
    for started in (5, 6):
        clock[0] = started
        if started == 6:
            h.insert(2, row(3, op(3, "join_room", key="three", membership_revision=0)))
        f.refresh(
            h,
            readers=("A",),
            snapshot_us=SNAPSHOT,
            history_through_us=SNAPSHOT,
            started=started,
            full=False,
        )
    clock[0] = 15
    f.refresh(
        h,
        readers=("A",),
        snapshot_us=SNAPSHOT,
        history_through_us=SNAPSHOT,
        started=15,
        full=False,
    )
    assert f.anchor() == 2


def test_existing_fold_file_gains_an_anchor_on_a_full_walk(tmp_path):
    import json

    f, h, _mid = start(tmp_path)
    commit(f, h)
    with closing(sqlite3.connect(f._path)) as db, db:
        row = db.execute("SELECT state FROM fold_state").fetchone()
        state = json.loads(row[0])
        state.pop("anchor_position", None)
        state.pop("anchor_chain", None)
        db.execute("UPDATE fold_state SET state=?", (json.dumps(state),))
    reopened = replica(tmp_path)
    status = reopened.refresh(
        h,
        readers=("A",),
        snapshot_us=SNAPSHOT,
        history_through_us=SNAPSHOT,
        started=0,
        full=True,
    )
    assert status == "ready"
    assert reopened.anchor() == h[-1].position


def test_first_observation_is_dropped_when_a_row_disappears(tmp_path):
    f, h, _mid = start(tmp_path)
    f._settle = 10
    clock = [100]
    f._timer = lambda: clock[0]
    h.append(row(2, op(2, "join_room", key="two", membership_revision=0)))
    f.refresh(h, readers=("A",), snapshot_us=SNAPSHOT, history_through_us=SNAPSHOT, started=100)
    clock[0] = 105
    f.refresh(h[:1], readers=("A",), snapshot_us=SNAPSHOT, history_through_us=SNAPSHOT, started=105)
    clock[0] = 111
    f.refresh(h, readers=("A",), snapshot_us=SNAPSHOT, history_through_us=SNAPSHOT, started=111)
    assert f.anchor() == h[0].position


def test_warm_and_cold_diverge_after_a_late_row_below_the_anchor(tmp_path):
    f, h, _mid = start(tmp_path)
    h.append(row(3, op(3, "join_room", key="three", membership_revision=0)))
    commit(f, h)
    cold = replica(tmp_path / "cold")
    cold_rows = [
        h[0],
        row(2, op(2, "join_room", key="two", membership_revision=0)),
        h[1],
    ]
    commit(cold, cold_rows)
    assert cold.anchor() == 3
    f.refresh(
        cold_rows,
        readers=("A",),
        snapshot_us=SNAPSHOT,
        history_through_us=SNAPSHOT,
        started=0,
        full=True,
    )
    assert f.read(snapshot_us=SNAPSHOT, readers=("A",))["status"] == "diverged"


def test_full_walk_on_reopen_and_after_a_day(tmp_path):
    import asyncio
    from time import monotonic

    from teamup_client._fold_writes import PublicRoom
    from teamup_client.communication import Change, FoldEvidence, Page

    evidence = FoldEvidence(
        tenant="T", user="A", channel="C",
        single_workspace=True, unique_order=True, full_history=True,
        editing_disabled=True, deletion_restricted=True,
    )

    class Provider:
        def __init__(self, changes):
            self.changes = changes
            self.calls = 0

        def fold_evidence(self):
            return evidence

        async def read_changes(self, cursor):
            self.calls += 1
            end = len(self.changes) if cursor is None else int(cursor)
            start = max(0, end - 100)
            return Page(
                tuple(reversed(self.changes[start:end])),
                str(start) if start > 0 else None,
                order="contract_newest_first",
            )

    changes = [
        Change(
            event_id=position, kind="message", conversation="C",
            text=f"chat {position}", sender_user="A", sender_team="T",
            ordered_at=position,
        )
        for position in range(1, 151)
    ]
    provider = Provider(changes)
    directory = tmp_path / "reopen"
    directory.mkdir()
    room = PublicRoom(provider, directory, evidence)

    async def run():
        await room._walk()
        await room._walk()
        provider.calls = 0
        room.full_walk_at = None
        await room._walk()
        assert provider.calls == 2
        provider.calls = 0
        room.full_walk_at = monotonic() - 86401
        await room._walk()
        assert provider.calls == 2
        provider.calls = 0
        await room._walk()
        assert provider.calls == 1

    asyncio.run(run())


@pytest.mark.parametrize("rows", [100, 1000, 10000])
def test_bounded_walk_budget(tmp_path, rows):
    import asyncio

    from teamup_client._fold_writes import PublicRoom
    from teamup_client.communication import Change, FoldEvidence, Page

    evidence = FoldEvidence(
        tenant="T", user="A", channel="C",
        single_workspace=True, unique_order=True, full_history=True,
        editing_disabled=True, deletion_restricted=True,
    )

    class Provider:
        def __init__(self, changes):
            self.changes = changes
            self.calls = 0

        def fold_evidence(self):
            return evidence

        async def read_changes(self, cursor):
            self.calls += 1
            end = len(self.changes) if cursor is None else int(cursor)
            start = max(0, end - 100)
            return Page(
                tuple(reversed(self.changes[start:end])),
                str(start) if start > 0 else None,
                order="contract_newest_first",
            )

    def change(position):
        return Change(
            event_id=position, kind="message", conversation="C",
            text=f"chat {position}", sender_user="A", sender_team="T",
            ordered_at=position,
        )

    changes = [change(position) for position in range(1, rows + 1)]
    provider = Provider(changes)
    directory = tmp_path / f"budget{rows}"
    directory.mkdir()
    room = PublicRoom(provider, directory, evidence)

    async def run():
        await room._walk()
        await room._walk()
        provider.calls = 0
        room.full_walk_at = None
        await room._walk()
        assert provider.calls == (rows + 99) // 100
        changes.extend(change(rows + 1 + n) for n in range(99))
        provider.calls = 0
        await room._walk()
        assert provider.calls == 1
        changes.append(change(rows + 100))
        provider.calls = 0
        await room._walk()
        assert provider.calls == 2

    asyncio.run(run())


def _public_room(tmp_path, changes, name="room"):
    from teamup_client._fold_writes import PublicRoom
    from teamup_client.communication import Change, FoldEvidence, Page

    evidence = FoldEvidence(
        tenant="T", user="A", channel="C",
        single_workspace=True, unique_order=True, full_history=True,
        editing_disabled=True, deletion_restricted=True,
    )

    class Provider:
        def __init__(self, changes):
            self.changes = changes
            self.calls = 0
            self.fail = False

        def fold_evidence(self):
            return evidence

        async def read_changes(self, cursor):
            if self.fail:
                from teamup_client.communication import ProviderError

                raise ProviderError("history_gap")
            self.calls += 1
            end = len(self.changes) if cursor is None else int(cursor)
            start = max(0, end - 100)
            return Page(
                tuple(reversed(self.changes[start:end])),
                str(start) if start > 0 else None,
                order="contract_newest_first",
            )

    def change(position):
        return Change(
            event_id=position, kind="message", conversation="C",
            text=f"chat {position}", sender_user="A", sender_team="T",
            ordered_at=position,
        )

    directory = tmp_path / name
    directory.mkdir()
    provider = Provider([change(position) for position in range(1, changes + 1)])
    return PublicRoom(provider, directory, evidence), provider


def test_small_room_deleting_the_oldest_row_diverges(tmp_path):
    import asyncio

    room, provider = _public_room(tmp_path, 5)
    asyncio.run(room._walk())
    asyncio.run(room._walk())
    provider.changes.pop(0)
    asyncio.run(room._walk())
    assert room.fold.read(snapshot_us=SNAPSHOT, readers=("A",))["status"] == "diverged"


def test_reopen_finds_a_deletion_below_the_anchor_page(tmp_path):
    import asyncio

    from teamup_client._fold_writes import PublicRoom

    room, provider = _public_room(tmp_path, 150)
    asyncio.run(room._walk())
    asyncio.run(room._walk())
    provider.changes.pop(0)
    reopened = PublicRoom(provider, room.fold._path.parent, room.evidence)
    asyncio.run(reopened._walk())
    assert (
        reopened.fold.read(snapshot_us=SNAPSHOT, readers=("A",))["status"]
        == "diverged"
    )


def test_a_failed_full_walk_stays_due(tmp_path):
    import asyncio
    from time import monotonic

    from teamup_client.communication import ProviderError

    room, provider = _public_room(tmp_path, 150)
    due = monotonic() - 86401
    room.full_walk_at = due
    provider.fail = True
    with pytest.raises(ProviderError):
        asyncio.run(room._walk())
    assert room.full_walk_at == due
    provider.fail = False
    provider.calls = 0
    asyncio.run(room._walk())
    assert provider.calls == 2


def _strip_anchor(f):
    import json

    with closing(sqlite3.connect(f._path)) as db, db:
        row = db.execute("SELECT state FROM fold_state").fetchone()
        state = json.loads(row[0])
        state.pop("anchor_position", None)
        state.pop("anchor_chain", None)
        db.execute("UPDATE fold_state SET state=?", (json.dumps(state),))


def test_missing_anchor_with_a_changed_row_diverges_and_persists(tmp_path):
    f, h, _mid = start(tmp_path)
    commit(f, h)
    _strip_anchor(f)
    changed = [replace(h[0], text="changed")]
    status = f.refresh(
        changed,
        readers=("A",),
        snapshot_us=SNAPSHOT,
        history_through_us=SNAPSHOT,
        started=0,
        full=True,
    )
    assert status == "diverged"
    assert (
        replica(tmp_path).read(snapshot_us=SNAPSHOT, readers=("A",))["status"]
        == "diverged"
    )


def test_missing_anchor_with_a_missing_row_diverges_and_persists(tmp_path):
    f, h, _mid = start(tmp_path)
    h.append(row(2, op(2, "join_room", key="two", membership_revision=0)))
    commit(f, h)
    _strip_anchor(f)
    status = f.refresh(
        h[:-1],
        readers=("A",),
        snapshot_us=SNAPSHOT,
        history_through_us=SNAPSHOT,
        started=0,
        full=True,
    )
    assert status == "diverged"
    assert (
        replica(tmp_path).read(snapshot_us=SNAPSHOT, readers=("A",))["status"]
        == "diverged"
    )


def test_crash_before_commit_on_a_bounded_read(tmp_path, monkeypatch):
    from teamup_client.fold import Fold

    f, h, _mid = start(tmp_path)
    commit(f, h)
    anchor = f.anchor()
    h.append(row(2, op(2, "join_room", key="two", membership_revision=0)))
    calls = 0
    original = Fold._save

    def fail_once(self, db, state, expected):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("crash")
        return original(db, state, expected)

    monkeypatch.setattr(Fold, "_save", fail_once)
    with pytest.raises(RuntimeError):
        f.refresh(
            h,
            readers=("A",),
            snapshot_us=SNAPSHOT,
            history_through_us=SNAPSHOT,
            started=0,
            full=False,
        )
    reopened = replica(tmp_path)
    assert reopened.anchor() == anchor
    for _ in range(2):
        reopened.refresh(
            h,
            readers=("A",),
            snapshot_us=SNAPSHOT,
            history_through_us=SNAPSHOT,
            started=0,
            full=False,
        )
    cold = replica(tmp_path / "cold")
    commit(cold, h)
    assert snapshot(reopened) == snapshot(cold)
