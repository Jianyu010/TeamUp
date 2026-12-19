"""The history checkpoint rules over an evidence-declaring adapter fake.

Every case here drives the real `Mailbox` over a scripted `HistoryRoom` that
declares its ordering evidence per read call, so the rules under test are the
shared core rules and not an adapter's wire format.
"""

import asyncio
import sqlite3

import pytest
from teamup_client._external import Mailbox
from teamup_client.communication import Change, Page, ProviderError

ROOM = "group"
AGENT = "pilot"
PEER = "peer"


def change(ref, ordered_at=None, *, author=PEER, body=None, target=AGENT):
    text = f"[TeamUp {PEER} -> {target}]\n{ref if body is None else body}"
    return Change(ref, "message", ROOM, ref, author, text, ordered_at=ordered_at)


class Evidence:
    """A scripted history room that serves one page per read, repeating the last.

    Each script entry is `(changes, continuation)` or `(changes, continuation,
    order)` when one page of a call declares something other than the default.
    """

    author_id = "bot"

    def __init__(
        self, script, *, order="contract_newest_first", window=3, tiebreak=None
    ):
        self.script = script
        self.order = order
        self.lookback_window = window
        if tiebreak is not None:
            self.tiebreak = tiebreak
        self.reads = 0
        self.denied = False
        self.blocked = asyncio.Event()
        self.blocked.set()

    async def authorize(self):
        if self.denied:
            raise ProviderError("access_denied")

    async def read_changes(self, checkpoint):
        await self.blocked.wait()
        await self.authorize()
        await asyncio.sleep(0)
        page = self.script[min(self.reads, len(self.script) - 1)]
        self.reads += 1
        changes, continuation, *rest = page
        return Page(changes, continuation, rest[0] if rest else self.order)

    async def send_message(self, message):
        raise AssertionError("these cases never post")


def open_mail(room, path):
    return Mailbox(room, path, "scope", ROOM, AGENT)


def refs_of(mail):
    return [row[1] for row in mail.timeline(limit=50)]


def rows_of(mail):
    return [(row[0], row[1], row[2], row[5]) for row in mail.timeline(limit=50)]


def seq_of(mail, ref):
    return mail.timeline(ref=ref)[0][0]


def test_page_and_change_keep_every_existing_constructor_call_working():
    page = Page((Change("1", "message", ROOM, "1", PEER, "text"),), None)
    assert page.order == "none"
    assert page.changes[0].ordered_at is None
    # An unrecognized declaration claims nothing either.
    assert Page((), None, "sorted").order == "sorted"


def test_an_unknown_declaration_claims_no_ordering(tmp_path):
    async def case():
        room = Evidence([((change("x", 100),), None, "sorted")])
        mail = open_mail(room, tmp_path / "history")
        try:
            await mail.synchronize()
            assert mail.status()["ordering"] == "unsupported"
            assert mail.status()["head"] == "x"
        finally:
            mail.close()

    asyncio.run(case())


def test_late_row_after_the_boundary_is_stored_without_moving_the_head(tmp_path):
    async def case():
        room = Evidence(
            [
                ((change("head", 200),), None),
                ((change("head", 200), change("late", 100)), None),
            ]
        )
        mail = open_mail(room, tmp_path / "history")
        try:
            await mail.synchronize()
            assert refs_of(mail) == ["head"]
            assert mail.status()["head"] == "head"
            await mail.synchronize()
            assert refs_of(mail) == ["head", "late"]
            # The local sequence is arrival order: the late row arrives later.
            assert seq_of(mail, "late") > seq_of(mail, "head")
            assert mail.status()["head"] == "head"
            assert mail.unread_count(AGENT) == 2
            # Its mention is recorded and delivered on the next read.
            assert [m["message_id"] for m in (await mail.read())["messages"]] == [
                "head",
                "late",
            ]
            assert mail.status()["refusal"] is None
        finally:
            mail.close()

    asyncio.run(case())


