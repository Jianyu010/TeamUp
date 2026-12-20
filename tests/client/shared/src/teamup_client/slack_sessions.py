"""Client test fixture for two registered sessions in one ordinary Slack room."""

import secrets

from teamup_client._room_backend import RoomBackend


async def check_sessions(mail, root, run):
    key = secrets.token_hex(24)
    backend = RoomBackend(mail, key, root, "Test", run)

    async def call(slot, method, **params):
        session = {"kind": "codex", "id": f"{run}-{slot}"}
        return await backend.execute(key, method, params, session)

    try:
        members = [
            await call(i, "register", name=f"Session {i}", description="Synthetic")
            for i in (1, 2)
        ]
        first, second = members
        if (
            first["member_id"] == second["member_id"]
            or first["label"] == second["label"]
            or first["provider_author"] != second["provider_author"]
        ):
            return False
        for i, member in enumerate(members, 1):
            marker = f"{run}-route-{i}"
            await mail.post(first["label"], member["label"], marker, marker)
        result = await call(1, "read_messages", room_id=backend.room_id, limit=100)
        rows = result["messages"]
        for i in (1, 2):
            matches = [r for r in rows if r["text"] == f"{run}-route-{i}"]
            notices = (await call(i, "notifications"))["notifications"]
            if (
                len(matches) != 1
                or matches[0]["sender_member_id"] != first["member_id"]
                or [n["message_id"] for n in notices] != [matches[0]["message_id"]]
            ):
                return False
        # A copied routing label cannot identify the victim's registered member.
        senders = {r["text"]: r["sender_member_id"] for r in rows}
        return senders[f"{run}-spoof"] != senders[f"{run}-2"]
    finally:
        await backend.shutdown()
