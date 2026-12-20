"""Transactional authority receipts and trusted replica replay. See docs/modules/authority.md."""

import json
import sqlite3
from base64 import b64encode
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field, replace
from hashlib import sha256
from pathlib import Path


class AuthorityError(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class AuthorityPin:
    deployment: str
    epoch: int
    key_id: str

    def __post_init__(self) -> None:
        if type(self.epoch) is not int or not 0 < self.epoch < 2**63:
            raise ValueError("Invalid epoch")
        if not all(isinstance(v, str) and v for v in (self.deployment, self.key_id)):
            raise ValueError("Missing authority identity")


@dataclass(frozen=True)
class Command:
    actor: str
    operation: str
    request_id: str
    payload: bytes = field(repr=False)
    private: bool = True

    def __post_init__(self) -> None:
        self._validate_fields()

    def _validate_fields(self) -> None:
        if not all(isinstance(v, str) and v for v in self.key):
            raise ValueError("Missing command identity")
        if type(self.private) is not bool or not isinstance(self.payload, bytes):
            raise ValueError("Invalid command")

    @property
    def key(self) -> tuple[str, str, str]:
        return self.actor, self.operation, self.request_id


@dataclass(frozen=True)
class Receipt:
    pin: AuthorityPin
    sequence: int
    previous: bytes
    command: Command
    result: bytes = field(repr=False)
    signature: bytes = field(repr=False)

    def signing_bytes(self) -> bytes:
        fields = [
            "teamup.authority.v1",
            self.pin.deployment,
            self.pin.epoch,
            self.pin.key_id,
            self.sequence,
            b64encode(self.previous).decode("ascii"),
            *self.command.key,
            self.command.private,
            b64encode(self.command.payload).decode("ascii"),
            b64encode(self.result).decode("ascii"),
        ]
        return json.dumps(fields, separators=(",", ":")).encode("ascii")

    def digest(self) -> bytes:
        return sha256(self.signing_bytes()).digest()


type Authorize = Callable[[sqlite3.Connection, Command], bool]
type Verify = Callable[[bytes, bytes], bool]
type Execute = Callable[[sqlite3.Connection, Command], bytes]
type Project = Callable[[sqlite3.Connection, Receipt], None]


@contextmanager
def write_transaction(path: Path) -> Iterator[sqlite3.Connection]:
    """One serialized commit for a dedicated authority or fold store."""
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("BEGIN IMMEDIATE")
        yield db


class _Ledger:
    _role: str

    def __init__(
        self,
        path: Path,
        pin: AuthorityPin,
        *,
        authorize: Authorize,
        verify: Verify,
        secure_private: bool = False,
    ):
        self._path = path.absolute()
        self._pin = pin
        self._authorize = authorize
        self._verify = verify
        self._secure_private = secure_private is True
        with self._transaction(initialize=True):
            pass

    @contextmanager
    def _transaction(self, *, initialize: bool = False) -> Iterator[sqlite3.Connection]:
        with write_transaction(self._path) as db:
            identity = (self._pin.deployment, self._pin.epoch, self._pin.key_id)
            if (
                initialize
                and not db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name IN ('authority_pin', 'authority_receipts')"
                ).fetchone()
            ):
                db.execute("""CREATE TABLE authority_pin (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                    deployment TEXT, epoch INTEGER, key_id TEXT, role TEXT)""")
                db.execute(
                    "INSERT INTO authority_pin VALUES(1,?,?,?,?)",
                    (*identity, self._role),
                )
                db.execute("""CREATE TABLE authority_receipts (
                    sequence INTEGER PRIMARY KEY, previous BLOB NOT NULL,
                    actor TEXT NOT NULL, operation TEXT NOT NULL, request_id TEXT NOT NULL,
                    payload BLOB NOT NULL, private INTEGER NOT NULL,
                    result BLOB NOT NULL, signature BLOB NOT NULL,
                    UNIQUE(actor, operation, request_id))""")
            row = db.execute(
                "SELECT deployment, epoch, key_id, role FROM authority_pin WHERE singleton=1"
            ).fetchone()
            if not row or row[:3] != identity:
                raise AuthorityError("pin_mismatch")
            if row[3] != self._role:
                raise AuthorityError("role_mismatch")
            if initialize:
                self._head(db)
            yield db

    def _check(self, db: sqlite3.Connection, command: Command) -> None:
        if command.private and not self._secure_private:
            raise AuthorityError("private_transport_unavailable")
        if self._authorize(db, command) is not True:
            raise AuthorityError("permission_denied")

    def _validate(self, receipt: Receipt) -> None:
        if receipt.pin != self._pin:
            raise AuthorityError("pin_mismatch")
        if not isinstance(receipt.command, Command):
            raise AuthorityError("invalid_signature")
        # Replica decoders may bypass Command.__post_init__.
        try:
            receipt.command._validate_fields()
        except (AttributeError, ValueError):
            raise AuthorityError("invalid_signature") from None
        if (
            type(receipt.sequence) is not int
            or not 1 <= receipt.sequence < 2**63
            or not isinstance(receipt.previous, bytes)
            or not isinstance(receipt.result, bytes)
            or not isinstance(receipt.signature, bytes)
            or not receipt.signature
            or self._verify(receipt.signing_bytes(), receipt.signature) is not True
        ):
            raise AuthorityError("invalid_signature")

    def _read(self, row: tuple) -> Receipt:
        (
            seq,
            previous,
            actor,
            operation,
            request_id,
            payload,
            private,
            result,
            signature,
        ) = row
        receipt = Receipt(
            self._pin,
            seq,
            previous,
            Command(actor, operation, request_id, payload, bool(private)),
            result,
            signature,
        )
        self._validate(receipt)
        return receipt

    def _existing(self, db: sqlite3.Connection, command: Command) -> Receipt | None:
        row = db.execute(
            "SELECT * FROM authority_receipts WHERE actor=? AND operation=? AND request_id=?",
            command.key,
        ).fetchone()
        return self._read(row) if row else None

    def _head(self, db: sqlite3.Connection) -> tuple[int, bytes]:
        row = db.execute(
            "SELECT * FROM authority_receipts ORDER BY sequence DESC LIMIT 1"
        ).fetchone()
        if not row:
            return 0, b""
        receipt = self._read(row)
        return receipt.sequence, receipt.digest()

    @staticmethod
    def _record(db: sqlite3.Connection, receipt: Receipt) -> None:
        cmd = receipt.command
        db.execute(
            "INSERT INTO authority_receipts VALUES(?,?,?,?,?,?,?,?,?)",
            (
                receipt.sequence,
                receipt.previous,
                *cmd.key,
                cmd.payload,
                cmd.private,
                receipt.result,
                receipt.signature,
            ),
        )


