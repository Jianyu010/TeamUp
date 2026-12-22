"""Trusted host acceptance tests for atomic, signed command receipts."""

import ast
import hashlib
import hmac
import json
import multiprocessing
import os
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import pytest
from teamup_core import (
    Collaboration,
    CollaborationError,
    CommandJournal,
    JournalEntry,
    JournalError,
)
from teamup_core.collaboration import ROOM_COMMAND_KINDS

ROOT = Path(__file__).resolve().parents[6]
KEYS = {"alice": "A" * 43}
TOKEN = "B" * 42 + "A"


def sign(data):
    return hmac.digest(b"test-only signing key", data, "sha256")


def verify(data, signature):
    return hmac.compare_digest(sign(data), signature)


def journal(deployment_id):
    return CommandJournal(deployment_id, 1, "key1", sign, verify)


@pytest.fixture
def setup(tmp_path):
    db = tmp_path / "core.db"
    core = Collaboration(db, KEYS)
    actor = core.enroll(
        KEYS["alice"],
        harness_instance_id="dev",
        session_key="leader",
        member_token=TOKEN,
        name="Leader",
        description="Test",
    )["member_id"]
    room = core.create_room(TOKEN, "Team", None, None)["room_id"]
    core.read_board(TOKEN, room)
    core.confirm_board(TOKEN, room, 1)
    membership = core.list_rooms(TOKEN, include_membership=True)[0]["membership_id"]
    return (
        db,
        journal(core.deployment_id),
        {
            "token": TOKEN,
            "expected_member_id": actor,
            "server_generation": core.sync_capabilities(TOKEN)["server_generation"],
            "operation_id": str(uuid4()),
            "kind": "create_task",
            "room_id": room,
            "parameters": {
                "membership_id": membership,
                "expected_board_version": 1,
                "title": "Confidential title",
                "description": None,
                "addressed_member_ids": None,
                "client_task_id": "client-1",
            },
        },
    )


def schema(db):
    with closing(sqlite3.connect(db)) as conn:
        return set(conn.execute("SELECT name,sql FROM sqlite_master"))


def numbers(core, args):
    return [
        task["task_number"] for task in core.list_tasks(TOKEN, args["room_id"])["tasks"]
    ]


def test_off_and_downgrade(setup):
    db, options, args = setup
    before = schema(db)
    assert not any(name == "room_command_journal" for name, _ in before)
    core = Collaboration(db, KEYS, command_journal=options)
    assert {name for name, _ in schema(db) - before} == {"room_command_journal"}
    receipt = core.submit_room_command(**args)
    old = Collaboration(db, KEYS)
    assert old.submit_room_command(**args) == receipt
    assert old.sync_capabilities(TOKEN) == core.sync_capabilities(TOKEN)
    with pytest.raises(JournalError):
        old.journal_page()
    assert numbers(old, args) == [1]