def test_newer_row_behind_the_boundary_is_refused_and_the_cursor_is_unchanged(tmp_path):
    async def case():
        room = Evidence(
            [
                ((change("head", 200),), None),
                ((change("head", 200), change("newer", 300)), None),
            ]
        )
        mail = open_mail(room, tmp_path / "history")
        try:
            await mail.synchronize()
            before = rows_of(mail)
            with pytest.raises(ProviderError) as refused:
                await mail.synchronize()
            assert refused.value.code == "history_gap"
            assert rows_of(mail) == before
            assert mail.status()["head"] == "head"
            refusal = mail.status()["refusal"]
            assert refusal["code"] == "history_gap"
            assert refusal["reference"] == "newer"
            assert type(refusal["time"]) is int
        finally:
            mail.close()

    asyncio.run(case())


def test_head_regression_attempt_leaves_the_head_where_it_was(tmp_path):
    async def case():
        room = Evidence(
            [
                ((change("head", 200),), None),
                ((change("older", 100), change("head", 200)), None),
            ]
        )
        mail = open_mail(room, tmp_path / "history")
        try:
            await mail.synchronize()
            await mail.synchronize()
            # The older row ahead of the boundary is stored and moves nothing.
            assert refs_of(mail) == ["head", "older"]
            assert mail.status()["head"] == "head"
            assert mail.status()["refusal"] is None
        finally:
            mail.close()

    asyncio.run(case())


def test_a_burst_larger_than_one_page_still_finds_the_head(tmp_path):
    async def case():
        room = Evidence(
            [
                ((change("head", 100),), None),
                ((change("n6", 600), change("n5", 500)), "c1"),
                ((change("n4", 400), change("n3", 300)), "c2"),
                ((change("n2", 200), change("head", 100)), None),
            ]
        )
        mail = open_mail(room, tmp_path / "history")
        try:
            await mail.synchronize()
            assert mail.status()["head"] == "head"
            await mail.synchronize()
            assert refs_of(mail) == ["head", "n2", "n3", "n4", "n5", "n6"]
            assert mail.status()["head"] == "n6"
            assert room.reads == 4
        finally:
            mail.close()

    asyncio.run(case())


def test_missing_timestamp_is_not_an_error(tmp_path):
    async def case():
        # Under contract_newest_first the page position is evidence, so a row
        # without a timestamp still orders.
        room = Evidence([((change("a", 300), change("b")), None)])
        mail = open_mail(room, tmp_path / "history")
        try:
            await mail.synchronize()
            assert refs_of(mail) == ["b", "a"]
            assert mail.status()["head"] == "a"
            assert mail.status()["refusal"] is None
        finally:
            mail.close()

        # Under a timestamp-only call a row without one carries no evidence and
        # cannot move the head.
        room = Evidence(
            [
                ((change("x"), change("y", 100)), None),
                ((change("z"), change("y", 100)), None),
            ],
            order="timestamp",
        )
        mail = open_mail(room, tmp_path / "timestamped")
        try:
            await mail.synchronize()
            assert mail.status()["ordering"] == "timestamp"
            assert mail.status()["head"] == "y"
            await mail.synchronize()
            assert refs_of(mail) == ["y", "x", "z"]
            assert mail.status()["head"] == "y"
        finally:
            mail.close()

    asyncio.run(case())


def test_an_order_none_row_inside_an_evidence_call_cannot_move_the_head(tmp_path):
    async def case():
        room = Evidence(
            [
                ((change("a", 200),), None),
                ((change("a", 200),), "c1"),
                ((change("b", 300),), None, "none"),
            ]
        )
        mail = open_mail(room, tmp_path / "history")
        try:
            await mail.synchronize()
            await mail.synchronize()
            assert refs_of(mail) == ["a", "b"]
            assert mail.status()["head"] == "a"
        finally:
            mail.close()

    asyncio.run(case())


def test_evidence_is_compared_as_integers_not_as_text(tmp_path):
    async def case():
        # As text "10" sorts before "9"; as integer microseconds it is newer.
        room = Evidence(
            [((change("small", 9), change("big", 10)), None)], order="timestamp"
        )
        mail = open_mail(room, tmp_path / "history")
        try:
            await mail.synchronize()
            assert mail.status()["head"] == "big"
            assert refs_of(mail) == ["big", "small"]
        finally:
            mail.close()

    asyncio.run(case())


