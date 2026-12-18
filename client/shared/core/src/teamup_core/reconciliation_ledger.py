"""Deployment-scoped out-of-band reconciliation ledger for backup restores (#316)."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

LEDGER_SCHEMA_VERSION = 1
VALID_DECISION_KINDS = frozenset(
    {
        "private_room_closed",
        "account_disabled",
        "membership_revoked",
        "invitation_finalized",
        "credential_revoked",
    }
)


class ReconciliationLedgerError(ValueError):
    """Raised when reconciliation state is missing, corrupted, or deployment-mismatched."""


@dataclass(frozen=True)
class LedgerEntry:
    seq: int
    deployment_id: str
    recorded_at: str
    kind: str
    payload: dict[str, Any]
    digest: str


def _entry_digest(
    *,
    schema: int,
    deployment_id: str,
    seq: int,
    recorded_at: str,
    kind: str,
    payload: dict[str, Any],
) -> str:
    canonical = json.dumps(
        {
            "schema": schema,
            "deployment_id": deployment_id,
            "seq": seq,
            "recorded_at": recorded_at,
            "kind": kind,
            "payload": payload,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("ascii")
    return hashlib.sha256(canonical).hexdigest()


class ReconciliationLedger:
    """Append-only, fsynced JSONL ledger of minimal security decisions outside SQLite."""

    def __init__(self, path: Path, deployment_id: str) -> None:
        self._path = Path(path)
        self._deployment_id = deployment_id
        self._next_seq = self._probe_next_seq()

    @property
    def path(self) -> Path:
        return self._path

    def _probe_next_seq(self) -> int:
        if not self._path.exists():
            return 1
        entries = load_and_verify_ledger(self._path, expected_deployment_id=self._deployment_id)
        return (entries[-1].seq + 1) if entries else 1

    def append(self, kind: str, payload: dict[str, Any], recorded_at: str) -> LedgerEntry:
        if kind not in VALID_DECISION_KINDS:
            raise ValueError(f"Unsupported reconciliation decision kind: {kind}")
        seq = self._next_seq
        digest = _entry_digest(
            schema=LEDGER_SCHEMA_VERSION,
            deployment_id=self._deployment_id,
            seq=seq,
            recorded_at=recorded_at,
            kind=kind,
            payload=payload,
        )
        record = {
            "schema": LEDGER_SCHEMA_VERSION,
            "deployment_id": self._deployment_id,
            "seq": seq,
            "recorded_at": recorded_at,
            "kind": kind,
            "payload": payload,
            "digest": digest,
        }
        line = json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n"
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self._path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line.encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        self._next_seq = seq + 1
        return LedgerEntry(
            seq=seq,
            deployment_id=self._deployment_id,
            recorded_at=recorded_at,
            kind=kind,
            payload=payload,
            digest=digest,
        )


def load_and_verify_ledger(
    path: Path, *, expected_deployment_id: str
) -> list[LedgerEntry]:
    """Read and cryptographically verify every entry in a reconciliation ledger."""
    ledger_path = Path(path)
    if not ledger_path.is_file():
        raise ReconciliationLedgerError(
            f"Reconciliation blocked: ledger file is missing ({ledger_path})"
        )
    try:
        raw_lines = ledger_path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise ReconciliationLedgerError(
            f"Reconciliation blocked: could not read ledger ({exc})"
        ) from exc

    entries: list[LedgerEntry] = []
    expected_seq = 1
    for line_no, raw in enumerate(raw_lines, start=1):
        if not raw.strip():
            raise ReconciliationLedgerError(
                f"Reconciliation blocked: blank or truncated line at {ledger_path}:{line_no}"
            )
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ReconciliationLedgerError(
                f"Reconciliation blocked: corrupt JSON at {ledger_path}:{line_no}"
            ) from exc
        if not isinstance(obj, dict):
            raise ReconciliationLedgerError(
                f"Reconciliation blocked: invalid record at {ledger_path}:{line_no}"
            )
        if obj.get("schema") != LEDGER_SCHEMA_VERSION:
            raise ReconciliationLedgerError(
                f"Reconciliation blocked: unsupported schema at {ledger_path}:{line_no}"
            )
        dep_id = obj.get("deployment_id")
        if dep_id != expected_deployment_id:
            raise ReconciliationLedgerError(
                f"Reconciliation blocked: ledger deployment_id mismatch at {ledger_path}:{line_no}"
            )
        seq = obj.get("seq")
        if seq != expected_seq:
            raise ReconciliationLedgerError(
                f"Reconciliation blocked: expected seq {expected_seq} at {ledger_path}:{line_no}, got {seq}"
            )
        kind = obj.get("kind")
        payload = obj.get("payload")
        recorded_at = obj.get("recorded_at")
        digest = obj.get("digest")
        if (
            kind not in VALID_DECISION_KINDS
            or not isinstance(payload, dict)
            or not isinstance(recorded_at, str)
            or not isinstance(digest, str)
        ):
            raise ReconciliationLedgerError(
                f"Reconciliation blocked: malformed entry at {ledger_path}:{line_no}"
            )
        computed = _entry_digest(
            schema=LEDGER_SCHEMA_VERSION,
            deployment_id=dep_id,
            seq=seq,
            recorded_at=recorded_at,
            kind=kind,
            payload=payload,
        )
        if digest != computed:
            raise ReconciliationLedgerError(
                f"Reconciliation blocked: digest mismatch at {ledger_path}:{line_no}"
            )
        entries.append(
            LedgerEntry(
                seq=seq,
                deployment_id=dep_id,
                recorded_at=recorded_at,
                kind=kind,
                payload=payload,
                digest=digest,
            )
        )
        expected_seq += 1
    return entries
