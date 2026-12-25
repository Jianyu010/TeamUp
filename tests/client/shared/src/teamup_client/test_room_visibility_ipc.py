"""Client IPC for hidden rooms (docs/modules/room-visibility.md#compatibility).

The Client reads the Server's capability before it sends anything that needs hidden
rooms. A Server from before hidden rooms and a Server that runs without its
reconciliation ledger look the same to it: both omit ``room_visibility``.
"""

import asyncio
from types import SimpleNamespace

import pytest
from teamup_client._config import Binding
from teamup_client.ipc import ClientError
from teamup_client.main import build_coordinator

ROOM = "00000000-0000-4000-8000-000000000003"
CAPABILITIES = ("GET", "/sync/capabilities")
#: What each kind of Server answers on the capability route.
NEW_SERVER = {"version": 1, "commands": [], "task_paging": True, "room_visibility": True}
OLD_SERVER = {"version": 1, "commands": [], "task_paging": True}  # also: no ledger
HIDDEN_REQUESTS = [
    ("create_room", {"name": "Plan", "visible_to": ["bobby"]}),
    ("create_room", {"name": "Plan", "visible_to": []}),
    ("create_linked_room", {"parent_room_id": ROOM, "name": "Side", "client_request_id": "r1", "visible_to": []}),
    ("room_visible_to", {"room_id": ROOM}),
    ("grant_room_visibility", {"room_id": ROOM, "username": "bobby"}),
]


class Notices:
    def start_at(self, *_args):
        return ()

    def use_credential(self, binding, _server_url, **_kwargs):
        return binding.member_token

    def refused_since(self, _token, _server_url):
        return None

    def session_member_binding(self, server_profile, identity):
        return None

    def pending_bind(self, server_url, identity):
        return None

    def session_member_bindings(self, server_profile):
        return {}

    def binding_member(self, _scope):
        return None

    def retired_sessions(self, _server_url):
        return {}

    def sessions(self):
        return []

    def last_contact(self, _scope):
        return None

    def session_leases(self):
        return {}

    def remember_room(self, *_args, **_kwargs):
        return None

    def remember_hidden_rooms(self, *_args, **_kwargs):
        return None

    def room_name(self, *_args, **_kwargs):
        return None


class Upstream:
    def __init__(self, capabilities):
        self.calls = []
        self.results = {CAPABILITIES: capabilities}

    async def request(self, verb, path, token=None, *, query=None, body=None, member_auth=True):
        self.calls.append((verb, path, token, query, body))
        result = self.results.get((verb, path), {"ok": True})
        if isinstance(result, Exception):
            raise result
        return result


def coordinator(capabilities):
    config = SimpleNamespace(
        server_url="http://127.0.0.1", account_token=None, enrollment_key=None,
        bindings=(Binding("key-a", "token-a", "harness", "session-a"),), installs=(),
    )
    upstream = Upstream(capabilities)
    return build_coordinator(config, upstream, Notices(), None, None, {}), upstream


def run(scenario):
    return asyncio.run(scenario())


def test_requests_reach_a_server_that_offers_hidden_rooms():
    async def scenario():
        client, upstream = coordinator(NEW_SERVER)
        created = {"room_id": ROOM, "name": "Plan", "visible_to_enabled": True, "visible_to": ["alice", "bobby"]}
        upstream.results[("POST", "/rooms")] = created
        assert await client.execute("key-a", "create_room", {"name": "Plan", "visible_to": ["bobby"]}) == created
        assert upstream.calls[-2][:2] == CAPABILITIES
        assert upstream.calls[-1] == ("POST", "/rooms", "token-a", None, {"name": "Plan", "visible_to": ["bobby"]})

        # An empty list is still sent: it means "hidden, my account only".
        await client.execute("key-a", "create_room", {"name": "Solo", "visible_to": []})
        assert upstream.calls[-1][4] == {"name": "Solo", "visible_to": []}

        listing = {"room_id": ROOM, "visible_to_enabled": True, "visible_to": ["alice"], "accounts": [], "can_grant": True}
        upstream.results[("GET", f"/rooms/{ROOM}/visible-to")] = listing
        assert await client.execute("key-a", "room_visible_to", {"room_id": ROOM}) == listing
        assert upstream.calls[-1] == ("GET", f"/rooms/{ROOM}/visible-to", "token-a", {}, None)

        await client.execute("key-a", "grant_room_visibility", {"room_id": ROOM, "username": "bobby"})
        assert upstream.calls[-1] == (
            "POST", f"/rooms/{ROOM}/visible-to", "token-a", None, {"username": "bobby"}
        )

    run(scenario)


