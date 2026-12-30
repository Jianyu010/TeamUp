"""The Workspace Console routes of the #951 owner release.

The release lives in local Workspace only (contract at 7b7f604f, builder's note of
2026-12-30): ``GET``/``POST /api/codex-owner-release`` for the setting, and
``POST /api/sessions/release-review`` and ``POST /api/sessions/release-chat`` with the
Console ``session`` and an ``expected_member`` that must match it. A returned
``queue_unknown`` is a decision and answers 409 blocked; no decision before the Console
timeout answers 503. Every route needs the launch credential and the Origin, and the signed-in
owner. A real Console listener serves a recording reader; nothing here starts Codex.
"""

from __future__ import annotations

import asyncio
import sys

import httpx
from teamup_client._console import serve_console
from teamup_client.ipc import ClientError

SESSION = "9" * 64
ROOM = "247629c4-8e54-4d0e-8b25-7a8c43bf85b2"
MEMBER = "93e57f02-b2d7-4145-a968-9f0b60319c71"
OTHER_MEMBER = "a4a4610b-42b2-45d3-9002-c4ee89fe3427"
SCOPE = "a" * 64
TOKEN = "0123456789abcdef" * 4  # the contract's token format: 64 lowercase hexadecimal characters
QUERY = {"session": SESSION, "expected_member": MEMBER}

REVIEW = "/api/sessions/release-review"
RELEASE = "/api/sessions/release-chat"
SETTING = "/api/codex-owner-release"


class Reader:
    """Records the reader calls the handlers await and answers what a test arranges."""

    def __init__(self):
        self.calls: list[tuple] = []
        self.review_answer: dict = {  # Console JSON carries IDs as decimal strings
            "state": "ready", "eligible": True, "queue": "empty",
            "mentions": [{"event_id": "30", "room_id": ROOM, "message_id": "7", "handled": False}],
            "token": TOKEN,
        }
        self.release_answer: dict = {"state": "ready", "released": True}
        self.setting: bool = False
        self.raise_now: Exception | None = None

    def private_operations_disabled(self, *, explicit=False):
        return False

    async def verify_console_account(self, *, include_session_status=False):
        if self.raise_now is not None:
            raise self.raise_now

    async def codex_owner_release(self, enabled=None):
        """The ConsoleReader method behind GET and POST /api/codex-owner-release."""
        self.calls.append(("codex_owner_release", enabled))
        if enabled is not None:
            self.setting = bool(enabled)
        return {"state": "ready", "enabled": self.setting}  # the ConsoleReader's answer

    async def codex_release(self, session_id, expected_member, confirmation=None):
        """The ConsoleReader method behind both session routes: ``confirmation`` is the JSON
        dict for release-chat and None for release-review."""
        self.calls.append(("codex_release", session_id, expected_member, confirmation))
        if self.raise_now is not None:
            raise self.raise_now
        if session_id != SESSION or expected_member != MEMBER:
            return {"state": "member_identity_changed"}  # the reader checks the expected member
        if not self.setting:
            return {"state": "forbidden"}  # the release is disabled for this profile
        return dict(self.review_answer if confirmation is None else self.release_answer)


def serve(reader):
    """A Console on the loopback listener with the recording reader."""
    return serve_console(
        reader, desktop=sys.platform != "win32", remember_scope=SCOPE,
        offline_cache=None, managed_connection=None, finish_update=None,
    )


def connect(endpoint):
    url, _, _ = endpoint.partition("\n")
    base, secret = url.split("/#")
    return base, secret, httpx.AsyncClient(base_url=base, trust_env=False, timeout=10)


async def run(cases):
    """Serve a Console and hand ``cases`` the client, the credential headers and the reader."""
    reader = Reader()
    async with serve(reader) as endpoint:
        base, secret, client = connect(endpoint)
        credentials = {"Authorization": "Bearer " + secret, "Origin": base}
        try:
            await cases(client, credentials, reader)
        finally:
            await client.aclose()


def test_the_setting_is_read_and_set_through_its_route():
    async def cases(client, credentials, reader):
        read = await client.get(SETTING, headers=credentials)
        assert read.status_code == 200 and read.json() == {"state": "ready", "enabled": False}
        assert reader.calls == [("codex_owner_release", None)]
        set_on = await client.post(SETTING, json={"enabled": True}, headers=credentials)
        assert set_on.status_code == 200 and set_on.json() == {"state": "ready", "enabled": True}
        assert reader.calls[-1] == ("codex_owner_release", True)
        refused = await client.post(SETTING, json={"enabled": "yes"}, headers=credentials)
        assert refused.status_code == 400 and reader.calls[-1] == ("codex_owner_release", True)

    asyncio.run(run(cases))


