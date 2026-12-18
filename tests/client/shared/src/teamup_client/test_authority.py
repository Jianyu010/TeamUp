import hmac
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from threading import Barrier

import pytest
from teamup_client.authority import (
    AuthorityError,
    AuthorityLedger,
    AuthorityPin,
    Command,
    ReplicaLedger,
)

PIN = AuthorityPin("deployment", 7, "writer")
COMMAND = Command("alice", "create_task", "req1", b"task", private=False)


def sign(body):
    return hmac.digest(b"fixture signer", body, "sha256")


def verify(body, signature):
    return hmac.compare_digest(sign(body), signature)


def allow(db, command):
    return True


def writer(path, *, pin=PIN, authorize=allow, **kwargs):
    return AuthorityLedger(
        path, pin, authorize=authorize, sign=sign, verify=verify, **kwargs
    )


def replica(path, *, authorize=allow, **kwargs):
    return ReplicaLedger(path, PIN, authorize=authorize, verify=verify, **kwargs)


def execute(db, command):
    db.execute("CREATE TABLE IF NOT EXISTS effects (value BLOB)")
    db.execute("INSERT INTO effects VALUES(?)", (command.payload,))
    return b"created"


def project(db, receipt):
    execute(db, receipt.command)


def effects(path):
    with closing(sqlite3.connect(path)) as db:
        return db.execute("SELECT value FROM effects ORDER BY rowid").fetchall()


def test_race_and_scoped_keys(tmp_path):
    path = tmp_path / "authority.db"
    gate = Barrier(2)

    def submit():
        ledger = writer(path)
        gate.wait(timeout=5)
        return ledger.commit(COMMAND, execute)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = (
            job.result() for job in [pool.submit(submit), pool.submit(submit)]
        )
    assert first == second
    assert first.sequence == 1
    assert effects(path) == [(b"task",)]
    ledger = writer(path)
    assert ledger.commit(replace(COMMAND, actor="bob"), execute).sequence == 2
    assert (
        ledger.commit(replace(COMMAND, operation="finish_task"), execute).sequence == 3
    )
    conflict = replace(COMMAND, payload=b"different")
    with pytest.raises(AuthorityError, match="idempotency_conflict"):
        ledger.commit(conflict, execute)
    with pytest.raises(AuthorityError, match="idempotency_conflict"):
        ledger.lookup(conflict)


def test_lost_ack_restore_and_late_replay(tmp_path):
    source, restored = tmp_path / "source", tmp_path / "restored"
    ledger = writer(source)
    assert ledger.lookup(COMMAND) is None
    original = ledger.commit(COMMAND, execute)
    ledger.commit(replace(COMMAND, request_id="later"), execute)
    with (
        closing(sqlite3.connect(source)) as before,
        closing(sqlite3.connect(restored)) as after,
    ):
        before.backup(after)
    recovered = writer(restored)
    assert recovered.lookup(COMMAND) == original
    assert recovered.commit(COMMAND, execute) == original
    assert len(effects(restored)) == 2


def test_failure_between_mutation_and_signature_rolls_back(tmp_path):
    path = tmp_path / "writer"
    ledger = AuthorityLedger(
        path, PIN, authorize=allow, sign=lambda body: b"bad", verify=verify
    )
    with pytest.raises(AuthorityError, match="invalid_signature"):
        ledger.commit(COMMAND, execute)
    assert ledger.lookup(COMMAND) is None
    assert writer(path).commit(COMMAND, execute).sequence == 1
    assert effects(path) == [(b"task",)]


def test_projection_rollback_and_gap_repair(tmp_path):
    ledger = writer(tmp_path / "writer")
    first = ledger.commit(COMMAND, execute)
    second = ledger.commit(replace(COMMAND, request_id="2", payload=b"next"), execute)
    path = tmp_path / "replica"
    target = replica(path)
    with pytest.raises(AuthorityError, match="sequence_gap"):
        target.apply(second, project)
    assert target.cursor() == 0
    assert target.apply(first, project)

    def crash(db, receipt):
        project(db, receipt)
        raise RuntimeError("lost process")

    with pytest.raises(RuntimeError, match="lost process"):
        target.apply(second, crash)
    target = replica(path)
    assert target.cursor() == 1
    assert target.apply(second, project)
    assert not target.apply(first, project)
    assert target.cursor() == 2
    assert effects(path) == [(b"task",), (b"next",)]


