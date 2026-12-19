"""A passing release node must leave observed production witnesses."""

import pytest
from teamup_core import Collaboration

from .witness import CORE, _real_instance, _trace, _validate, observe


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


@pytest.mark.parametrize("node", ["test_v1", "test_negative"])
def test_no_production_calls_cannot_satisfy_node(node):
    with (
        pytest.raises(AssertionError, match="Missing production execution"),
        observe("slack", "secure_private", node),
    ):
        pass


def test_wrong_adapter_and_unrelated_rejection_are_insufficient():
    labels = {"core", "coordinator", "slack", "projection"}
    _validate("slack", "task_serialization", "test_v1", labels)
    with pytest.raises(AssertionError, match="Missing production execution"):
        _validate("feishu", "task_serialization", "test_v1", labels)
    with pytest.raises(AssertionError, match="No production rejection"):
        _validate(
            "slack", "task_serialization", "test_negative", labels | {"forbidden"}
        )
    _validate("slack", "task_serialization", "test_negative", labels | {"conflict"})

    with pytest.raises(AssertionError, match="No production rejection"):
        _validate(
            "slack",
            "identity_and_replay",
            "test_negative",
            labels | {"member_identity_changed"},
        )


def test_designated_private_shares_require_all_four_core_methods():
    calls = {
        "create_room_share",
        "list_room_shares",
        "revoke_room_share",
        "redeem_room_share",
    }
    labels = {"core", "coordinator", "slack", "projection"} | calls
    _validate("slack", "secure_private", "test_v1", labels)
    for call in calls:
        with pytest.raises(AssertionError, match="Missing production execution"):
            _validate("slack", "secure_private", "test_v1", labels - {call})
