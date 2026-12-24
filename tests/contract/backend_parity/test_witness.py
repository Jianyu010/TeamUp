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


def test_rejection_counts_only_from_its_operation_and_actor(tmp_path, monkeypatch):
    refusal = ("unauthorized", "console_open", "client7")
    monkeypatch.setitem(DENIALS, "probe", {refusal})
    coordinator = object.__new__(sys.modules["teamup_client._coordinator"].Coordinator)
    coordinator.bindings = SimpleNamespace(owner_key=None)

    def refused(method):
        with pytest.raises(ClientError) as caught:
            asyncio.run(coordinator.execute("key", method, {}))
        return caught.value

    elsewhere, other_actor, other_operation, bound = (
        tmp_path / name for name in ("elsewhere", "actor", "operation", "bound")
    )
    for folder in (elsewhere, other_actor, other_operation, bound):
        folder.mkdir()
    # The same production error outside the operation frame is not a witness.
    with _trace(elsewhere, "client7"), pytest.raises(ClientError):
        raise ClientError("unauthorized", "Raised by the test, not by an operation")
    with _trace(other_actor, "client1"):
        assert refused("console_open").code == "unauthorized"
    with _trace(other_operation, "client7"):
        coordinator.bindings.owner_key = "key"
        assert refused("unknown").code != "unauthorized"
        coordinator.bindings.owner_key = None
    with _trace(bound, "client7"):
        assert refused("console_open").code == "unauthorized"
    observed = [
        {p.name for p in folder.iterdir()} - {"coordinator"}
        for folder in (elsewhere, other_actor, other_operation, bound)
    ]
    assert observed == [set(), set(), set(), {"unauthorized@console_open@client7"}]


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
