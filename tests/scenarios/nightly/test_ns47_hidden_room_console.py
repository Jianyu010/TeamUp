"""NS-47: a person manages a hidden room in the Console with the keyboard alone (#795).

Contract: docs/modules/client-console.md, "Hidden rooms". A real Server with its ledger, a
real Client and a real browser page.
"""

import time
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
from teamup_server.collaboration import Collaboration

from tests.scenarios._room_sync import console_session_id, room_sync_stack
from tests.scenarios._scenario_browser import (
    account_cli,
    browser_page,
    console_listener,
    console_login,
)
from tests.scenarios._stack import new_secret

LONG_NAME = "a-colleague-with-the-longest-username-that-a-server-will-accept"
LONG_ROOM = "Launch plan for the ninth, with every step that the harbour team still has to take"[:80]
NARROW = {"width": 390, "height": 800}
OPEN, CREATE = "#open-hidden-room", "#hidden-room-create"
SETTINGS, PANE = "#room-settings-btn", "#settings-pane-visible-to"
STATUS, USERNAME = "#visible-to-status", "#visible-to-username"


def tab_to(page, selector, *, back=False):
    """Reach a control as a person without a mouse does, and prove that it is in the tab order."""
    for _ in range(80):
        if page.evaluate("selector => document.activeElement?.matches(selector) === true", selector):
            return
        page.keyboard.press("Shift+Tab" if back else "Tab")
    raise AssertionError(f"{selector} cannot be reached with the Tab key")


def overflow(page, *selectors):
    """What scrolls sideways among the page itself and these elements."""
    return page.evaluate(
        """selectors => [document.documentElement, ...selectors.map(item => document.querySelector(item))]
            .filter(item => item.scrollWidth > item.clientWidth + 1).map(item => item.id || item.tagName)""",
        list(selectors),
    )


def close_for_lost_leadership(stack, room_id, ledger):
    """Let a day without its trusted leader pass for this room, on the Server's own database."""
    now = datetime.now(UTC)
    with closing(Collaboration(
        stack.relay.upstream.db, {}, clock=lambda: now, reconciliation_ledger_path=ledger
    )) as core:
        for hours in (1, 25):  # The grace period starts, and it is over.
            now = datetime.now(UTC) + timedelta(hours=hours)
            core.sweep_private_rooms()
    assert stack.api.call("GET", f"/v1/rooms/{room_id}", stack.reader.token)["archived_at"] is not None