def test_reject_stale_pin_and_role_change(tmp_path):
    path = tmp_path / "writer"
    writer(path)
    for pin in [
        replace(PIN, epoch=6),
        replace(PIN, deployment="other"),
        replace(PIN, key_id="stale"),
    ]:
        with pytest.raises(AuthorityError, match="pin_mismatch"):
            writer(path, pin=pin)
        old = writer(tmp_path / str(pin), pin=pin).commit(COMMAND, execute)
        with pytest.raises(AuthorityError, match="pin_mismatch"):
            replica(tmp_path / "replica").apply(old, project)
    with pytest.raises(AuthorityError, match="role_mismatch"):
        replica(path)
    with pytest.raises(AuthorityError, match="role_mismatch"):
        writer(tmp_path / "replica")


def test_reject_modified_content_and_signed_forks(tmp_path):
    original = writer(tmp_path / "writer").commit(COMMAND, execute)
    target = replica(tmp_path / "replica")
    for altered in [
        replace(original, command=replace(COMMAND, actor="mallory")),
        replace(original, command=replace(COMMAND, payload=b"tampered")),
        replace(original, sequence=2),
        replace(original, result=b"forged"),
        replace(original, previous=b"fake"),
    ]:
        with pytest.raises(AuthorityError, match="invalid_signature"):
            target.apply(altered, project)
    target.apply(original, project)
    fork = writer(tmp_path / "fork")
    for command in [
        replace(COMMAND, payload=b"fork"),
        replace(COMMAND, request_id="next"),
    ]:
        signed = fork.commit(command, execute)
        with pytest.raises(AuthorityError, match="divergent_history"):
            target.apply(signed, project)
    assert target.cursor() == 1


def test_private_disabled_stops_before_execution_and_projection(tmp_path):
    private = replace(COMMAND, private=True, payload=b"confidential")

    def forbidden(*args):
        pytest.fail("no callbacks on an insecure path")

    path = tmp_path / "authority"
    insecure = writer(path, authorize=forbidden)
    with pytest.raises(AuthorityError, match="private_transport_unavailable"):
        insecure.commit(private, forbidden)
    receipt = writer(path, secure_private=True).commit(private, execute)
    assert "confidential" not in repr(receipt)
    with pytest.raises(AuthorityError, match="private_transport_unavailable"):
        insecure.lookup(private)
    with pytest.raises(AuthorityError, match="private_transport_unavailable"):
        replica(tmp_path / "replica", authorize=forbidden).apply(receipt, forbidden)


def test_revoked_access_blocks_existing_receipts(tmp_path):
    access = True

    def authorize(db, command):
        return access

    ledger = writer(tmp_path / "writer", authorize=authorize)
    target = replica(tmp_path / "replica", authorize=authorize)
    receipt = ledger.commit(COMMAND, execute)
    assert target.apply(receipt, project)
    access = False
    with pytest.raises(AuthorityError, match="permission_denied"):
        ledger.commit(COMMAND, execute)
    with pytest.raises(AuthorityError, match="permission_denied"):
        ledger.lookup(COMMAND)
    with pytest.raises(AuthorityError, match="permission_denied"):
        target.apply(receipt, project)


def test_hard_exit_during_projection_keeps_cursor_and_effects_atomic(tmp_path):
    import multiprocessing

    context = multiprocessing.get_context("spawn")
    ledger = writer(tmp_path / "writer")
    receipt = ledger.commit(COMMAND, execute)
    path = tmp_path / "replica"
    proc = context.Process(target=_interrupt_replication, args=(path, receipt))
    proc.start()
    proc.join(timeout=15)
    if proc.is_alive():
        proc.kill()
        proc.join()
    assert proc.exitcode == 42
    target = replica(path)
    assert target.cursor() == 0
    assert target.apply(receipt, project)
    assert effects(path) == [(b"task",)]


def _interrupt_replication(path, receipt):
    import os

    def cut_power(db, receipt):
        project(db, receipt)
        os._exit(42)

    replica(path).apply(receipt, cut_power)


def test_malformed_replica_commands_rejected_before_verification(tmp_path):
    receipt = writer(tmp_path / "writer").commit(COMMAND, execute)

    def forbidden(*args):
        pytest.fail("malformed commands must not reach verification or projection")

    target = ReplicaLedger(
        tmp_path / "replica", PIN, authorize=forbidden, verify=forbidden
    )
    commands = [None, {}]
    for field, value in (
        ("payload", "text"),
        ("private", 1),
        ("actor", []),
        ("operation", ""),
        ("request_id", None),
    ):
        # Simulate a decoder bypassing the dataclass constructor.
        command = replace(COMMAND)
        object.__setattr__(command, field, value)
        commands.append(command)
    for malformed in commands:
        with pytest.raises(AuthorityError, match="invalid_signature"):
            target.apply(replace(receipt, command=malformed), forbidden)
    assert target.cursor() == 0