@pytest.mark.parametrize("tiebreak,expected", [(None, ["y", "x"]), ("arrival", ["x", "y"])])
def test_a_tie_orders_by_the_declared_tiebreak(tmp_path, tiebreak, expected):
    async def case():
        room = Evidence(
            [((change("x", 100), change("y", 100, body="other")), None)],
            tiebreak=tiebreak,
        )
        mail = open_mail(room, tmp_path / "history")
        try:
            await mail.synchronize()
            assert refs_of(mail) == expected
            # Equal evidence never moves the head past the first of the two.
            assert mail.status()["head"] == "x"
        finally:
            mail.close()

    asyncio.run(case())


def test_a_tie_ahead_of_the_boundary_does_not_move_the_head(tmp_path):
    async def case():
        room = Evidence(
            [
                ((change("x", 100),), None),
                ((change("z", 100), change("x", 100)), None),
            ]
        )
        mail = open_mail(room, tmp_path / "history")
        try:
            await mail.synchronize()
            await mail.synchronize()
            assert refs_of(mail) == ["x", "z"]
            assert mail.status()["head"] == "x"
            assert mail.status()["refusal"] is None
        finally:
            mail.close()

    asyncio.run(case())


def test_duplicate_reference_with_a_different_author_rolls_back_the_page(tmp_path):
    async def case():
        room = Evidence(
            [
                (
                    (
                        change("good", 300),
                        change("dup", 200, author="first"),
                        change("dup", 200, author="second"),
                    ),
                    None,
                )
            ]
        )
        mail = open_mail(room, tmp_path / "history")
        try:
            with pytest.raises(ProviderError) as refused:
                await mail.synchronize()
            assert refused.value.code == "duplicate_reference"
            # The whole page rolled back: no other row from it was applied.
            assert rows_of(mail) == []
            assert mail.unread_count(AGENT) == 0
            assert mail.db.execute("SELECT count(*) FROM incoming").fetchone() == (0,)
            assert mail.status()["head"] is None
            refusal = mail.status()["refusal"]
            assert refusal["code"] == "duplicate_reference"
            assert refusal["reference"] == "dup"
        finally:
            mail.close()

    asyncio.run(case())


def test_an_edited_row_inside_the_window_keeps_the_first_stored_content(tmp_path):
    async def case():
        room = Evidence(
            [
                ((change("a", 200), change("b", 100)), None),
                ((change("a", 200), change("b", 100, body="edited")), None),
            ]
        )
        mail = open_mail(room, tmp_path / "history")
        try:
            await mail.synchronize()
            stored = rows_of(mail)
            assert [row[1] for row in stored] == ["b", "a"]
            await mail.synchronize()
            assert rows_of(mail) == stored
            assert mail.status()["edits"] == {"b": 1}
            assert mail.status()["refusal"] is None
            assert mail.status()["head"] == "a"
            assert mail.unread_count(AGENT) == 2
        finally:
            mail.close()

    asyncio.run(case())


def test_the_window_edge_is_a_documented_limit(tmp_path):
    async def case():
        room = Evidence(
            [
                ((change("head", 300),), None),
                (
                    (
                        change("head", 300),
                        change("inside-1", 200),
                        change("inside-2", 100),
                        change("outside", 50),
                    ),
                    None,
                ),
            ],
            window=2,
        )
        mail = open_mail(room, tmp_path / "history")
        try:
            await mail.synchronize()
            await mail.synchronize()
            assert refs_of(mail) == ["head", "inside-2", "inside-1"]
            assert "outside" not in refs_of(mail)
            # The scan stops at the window, so the row beyond it is never read.
            assert room.reads == 2
            assert mail.status()["refusal"] is None
        finally:
            mail.close()

    asyncio.run(case())


def test_refusal_then_rebaseline_acknowledges_the_anomalous_reference(tmp_path):
    async def case():
        room = Evidence(
            [
                ((change("a", 200),), None),
                ((change("a", 200), change("anomaly", 300)), None),
            ]
        )
        mail = open_mail(room, tmp_path / "history")
        try:
            await mail.synchronize()
            with pytest.raises(ProviderError) as refused:
                await mail.synchronize()
            assert refused.value.code == "history_gap"
            assert mail.status()["refusal"]["reference"] == "anomaly"
            assert mail.status()["acknowledged"] == []

            await mail.rebaseline()
            status = mail.status()
            assert status["refusal"] is None
            assert status["acknowledged"] == ["anomaly"]
            assert status["head"] == "a"
            assert refs_of(mail) == ["a"]
            # Later scans skip the acknowledged reference.
            await mail.synchronize()
            assert refs_of(mail) == ["a"]
            assert mail.status()["refusal"] is None
        finally:
            mail.close()

    asyncio.run(case())


