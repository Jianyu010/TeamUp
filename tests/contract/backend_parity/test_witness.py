"""A passing release node must leave observed production witnesses."""

import asyncio
import sys
from types import SimpleNamespace

import pytest
import teamup_client.main  # noqa: F401  Loads the production Coordinator.
from teamup_client.ipc import ClientError
from teamup_core import Collaboration

from .witness import CORE, DENIALS, _real_instance, _trace, _validate, observe


def test_lookalike_class_cannot_submit_core_evidence(tmp_path):
    fake = type(
        "Collaboration",
        (),
        {"__module__": "teamup_core.collaboration", "enroll": lambda self: None},
    )
    path = CORE / "collaboration.py"
    assert not _real_instance(fake(), fake.__module__, fake.__name__, path)
    assert _real_instance(
        object.__new__(Collaboration), fake.__module__, fake.__name__, path
    )
    assert not _real_instance(
        object.__new__(Collaboration),
        fake.__module__,
        fake.__name__,
        tmp_path / path.name,
    )
    with _trace(tmp_path):
        fake().enroll()
    assert not list(tmp_path.iterdir())


def test_rejection_counts_only_from_its_operation_actor_and_request(
    tmp_path, monkeypatch
):
    plain = ("invalid_request", "console_open", "client7")
    named = (*plain, ("profile", 5))
    misplaced = (*plain[:2], "server")
    monkeypatch.setitem(DENIALS, "probe", {plain, named, misplaced})
    coordinator = object.__new__(sys.modules["teamup_client._coordinator"].Coordinator)

    def observed(actor, method, params=None, owner=True):
        folder = tmp_path / str(len(list(tmp_path.iterdir())))
        folder.mkdir()
        coordinator.bindings = SimpleNamespace(owner_key="key" if owner else None)
        with _trace(folder, actor), pytest.raises(ClientError) as caught:
            if method is None:
                raise ClientError(plain[0], "Raised by the test, not by an operation")
            asyncio.run(coordinator.execute("key", method, params or {}))
        return caught.value.code, {p.name for p in folder.iterdir()} - {"coordinator"}

    bound = "invalid_request@console_open@client7"
    # The same production error outside the operation frame is not a witness.
    assert observed("client7", None) == (plain[0], set())
    assert observed("client1", "console_open") == (plain[0], set())
    # The same code and actor from another operation earn nothing.
    assert observed("client7", "unknown") == (plain[0], set())
    assert observed("client7", "console_open", owner=False) == ("unauthorized", set())
    # A Client rejection inside a Server process is not the Server's entry.
    assert observed("server", "console_open") == (plain[0], set())
    assert observed("client7", "console_open") == (plain[0], {bound})
    assert observed("client7", "console_open", {"profile": 7}) == (plain[0], {bound})
    assert observed("client7", "console_open", {"profile": 5}) == (
        plain[0],
        {bound, bound + "@profile"},
    )


@pytest.mark.parametrize("node", ["test_v1", "test_negative"])
def test_no_production_calls_cannot_satisfy_node(node):
    with (
        pytest.raises(AssertionError, match="Missing production execution"),
        observe("native", "secure_private", node),
    ):
        pass


def test_missing_route_and_unrelated_rejection_are_insufficient():
    labels = {"core", "coordinator", "native"}
    _validate("native", "task_serialization", "test_v1", labels)
    for route in labels:
        with pytest.raises(AssertionError, match="Missing production execution"):
            _validate("native", "task_serialization", "test_v1", labels - {route})
    with pytest.raises(AssertionError, match="Missing production execution"):
        _validate("other", "task_serialization", "test_v1", labels)
    changed_intent = "conflict@create_task@client1"
    late_join = "conflict@join_task@client3"
    # The positive join and finish race can raise the join conflict by itself,
    # so neither that nor an unbound code may satisfy the negative node (#584).
    for incidental in (
        {"forbidden"},
        {"conflict"},
        {late_join},
        {changed_intent},
        {"conflict@create_task@client3", late_join},
        {"conflict@finish_task@client1", late_join},
    ):
        with pytest.raises(AssertionError, match="No production rejection"):
            _validate(
                "native", "task_serialization", "test_negative", labels | incidental
            )
    _validate(
        "native",
        "task_serialization",
        "test_negative",
        labels | {changed_intent, late_join},
    )

    with pytest.raises(AssertionError, match="No production rejection"):
        _validate(
            "native",
            "identity_and_replay",
            "test_negative",
            labels | {changed_intent, "member_identity_changed"},
        )
    _validate(
        "native",
        "identity_and_replay",
        "test_negative",
        labels | {"member_identity_changed@send_message@client1"},
    )

    # Both private_denied nodes refuse the send. Only the offline one also
    # finds the Server down, and board_cas needs the stale leader's own request.
    refused = "private_transport_unavailable@send_dm@client1"
    with pytest.raises(AssertionError, match="No production rejection"):
        _validate("native", "private_denied", "test_negative", labels | {refused})
    _validate(
        "native",
        "private_denied",
        "test_negative",
        labels | {refused, "unavailable@binding_status@client1"},
    )
    racing = "forbidden@publish_board@client1"
    with pytest.raises(AssertionError, match="No production rejection"):
        _validate("native", "board_cas", "test_negative", labels | {racing})
    _validate("native", "board_cas", "test_negative", labels | {racing + "@rules"})