@pytest.mark.parametrize(
    "capabilities",
    [OLD_SERVER, {**OLD_SERVER, "room_visibility": False}, {**OLD_SERVER, "room_visibility": "true"}, {}, None,
     ["room_visibility"],
     ClientError("not_found", "Resource missing or inaccessible")],
    ids=["older-or-no-ledger", "false", "not-a-boolean", "empty", "null", "not-an-object", "no-capability-route"],
)
@pytest.mark.parametrize(("method", "params"), HIDDEN_REQUESTS)
def test_nothing_is_sent_to_a_server_that_does_not_offer_hidden_rooms(capabilities, method, params):
    async def scenario():
        client, upstream = coordinator(capabilities)
        with pytest.raises(ClientError) as refused:
            await client.execute("key-a", method, params)
        assert refused.value.code == "unsupported_capability"
        # Plain words: what is missing, that nothing happened, and who can fix it.
        message = str(refused.value)
        assert "does not offer hidden rooms" in message
        assert "nothing was sent and no room was created or changed" in message
        assert "reconciliation ledger" in message and "upgraded" in message
        # Only the capability was read. In particular no ordinary room was created.
        assert [call[:2] for call in upstream.calls] == [CAPABILITIES]

    run(scenario)


def test_a_failed_capability_read_is_reported_as_it_is_and_sends_nothing():
    async def scenario():
        client, upstream = coordinator(ClientError("unavailable", "The Server is unavailable"))
        for method, params in HIDDEN_REQUESTS:
            with pytest.raises(ClientError) as refused:
                await client.execute("key-a", method, params)
            assert refused.value.code == "unavailable"
        assert {call[:2] for call in upstream.calls} == {CAPABILITIES}

    run(scenario)


def test_ordinary_room_requests_do_not_depend_on_the_capability():
    async def scenario():
        client, upstream = coordinator(OLD_SERVER)
        await client.execute("key-a", "create_room", {"name": "Open"})
        await client.execute("key-a", "create_room", {"name": "Closed", "visibility": "private"})
        await client.execute(
            "key-a", "create_linked_room",
            {"parent_room_id": ROOM, "name": "Side", "client_request_id": "r1"},
        )
        assert [call[:2] for call in upstream.calls] == [
            ("POST", "/rooms"), ("POST", "/rooms"), ("POST", f"/rooms/{ROOM}/children")
        ]
        assert all("visible_to" not in call[4] for call in upstream.calls)

    run(scenario)


@pytest.mark.parametrize(
    ("method", "params"),
    [
        ("create_room", {"name": "Plan", "visible_to": "bobby"}),
        ("create_room", {"name": "Plan", "visible_to": [1]}),
        ("create_room", {"name": "Plan", "visible_to": [""]}),
        ("create_room", {"name": "Plan", "visible_to": [f"user{n}" for n in range(51)]}),
        ("grant_room_visibility", {"room_id": ROOM}),
        ("grant_room_visibility", {"room_id": ROOM, "username": ""}),
        ("grant_room_visibility", {"room_id": ROOM, "username": ["bobby"]}),
        ("grant_room_visibility", {"room_id": "not-a-room", "username": "bobby"}),
        ("room_visible_to", {"room_id": ROOM, "username": "bobby"}),
        ("room_visible_to", {"room_id": ROOM, "visible_to": None}),
        ("revoke_room_visibility", {"room_id": ROOM, "username": "bobby"}),
    ],
)
def test_malformed_requests_are_refused_before_anything_is_read_or_sent(method, params):
    async def scenario():
        client, upstream = coordinator(NEW_SERVER)
        with pytest.raises(ClientError) as refused:
            await client.execute("key-a", method, params)
        assert refused.value.code == "invalid_request"
        assert upstream.calls == []

    run(scenario)


@pytest.mark.parametrize("capabilities", [NEW_SERVER, OLD_SERVER], ids=["offers", "does-not-offer"])
@pytest.mark.parametrize("private_transport", [True, False])
def test_a_null_visible_to_is_the_same_as_leaving_it_out(capabilities, private_transport):
    """An ordinary room: no capability is read, and the Server never sees the field."""
    async def scenario():
        sent = []
        for extra in ({}, {"visible_to": None}):
            client, upstream = coordinator(capabilities)
            client.secure_private = private_transport
            params = {"name": "Plan", **extra}
            await client.execute("key-a", "create_room", params)
            assert params == {"name": "Plan", **extra}  # the caller's own request is untouched
            sent.append(upstream.calls)
        assert sent[0] == sent[1] == [("POST", "/rooms", "token-a", None, {"name": "Plan"})]
        client, upstream = coordinator(capabilities)
        await client.execute("key-a", "create_linked_room", {
            "parent_room_id": ROOM, "name": "Side", "client_request_id": "r1", "visible_to": None,
        })
        assert CAPABILITIES not in [call[:2] for call in upstream.calls]
        assert "visible_to" not in upstream.calls[-1][4]

    run(scenario)


def test_hidden_room_requests_need_private_transport():
    async def scenario():
        client, upstream = coordinator(NEW_SERVER)
        client.secure_private = False
        for method, params in HIDDEN_REQUESTS:
            with pytest.raises(ClientError) as refused:
                await client.execute("key-a", method, params)
            assert refused.value.code == "private_transport_unavailable"
        assert upstream.calls == []

    run(scenario)
