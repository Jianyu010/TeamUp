"""Local approval for an interactive receiver. The Client owns every decision."""

import asyncio
import os
import secrets
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime

from ._local import private_file
from ._protocol import is_secret, is_uuid
from ._worker_policy import membership
from .ipc import ClientError


@dataclass(frozen=True)
class Consent:
    requester: str
    membership: str
    scope: str


@dataclass
class Pending:
    task: str
    kind: str
    requester: str
    membership: str
    until: float
    challenge: str | None = None


def _require(condition):
    if not condition:
        raise ClientError("unauthorized", "No eligible worker request for this receiver")


class Approvals:
    def __init__(self, policy, db):
        self.policy = policy
        self.db = db
        self.pending: dict[str, Pending] = {}
        self.proof = secrets.token_urlsafe(32)
        db.execute("""
            CREATE TABLE IF NOT EXISTS worker_consents (
                task TEXT PRIMARY KEY, grant_id TEXT, kind TEXT,
                requester TEXT, membership TEXT, scope TEXT
            )
        """)

    @contextmanager
    def published(self, socket):
        # Client startup already holds the profile lock. Never follow or truncate
        # unrelated files. Rotate a previous process's stale proof on startup.
        path = socket.with_name(socket.name + ".worker-prompts")
        try:
            with os.fdopen(private_file(path), "rb") as previous:
                if not is_secret(previous.read(44).decode("ascii")):
                    raise ValueError("Invalid worker prompt file")
                path.unlink()
        except FileNotFoundError:
            pass
        with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as out:
            published = os.fstat(out.fileno())
            out.write(self.proof)
        try:
            yield
        finally:
            self.pending.clear()
            if path.exists() and os.path.samestat(published, path.lstat()):
                path.unlink(missing_ok=True)

    @staticmethod
    def has_consent(db, task):
        # A journal used only for direct grants has no consent table.
        return bool(db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='worker_consents'"
        ).fetchone() and db.execute(
            "SELECT 1 FROM worker_consents WHERE task=?", (task,)
        ).fetchone())

    def restore(self, task, kind):
        row = self.db.execute("""
            SELECT requester, membership, scope FROM worker_consents
            WHERE task=? AND grant_id=? AND kind=?
        """, (task, self.policy.digest, kind)).fetchone()
        if not row or not (is_uuid(row[2]) if self.policy.on_join else row[2] in ("once", "allow", "repeat")):
            raise ValueError("Missing worker consent")
        return Consent(*row)

    def save(self, task, kind, consent):
        self.db.execute("INSERT INTO worker_consents VALUES (?, ?, ?, ?, ?, ?)", (
            task, self.policy.digest, kind, consent.requester, consent.membership, consent.scope,
        ))

    def remaining(self):
        count, = self.db.execute("SELECT count(*) FROM launches WHERE grant_id=?",
                                 (self.policy.digest,)).fetchone()
        return self.policy.quota - count

    def observe(self, task, kind, roster):
        requester = task["creator_member_id"]
        generation = membership(roster, requester)["membership_id"]
        if self.db.execute("""
            SELECT 1 FROM worker_consents WHERE grant_id=? AND kind=?
            AND requester=? AND membership=? AND scope='allow'
        """, (self.policy.digest, kind, requester, generation)).fetchone():
            return Consent(requester, generation, "repeat")
        now = time.monotonic()
        self.pending = {k: p for k, p in self.pending.items() if p.until > now}
        if self.remaining() > 0 and len(self.pending) < 128:
            key = task["task_id"]
            self.pending.setdefault(key, Pending(key, kind, requester, generation, now + 300))
        return None

    def authenticate(self, identity, session, method, params):
        local = self.policy.controller
        fields = {"room_id", "proof"}
        if self.policy.on_join:
            valid = method in ("worker_share_prompt", "worker_share_answer")
            fields.update({"automatic"} if method == "worker_share_prompt" else {"challenge", "harnesses"})
        else:
            valid = method in ("worker_prompt", "worker_answer") and is_uuid(params.get("task_id"))
            fields.add("task_id")
            if method == "worker_answer":
                fields.update(("challenge", "decision"))
        _require(
            set(params) == fields and valid and params["room_id"] == self.policy.room
            and identity == (local["harness_instance_id"], local["session_key"])
            and session == {"kind": local["harness"], "id": local["session_key"]}
            and is_secret(params["proof"]) and secrets.compare_digest(params["proof"], self.proof)
        )

    async def begin(self, key):
        # A wake can arrive before the next task poll. Never enroll an old
        # task just because a tool named it.
        for _ in range(50):
            if self.db.execute("SELECT 1 FROM worker_consents WHERE task=? AND grant_id=?",
                               (key, self.policy.digest)).fetchone():
                return None
            if item := self.pending.get(key):
                _require(item.challenge is None and item.until > time.monotonic() and self.remaining() > 0)
                item.challenge = secrets.token_urlsafe(32)
                item.until = min(item.until, time.monotonic() + 120)
                return item
            await asyncio.sleep(0.1)
        raise ClientError("unavailable", "No new worker request available on this Client")

    def consume(self, key, params):
        item = self.pending.get(key)
        _require(item and item.challenge and is_secret(params["challenge"])
                 and secrets.compare_digest(item.challenge, params["challenge"]))
        del self.pending[key]
        _require(item.until > time.monotonic() and params["decision"] in ("deny", "once", "allow"))
        return item

    def describe(self, item, task, roster):
        owner = membership(roster, item.requester)["owner_username"]
        _require(isinstance(owner, str) and owner and item.until > time.monotonic())
        policy = self.policy
        expires = datetime.fromtimestamp(policy.expires, UTC).isoformat(timespec="seconds")
        return {
            "challenge": item.challenge, "requester": item.requester, "account": owner,
            "room": policy.room, "number": task["task_number"], "kind": item.kind,
            "workspace": str(policy.workspace), "remaining": self.remaining(), "expires": expires,
            "max_followups": policy.max_followups, "invite": policy.invite,
            "title": task["title"][len(policy.prefix(item.kind)):], "goal": task["description"],
        }
