"""Deterministic barriers for the desktop's preview and history responses."""

from time import time
from urllib.parse import parse_qs

import pytest

from tests.scenarios._desktop_renderer import (
    desktop_route,
    message_anchor,
    room_card,
    view_on_next_frame,
)
from tests.scenarios._scenario_browser import browser_page

ORIGIN = "http://127.0.0.1:41831"
ALPHA = "3606be57-6b1e-43bf-b45a-0692d72ba03a"
BETA = "3606be57-6b1e-43bf-b45a-0692d72ba03b"


class ControlledRooms:
    def __init__(self):
        self.session = {
            "id": "reader",
            "member_id": "reader",
            "state": "ready",
            "label": "Reader",
            "harness": "codex",
        }
        self.scopes = {
            room: {
                "room": room,
                "session": "reader",
                "member_id": "reader",
                "current": 1,
                "acknowledged": 1,
                "membership_id": f"join-{room}",
            }
            for room in (ALPHA, BETA)
        }
        self.connection = "live"
        self.revision = 1
        self.latest = {ALPHA: 40, BETA: 40}
        self.hold_refreshes = False
        self.held = []
        self.older = []
        self.ordered_requests = []

    def chat(self, room, *, before=None, after=None):
        label = "Alpha" if room == ALPHA else "Beta"
        last = self.latest[room] if before is None else int(before) - 1
        first = max(1, last - 19) if after is None else int(after) + 1
        return {
            "state": "ready",
            "board": self.scopes[room],
            "history_policy": "retained",
            "older": str(first) if first > 1 else None,
            "messages": [
                {"id": str(i), "sender": label, "text": f"{label} message {i:02}"}
                for i in range(first, last + 1)
            ],
        }

    def roster(self, room):
        name = "Alpha" if room == ALPHA else "Beta"
        return {
            "state": "ready",
            "current": 1,
            "history_policy": "retained",
            "members": [
                {
                    "id": f"peer-{name}",
                    "role": f"{name} peer",
                    "acknowledged": 1,
                    "presence": {
                        "state": "online",
                        "observed_at": "2026-12-01T00:00:00Z",
                        "age_ms": 500,
                    },
                }
            ],
        }

    def preview(self, after=None):
        return {
            "state": "ready",
            "revision": str(self.revision),
            "reset": after is None,
            "scopes": list(self.scopes.values()),
            "invalidated": [],
            "previews": [
                {**scope, "chat": self.chat(room), "members": self.roster(room)}
                for room, scope in self.scopes.items()
                if str(self.revision) != after
            ],
        }

    def send(self, room):
        self.latest[room] += 1
        self.revision += 1

    def __call__(self, route, url):
        params = {key: values[0] for key, values in parse_qs(url.query).items()}
        room = params.get("room", ALPHA)
        self.ordered_requests.append((url.path, params))
        match url.path:
            case "/api/workspace":
                body = {
                    "connection": self.connection,
                    "sessions": [self.session],
                    "directory_available": True,
                    "workspace_poll_supported": True,
                    "room_previews_supported": True,
                    "offline_expires_at": int(time()) + 120,
                    "rooms": [
                        {
                            "id": identifier,
                            "name": name,
                            "memberships": [self.scopes[identifier]],
                        }
                        for identifier, name in [
                            (ALPHA, "Alpha room"),
                            (BETA, "Beta room"),
                        ]
                    ],
                }
            case "/api/room-previews":
                body = self.preview(params.get("after"))
            case "/api/room" if "before" in params:
                self.older.append((route, room, params))
                return
            case "/api/room" | "/api/room-members" if (
                room == BETA and self.connection != "live"
            ):
                body = {"state": "unavailable"}
            case "/api/room":
                body = self.chat(room, after=params.get("after"))
            case "/api/room-members":
                body = self.roster(room)
            case _:
                body = {"state": "unavailable"}
        if self.hold_refreshes and url.path in {
            "/api/room",
            "/api/room-members",
            "/api/room-previews",
        }:
            self.held.append((url.path, params, route, body))
        else:
            route.fulfill(json=body)


def open_alpha(page, expect, rooms):
    desktop_route(page, ORIGIN, rooms)
    page.goto(ORIGIN + "/")
    room_card(page, ALPHA).press("Enter")
    expect(page.get_by_text("Alpha message 40", exact=True)).to_be_visible()
    expect(page.locator("#roster [data-presence=online]")).to_have_text("Online")


@pytest.mark.scenario(
    "NS-31A", "Unopened warm room paints both panes while refresh replies wait"
)
def test_unopened_warm_room_paints_with_refreshes_held():
    rooms = ControlledRooms()
    with browser_page(ORIGIN) as (page, expect):
        open_alpha(page, expect, rooms)
        rooms.hold_refreshes = True
        painted = view_on_next_frame(room_card(page, BETA))
        assert "Beta message 40" in painted["messages"]
        assert "Alpha message" not in painted["messages"]
        assert painted["members"] == {"peer-Beta": "online"}

        # Prove the renderer is actually waiting on a refresh while both panes remain visible.
        page.evaluate('window.dispatchEvent(new Event("focus"))')
        for _ in range(100):
            if any(path == "/api/room-previews" for path, _, _, _ in rooms.held):
                break
            page.wait_for_timeout(50)
        assert any(path == "/api/room-previews" for path, _, _, _ in rooms.held)
        expect(page.get_by_text("Beta message 40", exact=True)).to_be_visible()
        expect(page.locator("#roster [data-presence=online]")).to_have_text("Online")
        assert not any(
            path == "/api/room-members" and params.get("room") == BETA
            for path, params in rooms.ordered_requests
        )


