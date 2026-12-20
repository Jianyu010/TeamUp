"""Fold authenticated complete history snapshots. No network, polling or provider credentials."""

import json
import re
from contextlib import nullcontext
from dataclasses import asdict, dataclass, field
from hashlib import sha256
from pathlib import Path
from time import monotonic
from typing import Literal
from uuid import NAMESPACE_URL, uuid4, uuid5

from teamup_core import CollaborationError, FoldProjection, envelope

from ._authority_rooms import command_parameters
from ._room_commands import (
    RETRY_KEYS,
    Membership,
    _intent_parameters,
    capture_context,
    captures,
    intent_targets,
)
from .authority import write_transaction
from .ipc import ClientError, refusal_reason


@dataclass(frozen=True)
class Row:
    """Sender and membership events come exclusively from the history adapter."""

    position: int
    micros: int
    sender: str | None
    text: str = ""
    edited: bool = False
    thread: bool = False
    membership: Literal["join", "leave", "kick"] | None = None


@dataclass
class _State:
    room: str | None = None
    private: bool = False
    status: str = "ready"
    notice: str | None = None
    clock: int = 0
    cursor: int = 0
    reads: dict[str, list] = field(default_factory=dict)
    activity: dict[str, int] = field(default_factory=dict)
    incomplete: list[str] = field(default_factory=list)
    revoking: list[str] = field(default_factory=list)
    admissions: dict[str, str] = field(default_factory=dict)
    holds: dict[str, int] = field(default_factory=dict)
    history_through_us: int = 0
    unsettled_since: int | None = None
    anchor_position: int | None = None
    anchor_chain: str = ""

    def diverge(self, reason):
        self.status = "diverged"
        self.notice = self.notice or reason