def test_release_review_and_release_chat_reach_the_reader_for_the_session_and_member():
    async def cases(client, credentials, reader):
        reader.setting = True
        review = await client.post(REVIEW, params=QUERY, json={}, headers=credentials)
        assert review.status_code == 200
        assert review.json() == reader.review_answer
        assert reader.calls[-1] == ("codex_release", SESSION, MEMBER, None)
        release = await client.post(
            RELEASE, params=QUERY,
            json={"token": TOKEN, "no_turn_running": True, "responsibility": True},
            headers=credentials,
        )
        assert release.status_code == 200 and release.json() == {"state": "ready", "released": True}
        assert reader.calls[-1] == (
            "codex_release", SESSION, MEMBER,
            {"token": TOKEN, "no_turn_running": True, "responsibility": True},
        )

    asyncio.run(run(cases))


def test_release_routes_refuse_another_member_and_a_missing_expected_member():
    async def cases(client, credentials, reader):
        # A different member: the reader fails closed with member_identity_changed (409).
        for path, body in ((REVIEW, {}), (RELEASE, {"token": TOKEN, "no_turn_running": True, "responsibility": True})):
            answer = await client.post(
                path, params={"session": SESSION, "expected_member": OTHER_MEMBER}, json=body, headers=credentials,
            )
            assert answer.status_code == 409 and answer.json() == {"state": "member_identity_changed"}, path
        # A missing or malformed session or expected member is refused before any reader call.
        for query in ({"session": SESSION}, {"expected_member": MEMBER}, {"session": "x", "expected_member": MEMBER},
                      {"session": SESSION, "expected_member": "not-a-uuid"}):
            for path, body in ((REVIEW, {}), (RELEASE, {"token": TOKEN, "no_turn_running": True, "responsibility": True})):
                answer = await client.post(path, params=query, json=body, headers=credentials)
                assert answer.status_code == 400, (query, path, answer.status_code)
        # Only the two other-member calls reached the reader; nothing was released.
        # Only the two other-member calls reached the reader, each without a release body
        # from the refused review; nothing was released.
        assert [c[:3] for c in reader.calls] == [("codex_release", SESSION, OTHER_MEMBER)] * 2
        assert [c[3] for c in reader.calls] == [None, {"token": TOKEN, "no_turn_running": True, "responsibility": True}]

    asyncio.run(run(cases))


def test_release_chat_needs_both_confirmations():
    async def cases(client, credentials, reader):
        for body in (
            {"token": TOKEN},
            {"token": TOKEN, "no_turn_running": True},
            {"token": TOKEN, "responsibility": True},
            {"token": TOKEN, "no_turn_running": "yes", "responsibility": True},
            {"no_turn_running": True, "responsibility": True},
        ):
            answer = await client.post(RELEASE, params=QUERY, json=body, headers=credentials)
            assert answer.status_code == 400, (body, answer.status_code)
        assert reader.calls == []

    asyncio.run(run(cases))


def test_a_returned_queue_unknown_is_a_409_decision_on_both_routes():
    """The Lab lead's table (04:24 UTC): a queue answer of unknown is a decision."""
    async def cases(client, credentials, reader):
        reader.setting = True
        reader.review_answer = {"state": "blocked", "eligible": False, "queue": "unknown"}
        review = await client.post(REVIEW, params=QUERY, json={}, headers=credentials)
        assert review.status_code == 409
        assert review.json() == {"state": "blocked", "eligible": False, "queue": "unknown"}
        reader.release_answer = {"state": "blocked", "released": False}
        release = await client.post(
            RELEASE, params=QUERY,
            json={"token": TOKEN, "no_turn_running": True, "responsibility": True},
            headers=credentials,
        )
        assert release.status_code == 409 and release.json() == {"state": "blocked", "released": False}

    asyncio.run(run(cases))