@pytest.mark.scenario(
    "NS-31B",
    "A delayed preview for a departed view preserves the current room and its badges",
)
def test_delayed_preview_cannot_change_the_visible_room():
    rooms = ControlledRooms()
    with browser_page(ORIGIN) as (page, expect):
        open_alpha(page, expect, rooms)
        rooms.hold_refreshes = True
        rooms.send(ALPHA)
        with page.expect_request(lambda request: "/api/room-previews?" in request.url):
            page.evaluate('window.dispatchEvent(new Event("focus"))')
        page.wait_for_function("true")
        assert rooms.held
        painted = view_on_next_frame(room_card(page, BETA))
        assert painted["members"] == {"peer-Beta": "online"}

        page.evaluate("""() => {
          window.wrongRoomRendered = false;
          const messages = document.querySelector("#messages");
          const roster = document.querySelector("#roster");
          const observer = new MutationObserver(() => requestAnimationFrame(() => {
            window.wrongRoomRendered ||= messages.textContent.includes("Alpha message") ||
              Boolean(roster.querySelector('[data-member="peer-Alpha"]'));
          }));
          for (const pane of [messages, roster]) observer.observe(pane, {childList: true, subtree: true});
        }""")
        rooms.send(BETA)
        rooms.hold_refreshes = False
        for _, _, route, body in rooms.held:
            route.fulfill(json=body)

        # The next preview includes Beta's update only after the held result completes.
        page.evaluate('window.dispatchEvent(new Event("focus"))')
        expect(page.get_by_text("Beta message 41", exact=True)).to_be_visible(
            timeout=15000
        )
        expect(page.locator("#messages")).not_to_contain_text("Alpha message")
        assert not page.evaluate("window.wrongRoomRendered")
        expect(page.locator("#roster [data-member=peer-Beta] .presence")).to_have_text(
            "Online"
        )


@pytest.mark.scenario(
    "NS-31C", "A 20-message prepend preserves the viewport while new chat arrives"
)
def test_older_history_is_single_flight_and_preserves_the_anchor():
    rooms = ControlledRooms()
    with browser_page(ORIGIN) as (page, expect):
        open_alpha(page, expect, rooms)
        scroll = page.locator("#chat-scroll")
        scroll.hover()
        with page.expect_request(lambda request: "before=" in request.url):
            page.mouse.wheel(0, -10000)
        anchor = message_anchor(page)
        assert anchor is not None
        # Scroll and use the accessible action while the first cursor is pending.
        scroll.evaluate('node => node.dispatchEvent(new Event("scroll"))')
        page.locator("#older").evaluate("button => button.click()")
        rooms.send(ALPHA)
        with page.expect_request(lambda request: "/api/room-previews?" in request.url):
            page.evaluate('window.dispatchEvent(new Event("focus"))')
        expect(page.get_by_text("Alpha message 41", exact=True)).to_be_attached()
        assert len(rooms.older) == 1
        pending, room, params = rooms.older[0]
        assert params == {
            "room": ALPHA,
            "session": "reader",
            "before": "21",
            "limit": "20",
        }
        entry, offset = message_anchor(page)
        assert entry == anchor[0]
        assert offset == pytest.approx(anchor[1], abs=1)
        pending.fulfill(json=rooms.chat(room, before="21"))
        expect(page.get_by_text("Alpha message 01", exact=True)).to_be_attached()
        entry, offset = message_anchor(page, anchor[0])
        assert entry == anchor[0]
        assert offset == pytest.approx(anchor[1], abs=1)
        expect(page.locator("#messages > article")).to_have_count(41)
        expect(page.locator("#older")).to_be_hidden()


@pytest.mark.scenario(
    "NS-31D", "Offline entry honors saved access instead of opening an unseen warm room"
)
def test_offline_entry_cannot_use_a_previously_unseen_warm_room():
    rooms = ControlledRooms()
    with browser_page(ORIGIN) as (page, expect):
        open_alpha(page, expect, rooms)
        assert not any(
            params.get("room") == BETA
            for path, params in rooms.ordered_requests
            if path == "/api/room"
        )
        rooms.connection = "connecting"
        page.evaluate('window.dispatchEvent(new Event("focus"))')
        expect(page.locator("#connection")).to_have_text("Connecting")

        with page.expect_request(
            lambda request: "/api/room?" in request.url and BETA in request.url
        ):
            painted = view_on_next_frame(room_card(page, BETA))
        assert "Beta message" not in painted["messages"]
        assert "peer-Beta" not in painted["members"]
        expect(page.locator("#chat-status")).to_contain_text("temporarily unavailable")
        expect(page.locator("#messages")).not_to_contain_text("Beta message")
        expect(page.locator('#roster [data-member="peer-Beta"]')).to_have_count(0)