def test_concurrent_retries_and_chain(setup):
    db, options, args = setup
    hosts = [Collaboration(db, KEYS, command_journal=options) for _ in range(2)]
    commands = [
        {
            **args,
            "operation_id": str(uuid4()),
            "parameters": {**args["parameters"], "client_task_id": str(i)},
        }
        for i in range(8)
    ]
    with ThreadPoolExecutor(8) as pool:
        receipts = list(
            pool.map(
                lambda i: hosts[i % 2].submit_room_command(**commands[i // 2]),
                range(16),
            )
        )
    assert receipts[::2] == receipts[1::2]
    core = hosts[0]
    assert numbers(core, args) == list(range(1, 9))
    page = core.journal_page(limit=4) + core.journal_page(after=4)
    assert len(page) == 8
    assert core.journal_page(after=8) == []
    for i, row in enumerate(page, 1):
        assert isinstance(row, JournalEntry) and row.sequence == i
        assert verify(row.signed_bytes, row.signature)
        assert hashlib.sha256(row.signed_bytes).hexdigest() == row.digest
        if i > 1:
            assert row.previous_digest == page[i - 2].digest
        assert json.loads(row.signed_bytes)["receipt"] in receipts
    with pytest.raises(JournalError):
        core.journal_page(after=9)


def test_conflict_and_authorization(setup):
    db, options, args = setup
    core = Collaboration(db, KEYS, command_journal=options)
    core.submit_room_command(**args)
    for host in [core, Collaboration(db, KEYS)]:
        with pytest.raises(CollaborationError) as exc:
            host.submit_room_command(
                **{**args, "parameters": {**args["parameters"], "title": "Changed"}}
            )
        assert exc.value.code == "conflict"
        with pytest.raises(CollaborationError) as exc:
            host.submit_room_command(**{**args, "token": "wrong"})
        assert exc.value.code == "unauthorized"
    assert len(core.journal_page()) == 1


def test_pin_and_signing_failure_roll_back(setup):
    db, options, args = setup
    good = Collaboration(db, KEYS, command_journal=options)
    for pin in (
        replace(options, epoch=2),
        replace(options, key_id="other"),
        replace(options, deployment_id=str(uuid4())),
        replace(options, verify=lambda *_: False),
    ):
        with pytest.raises(JournalError):
            Collaboration(db, KEYS, command_journal=pin)

    def fail(_):
        raise LookupError("missing key")

    for signer in (fail, lambda _: b"", lambda _: b"wrong"):
        with pytest.raises(JournalError):
            Collaboration(
                db, KEYS, command_journal=replace(options, sign=signer)
            ).submit_room_command(**args)
        assert good.journal_page() == [] and numbers(good, args) == []
    good.submit_room_command(**args)
    assert len(good.journal_page()) == 1


def test_restore_same_generation_preserves_secret_and_receipt(setup, tmp_path):
    db, options, args = setup
    core = Collaboration(db, KEYS, command_journal=options)
    receipt = core.submit_room_command(**args)
    entries = core.journal_page()
    with (
        closing(sqlite3.connect(db)) as conn,
        closing(sqlite3.connect(tmp_path / "snapshot")) as backup,
    ):
        secret = conn.execute("SELECT secret FROM room_command_secret").fetchone()[0]
        conn.backup(backup)
        conn.execute("DELETE FROM room_command_receipts")
        conn.execute("DELETE FROM room_command_journal")
        conn.commit()
        backup.backup(conn)
    restarted = Collaboration(db, KEYS, command_journal=options)
    assert restarted.submit_room_command(**args) == receipt
    assert restarted.journal_page() == entries
    assert numbers(restarted, args) == [1]
    for value in [
        TOKEN.encode(),
        secret,
        secret.hex().encode(),
        b"Confidential title",
        b"fingerprint",
    ]:
        assert value not in entries[0].signed_bytes


def crash(db, options, args, phase):
    def fail_sign(_):
        os._exit(61)

    if phase == "before_insert":
        options = replace(options, sign=fail_sign)
    core = Collaboration(db, KEYS, command_journal=options)
    if phase == "before_commit":
        from teamup_core import collaboration

        collaboration.end_room_change_group = lambda _: os._exit(62)
    core.submit_room_command(**args)
    if phase == "before_publish":
        os._exit(63)
    row = core.journal_page()[0]
    (db.parent / "sent").write_bytes(row.signed_bytes)
    os._exit(64)


@pytest.mark.parametrize(
    ("phase", "code"),
    [
        ("before_insert", 61),
        ("before_commit", 62),
        ("before_publish", 63),
        ("before_cursor", 64),
    ],
)
def test_process_exit(setup, phase, code):
    db, options, args = setup
    Collaboration(db, KEYS, command_journal=options)
    p = multiprocessing.get_context("spawn").Process(
        target=crash, args=(db, options, args, phase)
    )
    p.start()
    p.join(20)
    assert p.exitcode == code
    host = Collaboration(db, KEYS, command_journal=options)
    committed = code >= 63
    assert bool(host.journal_page()) == committed
    assert numbers(host, args) == ([1] if committed else [])
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT count(*) FROM room_command_receipts").fetchone()[
            0
        ] == int(committed)
    receipt = host.submit_room_command(**args)
    (entry,) = host.journal_page()
    assert json.loads(entry.signed_bytes)["receipt"] == receipt
    assert numbers(host, args) == [1]
    if phase == "before_cursor":
        assert entry.signed_bytes == (db.parent / "sent").read_bytes()


def test_documented_write_coverage():
    contract = (ROOT / "docs/modules/command-journal.md").read_text(encoding="utf-8")

    def names(label):
        return re.search(rf"^- {label}: `([^`]+)`", contract, re.MULTILINE)[1].split()

    assert tuple(names("Journaled kinds")) == ROOM_COMMAND_KINDS
    inventory = [
        name
        for label in [
            "Journal owner",
            "Replicate later",
            "Local only",
            "Authority internal",
        ]
        for name in names(label)
    ]
    assert len(inventory) == len(set(inventory))
    tree = ast.parse(
        (ROOT / "client/shared/core/src/teamup_core/collaboration.py").read_text(encoding="utf-8")
    )
    writes = set()
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            # Direct SQL in a public method also counts even if it accidentally
            # bypasses the usual write=True transaction boundary.
            if not fn.name.startswith("_") and any(
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and re.match(
                    r"\s*(INSERT|UPDATE|DELETE|ALTER|CREATE|DROP|REPLACE)\s+",
                    node.value,
                    re.IGNORECASE,
                )
                for node in ast.walk(fn)
            ):
                writes.add(fn.name)
            for call in ast.walk(fn):
                if (
                    isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Attribute)
                    and call.func.attr == "_transaction"
                ) and (call.args or call.keywords):
                    writes.add(fn.name)
    assert writes == set(inventory)


