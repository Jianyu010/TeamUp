"""One operator turn for #483. Never run as part of general live pytest."""

import asyncio
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from teamup_client import chat

from tests._env import minimal_env
from tests.client.shared.src.teamup_client.slack_sessions import check_sessions
from tests.live._live_support import (
    CREDENTIAL_VARIABLES,
    REDACTOR,
    Pacer,
    Recorder,
    configuration,
    instrumented,
    provider_call_counts,
    redacted_logging,
)

SCOPES = {"chat:write", "channels:history", "groups:history"}


class TurnRecorder(Recorder):
    def observe_http(self, method, url, kwargs, response):
        observation = super().observe_http(method, url, kwargs, response)
        self.guard()
        if observation["api_method"] == "auth.test":
            scopes = response.headers.get("x-oauth-scopes", "")
            if not SCOPES.issubset(s.strip() for s in scopes.split(",")):
                raise ValueError("scope check failed")
        return observation

    def evidence(self):
        return {
            **provider_call_counts(self),
            "pages": [
                [o["requested_limit"], o["rows"], o["continues"]]
                for o in self.observations
                if o["kind"] == "history"
            ],
            "limited": self.stop is not None,
            "first_limit": self.observations[-1]["kind"] if self.stop else None,
            "http_429": any(o["status"] == 429 for o in self.observations),
        }


def fingerprint(run, config, author):
    # Never hash or transmit a credential. Bind the roster to this channel and run.
    data = [run, config.workspace, config.room, author]
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()[:16]


def verify(rows, run, config, roster):
    expected = {f"{run}-{i}": (fp, f"slot{i}") for i, fp in enumerate(roster, 1)}
    expected[f"{run}-spoof"] = (roster[0], "slot2")
    for _, _, author, label, target, text in rows:
        if target != "*" or expected.pop(text, None) != (
            fingerprint(run, config, author),
            label,
        ):
            return False
    return not expected


async def turn(phase, run, slot, root, recorder):
    config = configuration()
    roster = os.environ.get("TEAMUP_LIVE_ROSTER", "").split(",")
    if phase != "check" and not (
        2 <= len(roster) <= 90
        and slot <= len(roster)
        and len(set(roster)) == len(roster)
        and all(re.fullmatch("[a-f0-9]{16}", fp) for fp in roster)
    ):
        raise ValueError("invalid roster")
    recorder.room = config.room
    with instrumented(recorder):
        async with chat.open_chat() as mail:
            author = await mail.synchronize()
            fp = fingerprint(run, config, author)
            if phase == "check":
                if mail.timeline():
                    raise ValueError("channel already used")
                return {"fingerprint": fp}
            if fp != roster[slot - 1]:
                raise ValueError("unexpected profile")
            if phase == "send":
                marker = f"{run}-{slot}"
                await mail.post(config.agent, "*", marker, marker)
                if slot == 1:
                    marker = f"{run}-spoof"
                    await mail.post("slot2", "*", marker, marker)
                return {"sent": recorder.count("send")}
            if not verify(mail.timeline(limit=100), run, config, roster):
                raise ValueError("marker mismatch")
            if slot == 1 and not await check_sessions(mail, root, run):
                raise ValueError("session mismatch")
            return {
                "other_bots": len(roster) - 1,
                "spoof_author": "slot1",
                "routing": "separate" if slot == 1 else "not tested",
            }


def main(args):
    recorder = TurnRecorder(Pacer())
    report = {"state": "STOP"}
    try:
        phase, run, number = args
        if not (
            os.getenv("TEAMUP_LIVE") == "1"
            and phase in ("check", "send", "verify")
            and re.fullmatch("[a-f0-9]{12}", run)
            and re.fullmatch("[1-9][0-9]?", number)
            and int(number) <= 90
            and not any(os.getenv(k) for k in CREDENTIAL_VARIABLES[1:])
        ):
            raise ValueError("wrong invocation")
        fields = {
            k: os.environ[k]
            for k in (
                "TEAMUP_CHAT_WORKSPACE",
                "TEAMUP_CHAT_ROOM",
                "TEAMUP_CHAT_CREDENTIAL",
            )
        }
        if not (
            re.fullmatch("T[A-Z0-9]+", fields["TEAMUP_CHAT_WORKSPACE"])
            and re.fullmatch("[CG][A-Z0-9]+", fields["TEAMUP_CHAT_ROOM"])
            and fields["TEAMUP_CHAT_CREDENTIAL"].startswith("xoxb-")
        ):
            raise ValueError("wrong profile")
        fields.update(
            TEAMUP_CHAT_PROVIDER="slack",
            TEAMUP_CHAT_AGENT=f"slot{number}",
            TEAMUP_LIVE_ROSTER=os.getenv("TEAMUP_LIVE_ROSTER", ""),
        )
        report.update(phase=phase, slot=int(number), custody="local environment")
        with (
            tempfile.TemporaryDirectory() as home,
            patch.dict(os.environ, minimal_env(fields, home=home), clear=True),
            redacted_logging(),
        ):
            result = asyncio.run(turn(phase, run, int(number), Path(home), recorder))
        report.update(result, state="OK")
    except (Exception, KeyboardInterrupt):  # noqa: BLE001 - never disclose failure data
        # A provider exception, interrupt or setup failure must never emit its text.
        report["state"] = "STOP"
    finally:
        REDACTOR.clear()
    print(json.dumps({**report, **recorder.evidence()}))
    return int(report["state"] != "OK")


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