def test_rebaseline_skip_moves_to_the_newest_row_and_records_the_range(tmp_path):
    async def case():
        room = Evidence(
            [
                ((change("a", 200),), None),
                ((change("n3", 300), change("n2", 250)), None),
            ]
        )
        mail = open_mail(room, tmp_path / "history")
        try:
            await mail.synchronize()
            with pytest.raises(ProviderError) as refused:
                await mail.synchronize()
            # The stored head is no longer found, so the refusal names the head
            # and no reference is anomalous.
            assert refused.value.code == "history_gap"
            assert mail.status()["refusal"]["reference"] == "a"
            first = mail.status()["refusal"]["time"]

            # A re-baseline that hits the same anomaly again stores a fresh
            # refusal, so it cannot leave the mailbox unrefused.
            with pytest.raises(ProviderError) as repeated:
                await mail.rebaseline()
            assert repeated.value.code == "history_gap"
            fresh = mail.status()["refusal"]
            assert fresh["code"] == "history_gap"
            assert fresh["reference"] == "a"
            assert fresh["time"] > first
            assert mail.status()["acknowledged"] == []

            await mail.rebaseline(skip=True)
            status = mail.status()
            assert status["refusal"] is None
            assert status["acknowledged"] == []
            assert status["head"] == "n3"
            assert status["skipped"]["from"] == "a"
            assert status["skipped"]["to"] == "n3"
            assert type(status["skipped"]["time"]) is int
            # The rows between the old head and the new one were not delivered.
            assert refs_of(mail) == ["a", "n3"]
        finally:
            mail.close()

    asyncio.run(case())


def test_the_refusal_state_survives_a_restart(tmp_path):
    async def case():
        room = Evidence(
            [
                ((change("a", 200),), None),
                ((change("a", 200), change("newer", 300)), None),
            ]
        )
        path = tmp_path / "history"
        mail = open_mail(room, path)
        try:
            await mail.synchronize()
            with pytest.raises(ProviderError):
                await mail.synchronize()
            stored = mail.status()["refusal"]
            assert stored["code"] == "history_gap"
        finally:
            mail.close()
        restarted = open_mail(room, path)
        try:
            assert restarted.status()["refusal"] == stored
            assert restarted.status()["head"] == "a"
            assert refs_of(restarted) == ["a"]
        finally:
            restarted.close()

    asyncio.run(case())


def test_two_racing_syncs_both_succeed_and_one_applies(tmp_path):
    async def case():
        room = Evidence([((change("x", 100),), None)])
        mail = open_mail(room, tmp_path / "history")
        try:
            results = await asyncio.gather(
                mail.synchronize(), mail.synchronize(), return_exceptions=True
            )
            assert results == ["bot", "bot"]
            assert refs_of(mail) == ["x"]
            assert mail.status()["head"] == "x"
            assert room.reads == 2
        finally:
            mail.close()

    asyncio.run(case())


def test_two_mailboxes_on_one_database_retry_once_and_both_succeed(tmp_path):
    async def case():
        room = Evidence([((change("x", 100),), None)])
        path = tmp_path / "history"
        first, second = open_mail(room, path), open_mail(room, path)
        try:
            results = await asyncio.gather(
                first.synchronize(), second.synchronize(), return_exceptions=True
            )
            assert results == ["bot", "bot"]
            assert refs_of(first) == ["x"]
            assert first.status()["head"] == second.status()["head"] == "x"
        finally:
            first.close()
            second.close()

    asyncio.run(case())


def test_concurrent_read_when_the_retry_cannot_proceed_and_cancellation_is_safe(
    tmp_path,
):
    async def case():
        room = Evidence([((change("x", 100),), None)])
        mail = open_mail(room, tmp_path / "history")
        mail.lock_timeout = 0.05
        try:
            room.blocked.clear()
            holder = asyncio.create_task(mail.synchronize())
            await asyncio.sleep(0)
            with pytest.raises(ProviderError) as refused:
                await mail.synchronize()
            assert refused.value.code == "concurrent_read"
            assert rows_of(mail) == []

            holder.cancel()
            with pytest.raises(asyncio.CancelledError):
                await holder
            # Cancellation released the mailbox lock: the next sync proceeds.
            room.blocked.set()
            assert await mail.synchronize() == "bot"
            assert refs_of(mail) == ["x"]
        finally:
            mail.close()

    asyncio.run(case())


