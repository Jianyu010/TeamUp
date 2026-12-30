"""Receiver-owned sharing. A Server offer is discovery, never permission to run."""

import asyncio
import json
import secrets
import time
from datetime import UTC, datetime
from uuid import uuid4

from ._protocol import is_integer, is_secret, is_uuid
from ._worker_approval import Consent
from ._worker_policy import membership
from .ipc import ClientError


def _require(condition):
    if not condition:
        raise ClientError("conflict", "Worker sharing requires the current room leader and both memberships")


class Sharing:
    def __init__(self, approvals, publish):
        self.approvals = approvals
        self.policy = approvals.policy
        self.publish = publish
        self.lock = asyncio.Lock()
        self.scanned = asyncio.Event()
        self.renew = 0.0
        self.prompt = None
        self.publisher = secrets.token_urlsafe(32)
        db = approvals.db
        db.execute("CREATE TABLE IF NOT EXISTS worker_sharing (policy TEXT PRIMARY KEY, choice TEXT)")
        row = db.execute("SELECT choice FROM worker_sharing WHERE policy=?", (self.policy.digest,)).fetchone()
        self.record = json.loads(row[0]) if row else None

    def _save(self, scope, harnesses, offer_id=None):
        choice = {"scope": scope, "harnesses": harnesses, "offer_id": offer_id}
        self.approvals.db.execute("INSERT OR REPLACE INTO worker_sharing VALUES (?, ?)",
                                  (self.policy.digest, json.dumps(choice)))
        self.record = choice
        self.renew = 0.0

    def scope(self, room, roster):
        local = self.policy.controller["member_id"]
        role = room["leadership"]
        leader = (role["leader"] or {}).get("member_id")
        _require(is_uuid(leader) and leader != local and is_integer(role["leadership_epoch"], 1))
        receiver = membership(roster, local)
        peer = membership(roster, leader)
        _require(peer.get("leadership_role") == "leader")
        _require(receiver["acked_board_version"] == room["current_board_version"])
        return {"leader_member_id": leader, "leadership_epoch": role["leadership_epoch"],
                "receiver_membership_id": receiver["membership_id"], "leader_membership_id": peer["membership_id"]}

    def begin(self, scope, roster, automatic):
        _require(type(automatic) is bool)
        if automatic and self.record and self.record["scope"] == scope:
            return {"state": "unchanged"}
        now = time.monotonic()
        _require(not self.prompt or self.prompt[1] <= now)
        leader = membership(roster, scope["leader_member_id"])
        _require(leader.get("owner_username"))
        current = self.record["harnesses"] if self.record and self.record["scope"] == scope else []
        remaining = self.approvals.remaining()
        _require(remaining > 0 or current)
        ticket = secrets.token_urlsafe(32)
        self.prompt = (ticket, now + 120, scope)
        return {"challenge": ticket, "leader": scope["leader_member_id"], "account": leader["owner_username"],
                "room": self.policy.room, "workspace": str(self.policy.workspace), "current": current,
                "harnesses": sorted(self.policy.harnesses) if remaining else [], "remaining": remaining,
                "invite": self.policy.invite, "max_followups": self.policy.max_followups,
                "expires": datetime.fromtimestamp(self.policy.expires, UTC).isoformat(timespec="seconds")}

    async def choose(self, scope, challenge, harnesses):
        _require(self.prompt and is_secret(challenge) and secrets.compare_digest(self.prompt[0], challenge))
        _, deadline, expected = self.prompt
        self.prompt = None
        _require(expected == scope and time.monotonic() < deadline)
        if harnesses is None:
            # Remember a skip locally so another Board acknowledgement won't ask again.
            if not self.record or self.record["scope"] != scope:
                self._save(scope, [])
            return {"state": "unchanged"}
        _require(isinstance(harnesses, list) and all(isinstance(k, str) and k in self.policy.harnesses
                                                    for k in harnesses) and len(harnesses) == len(set(harnesses)))
        _require(not harnesses or self.approvals.remaining() > 0)
        previous = self.record
        # Drop the old permission durably before changing it, including on a failed publish.
        self._save(scope, [])
        if not harnesses:
            if previous and previous["harnesses"] and previous["scope"] == scope:
                await self.publish(previous, 0, 0)
            return {"state": "private"}
        # Publish only after the initial task scan. A fast lead can act on the DM immediately.
        await asyncio.wait_for(self.scanned.wait(), timeout=8)
        selected = sorted(harnesses)
        offer = str(uuid4())
        await self.publish({"scope": scope, "harnesses": selected, "offer_id": offer},
                           self.approvals.remaining(), self._lease())
        self.policy.check()
        self._save(scope, selected, offer)
        self.renew = time.monotonic() + 20
        return {"state": "shared", "harnesses": selected}

    def consent(self):
        if not self.record or not self.record["harnesses"]:
            return None
        scope = self.record["scope"]
        return Consent(scope["leader_member_id"], scope["leader_membership_id"], self.record["offer_id"])

    def validate(self, scope, consent=None):
        _require(self.record and self.record["scope"] == scope and self.record["harnesses"])
        if consent is not None:
            _require(self.consent() == consent)

    def prefix(self, kind):
        return f"[auto:{kind}@{self.record['offer_id']}] "

    async def refresh(self, scope):
        async with self.lock:
            if self.consent() and self.record["scope"] == scope and time.monotonic() >= self.renew:
                await self._refresh()

    def _lease(self):
        self.policy.check()
        lease = min(60, max(0, int(self.policy.expires - time.time())))
        _require(lease > 0)
        return lease

    async def _refresh(self):
        remaining = self.approvals.remaining()
        await self.publish(self.record, remaining, self._lease())
        self.renew = time.monotonic() + 20 if remaining else float("inf")

    async def withdraw(self):
        async with self.lock:
            if self.consent():
                await self.publish(self.record, 0, 0)