def _pack(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _digest(value):
    return sha256(_pack(value).encode()).hexdigest()


def provider_member_id(provider, tenant, account, member_key):
    return str(uuid5(NAMESPACE_URL, _pack([provider, tenant, account, member_key])))


def _parameters(kind, room, args):
    if kind in ("create_share", "redeem_share", "revoke_share"):
        return args  # Exact schemas are already enforced by the codec.
    try:
        return command_parameters(kind, room, args, secure_private=True)
    except (TypeError, ValueError, OverflowError):
        raise ClientError("invalid_request", "Invalid room request") from None


def _matches(kind, fields, old_kind, args):
    caller = intent_targets(kind, fields)
    captured = captures(kind)
    original = {k: v for k, v in args.items() if k in caller or k not in captured}
    return old_kind == kind and _pack(original) == _pack(caller)


def _keyed_id(db, scope, member, prior):
    # Skip only previously observed rejections. A retry bound to a pending
    # operation must report its rejection instead of starting another attempt.
    index = 0
    while True:
        op_id = str(uuid5(NAMESPACE_URL, _pack([*scope, index])))
        hit = db.execute(
            "SELECT result FROM fold_receipts WHERE member=? AND op=?", (member, op_id)
        ).fetchone()
        if not hit or op_id == prior or "error" not in json.loads(hit[0]):
            return op_id
        index += 1


class Fold:
    """One reader's durable replica. Adapters supply ordered prefix snapshots and fresh ACLs."""

    def __init__(
        self,
        profile: Path,
        provider,
        tenant,
        room,
        reader,
        *,
        verified_order,
        immutable,
        settle,
        timer=monotonic,
    ):
        if verified_order is not True or immutable is not True:
            raise ClientError(
                "unsupported_capability", "Requires ordered immutable history"
            )
        if not all((provider, tenant, room, reader)) or settle < 0:
            raise ValueError("Invalid fold scope")
        self._scope = (provider, tenant, room)
        self._reader = reader
        self._path = profile / (_digest([*self._scope, reader]) + ".fold")
        self._timer = timer
        self._settle = settle
        self._attempts: dict[str, tuple[str, int, float]] = {}
        self._first: dict[str, float] = {}
        with write_transaction(self._path) as db:
            fresh = not db.execute("SELECT 1 FROM sqlite_master").fetchone()
            FoldProjection(db, self._scope)
            if fresh:
                db.execute("""CREATE TABLE fold_state(
                    id INTEGER PRIMARY KEY CHECK(id=1), reader TEXT, cursor INTEGER, state TEXT)""")
                db.execute(
                    "INSERT INTO fold_state VALUES(1,?,0,?)",
                    (reader, _pack(asdict(_State()))),
                )
                db.execute(
                    "CREATE TABLE fold_rows(idx INTEGER PRIMARY KEY, digest TEXT)"
                )
                db.execute("""CREATE TABLE fold_receipts(
                    member TEXT, op TEXT, payload BLOB, result TEXT,
                    PRIMARY KEY(member,op))""")
                db.execute(
                    "CREATE TABLE fold_pending(member TEXT PRIMARY KEY, op TEXT, wire TEXT, attempts INTEGER)"
                )
                db.execute("""CREATE TABLE fold_outbox(
                    member TEXT, op TEXT, recipients TEXT, delivered INTEGER DEFAULT 0,
                    PRIMARY KEY(member,op))""")
            self._load(db)
            if [r[1] for r in db.execute("PRAGMA table_info(fold_pending)")] != [
                "member",
                "op",
                "wire",
                "attempts",
            ]:
                raise ValueError("Incompatible fold reservation schema")

    def member_id(self, account, member_key):
        return provider_member_id(*self._scope[:2], account, member_key)

    def anchor(self):
        """The backend position of the last applied row."""
        with write_transaction(self._path) as db:
            state = self._load(db)
            if state.cursor == 0 or state.anchor_position is None:
                return None
            return state.anchor_position

    def _load(self, db):
        row = db.execute("SELECT reader,cursor,state FROM fold_state").fetchone()
        if not row or row[0] != self._reader:
            raise ValueError("Incompatible fold reader")
        state = _State(**json.loads(row[2]))
        if row[1] != state.cursor:
            raise ValueError("Broken fold cursor")
        return state

    @staticmethod
    def _save(db, state, expected):
        changed = db.execute(
            "UPDATE fold_state SET cursor=?,state=? WHERE id=1 AND cursor=?",
            (state.cursor, _pack(asdict(state)), expected),
        )
        if changed.rowcount != 1:
            raise ClientError("catching_up", "Reread fold cursor")

    @staticmethod
    def _check_cutoffs(state, roster, earliest):
        # Do this before applying later rows: an admission after S cannot
        # explain why an account could already read at S.
        for account, cutoff in list(state.holds.items()):
            if state.history_through_us < cutoff or (
                earliest is not None and earliest <= cutoff
            ):
                continue
            if account not in roster and account not in state.revoking:
                state.diverge("unknown_reader")
                state.notice = "unknown_reader"
            del state.holds[account]

    def _acl(self, state, projection, readers, snapshot_us):
        if type(snapshot_us) is not int:
            raise ValueError("Expected ACL snapshot time")
        if not state.private:
            return None
        roster = set(projection.roster().values())
        for unknown in set(readers) - roster - set(state.revoking):
            state.holds.setdefault(unknown, snapshot_us)
        if state.status != "catching_up":
            self._check_cutoffs(state, roster, state.unsettled_since)
        if state.notice == "unknown_reader":
            return "forbidden"
        if state.holds:
            return "catching_up"
        if (
            self._reader not in readers
            or self._reader not in roster
            or self._reader in state.admissions
        ):
            return "forbidden"
        return None

    def _access(self, db, readers, snapshot_us):
        state = self._load(db)
        projection = FoldProjection(db, self._scope)
        return state, self._acl(state, projection, readers, snapshot_us), projection

    def read(self, *, readers, snapshot_us):
        with write_transaction(self._path) as db:
            state, denied, projection = self._access(db, readers, snapshot_us)
            self._save(db, state, state.cursor)
            if denied or state.status == "unsupported_version":
                return {"status": denied or state.status, "notice": state.notice}
            view = asdict(state)
            view.pop("reads")  # The issuer's local board read is never replicated.
            return {**view, "roster": projection.roster()}

    @staticmethod
    def _receipt(db, member, operation):
        row = db.execute(
            "SELECT payload,result FROM fold_receipts WHERE member=? AND op=?",
            (member, operation["op_id"]),
        ).fetchone()
        if row is None:
            return None
        if row[0] != envelope.canonical_payload(operation):
            return {"error": "idempotency_conflict"}
        return json.loads(row[1])

    @staticmethod
    def pinned(profile, provider, tenant, channel, reader):
        path = profile / (_digest([provider, tenant, channel, reader]) + ".fold")
        if not path.exists():
            return False
        with write_transaction(path) as db:
            row = db.execute(
                "SELECT state FROM fold_state WHERE reader=?", (reader,)
            ).fetchone()
            if not row:
                raise ValueError("Incompatible fold reader")
            state = _State(**json.loads(row[0]))
            return bool(
                state.room
                or state.status != "ready"
                or db.execute("SELECT 1 FROM fold_pending LIMIT 1").fetchone()
            )

    def unsettled(self):
        with write_transaction(self._path) as db:
            return self._load(db).unsettled_since is not None

    def pins_mode(self):
        return self.pinned(self._path.parent, *self._scope, self._reader)

    def public_state(self, key=None, *, read_board=False):
        with write_transaction(self._path) as db:
            state = self._load(db)
            if state.private:
                raise ClientError("private_transport_unavailable", "Private room")
            if state.status == "unsupported_version":
                raise ClientError(state.status, "Unsupported room")
            if not state.room or not read_board:
                return state.room
            member = self.member_id(self._reader, key)
            try:
                context = FoldProjection(db, self._scope).command_context(
                    state.room, member
                )
            except CollaborationError as exc:
                raise ClientError(exc.code, "Board unavailable") from None
            if "board" not in context:
                raise ClientError("not_found", "No board access")
            state.reads[member] = [
                context["membership_id"],
                context["current_board_version"],
            ]
            self._save(db, state, state.cursor)
            return {"room_id": state.room, **context["board"]}

    def view_board(self, key, *, local=False):
        """Use the applied prefix for workspace metadata and confirmed publishes."""
        with write_transaction(self._path) as db:
            state = self._load(db)
            if state.private:
                raise ClientError("private_transport_unavailable", "Private room")
            if state.status != "ready":
                raise ClientError(state.status, "Room unavailable")
            if not state.room:
                raise ClientError("not_found", "No room")
            member = self.member_id(self._reader, key)
            if member in state.incomplete or state.revoking:
                raise ClientError("unavailable", "Membership unavailable")
            if not local and state.unsettled_since is not None:
                raise ClientError("catching_up", "Board not settled")
            try:
                return FoldProjection(db, self._scope).view_board(state.room, member)
            except CollaborationError as exc:
                raise ClientError(exc.code, "Board unavailable") from None

    def public_membership(self, key):
        """List a session from the same projection used by command dispatch."""
        with write_transaction(self._path) as db:
            state = self._load(db)
            if state.private or state.status != "ready":
                raise ClientError("unavailable", "Not an available public room")
            member = self.member_id(self._reader, key)
            return state.room, member in FoldProjection(db, self._scope).roster()

    def pending_attempt(self, key):
        # Observe before the walk. It might finalize an unkeyed retry.
        member = self.member_id(self._reader, key)
        with write_transaction(self._path) as db:
            row = db.execute(
                "SELECT op,attempts FROM fold_pending WHERE member=?", (member,)
            ).fetchone()
            return row

    def release_first(self, key, op_id):
        with write_transaction(self._path) as db:
            db.execute(
                "DELETE FROM fold_pending WHERE member=? AND op=? AND attempts=1",
                (self.member_id(self._reader, key), op_id),
            )

    def _dispatch(self, db, member, operation, wire, attempts):
        op_id = operation["op_id"]
        db.execute(
            "INSERT OR REPLACE INTO fold_pending VALUES(?,?,?,?)",
            (member, op_id, wire, attempts + 1),
        )
        self._attempts[member] = (op_id, attempts + 1, float("inf"))
        return {
            "wire": wire,
            "op_id": op_id,
            "attempt": attempts + 1,
            "error": "outcome_unknown",
        }

    def attempt_ended(self, key, op_id, attempt):
        member = self.member_id(self._reader, key)
        if self._attempts.get(member) == (op_id, attempt, float("inf")):
            self._attempts[member] = (op_id, attempt, self._timer())

    def reserve(self, key, kind, supplied, *, prior, started, rows):
        """Bind one IPC intent after a complete walk. Only dispatch returned wire."""
        fields = _intent_parameters(kind, supplied)
        retry = (
            fields.pop("client_request_id", None)
            if kind in ("join_room", "leave_room")
            else fields.get(RETRY_KEYS.get(kind))
        )
        member = self.member_id(self._reader, key)
        op_id = prior[0] if prior else None

        with write_transaction(self._path) as db:
            state = self._load(db)
            if state.private:
                return {"error": "private_transport_unavailable"}
            if state.status != "ready":
                return {"error": state.status}
            if retry is not None:
                op_id = _keyed_id(
                    db, (*self._scope, self._reader, key, kind, retry), member, op_id
                )
            if op_id:
                hit = db.execute(
                    "SELECT payload,result FROM fold_receipts WHERE member=? AND op=?",
                    (member, op_id),
                ).fetchone()
                if hit:
                    old_kind, args, _ = json.loads(hit[0])
                    if _matches(kind, fields, old_kind, args):
                        return json.loads(hit[1])
                    if retry is not None:
                        return {"error": "idempotency_conflict"}
                    op_id = None  # A different unkeyed intent may now proceed.
            if member in state.incomplete or state.revoking:
                return {"error": "revoking" if state.revoking else "incomplete"}
            pending = db.execute(
                "SELECT op,wire,attempts FROM fold_pending WHERE member=?", (member,)
            ).fetchone()
            if pending:
                old_id, wire, count = pending
                old = envelope.decode(wire)
                if retry is not None and old_id != op_id:
                    return {"error": "pending"}
                if not _matches(kind, fields, old["kind"], old["args"]):
                    return {
                        "error": "pending" if retry is None else "idempotency_conflict"
                    }
                op_id = old_id
            # An observed, unsettled original can still become the winning row
            # after disk loss. Never race it with a second dispatch.
            if op_id and any(
                row.sender == self._reader
                and not row.thread
                and (seen := envelope.decode(row.text))
                and seen["op_id"] == op_id
                and seen["member_key"] == key
                for row in rows
            ):
                return {"error": "outcome_unknown"}
            if pending:
                last = self._attempts.get(member)
                if not last or last[:2] != (old_id, count):
                    self._attempts[member] = (old_id, count, self._timer())
                    return {"error": "outcome_unknown"}
                if prior != (old_id, count) or started < last[2] + self._settle:
                    return {"error": "outcome_unknown"}
                return self._dispatch(db, member, old, wire, count)
            if (kind == "create_room") != (state.room is None):
                return {"error": "conflict" if state.room else "incomplete"}
            if kind == "create_room" and state.unsettled_since is not None:
                return {"error": "catching_up"}
            context = (
                FoldProjection(db, self._scope).command_context(state.room, member)
                if state.room
                else {}
            )
            membership = Membership(
                context.get("membership_id"), context.get("membership_revision", 0)
            )
            args = capture_context(kind, fields, membership, context)
            read = state.reads.get(member)
            read_version = (
                read[1] if read and read[0] == membership.identifier else None
            )
            prev = db.execute(
                "SELECT op FROM fold_receipts WHERE member=? ORDER BY rowid DESC LIMIT 1",
                (member,),
            ).fetchone()
            operation = {
                "member_key": key,
                "op_id": op_id if retry is not None else str(uuid4()),
                "kind": kind,
                "args": args,
                "prev": prev[0] if prev else None,
            }
            try:
                return self._prepare(
                    operation,
                    readers=(),
                    snapshot_us=0,
                    read_version=read_version,
                    transaction=db,
                )
            except envelope.EnvelopeError as exc:
                return {"error": exc.code}

    def outcome(self, key, op_id, kind, supplied):
        with write_transaction(self._path) as db:
            if self._load(db).private:
                return {"error": "private_transport_unavailable"}
            row = db.execute(
                "SELECT payload,result FROM fold_receipts WHERE member=? AND op=?",
                (self.member_id(self._reader, key), op_id),
            ).fetchone()
            if not row:
                return {"error": "outcome_unknown"}
            old_kind, args, _ = json.loads(row[0])
            fields = _intent_parameters(kind, supplied)
            fields.pop("client_request_id", None)
            if not _matches(kind, fields, old_kind, args):
                return {"error": "idempotency_conflict"}
            return json.loads(row[1])

    def _prepare(
        self, operation, *, readers, snapshot_us, read_version=None, transaction=None
    ):
        """Reserve before posting. Only a new reservation returns wire text for delivery."""
        wire = envelope.encode(operation)
        member = self.member_id(self._reader, operation["member_key"])
        with (
            nullcontext(transaction)
            if transaction is not None
            else write_transaction(self._path)
        ) as db:
            state, denied, _ = self._access(db, readers, snapshot_us)
            self._save(db, state, state.cursor)
            if denied or state.status == "unsupported_version":
                return {"error": denied or state.status}
            receipt = self._receipt(db, member, operation)
            if receipt is not None:
                return receipt
            if state.status != "ready":
                return {"error": state.status}
            if member in state.incomplete:
                return {"error": "incomplete"}
            if state.revoking:
                return {"error": "revoking"}
            pending = db.execute(
                "SELECT wire FROM fold_pending WHERE member=?", (member,)
            ).fetchone()
            if pending:
                if pending[0] == wire:
                    return {"error": "outcome_unknown"}
                previous = envelope.decode(pending[0])
                if previous and previous["op_id"] == operation["op_id"]:
                    return {"error": "idempotency_conflict"}
                return {"error": "pending"}
            kind, args = operation["kind"], operation["args"]
            if (kind == "create_room") != (state.room is None):
                return {"error": "conflict" if state.room else "incomplete"}
            if (
                kind == "create_room"
                and args.get("visibility") == "private"
                and set(readers) != {self._reader}
            ):
                return {"error": "forbidden"}
            try:
                _parameters(kind, state.room, args)
            except ClientError as exc:
                return {"error": exc.code}
            if kind == "acknowledge_board" and args["version"] != read_version:
                return {"error": "board_read_required"}
            return self._dispatch(db, member, operation, wire, 0)

    def outbox(self, *, readers, snapshot_us, delivered=None):
        with write_transaction(self._path) as db:
            state, denied, _ = self._access(db, readers, snapshot_us)
            self._save(db, state, state.cursor)
            if denied or state.status != "ready" or state.revoking:
                return []
            if delivered is not None:
                db.execute(
                    "UPDATE fold_outbox SET delivered=1 WHERE member=? AND op=?",
                    delivered,
                )
            return [
                (m, op, json.loads(targets))
                for m, op, targets in db.execute(
                    "SELECT member,op,recipients FROM fold_outbox WHERE delivered=0 ORDER BY rowid"
                )
            ]

    def refresh(
        self,
        rows: list[Row],
        *,
        readers,
        snapshot_us: int,
        history_through_us: int,
        started: float,
        gap=False,
        expected_cursor=None,
        full=True,
    ):
        """Consume a full prefix or a bounded anchor-to-head range.

        A bounded range returns ``full_walk`` when the anchor is missing, a
        held digest differs, or the range is short or gapped; the caller then
        repeats the read from genesis. Only a full walk may diverge on a
        mismatch below the cursor.
        """
        now = self._timer()
        observed: dict[str, float] = {}
        with write_transaction(self._path) as db:
            state = self._load(db)
            old = state.cursor
            if expected_cursor is not None and expected_cursor != old:
                return "reread"
            if state.status in ("unsupported_version", "diverged"):
                return state.status
            if state.status == "catching_up":
                state.status = "ready"
            projection = FoldProjection(db, self._scope)
            prior = [
                r[0] for r in db.execute("SELECT digest FROM fold_rows ORDER BY idx")
            ]
            if len(prior) != old:
                raise ValueError("Broken fold prefix")
            if type(history_through_us) is not int:
                raise ValueError("Expected history coverage time")

            base = 0
            if not full:
                if old and (state.anchor_position is None or not state.anchor_chain):
                    return "full_walk"
                anchor_at = next(
                    (
                        i
                        for i, row in enumerate(rows)
                        if row.position == state.anchor_position
                    ),
                    None,
                )
                if anchor_at is None:
                    return "full_walk"
                base = old - 1 - anchor_at
                if base < 0 or len(rows) <= anchor_at:
                    return "full_walk"
                for i in range(1, len(rows)):
                    if rows[i - 1].position >= rows[i].position:
                        return "full_walk"

            state.history_through_us = history_through_us
            # Backend timestamps may regress even though positions never do.
            suffix_min = [row.micros for row in rows]
            for i in reversed(range(len(rows) - 1)):
                suffix_min[i] = min(suffix_min[i], suffix_min[i + 1])
            stored_chain = state.anchor_chain
            chain = state.anchor_chain if not full else ""
            for index, row in enumerate(rows):
                if index and rows[index - 1].position >= row.position:
                    gap = True
                    break
                digest = _digest(asdict(row))
                absolute = base + index
                if full:
                    chain = _digest([chain, digest])
                if absolute < old:
                    if digest != prior[absolute]:
                        if full:
                            state.diverge(row.sender if row.edited else "history_lost")
                        else:
                            return "full_walk"
                        break
                    if full and absolute == old - 1:
                        if stored_chain and chain != stored_chain:
                            state.diverge(
                                row.sender if row.edited else "history_lost"
                            )
                            break
                        state.anchor_position = row.position
                        state.anchor_chain = chain
                    continue
                if not full:
                    chain = _digest([chain, digest])
                if (
                    row.edited
                    and not row.thread
                    and (state.room or row.text.startswith("teamup-op v"))
                ):
                    state.diverge(row.sender or "edited")
                    break
                observed[chain] = self._first.get(chain, now)
                if (
                    absolute != state.cursor
                    or chain not in self._first
                    or started - observed[chain] < self._settle
                ):
                    continue
                if state.holds and not gap:
                    self._check_cutoffs(
                        state, set(projection.roster().values()), suffix_min[index]
                    )
                    if state.status == "diverged":
                        break
                self._apply(db, projection, state, row)
                if state.status in ("unsupported_version", "incomplete"):
                    break
                db.execute("INSERT INTO fold_rows VALUES(?,?)", (absolute, digest))
                state.cursor += 1
                state.anchor_position = row.position
                state.anchor_chain = chain
            if full and not gap and len(rows) < old:
                state.diverge("history_lost")
            if gap and state.status == "ready":
                state.status = "catching_up"
            position = state.cursor - base
            state.unsettled_since = (
                suffix_min[position] if 0 <= position < len(rows) else None
            )
            self._acl(state, projection, readers, snapshot_us)
            self._save(db, state, old)
        self._first = observed
        return state.status

    def _apply(self, db, projection, state, row):
        if row.thread or not row.sender:
            return
        account = row.sender
        if row.membership:
            if row.membership == "join":
                state.admissions.pop(account, None)
            elif account in state.revoking:
                state.revoking.remove(account)
            return
        if state.room is None:
            pin = re.match(r"teamup-op v([0-9]+) ", row.text)
            if pin and pin[1] != "1":
                state.status = "unsupported_version"
                return
        operation = envelope.decode(row.text)
        if operation is None:
            return
        kind = operation["kind"]
        if not state.room and kind != "create_room":
            state.status = "incomplete"
            return
        member = self.member_id(account, operation["member_key"])
        op_id = operation["op_id"]
        if (
            self._receipt(db, member, operation) is not None
            or member in state.incomplete
        ):
            return
        prev = operation["prev"]
        if (
            prev
            and not db.execute(
                "SELECT 1 FROM fold_receipts WHERE member=? AND op=?", (member, prev)
            ).fetchone()
        ):
            state.incomplete.append(member)
            return
        state.clock = max(state.clock, row.micros)
        state.activity[member] = state.clock
        try:
            result, recipients = self._execute(
                projection, state, account, member, operation
            )
        except (CollaborationError, ClientError) as exc:
            receipt = {"error": exc.code}
            reason = refusal_reason(getattr(exc, "reason", None))
            if reason is not None:
                receipt["reason"] = reason
        else:
            receipt = {"result": result}
            if recipients:
                db.execute(
                    "INSERT INTO fold_outbox(member,op,recipients) VALUES(?,?,?)",
                    (member, op_id, _pack(recipients)),
                )
        db.execute(
            "INSERT INTO fold_receipts VALUES(?,?,?,?)",
            (member, op_id, envelope.canonical_payload(operation), _pack(receipt)),
        )
        db.execute("DELETE FROM fold_pending WHERE member=? AND op=?", (member, op_id))
        if not state.room:
            state.status = "incomplete"

    def _execute(self, projection, state, account, member, operation):
        kind, args = operation["kind"], operation["args"]
        if state.room and kind == "create_room":
            raise CollaborationError("conflict")
        if account in state.admissions:
            raise CollaborationError("forbidden")
        if state.revoking:
            raise CollaborationError("revoking")
        params = _parameters(kind, state.room, args)
        before = projection.roster()
        claimant = None
        if kind == "redeem_share":
            claimant = self.member_id(
                args["redeemer_account"], args["redeemer_member_key"]
            )
        result, recipients = projection.apply_folded_command(
            member=member,
            account=account,
            op_id=operation["op_id"],
            kind=kind,
            room=state.room,
            parameters=params,
            micros=state.clock,
            activity=state.activity,
            claimant=claimant,
        )
        if kind == "create_room":
            state.room = result["room_id"]
            state.private = params["visibility"] == "private"
        if state.private:
            after = projection.roster()
            for removed in sorted(set(before.values()) - set(after.values())):
                state.revoking.append(removed)
            for owner, target in list(state.admissions.items()):
                if target not in after:
                    del state.admissions[owner]
            if claimant and args["redeemer_account"] not in before.values():
                state.admissions[args["redeemer_account"]] = claimant
        return result, recipients