@pytest.mark.scenario("NS-47", "A person creates, widens and narrows a hidden room with the keyboard alone")
def test_a_hidden_room_is_managed_with_the_keyboard_and_in_a_narrow_window(ws):
    ledger = str(ws.path("reconciliation.jsonl"))
    with room_sync_stack(ws, server_args=("--allow-private-rooms", "--reconciliation-ledger", ledger)) as stack:
        for name in (LONG_NAME, "third"):
            account_cli(stack.relay.upstream, "create", name, password=new_secret())
        writer = stack.api.call(
            "POST", "/v1/auth/login",
            json={"username": stack.writer_account, "password": stack.writer_password},
        )["access_token"]
        with console_listener(stack.first_reader) as (console, url):
            console_login(console, stack.account, stack.password)
            console_session_id(console, stack.reader)
            origin = url.split("/#")[0]
            with browser_page(origin, redact=(url,)) as (page, expect):
                page.set_viewport_size(NARROW)
                page.goto(url)
                expect(page.locator(OPEN)).to_be_visible()

                # A connection that is lost for longer than the Client keeps its session listed
                # leaves the dialog open with what was typed, and usable once it is back.
                tab_to(page, OPEN)
                page.keyboard.press("Enter")
                expect(page.locator("#hidden-room-name")).to_be_focused()
                page.keyboard.type("Typed before the outage")
                stack.relay.online.clear()
                with page.expect_response(
                    lambda answer: "/api/workspace" in answer.url and answer.json().get("sessions") == [],
                    timeout=60_000,
                ):
                    pass
                lost = time.monotonic()
                while time.monotonic() - lost < 16:
                    expect(page.locator("#hidden-room-dialog")).to_be_visible()
                    expect(page.locator("#hidden-room-name")).to_have_value("Typed before the outage")
                    expect(page.locator("#hidden-room-name")).to_be_disabled()
                    page.wait_for_timeout(500)
                stack.relay.online.set()
                expect(page.locator("#hidden-room-name")).to_be_enabled(timeout=60_000)
                expect(page.locator("#hidden-room-name")).to_have_value("Typed before the outage")
                expect(page.locator("#hidden-room-connection")).to_have_text("")

                # Create: Enter in the account field adds the account and does not create the room.
                tab_to(page, "#hidden-room-name", back=True)
                page.keyboard.press("ControlOrMeta+a")
                shown = page.locator("#hidden-room-session").evaluate(
                    "item => (item.querySelector('selectedcontent') ?? item.selectedOptions[0]).innerText"
                )
                assert shown.strip() == "Reader"  # the account is named in the line below it
                expect(page.locator("#hidden-room-included")).to_contain_text("reader owns this session")
                # A status line that is out of the page while empty is one a screen reader misses.
                for line in ("#hidden-room-status", "#hidden-room-connection"):
                    assert page.locator(line).evaluate("item => getComputedStyle(item).display") != "none"
                page.keyboard.type(LONG_ROOM)
                tab_to(page, "#hidden-room-username")
                page.keyboard.type(LONG_NAME)
                page.keyboard.press("Enter")
                expect(page.locator("#hidden-room-accounts li")).to_have_count(1)
                expect(page.locator("#hidden-room-dialog")).to_be_visible()
                assert overflow(page, "#hidden-room-dialog") == []
                tab_to(page, CREATE)
                page.keyboard.press("Enter")
                expect(page.locator("#hidden-room-dialog")).to_be_hidden()
                expect(page.locator("#compact-room .room-hidden-label")).to_have_text("Hidden")
                # The longest name is cut short, and the label stays in view beside it.
                expect(page.locator("#compact-room")).to_contain_text(LONG_ROOM)
                assert page.locator("#compact-room .room-hidden-label").evaluate(
                    """label => { const {left, right, top, bottom} = label.getBoundingClientRect();
                        const x = (left + right) / 2, y = (top + bottom) / 2;
                        return [[left + 1, y], [right - 1, y], [x, top + 1], [x, bottom - 1]]
                            .every(([x, y]) => label.contains(document.elementFromPoint(x, y))); }"""
                )

                # The list replaces the public/private switch, which a hidden room does not have.
                tab_to(page, SETTINGS)
                page.keyboard.press("Enter")
                expect(page.locator("#settings-open-visibility")).to_be_hidden()
                tab_to(page, "#settings-open-visible-to")
                page.keyboard.press("Enter")
                rows = page.locator(f"{PANE} li")
                expect(rows).to_have_count(2)
                expect(page.locator(f"{PANE} li", has_text="reader")).to_contain_text("Created this room")
                expect(page.locator(f"{PANE} li", has_text="reader").locator("button")).to_have_count(0)

                tab_to(page, USERNAME)
                page.keyboard.type("nobody")
                page.keyboard.press("Enter")
                expect(page.locator(STATUS)).to_contain_text("Check the spelling")
                expect(rows).to_have_count(2)
                page.locator(USERNAME).press("ControlOrMeta+a")
                page.keyboard.type("third")
                page.keyboard.press("Enter")
                expect(page.locator(STATUS)).to_have_text("third can now see this room.")
                expect(rows).to_have_count(3)
                assert overflow(page, "#room-settings-drawer", PANE, ".settings-drawer-body") == []

                # Someone acknowledging or editing the board does not disturb a typed name.
                room_id = page.locator("#room-id").input_value()
                page.keyboard.type("half a na")
                reads = []

                def second_read(answer):
                    if "/api/room-visible-to" in answer.url:
                        reads.append(answer)
                    return len(reads) >= 2

                # Waiting starts before the change, so that a quick answer is not missed.
                with page.expect_response(second_read):
                    stack.api.read_and_ack_board(stack.reader, room_id)
                expect(page.locator(USERNAME)).to_have_value("half a na")
                page.locator(USERNAME).press("ControlOrMeta+a")
                page.keyboard.press("Backspace")

                # Remove asks first, with the harmless answer in focus.
                expect(page.locator(USERNAME)).to_be_focused()
                tab_to(page, "[aria-label='Remove third']", back=True)
                page.keyboard.press("Enter")
                expect(page.locator("[aria-label='Keep third']")).to_be_focused()
                assert overflow(page, "#room-settings-drawer", ".settings-drawer-body") == []
                page.keyboard.press("Enter")
                expect(page.locator("[aria-label='Remove third']")).to_be_focused()
                page.keyboard.press("Enter")
                page.keyboard.press("Shift+Tab")
                page.keyboard.press("Enter")
                expect(page.locator(STATUS)).to_have_text("third can no longer see this room.")
                expect(rows).to_have_count(2)
                expect(page.locator(USERNAME)).to_be_focused()
                page.keyboard.press("Escape")
                expect(page.locator("#room-settings-drawer")).to_be_hidden()
                expect(page.locator(SETTINGS)).to_be_focused()

                # A room someone else hides appears for a listed account, and leaves with the account.
                tab_to(page, "#back", back=True)
                page.keyboard.press("Enter")
                shared = stack.api.create_room(stack.writer, name="Shared by the writer", visible_to=["reader"])
                unlisted = stack.api.create_room(stack.writer, name="Kept from the reader", visible_to=[])
                card = page.locator(f"[data-room='{shared}']")
                expect(card.locator(".room-hidden-label")).to_have_text("Hidden")
                expect(card).to_contain_text("Visible to your account")
                expect(page.locator(f"[data-room='{unlisted}']")).to_have_count(0)
                assert overflow(page, "#room-scroll") == []
                stack.api.call(
                    "POST", f"/v1/account/rooms/{shared}/visible-to/revoke", writer,
                    json={"username": "reader"},
                )
                expect(card).to_have_count(0)

                # A closed hidden room is found in Archived rooms and revived from there.
                close_for_lost_leadership(stack, room_id, ledger)
                expect(page.locator(f"[data-room='{room_id}']")).to_have_count(0)
                tab_to(page, "#open-room-archive")
                page.keyboard.press("Enter")
                archived = "#room-archive-dialog"
                expect(page.locator(archived)).to_be_visible()
                shown = page.locator("#room-archive-session").evaluate(
                    "item => (item.querySelector('selectedcontent') ?? item.selectedOptions[0]).innerText"
                )
                assert shown.strip() == "Reader"
                expect(page.locator("#room-archive-room option")).to_have_count(1)
                expect(page.locator("#room-archive-room option")).to_contain_text(
                    f"{LONG_ROOM} · Hidden · Leadership lost"
                )
                expect(page.locator("#room-archive-revive-btn")).to_be_visible()
                assert overflow(page, archived) == []
                tab_to(page, "#room-archive-revive-btn")
                page.keyboard.press("Enter")
                expect(page.locator(archived)).to_be_hidden()
                expect(page.locator("#compact-room")).to_contain_text(LONG_ROOM)
                expect(page.locator("#compact-room .room-hidden-label")).to_have_text("Hidden")
                revived = page.locator("#room-id").input_value()
                assert revived != room_id
                accounts = stack.api.call("GET", f"/v1/rooms/{revived}/visible-to", stack.reader.token)["accounts"]
                assert {account["username"] for account in accounts} == {"reader", LONG_NAME}