def test_no_decision_before_the_console_timeout_is_503():
    async def cases(client, credentials, reader):
        reader.setting = True
        reader.raise_now = TimeoutError("queue inspection took too long")
        review = await client.post(REVIEW, params=QUERY, json={}, headers=credentials)
        assert review.status_code == 503 and review.json().get("state") == "unavailable"
        release = await client.post(
            RELEASE, params=QUERY,
            json={"token": TOKEN, "no_turn_running": True, "responsibility": True},
            headers=credentials,
        )
        assert release.status_code == 503 and release.json().get("state") == "unavailable"

    asyncio.run(run(cases))


def test_every_release_route_needs_the_launch_credential_and_the_origin():
    async def cases(client, credentials, reader):
        base = credentials["Origin"]
        requests = [
            ("GET", SETTING, None, None),
            ("POST", SETTING, None, {"enabled": True}),
            ("POST", REVIEW, QUERY, {}),
            ("POST", RELEASE, QUERY, {"token": TOKEN, "no_turn_running": True, "responsibility": True}),
        ]
        for lacking, headers in (
            ("no Authorization header", {"Origin": base}),
            ("another bearer value", {"Authorization": "Bearer " + "x" * 64, "Origin": base}),
        ):
            for method, path, params, body in requests:
                request = {"params": params, "headers": headers}
                if body is not None:
                    request["json"] = body
                answer = await client.request(method, path, **request)
                assert answer.status_code in (401, 403), (lacking, method, path, answer.status_code)
        # The read contract allows a GET without an Origin; every POST needs the exact Origin.
        read = await client.get(SETTING, headers={"Authorization": credentials["Authorization"]})
        assert read.status_code == 200
        for method, path, params, body in requests[1:]:
            request = {"params": params, "headers": {"Authorization": credentials["Authorization"]}}
            if body is not None:
                request["json"] = body
            answer = await client.request(method, path, **request)
            assert answer.status_code in (401, 403), ("no Origin", method, path, answer.status_code)
        assert reader.calls == [("codex_owner_release", None)]

    asyncio.run(run(cases))


def test_the_release_routes_do_not_exist_as_get():
    async def cases(client, credentials, reader):
        for path in (REVIEW, RELEASE):
            answer = await client.get(path, params=QUERY, headers=credentials)
            assert answer.status_code in (404, 405), (path, answer.status_code)
        assert reader.calls == []

    asyncio.run(run(cases))


# Kept for the handler's own error type, so a test can raise the contract's errors.
_ = ClientError


def test_a_signed_out_owner_gets_the_sign_in_answer_on_both_session_routes():
    """Signed out means the Console has no reader (builder's note): both session routes answer
    the normal sign-in answer, and nothing reaches a release. A Console that never has an
    account answers 403 forbidden (Lab lead, 05:06 UTC); that needs the real Coordinator and
    is left to the integration tests."""
    reader = Reader()
    async def cases(client, credentials, _):
        for path, body in ((REVIEW, {}), (RELEASE, {"token": TOKEN, "no_turn_running": True, "responsibility": True})):
            answer = await client.post(path, params=QUERY, json=body, headers=credentials)
            assert answer.status_code == 409 and answer.json().get("state") == "sign_in_required", (path, answer.status_code)
        assert reader.calls == []

    async def go():
        async with serve_console(None, desktop=sys.platform != "win32", remember_scope=SCOPE,
                                 offline_cache=None, managed_connection=None, finish_update=None) as endpoint:
            base, secret, client = connect(endpoint)
            try:
                await cases(client, {"Authorization": "Bearer " + secret, "Origin": base}, reader)
            finally:
                await client.aclose()

    asyncio.run(go())


def test_a_disabled_setting_refuses_both_session_routes_but_keeps_the_setting_route():
    """Integrator's reading of the contract (05:05 UTC): disabled release blocks both session
    routes; the setting itself stays accessible under its usual checks."""
    async def cases(client, credentials, reader):
        # The setting is off (the default): the reader answers forbidden for both session routes.
        review = await client.post(REVIEW, params=QUERY, json={}, headers=credentials)
        assert review.status_code == 403 and review.json() == {"state": "forbidden"}
        release = await client.post(
            RELEASE, params=QUERY,
            json={"token": TOKEN, "no_turn_running": True, "responsibility": True},
            headers=credentials,
        )
        assert release.status_code == 403
        setting = await client.get(SETTING, headers=credentials)
        assert setting.status_code == 200 and setting.json() == {"state": "ready", "enabled": False}

    asyncio.run(run(cases))
