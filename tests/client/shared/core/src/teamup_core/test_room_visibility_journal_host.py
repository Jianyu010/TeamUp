"""Hidden rooms on a command-journal host (docs/modules/room-visibility.md)."""

from contextlib import closing
from pathlib import Path

import pytest
from teamup_core import Collaboration, CollaborationError, CommandJournal


def test_a_command_journal_host_does_not_offer_hidden_rooms(tmp_path: Path) -> None:
    """A journal host cannot keep the ledger, so it takes the no-ledger path."""
    db_path = tmp_path / "host.db"
    first = Collaboration(db_path, {})
    first.create_account("alice", "a sufficiently long password")
    session = first.login("alice", "a sufficiently long password", purpose="enrollment")["access_token"]
    token = "B" * 42 + "A"
    first.enroll(
        session, harness_instance_id="h", session_key="s", member_token=token,
        name="Lead", description="Lead role",
    )
    journal = CommandJournal(first.deployment_id, 1, "key1", lambda data: b"s", lambda data, sig: True)
    first.close()

    with closing(Collaboration(db_path, {}, command_journal=journal)) as host:
        assert "room_visibility" not in host.sync_capabilities(token)
        assert "room_visibility" not in host.account_capabilities(session)
        with pytest.raises(CollaborationError) as refused:
            host.create_room(token, "Plan", None, None, visibility="private", visible_to=[])
        assert refused.value.code == "invalid_request"
        assert host.create_room(token, "Plan", None, None, visibility="private")["visibility"] == "private"
