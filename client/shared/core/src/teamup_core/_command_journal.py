"""Value objects and local signing boundary for the opt-in core command journal."""

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from hashlib import sha256


class JournalError(Exception):
    """The authority could not authenticate or append its journal."""


@dataclass(frozen=True)
class JournalEntry:
    sequence: int
    previous_digest: str
    signed_bytes: bytes = field(repr=False)
    signature: bytes = field(repr=False)

    @property
    def digest(self) -> str:
        return sha256(self.signed_bytes).hexdigest()


@dataclass(frozen=True)
class CommandJournal:
    """Pinned host configuration. Sign and verify must be local and non-reentrant."""

    deployment_id: str
    epoch: int
    key_id: str
    sign: Callable[[bytes], bytes] = field(repr=False)
    verify: Callable[[bytes, bytes], bool] = field(repr=False)

    def __post_init__(self) -> None:
        if (
            not all(isinstance(s, str) and s for s in (self.deployment_id, self.key_id))
            or type(self.epoch) is not int
            or not 0 < self.epoch < 2**63
            or not callable(self.sign)
            or not callable(self.verify)
        ):
            raise JournalError("Invalid journal configuration")

    def _pin(self) -> dict:
        return {
            "domain": "teamup.room-command-journal.v1",
            "deployment_id": self.deployment_id,
            "epoch": self.epoch,
            "key_id": self.key_id,
        }

    def _check(self, data: bytes, signature: bytes) -> None:
        try:
            valid = (
                isinstance(data, bytes)
                and isinstance(signature, bytes)
                and signature
                and self.verify(data, signature) is True
            )
        except Exception:  # noqa: BLE001 - redact host key-provider diagnostics
            valid = False
        if not valid:
            raise JournalError("Invalid journal signature")

    def _issue(
        self, prior: JournalEntry | None, actor: str | None, receipt: dict | None
    ) -> JournalEntry:
        sequence = prior.sequence + 1 if prior else 0
        previous = prior.digest if prior else ""
        data = json.dumps(
            {
                **self._pin(),
                "sequence": sequence,
                "previous_digest": previous,
                "actor": actor,
                "receipt": receipt,
            },
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("ascii")
        try:
            signature = self.sign(data)
        except Exception:  # noqa: BLE001 - redact host key-provider diagnostics
            raise JournalError("Journal signing unavailable") from None
        self._check(data, signature)
        return JournalEntry(sequence, previous, data, signature)

    def _decode(self, sequence: int, data: bytes, signature: bytes) -> JournalEntry:
        self._check(data, signature)
        try:
            record = json.loads(data)
        except (ValueError, RecursionError):
            raise JournalError("Invalid journal encoding") from None
        if (
            not isinstance(record, dict)
            or any(record.get(k) != v for k, v in self._pin().items())
            or record.get("sequence") != sequence
            or not isinstance(record.get("previous_digest"), str)
        ):
            raise JournalError("Journal pin or sequence mismatch")
        return JournalEntry(sequence, record["previous_digest"], data, signature)