def test_copy_invalidates_generation_without_replaying(setup, tmp_path):
    db, options, args = setup
    core = Collaboration(db, KEYS, command_journal=options)
    core.submit_room_command(**args)
    copy = tmp_path / "copied.db"
    with closing(sqlite3.connect(db)) as source, closing(sqlite3.connect(copy)) as dest:
        source.backup(dest)
    restored = Collaboration(copy, KEYS, command_journal=options)
    with pytest.raises(CollaborationError) as exc:
        restored.submit_room_command(**args)
    assert exc.value.code == "server_generation_changed"
    assert restored.journal_page() == core.journal_page()


def test_off_receipts_are_unchanged_and_never_backfilled(setup):
    db, options, args = setup
    legacy = Collaboration(db, KEYS)
    receipt = legacy.submit_room_command(**args)
    assert set(receipt) == {"operation_id", "server_generation", "receipt"}
    assert "room_command_journal" not in {name for name, _ in schema(db)}
    host = Collaboration(db, KEYS, command_journal=options)
    assert host.submit_room_command(**args) == receipt
    assert host.journal_page() == []


@pytest.mark.parametrize(
    "corrupt",
    [
        "DELETE FROM room_command_journal WHERE sequence=1",
        "UPDATE room_command_journal SET signature=x'00' WHERE sequence=1",
        "UPDATE room_command_journal SET signature=x'00' WHERE sequence=2",
        "UPDATE room_command_journal SET signed_bytes=x'00' WHERE sequence=0",
    ],
)
def test_corrupt_journal_stops_live_commands_publication_and_reopen(setup, corrupt):
    db, options, args = setup
    core = Collaboration(db, KEYS, command_journal=options)
    core.submit_room_command(**args)
    core.submit_room_command(
        **{
            **args,
            "operation_id": str(uuid4()),
            "parameters": {**args["parameters"], "client_task_id": "second"},
        }
    )
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(corrupt)
        conn.commit()
        sequences = conn.execute(
            "SELECT sequence FROM room_command_journal ORDER BY sequence"
        ).fetchall()
        third = {
            **args,
            "operation_id": str(uuid4()),
            "parameters": {**args["parameters"], "client_task_id": "third"},
        }
        with pytest.raises(JournalError):
            core.submit_room_command(**third)
        with pytest.raises(JournalError):
            core.submit_room_command(**args)
        assert numbers(core, args) == [1, 2]
        assert (
            conn.execute("SELECT count(*) FROM room_command_receipts").fetchone()[0]
            == 2
        )
        assert (
            conn.execute(
                "SELECT sequence FROM room_command_journal ORDER BY sequence"
            ).fetchall()
            == sequences
        )
    with pytest.raises(JournalError):
        core.journal_page()
    with pytest.raises(JournalError):
        Collaboration(db, KEYS, command_journal=options)


def test_private_material_cannot_be_used_as_the_operation_id(setup):
    db, options, args = setup
    host = Collaboration(db, KEYS, command_journal=options)
    with pytest.raises(CollaborationError) as exc:
        host.submit_room_command(**{**args, "operation_id": TOKEN})
    assert exc.value.code == "invalid_request"
    assert host.journal_page() == []
    assert numbers(host, args) == []


def test_external_backup_ledger_is_incompatible_with_journal(setup, tmp_path):
    db, options, _ = setup
    ledger = tmp_path / "backup.jsonl"
    before = schema(db)
    with pytest.raises(JournalError, match="out-of-band ledger"):
        Collaboration(
            db, KEYS, command_journal=options, reconciliation_ledger_path=ledger
        )
    assert schema(db) == before
    assert not ledger.exists()