class AuthorityLedger(_Ledger):
    _role = "writer"

    def __init__(
        self,
        path: Path,
        pin: AuthorityPin,
        *,
        authorize: Authorize,
        sign: Callable[[bytes], bytes],
        verify: Verify,
        secure_private: bool = False,
    ):
        super().__init__(
            path, pin, authorize=authorize, verify=verify, secure_private=secure_private
        )
        self._sign = sign

    def _lookup(self, db: sqlite3.Connection, command: Command) -> Receipt | None:
        self._check(db, command)
        existing = self._existing(db, command)
        if existing and existing.command != command:
            raise AuthorityError("idempotency_conflict")
        return existing

    def lookup(self, command: Command) -> Receipt | None:
        with self._transaction() as db:
            return self._lookup(db, command)

    def commit(self, command: Command, execute: Execute) -> Receipt:
        with self._transaction() as db:
            if existing := self._lookup(db, command):
                return existing
            sequence, previous = self._head(db)
            result = execute(db, command)
            if not isinstance(result, bytes):
                raise TypeError("Expected result bytes")
            receipt = Receipt(self._pin, sequence + 1, previous, command, result, b"")
            receipt = replace(receipt, signature=self._sign(receipt.signing_bytes()))
            self._validate(receipt)
            self._record(db, receipt)
            return receipt


class ReplicaLedger(_Ledger):
    _role = "replica"

    def cursor(self) -> int:
        with self._transaction() as db:
            return self._head(db)[0]

    def apply(self, receipt: Receipt, project: Project) -> bool:
        self._validate(receipt)
        with self._transaction() as db:
            self._check(db, receipt.command)
            if existing := self._existing(db, receipt.command):
                if existing != receipt:
                    raise AuthorityError("divergent_history")
                return False
            sequence, previous = self._head(db)
            if receipt.sequence > sequence + 1:
                raise AuthorityError("sequence_gap")
            if receipt.sequence != sequence + 1 or receipt.previous != previous:
                raise AuthorityError("divergent_history")
            project(db, receipt)
            self._record(db, receipt)
            return True
