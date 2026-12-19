"""Bounded, volatile routing handles. All transitions run on the Client event loop."""

import secrets
import time
from dataclasses import dataclass

from .ipc import ClientError, invalid_authorization


@dataclass
class _Ticket:
    installation: str
    conversation: str
    tool: str
    digest: str
    call_id: str | None
    expires: float
    consumed: bool = False


class Tickets:
    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._records: dict[str, _Ticket] = {}

    def mint(
        self, harness_instance_id, conversation, tool, payload_digest, tool_call_id=None
    ):
        conversation = conversation.lower()
        now = self._clock()
        self._records = {k: v for k, v in self._records.items() if v.expires > now}
        total = local = 0
        for handle, record in self._records.items():
            if record.installation != harness_instance_id:
                continue
            total += 1
            local += int(record.conversation == conversation)
            if tool_call_id and record.call_id == tool_call_id:
                if (
                    record.consumed
                    or record.conversation != conversation
                    or record.tool != tool
                    or record.digest != payload_digest
                ):
                    raise invalid_authorization()
                return {"ticket": handle}
        if total >= 128 or local >= 16:
            raise ClientError(
                "authorization_capacity_exceeded", "Too many authorizations"
            )
        handle = secrets.token_urlsafe(32)
        self._records[handle] = _Ticket(
            harness_instance_id,
            conversation,
            tool,
            payload_digest,
            tool_call_id,
            now + 30,
        )
        return {"ticket": handle}

    def redeem(self, installation, ticket, tool, payload_digest):
        record = self._records.get(ticket)
        if (
            record is None
            or record.consumed
            or self._clock() >= record.expires
            or record.installation != installation
            or record.tool != tool
            or record.digest != payload_digest
        ):
            raise invalid_authorization()
        record.consumed = True
        return {"conversation": record.conversation}