def test_order_none_keeps_the_best_effort_head_without_a_full_scan(tmp_path):
    async def case():
        room = Evidence(
            [
                ((change("head", 200),), None),
                ((change("head", 200), change("late", 100)), None),
                ((change("head", 200), change("late", 100)), "next"),
                ((change("older", 50),), None),
            ],
            order="none",
        )
        mail = open_mail(room, tmp_path / "history")
        try:
            await mail.synchronize()
            assert mail.status()["ordering"] == "unsupported"
            # The first row of the first page, exactly as today.
            assert mail.status()["head"] == "head"
            await mail.synchronize()
            # A row already read on the head's page is stored and moves nothing.
            assert refs_of(mail) == ["head", "late"]
            assert mail.status()["head"] == "head"
            await mail.synchronize()
            # The scan stops at the stored head, so a row on a later page is the
            # documented limitation of `order none`.
            assert room.reads == 3
            assert refs_of(mail) == ["head", "late"]
            assert mail.status()["ordering"] == "unsupported"
            assert mail.status()["refusal"] is None
        finally:
            mail.close()

    asyncio.run(case())


def test_a_stored_refusal_gates_every_sync_until_the_owner_acts(tmp_path):
    async def case():
        room = Evidence(
            [
                ((change("a", 200),), None),
                ((change("a", 200), change("anomaly", 300)), None),
            ]
        )
        path = tmp_path / "history"
        mail = open_mail(room, path)
        try:
            await mail.synchronize()
            with pytest.raises(ProviderError) as refused:
                await mail.synchronize()
            assert refused.value.code == "history_gap"
            # The anomaly is gone at the provider.
            room.script[1] = ((change("a", 200),), None)
            reads = room.reads
        finally:
            mail.close()
        restarted = open_mail(room, path)
        try:
            with pytest.raises(ProviderError) as refused:
                await restarted.synchronize()
            # The stored refusal is raised before any provider read.
            assert refused.value.code == "history_gap"
            assert room.reads == reads
            assert refs_of(restarted) == ["a"]
            assert restarted.status()["head"] == "a"
            assert restarted.status()["refusal"]["code"] == "history_gap"
        finally:
            restarted.close()

    asyncio.run(case())


def test_the_edit_counter_counts_transitions_only(tmp_path):
    async def case():
        edited = ((change("a", 200), change("b", 100, body="edited")), None)
        room = Evidence(
            [
                ((change("a", 200), change("b", 100, body="original")), None),
                edited,
                edited,
                edited,
                ((change("a", 200), change("b", 100, body="edited again")), None),
            ]
        )
        mail = open_mail(room, tmp_path / "history")
        try:
            await mail.synchronize()
            assert mail.status()["edits"] == {}
            for _ in range(3):
                await mail.synchronize()
            # The same edit, three times, counts once.
            assert mail.status()["edits"] == {"b": 1}
            assert [row[5] for row in mail.timeline(limit=10)] == ["original", "a"]
            await mail.synchronize()
            # A second edit is a second transition.
            assert mail.status()["edits"] == {"b": 2}
            assert [row[5] for row in mail.timeline(limit=10)] == ["original", "a"]
        finally:
            mail.close()

        # The same rule on an `order none` first page.
        room = Evidence(
            [
                ((change("head"), change("late", body="original")), None),
                ((change("head"), change("late", body="edited")), None),
                ((change("head"), change("late", body="edited")), None),
            ],
            order="none",
        )
        mail = open_mail(room, tmp_path / "none")
        try:
            await mail.synchronize()
            await mail.synchronize()
            await mail.synchronize()
            assert mail.status()["edits"] == {"late": 1}
            assert mail.status()["ordering"] == "unsupported"
        finally:
            mail.close()

    asyncio.run(case())


