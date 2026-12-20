"""Fold authenticated complete history snapshots. No network, polling or provider credentials."""

import json
import re
from dataclasses import asdict, dataclass, field
from hashlib import sha256
from pathlib import Path
from time import monotonic
from typing import Literal
from uuid import NAMESPACE_URL, uuid5

from teamup_core import CollaborationError, FoldProjection, envelope

from ._authority_rooms import command_parameters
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
    activity: dict[str, int] = field(default_factory=dict)
    incomplete: list[str] = field(default_factory=list)
    revoking: list[str] = field(default_factory=list)
    admissions: dict[str, str] = field(default_factory=dict)
    holds: dict[str, int] = field(default_factory=dict)
    history_through_us: int = 0
    unsettled_since: int | None = None

    def diverge(self, reason):
        self.status = "diverged"
        self.notice = self.notice or reason


def _pack(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _digest(value):
    return sha256(_pack(value).encode()).hexdigest()


def _parameters(kind, room, args):
    if kind in ("create_share", "redeem_share", "revoke_share"):
        return args  # Exact schemas are already enforced by the codec.
    try:
        return command_parameters(kind, room, args, secure_private=True)
    except (TypeError, ValueError, OverflowError):
        raise ClientError("invalid_request", "Invalid room request") from None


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
                    "CREATE TABLE fold_pending(member TEXT PRIMARY KEY, wire TEXT)"
                )
                db.execute("""CREATE TABLE fold_outbox(
                    member TEXT, op TEXT, recipients TEXT, delivered INTEGER DEFAULT 0,
                    PRIMARY KEY(member,op))""")
            self._load(db)

    def member_id(self, account, member_key):
        return str(uuid5(NAMESPACE_URL, _pack([*self._scope[:2], account, member_key])))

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
            return {**asdict(state), "roster": projection.roster()}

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

    def prepare(self, operation, *, readers, snapshot_us, read_version=None):
        """Reserve before posting. Only a new reservation returns wire text for delivery."""
        wire = envelope.encode(operation)
        member = self.member_id(self._reader, operation["member_key"])
        with write_transaction(self._path) as db:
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
            db.execute("INSERT INTO fold_pending VALUES(?,?)", (member, wire))
            return {"wire": wire, "error": "outcome_unknown"}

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
        gap=False,
        expected_cursor=None,
    ):
        """Consume a complete prefix through a known backend time.

        The ACL read has its own timestamp. History fetched before that
        instant cannot settle an unknown reader. A gapped fetch supplies
        only the contiguous part.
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
            state.history_through_us = history_through_us
            # Backend timestamps may regress even though positions never do.
            suffix_min = [row.micros for row in rows]
            for i in reversed(range(len(rows) - 1)):
                suffix_min[i] = min(suffix_min[i], suffix_min[i + 1])
            prefix = ""
            for index, row in enumerate(rows):
                if index and rows[index - 1].position >= row.position:
                    gap = True
                    break
                digest = _digest(asdict(row))
                prefix = _digest([prefix, digest])
                if index < old:
                    if digest != prior[index]:
                        state.diverge(row.sender if row.edited else "history_lost")
                        break
                    continue
                if (
                    row.edited
                    and not row.thread
                    and (state.room or row.text.startswith("teamup-op v"))
                ):
                    state.diverge(row.sender or "edited")
                    break
                observed[prefix] = self._first.get(prefix, now)
                if (
                    index != state.cursor
                    or prefix not in self._first
                    or now - observed[prefix] < self._settle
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
                db.execute("INSERT INTO fold_rows VALUES(?,?)", (index, digest))
                state.cursor += 1
            if not gap and len(rows) < old:
                state.diverge("history_lost")
            if gap and state.status == "ready":
                state.status = "catching_up"
            state.unsettled_since = (
                suffix_min[state.cursor] if state.cursor < len(rows) else None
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
        db.execute(
            "DELETE FROM fold_pending WHERE member=? AND wire=?", (member, row.text)
        )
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
