from uuid import uuid4

import pytest
from teamup_client._antigravity_tickets import Tickets
from teamup_client.ipc import ClientError, argument_digest


def test_limits_and_retries():
    time = [0]
    store = Tickets(lambda: time[0])
    digest = argument_digest({})
    tool = "teamup_list_rooms"
    first = str(uuid4())

    def mint(conversation, call_id):
        return store.mint("local", conversation, tool, digest, call_id)["ticket"]

    ticket = mint(first.upper(), "id")
    assert ticket == mint(first, "id")
    with pytest.raises(ClientError, match="Invalid Antigravity authorization"):
        mint(str(uuid4()), "id")
    for _ in range(15):
        mint(first, str(uuid4()))
    with pytest.raises(ClientError) as limit:
        mint(first.upper(), "more")
    assert limit.value.code == "authorization_capacity_exceeded"
    for _ in range(112):
        mint(str(uuid4()), str(uuid4()))
    with pytest.raises(ClientError) as limit:
        mint(str(uuid4()), "full")
    assert limit.value.code == "authorization_capacity_exceeded"
    for installation, method, body in (
        ("other", tool, digest),
        ("local", "teamup_register", digest),
        ("local", tool, "bad"),
    ):
        with pytest.raises(ClientError, match="Invalid Antigravity authorization"):
            store.redeem(installation, ticket, method, body)
    assert store.redeem("local", ticket, tool, digest) == {"conversation": first}
    with pytest.raises(ClientError):
        mint(first, "id")
    with pytest.raises(ClientError):
        store.redeem("local", ticket, tool, digest)
    time[0] = 30
    new = mint(first, "id")
    assert new != ticket
    with pytest.raises(ClientError):
        Tickets().redeem("local", new, tool, digest)
    time[0] = 60
    with pytest.raises(ClientError):
        store.redeem("local", new, tool, digest)


def test_canonical_digest():
    assert argument_digest({"a": [1, "🤖", None], "b": True}) == argument_digest(
        {"b": True, "a": [1, "🤖", None]}
    )
    assert argument_digest({"s": "é"}) != argument_digest({"s": "e\u0301"})
    for bad in (1.0, float("inf"), 2**53, -(2**53), {42: 1}):
        with pytest.raises(ValueError):
            argument_digest({"x": [bad]})


def test_hook_rejects_duplicate_fields_without_profile_access(tmp_path):
    import asyncio
    from io import BytesIO

    from teamup_client._session_hook import authorize_antigravity

    event = b'{"hookEventName":"PreToolUse","toolCall":{"name":"other","name":"other","args":{}}}'
    result = asyncio.run(
        authorize_antigravity(None, "test", "demo", tmp_path, BytesIO(event))
    )
    assert result == {
        "decision": "deny",
        "reason": "TeamUp could not authorize this call.",
    }