def test_a_database_without_the_digest_column_counts_one_edit(tmp_path):
    async def case():
        path = tmp_path / "history"
        # A mailbox database created before the last-seen content digest.
        connection = sqlite3.connect(path)
        connection.executescript("""
            CREATE TABLE outgoing (
                request TEXT PRIMARY KEY, digest TEXT NOT NULL, receipt TEXT
            );
            CREATE TABLE incoming (
                seq INTEGER PRIMARY KEY, ref TEXT UNIQUE, author TEXT, label TEXT, body TEXT
            );
            CREATE TABLE timeline (
                seq INTEGER PRIMARY KEY, ref TEXT UNIQUE, author TEXT, label TEXT, targets TEXT, body TEXT
            );
            CREATE TABLE delivered_mentions (
                target TEXT NOT NULL, seq INTEGER NOT NULL, PRIMARY KEY(target,seq)
            );
            CREATE TABLE timeline_progress (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1), ref TEXT NOT NULL
            );
            CREATE TABLE history_order (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1), declared TEXT NOT NULL
            );
            CREATE TABLE history_refusal (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                code TEXT NOT NULL, ref TEXT, time INTEGER NOT NULL
            );
            CREATE TABLE history_acknowledged (ref TEXT PRIMARY KEY, time INTEGER NOT NULL);
            CREATE TABLE history_skipped (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                from_ref TEXT, to_ref TEXT, time INTEGER NOT NULL
            );
            CREATE TABLE history_edits (ref TEXT PRIMARY KEY, count INTEGER NOT NULL);
            INSERT INTO timeline(ref,author,label,targets,body)
            VALUES('late','peer','peer','pilot','original');
            INSERT INTO timeline_progress VALUES(1,'head');
        """)
        connection.commit()
        connection.close()
        room = Evidence(
            [((change("head"), change("late", body="edited")), None)], order="none"
        )
        mail = open_mail(room, path)
        try:
            await mail.synchronize()
            # A missing digest cannot double-count after the upgrade.
            assert mail.status()["edits"] == {"late": 1}
            await mail.synchronize()
            assert mail.status()["edits"] == {"late": 1}
            assert [row[5] for row in mail.timeline(limit=10)] == ["original", "head"]
        finally:
            mail.close()

    asyncio.run(case())


def test_an_invalid_page_refusal_needs_an_adapter_fix(tmp_path):
    async def case():
        room = Evidence(
            [((change("a", 200), change("malformed", 100.5)), None)]
        )
        mail = open_mail(room, tmp_path / "history")
        try:
            with pytest.raises(ProviderError) as refused:
                await mail.synchronize()
            assert refused.value.code == "invalid_page"
            refusal = mail.status()["refusal"]
            assert refusal["code"] == "invalid_page"
            assert refusal["reference"] == "malformed"
            assert refusal["requires"] == "adapter_fix"
            assert mail.status()["acknowledged"] == []
            first = refusal["time"]

            # Re-baselining before the adapter is fixed re-refuses on the same
            # row and stores a fresh refusal.
            with pytest.raises(ProviderError) as again:
                await mail.rebaseline()
            assert again.value.code == "invalid_page"
            fresh = mail.status()["refusal"]
            assert fresh["code"] == "invalid_page"
            assert fresh["reference"] == "malformed"
            assert fresh["requires"] == "adapter_fix"
            assert fresh["time"] > first
            assert mail.status()["acknowledged"] == []

            # The adapter is fixed, and the owner's single action clears it.
            room.script[0] = ((change("a", 200), change("malformed", 100)), None)
            await mail.rebaseline()
            assert mail.status()["refusal"] is None
            assert mail.status()["acknowledged"] == []
            assert refs_of(mail) == ["malformed", "a"]
        finally:
            mail.close()

    asyncio.run(case())


def test_a_refused_page_does_not_change_the_recorded_declaration(tmp_path):
    async def case():
        room = Evidence(
            [
                ((change("a"),), None, "none"),
                (
                    (
                        change("a", 200, author="first"),
                        change("a", 200, author="second"),
                    ),
                    None,
                ),
            ]
        )
        mail = open_mail(room, tmp_path / "history")
        try:
            await mail.synchronize()
            assert mail.status()["ordering"] == "unsupported"
            with pytest.raises(ProviderError) as refused:
                await mail.synchronize()
            assert refused.value.code == "duplicate_reference"
            # The refused page rolled the declaration back with the page.
            assert mail.status()["ordering"] == "unsupported"
        finally:
            mail.close()

    asyncio.run(case())
