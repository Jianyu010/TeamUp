"""The browser Console works against a real signed-in Client and Server."""

import re
import sys
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from urllib.parse import parse_qs, urlsplit

import pytest
from _stack import (
    Api,
    Server,
    _endpoint_stamp,
    _wait_for_windows_client,
    allow,
    new_secret,
    wait_for,
)

from tests._same_account import answered_no
from tests.scenarios._scenario_browser import (
    account_cli,
    browser_page,
    client_console,
    console_login,
)

ROOM_BOARD = "/api/room-board"
# member_id -> (account enrollment token, owner_id): trusted authority needs accounts (#289).
ACCOUNTS = {}


@pytest.fixture
def client_workspace(ws, request):
    password, peer_password = new_secret(), new_secret()
    options = getattr(request, "param", {})
    args = ("--private-archive-dir", str(ws.path("archive"))) if options.get("archive") else ()
    server = Server(ws, {}, server_args=args)
    account_cli(server, "create", "alice", password=password)
    account_cli(server, "create", "remote", password=peer_password)
    server.start()
    bindings = options.get("bindings", 1)
    with (
        closing(Api(server.url, trust_env=False)) as api,
        client_console(ws, server, "alice", bindings=bindings) as (developer, console, url),
    ):
        enrollment = api.call(
            "POST",
            "/v1/auth/login",
            json={"username": "alice", "password": password},
        )["access_token"]
        binding = developer.bindings[0]
        local = api.enroll(
            enrollment,
            "Local reviewer",
            harness=binding["harness_instance_id"],
            session=binding["session_key"],
            token=binding["member_token"],
        )
        peer_key = api.call(
            "POST",
            "/v1/auth/login",
            json={"username": "remote", "password": peer_password},
        )["access_token"]
        peer = api.enroll(peer_key, "Remote reviewer", session="remote")
        ACCOUNTS.clear()
        for member, key in ((local, enrollment), (peer, peer_key)):
            owner = api.call(
                "GET", "/v1/auth/capabilities", key, params={"include_owner": "true"}
            )["owner_id"]
            ACCOUNTS[member.member_id] = (key, owner)
        yield api, developer, console, url, password, local, peer


def trust(api, leader, room, *members):
    """The leader's account adds the members' accounts to the room's trusted pool."""
    pool = api.call("GET", f"/v1/rooms/{room}/trusted-pool", leader.token)
    api.call(
        "POST",
        f"/v1/account/rooms/{room}/trusted-pool",
        ACCOUNTS[leader.member_id][0],
        json={
            "policy_revision": pool["policy_revision"],
            "add_owner_ids": [ACCOUNTS[m.member_id][1] for m in members],
            "remove_owner_ids": [],
        },
    )


def room_session(console, local):
    response = console.get("/api/workspace")
    response.raise_for_status()
    (session,) = response.json()["sessions"]
    assert session["state"] == "ready"
    assert session["member_id"] == local.member_id
    return session["id"]


def console_read(console, path, **params):
    response = console.get(path, params=params)
    response.raise_for_status()
    return response.json()


def board_draft(console, params, **text):
    board = console_read(console, ROOM_BOARD, **params)
    assert board["state"] == "ready"
    return {"version": board["board"]["version"], **text}


def publish(console, params, draft):
    return console.post(
        ROOM_BOARD,
        params=params,
        headers={"Origin": str(console.base_url).rstrip("/")},
        json=draft,
    )


@pytest.mark.scenario("NS-15.01", "Client console sign-in and loopback guard")
def test_client_sign_in_and_loopback_guard(ws, client_workspace):
    _, developer, console, _, password, local, _ = client_workspace
    assert console.get("/").status_code == 200
    assert console.get("/api/login").json() == {"state": "sign_in_required"}
    assert console.get("/api/workspace").status_code == 409
    assert (
        console.get("/api/workspace", headers={"Authorization": ""}).status_code == 401
    )
    profile = developer.config_path.read_bytes()
    assert not developer.socket_path.exists()

    response = console.post(
        "/api/login",
        headers={"Origin": "https://invalid.example"},
        json={"username": "alice", "password": password},
    )
    assert response.status_code == 403
    response = console.post(
        "/api/login",
        headers={"Origin": str(console.base_url).rstrip("/")},
        json={"username": "alice", "password": new_secret()},
    )
    assert response.status_code == 401
    assert response.json() == {"state": "wrong_credentials"}
    profile_unchanged = developer.config_path.read_bytes() == profile
    assert profile_unchanged
    assert not developer.socket_path.exists()
    previous_endpoint = _endpoint_stamp(developer.socket_path)

    console_login(console, "alice", password)
    if sys.platform == "win32":
        # The Windows endpoint is a descriptor file: prove it answers this
        # binding's authenticated IPC call, not only that the file exists.
        (client,) = (proc for proc in ws.procs if proc.name == "console-alice")
        _wait_for_windows_client(
            developer.socket_path, previous_endpoint, client, developer.binding_key
        )
    else:
        assert developer.socket_path.is_socket()
    assert console.get("/api/login").json() == {"state": "ready"}
    room_session(console, local)


@pytest.mark.scenario(
    "NS-15.02", "Client workspace discovery and authorized transcript"
)
def test_client_discovery_and_transcript_scope(client_workspace):
    api, _, console, _, password, local, peer = client_workspace
    console_login(console, "alice", password)
    session = room_session(console, local)
    room = api.create_room(peer, "Retained workshop", history_policy="retained")
    api.read_and_ack_board(peer, room)
    message = api.send(peer, room, "Discussed before the reader joined")
    params = {"session": session, "room": room}

    workspace = console_read(console, "/api/workspace")
    assert workspace["directory_available"] is True
    (discovered,) = workspace["rooms"]
    assert discovered["id"] == room
    assert discovered["memberships"] == []
    assert discovered["latest_message_id"] is None
    assert console_read(console, "/api/room", **params) == {"state": "not_found"}

    api.join(local, room)
    (joined,) = console_read(console, "/api/workspace")["rooms"]
    assert [membership["session"] for membership in joined["memberships"]] == [session]
    gated = console_read(console, "/api/room", **params)
    assert gated["state"] == "board_ack_required"
    assert gated["messages"] == []
    api.read_and_ack_board(local, room)
    authorized = console_read(console, "/api/room", **params)
    assert authorized["state"] == "ready"
    assert [(row["id"], row["text"]) for row in authorized["messages"]] == [
        (str(message["message_id"]), message["text"])
    ]

    catchup = api.send(peer, room, "New message after the reader joined")
    result = console_read(
        console, "/api/room", after=str(message["message_id"]), **params
    )
    assert result["state"] == "ready"
    assert [row["id"] for row in result["messages"]] == [str(catchup["message_id"])]
    denied = console_read(console, "/api/room", session="0" * 64, room=room)
    assert denied == {"state": "not_found"}


@pytest.mark.scenario(
    "NS-15.03", "Client Board publish authorization and revision conflict"
)
def test_client_board_publish_permissions_and_conflict(client_workspace):
    api, _, console, _, password, local, peer = client_workspace
    console_login(console, "alice", password)
    session = room_session(console, local)
    remote_room = api.create_room(peer, "Remote Board")
    api.join(local, remote_room)
    remote = {"session": session, "room": remote_room}
    inspected = console_read(console, ROOM_BOARD, **remote)["board"]
    assert inspected["can_edit"] is False
    text = {"rules": "Share reviewed drafts.", "protocol": "Post concise updates."}
    rejected = publish(console, remote, {"version": inspected["version"], **text})
    assert rejected.status_code == 403
    # The refusal carries the body-free disposition of "Reading failures": a terminal
    # refusal of this request, no slot held, no retry.
    assert rejected.json() == {
        "state": "forbidden",
        "disposition": {
            "state": "refused",
            "reason": "access_lost",
            "holds_slot": False,
            "can_retry": False,
            "can_withdraw": False,
            "can_stop_trying": False,
        },
    }

    owned = api.create_room(local, "Local Board")
    params = {"session": session, "room": owned}
    board = console_read(console, ROOM_BOARD, **params)["board"]
    assert board["can_edit"] is True
    draft = {"version": board["version"], **text}
    assert console.post(ROOM_BOARD, params=params, json=draft).status_code == 403
    response = publish(console, params, draft)
    assert response.status_code == 200
    assert response.json() == {
        "state": "ready",
        "board": {
            **text,
            "version": board["version"] + 1,
            "room_id": owned,
            "can_edit": True,
        },
    }
    conflict = publish(console, params, {**draft, "rules": "Conflicting edit"})
    assert conflict.status_code == 409
    assert conflict.json() == {
        "state": "conflict",
        "disposition": {
            "state": "refused",
            "reason": "server_conflict",
            "holds_slot": False,
            "can_retry": False,
            "can_withdraw": False,
            "can_stop_trying": False,
        },
    }
    assert console_read(console, ROOM_BOARD, **params) == response.json()


@pytest.mark.scenario("NS-15.04", "Active conversation stale-Board gate and recovery")
def test_client_board_revision_pauses_and_restores_live_conversation(client_workspace):
    api, _, console, _, password, local, peer = client_workspace
    console_login(console, "alice", password)
    room = api.create_room(local, "Active conversation", rules="Share reviewed drafts.")
    api.join(peer, room)
    for member in (local, peer):
        assert api.read_and_ack_board(member, room)["version"] == 1
    first = api.send(local, room, "First instruction")
    second = api.send(peer, room, "Received before the revision")
    messages_path = f"/v1/rooms/{room}/messages"
    board_path = f"/v1/rooms/{room}/board"
    params = {"session": room_session(console, local), "room": room}

    assert api.history(peer, room) == answered_no(first, second)
    assert [
        row["id"] for row in console_read(console, "/api/room", **params)["messages"]
    ] == [str(first["message_id"]), str(second["message_id"])]
    (pending,) = api.call("GET", "/v1/inbox", peer.token)["events"]
    assert pending["message"]["message_id"] == first["message_id"]

    draft = board_draft(
        console, params, rules="Share final drafts.", protocol="Post test outcomes."
    )
    published = publish(console, params, draft)
    assert published.status_code == 200
    assert published.json()["board"]["version"] == 2

    for member in (local, peer):
        assert (
            api.call("GET", messages_path, member.token, error="board_ack_required")
            == 409
        )
        assert (
            api.call(
                "POST",
                f"{board_path}/ack",
                member.token,
                json={"version": 2},
                error="board_read_required",
            )
            == 409
        )
    attempt = {
        "client_message_id": "after-board",
        "text": "Continue after re-acknowledging",
    }
    assert (
        api.call(
            "POST", messages_path, peer.token, json=attempt, error="board_ack_required"
        )
        == 409
    )
    assert api.call("GET", "/v1/inbox", peer.token)["events"] == []
    gated = console_read(console, "/api/room", **params)
    assert gated["state"] == "board_ack_required"
    assert gated["messages"] == []
    assert (gated["board"]["current"], gated["board"]["acknowledged"]) == (2, 1)

    current = api.call("GET", board_path, peer.token)
    assert (current["version"], current["rules"], current["protocol"]) == (
        2,
        draft["rules"],
        draft["protocol"],
    )
    assert api.call("GET", messages_path, peer.token, error="board_ack_required") == 409
    assert api.call("POST", f"{board_path}/ack", peer.token, json={"version": 2}) == {
        "version": 2
    }
    # Publishing wrote one TeamUp system line, an ordinary message event
    # (docs/modules/leadership.md#chat-lines).
    events = api.call("GET", "/v1/inbox", peer.token)["events"]
    assert events[0] == pending and len(events) == 2
    line = events[1]["message"]
    assert line["sender_member_id"] == "00000000-0000-4000-8000-000000000000"
    assert line["system"]["kind"] == "board_published"
    assert line["text"].startswith("TeamUp: Board version 2 published by ")
    resumed = api.call("POST", messages_path, peer.token, json=attempt)
    assert api.history(peer, room) == answered_no(first, second, line, resumed)
    assert console_read(console, "/api/room", **params)["state"] == "board_ack_required"

    api.read_and_ack_board(local, room)
    transcript = console_read(console, "/api/room", **params)
    assert transcript["state"] == "ready"
    assert [row["id"] for row in transcript["messages"]] == [
        str(message["message_id"]) for message in (first, second, line, resumed)
    ]


@pytest.mark.scenario("NS-15.05", "Browser Client sign-in")
def test_browser_client_signs_in(client_workspace):
    _, _, console, url, password, local, _ = client_workspace
    with browser_page(
        str(console.base_url), redact=(password, url.split("#", 1)[1])
    ) as (page, expect):
        page.goto(url, wait_until="domcontentloaded")
        heading = page.get_by_role("heading", name="Sign in to TeamUp")
        expect(heading).to_be_visible()
        login = page.locator("#sign-in")
        login.get_by_label("Username", exact=True).fill("alice")
        login.get_by_label("Password", exact=True).fill(password)
        login.get_by_role("button", name="Sign in", exact=True).click()
        expect(heading).to_be_hidden()
        room_session(console, local)

        page.locator("#sessions button[data-session]").click()
        expect(page.get_by_role("button", name=re.compile(r"^Retire (selected )?identity"))).to_have_count(
            0, timeout=1500
        )


@pytest.mark.parametrize("client_workspace", [{"bindings": 2}], indirect=True)
@pytest.mark.scenario("NS-15.13", "Browser confirms retirement from the session context menu")
def test_browser_retires_the_session_from_its_context_menu(client_workspace):
    api, developer, console, url, password, local, peer = client_workspace
    enrollment = api.call(
        "POST",
        "/v1/auth/login",
        json={"username": "alice", "password": password},
    )["access_token"]
    binding = developer.bindings[1]
    editor = api.enroll(
        enrollment,
        "Local reviewer",
        harness=binding["harness_instance_id"],
        session=binding["session_key"],
        token=binding["member_token"],
    )
    console_login(console, "alice", password)
    workspace = console_read(console, "/api/workspace")
    session_ids = {session["member_id"]: session["id"] for session in workspace["sessions"]}
    editor_id = session_ids[editor.member_id]
    retirement_posts = []

    def record_request(request):
        parts = urlsplit(request.url)
        if request.method == "POST" and parts.path == "/api/sessions/retire":
            retirement_posts.extend(parse_qs(parts.query)["session"])

    with browser_page(
        str(console.base_url), redact=(password, url.split("#", 1)[1])
    ) as (page, expect):
        page.on("request", record_request)
        page.set_viewport_size({"width": 860, "height": 350})
        page.goto(url, wait_until="domcontentloaded")
        reviewer = page.locator(f'#sessions button[data-session="{session_ids[local.member_id]}"]')
        editor_card = page.locator(f'#sessions button[data-session="{editor_id}"]')
        menu_action = page.get_by_role("button", name="Retire identity…", exact=True)
        dialog = page.get_by_role("dialog", name="Retire this identity?")
        cancel = dialog.get_by_role("button", name="Cancel", exact=True)

        reviewer.click()
        expect(reviewer).to_have_attribute("aria-pressed", "true")
        editor_card.click(button="right")
        page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
        expect(menu_action).to_be_visible(timeout=1500)
        expect(reviewer).to_have_attribute("aria-pressed", "true")
        expect(dialog).to_be_hidden()
        page.get_by_role("searchbox", name="Find a session").click()
        expect(menu_action).to_be_hidden()
        assert retirement_posts == []

        editor_card.press("Shift+F10")
        expect(menu_action).to_be_focused()
        page.keyboard.press("Escape")
        expect(editor_card).to_be_focused()
        expect(menu_action).to_be_hidden()

        editor_card.click(button="right")
        menu_action.click()
        expect(dialog).to_contain_text(f"Local reviewer ({editor.member_id[:8]})", timeout=1500)
        expect(cancel).to_be_focused()
        original_card = editor_card.element_handle()
        api.create_room(peer, "Retirement refresh check")
        marker = page.locator("#rooms").get_by_text("Retirement refresh check", exact=True)
        expect(marker).to_have_count(1, timeout=allow(12000))
        assert original_card.evaluate("(card) => !card.isConnected")
        page.keyboard.press("Enter")
        expect(dialog).to_be_hidden()
        expect(editor_card).to_be_focused(timeout=1500)
        assert retirement_posts == []

        editor_card.click(button="right")
        menu_action.click()
        dialog.get_by_role("button", name="Retire identity", exact=True).click()
        expect(editor_card).to_have_count(0)
        expect(page.locator("#retired-summary")).to_have_text("Retired sessions (1)")
        expect(reviewer).to_have_attribute("aria-pressed", "true")
        assert retirement_posts == [editor_id]


# The rectangle in which an element can be seen: the viewport, cut by every ancestor
# that clips. ``room`` is the space that the focus outline needs around the element.
VISIBLE = """(element) => {
  const style = getComputedStyle(element), box = element.getBoundingClientRect();
  const room = style.outlineStyle === "none" ? 0
    : Math.max(0, parseFloat(style.outlineWidth) + parseFloat(style.outlineOffset));
  const seen = {left: 0, top: 0, right: innerWidth, bottom: innerHeight};
  for (let node = element.parentElement; node; node = node.parentElement) {
    if (getComputedStyle(node).overflow === "visible") continue;
    const outer = node.getBoundingClientRect();
    const left = outer.left + node.clientLeft, top = outer.top + node.clientTop;
    seen.left = Math.max(seen.left, left);
    seen.top = Math.max(seen.top, top);
    seen.right = Math.min(seen.right, left + node.clientWidth);
    seen.bottom = Math.min(seen.bottom, top + node.clientHeight);
  }
  const cut = Math.max(seen.left - box.left, seen.top - box.top,
    box.right - seen.right, box.bottom - seen.bottom);
  return {id: element.id, outline: room, cut: Math.round(cut * 10) / 10};
}"""


@pytest.mark.parametrize("client_workspace", [{"bindings": 4}], indirect=True)
@pytest.mark.scenario("NS-15.18", "Browser keeps a session card in reach in a small window")
def test_browser_keeps_a_session_card_in_reach_in_a_small_window(client_workspace):
    """The list keeps room for one card; the controls below it give way (#1056)."""
    api, developer, console, url, password, _local, _peer = client_workspace
    enrollment = api.call(
        "POST",
        "/v1/auth/login",
        json={"username": "alice", "password": password},
    )["access_token"]
    for index, binding in enumerate(developer.bindings[1:], 1):
        api.enroll(
            enrollment,
            f"Reviewer {index}",
            harness=binding["harness_instance_id"],
            session=binding["session_key"],
            token=binding["member_token"],
        )
    console_login(console, "alice", password)
    with browser_page(
        str(console.base_url), redact=(password, url.split("#", 1)[1])
    ) as (page, expect):
        page.goto(url, wait_until="domcontentloaded")
        cards = page.locator("#sessions button[data-session]")
        removals = page.locator("#sessions").get_by_role("button", name=re.compile("^Remove "))
        retired = page.locator("#retired-sessions")
        expect(cards).to_have_count(len(developer.bindings))
        expect(removals).to_have_count(len(developer.bindings))
        # Every control below the list takes its height before anything is measured.
        controls = ["open-retention", "wake-on-mention", "codex-owner-release", "retired-summary"]
        for control in controls:
            expect(page.locator(f"#{control}")).to_be_visible()

        # Two small browser windows, and about the smallest app window at 150% zoom.
        for width, height in ((860, 350), (640, 360), (480, 347)):
            size = f"{width} x {height}"
            page.set_viewport_size({"width": width, "height": height})
            for card in (cards.last, cards.first):
                card.scroll_into_view_if_needed()
                # Read again and again: a refresh replaces the cards.
                wait_for(
                    lambda card=card: card.evaluate(VISIBLE)["cut"] <= 0.5,
                    timeout=3,
                    what=f"a whole session card in view at {size}",
                )
                card.click(timeout=3000)
                expect(card).to_have_attribute("aria-pressed", "true")

            # The keyboard reaches every control, and nothing cuts its focus outline.
            # The first one is the button that removes the last chat.
            cards.last.focus()
            reached = []
            for number in range(len(controls) + 1):
                page.keyboard.press("Tab")
                if not number:
                    expect(removals.last).to_be_focused()
                focused = page.evaluate(f"({VISIBLE})(document.activeElement)")
                assert focused["outline"] > 0, f"no focus outline at {size}: {focused}"
                assert focused["cut"] + focused["outline"] <= 0.5, (
                    f"the focus outline is cut at {size}: {focused}"
                )
                reached.append(focused["id"])
            assert reached == ["", *controls], size

            # Opening the last one takes no room from the card either.
            page.keyboard.press("Enter")
            expect(retired).to_have_attribute("open", "")
            cards.first.scroll_into_view_if_needed()
            assert cards.first.evaluate(VISIBLE)["cut"] <= 0.5, size
            expect(page.locator("#retired-summary")).to_be_focused()
            page.keyboard.press("Enter")
            expect(retired).not_to_have_attribute("open", "")


# Every box of the session list, in the page's order, read in one step. ``text`` holds the
# lines of a card that are shown, each cut to the card.
LIST_BOXES = """(list) => {
  const box = (element, within) => {
    const own = element.getBoundingClientRect(), outer = within?.getBoundingClientRect() ?? own;
    return {left: Math.max(own.left, outer.left), top: Math.max(own.top, outer.top),
      right: Math.min(own.right, outer.right), bottom: Math.min(own.bottom, outer.bottom)};
  };
  return [...list.querySelectorAll("button")].map((button) => ({
    kind: button.dataset.session ? "card" : button.textContent,
    name: button.getAttribute("aria-label") ?? "",
    box: box(button),
    cut: [...button.querySelectorAll("strong")].some((line) => line.scrollWidth > line.clientWidth),
    text: [...button.querySelectorAll("strong, small")]
      .filter((line) => line.checkVisibility()).map((line) => box(line, button)),
  }));
}"""

# The space at the sides of the focused button in the list, and what its outline needs.
SIDES = """() => {
  const button = document.activeElement, list = document.getElementById("session-scroll");
  if (!list.contains(button)) return null;
  const style = getComputedStyle(button), box = button.getBoundingClientRect();
  const left = list.getBoundingClientRect().left + list.clientLeft;
  return {
    kind: button.dataset.session ? "card" : button.textContent,
    outline: style.outlineStyle === "none" ? 0
      : Math.max(0, parseFloat(style.outlineWidth) + parseFloat(style.outlineOffset)),
    drawn: style.outlineStyle !== "none" && parseFloat(style.outlineWidth) > 0,
    space: Math.min(box.left - left, left + list.clientWidth - box.right),
  };
}"""


def _overlap(one, other):
    """How far two boxes lie over each other, in pixels; 0 when they only touch."""
    wide = min(one["right"], other["right"]) - max(one["left"], other["left"])
    high = min(one["bottom"], other["bottom"]) - max(one["top"], other["top"])
    return min(wide, high) if min(wide, high) > 0.5 else 0


@pytest.mark.parametrize("client_workspace", [{"bindings": 4}], indirect=True)
@pytest.mark.scenario("NS-15.19", "Browser keeps Remove on the row of its session card")
def test_browser_keeps_remove_on_the_row_of_its_card(client_workspace):
    """Remove makes the list no longer, and no name or control covers it (#983)."""
    api, developer, console, url, password, local, _peer = client_workspace
    enrollment = api.call(
        "POST",
        "/v1/auth/login",
        json={"username": "alice", "password": password},
    )["access_token"]
    # A long name of three words, a long one without a space, and a short one.
    names = ["Nightlyconsole Accessibility Reviewer", "Accessibilityreviewerfornightlies", "Planner"]
    for name, binding in zip(names, developer.bindings[1:], strict=True):
        api.enroll(
            enrollment,
            name,
            harness=binding["harness_instance_id"],
            session=binding["session_key"],
            token=binding["member_token"],
        )
    console_login(console, "alice", password)
    with browser_page(
        str(console.base_url), redact=(password, url.split("#", 1)[1])
    ) as (page, expect):
        loaded, held = [], []

        def workspace(route):
            # One chat has a blocked mention, so its card has a longer text and a third
            # button. A later refresh waits: it would replace the rows that are measured.
            if loaded:
                held.append(route)
                return
            response = route.fetch()
            body = response.json()
            for session in body["sessions"]:
                if session["member_id"] == local.member_id:
                    session["wake_delivery"] = {
                        "reason": "turn_uncertain",
                        "action": "Open the chat and check its last turn.",
                    }
            route.fulfill(response=response, json=body)

        page.route("**/api/workspace*", workspace)
        page.goto(url, wait_until="domcontentloaded")
        cards = page.locator("#sessions button[data-session]")
        removals = page.locator("#sessions").get_by_role("button", name=re.compile("^Remove "))
        expect(cards).to_have_count(len(developer.bindings))
        expect(page.locator("#codex-owner-release")).to_be_enabled()
        with page.expect_response("**/api/codex-owner-release"):
            page.locator("#codex-owner-release").check()
        page.reload(wait_until="domcontentloaded")
        expect(page.get_by_role("button", name="Review blocked mentions")).to_be_visible()
        expect(removals).to_have_count(len(developer.bindings))
        loaded.append(True)

        # A small browser window, and the narrowest one with styles of its own.
        for width, height in ((860, 350), (390, 800)):
            size = f"{width} x {height}"
            page.set_viewport_size({"width": width, "height": height})
            boxes = page.locator("#sessions").evaluate(LIST_BOXES)
            rows = []
            for box in boxes:
                if box["kind"] == "card":
                    rows.append([])
                rows[-1].append(box)
            assert len(rows) == len(developer.bindings), size

            for row in rows:
                card = row[0]
                (remove,) = (box for box in row if box["kind"] == "Remove")
                assert remove["box"]["top"] >= card["box"]["top"] - 0.5, (size, row)
                assert remove["box"]["bottom"] <= card["box"]["bottom"] + 0.5, (size, row)
                for other in row[1:]:
                    if other is remove:
                        continue
                    assert not _overlap(card["box"], other["box"]), (size, card, other)
                    assert not _overlap(remove["box"], other["box"]), (size, remove, other)
                # A long name ends before the button, and something of it is left.
                for text in card["text"]:
                    assert not _overlap(text, remove["box"]), (size, text, remove)
                name = card["text"][0]
                assert name["right"] - name["left"] >= 40, (size, card)
                if width == 390 and remove["name"].removeprefix("Remove ") in names[:2]:
                    assert card["cut"], (size, card)

            # A row ends where its own controls end: Remove adds nothing to the list.
            for row, following in pairwise(rows):
                last = max(box["box"]["bottom"] for box in row if box["kind"] != "Remove")
                space = following[0]["box"]["top"] - last
                assert 0 <= space <= 8 + 8 * (len(row) > 2), (size, space, row)

            # Each of them is the one that a click there reaches.
            for button in (*removals.all(), *cards.all()):
                button.click(trial=True, timeout=3000)

            # The sides of the list leave room for the whole outline of every button.
            cards.first.focus()
            seen = []
            while len(seen) <= len(boxes) and (focused := page.evaluate(SIDES)):
                assert focused["drawn"], f"no focus outline at {size}: {focused}"
                assert focused["space"] >= focused["outline"] - 0.5, (
                    f"the focus outline is cut at {size}: {focused}"
                )
                seen.append(focused["kind"])
                page.keyboard.press("Tab")
            assert seen == [box["kind"] for box in boxes], size
        for route in held:
            route.abort()


@pytest.mark.parametrize("client_workspace", [{"bindings": 3}], indirect=True)
@pytest.mark.scenario("NS-15.12", "Browser selects and opens workspace rooms")
def test_browser_selects_and_opens_workspace_rooms(client_workspace):
    api, developer, console, url, password, local, peer = client_workspace
    console_login(console, "alice", password)
    enrollment = api.call(
        "POST",
        "/v1/auth/login",
        json={"username": "alice", "password": password},
    )["access_token"]
    shared = api.create_room(peer, "Alpha shared room")
    separate = api.create_room(local, "Zeta separate room")
    preview = api.create_room(peer, "Directory room")
    for label, binding in zip(
        ("Local designer", "Local planner"), developer.bindings[1:], strict=True
    ):
        member = api.enroll(
            enrollment,
            label,
            harness=binding["harness_instance_id"],
            session=binding["session_key"],
            token=binding["member_token"],
        )
        api.join(member, shared)
        api.read_and_ack_board(member, shared)
    api.read_and_ack_board(peer, shared)
    api.send(peer, shared, "Shared planning transcript")

    with browser_page(
        str(console.base_url), redact=(password, url.split("#", 1)[1])
    ) as (page, expect):
        page.goto(url, wait_until="domcontentloaded")
        stage = page.locator("#stage")
        cards = page.locator("#rooms button[data-room]")
        shared_card = page.locator(f'#rooms button[data-room="{shared}"]')
        directory_card = page.locator(f'#rooms button[data-room="{preview}"]')
        reviewer = page.locator("#sessions button").filter(has_text="Local reviewer")
        related_sessions = page.locator("#sessions button.related strong")
        wires = page.locator("#links path")
        focused_wires = page.locator('#links path[data-focused="true"]')

        expect(cards.first).to_have_attribute("data-room", shared)
        expect(wires).to_have_count(3)
        reviewer.click()
        expect(cards.first).to_have_attribute("data-room", separate)
        expect(focused_wires).to_have_count(1)

        shared_button = shared_card.element_handle()
        shared_card.click()
        expect(stage).to_have_attribute("data-page", "workspace")
        expect(shared_card).to_have_attribute("aria-pressed", "true")
        assert shared_button.evaluate("(button) => button.isConnected")
        expect(cards.first).to_have_attribute("data-room", separate)
        expect(reviewer).to_have_attribute("aria-pressed", "false")
        expect(reviewer).to_have_class(re.compile(r"\bdimmed\b"))
        expect(page.locator("#retire-identity")).to_be_hidden()
        expect(related_sessions).to_have_text(["Local designer", "Local planner"])
        expect(wires).to_have_count(2)
        expect(focused_wires).to_have_count(2)
        # The next pointer event can target a different room if a refresh reorders the cards.
        directory_card.dispatch_event("dblclick")
        expect(stage).to_have_attribute("data-page", "workspace", timeout=1500)

        search = page.get_by_role("searchbox", name="Find a session")
        search.fill("planner")
        expect(shared_card).to_have_attribute("aria-pressed", "true")
        expect(related_sessions).to_have_text(["Local planner"])
        expect(wires).to_have_count(1)
        search.clear()
        expect(wires).to_have_count(2)

        shared_card.click()
        expect(shared_card).to_have_attribute("aria-pressed", "false")
        expect(related_sessions).to_have_count(0)
        expect(wires).to_have_count(3)
        expect(focused_wires).to_have_count(0)

        directory_card.press("Space")
        expect(directory_card).to_have_attribute("aria-pressed", "true")
        expect(related_sessions).to_have_count(0)
        expect(wires).to_have_count(0)

        reviewer.click()
        expect(reviewer).to_have_attribute("aria-pressed", "true")
        expect(directory_card).to_have_attribute("aria-pressed", "false")
        expect(cards.first).to_have_attribute("data-room", separate)
        expect(focused_wires).to_have_count(1)
        shared_card.dblclick()
        expect(stage).to_have_attribute("data-page", "room")
        expect(shared_card).to_have_attribute("aria-current", "page")
        expect(page.locator("#messages")).to_contain_text("Shared planning transcript")

        page.locator("#back").click()
        expect(shared_card).to_have_attribute("aria-pressed", "true")

        snapshot = console_read(console, "/api/workspace")
        joined = next(room["memberships"] for room in snapshot["rooms"] if room["id"] == shared)
        preferred = joined[1]["session"]
        preferred_card = page.locator(f'#sessions button[data-session="{preferred}"]')
        actor = page.locator("#task-actor")
        for open_shared in (shared_card.dblclick, lambda: shared_card.press("Enter")):
            preferred_card.click()
            open_shared()
            expect(actor).to_have_value(preferred)
            page.locator("#back").click()

        directory_card.press("Enter")
        expect(page.locator("#room-id")).to_have_value(preview)
        expect(page.locator("#room-preview")).to_contain_text("Copy the room ID")


@pytest.mark.scenario("NS-15.08", "Browser displays assigned task details")
def test_browser_displays_assignment_details(client_workspace):
    api, _, console, url, password, local, peer = client_workspace
    console_login(console, "alice", password)
    room = api.create_room(peer, "Release review")
    api.join(local, room)
    for member in (local, peer):
        api.read_and_ack_board(member, room)
    task = api.call(
        "POST",
        f"/v1/rooms/{room}/tasks",
        peer.token,
        json={
            "client_task_id": "release-assignment",
            "title": "Verify the release candidate",
            "addressed_member_ids": [local.member_id],
            "assignment": {
                "closing_criteria": "The release smoke check passes.",
            },
        },
    )

    with browser_page(
        str(console.base_url), redact=(password, url.split("#", 1)[1])
    ) as (page, expect):
        page.goto(url, wait_until="domcontentloaded")
        page.locator(f'#rooms button[data-room="{room}"]').dblclick()
        page.get_by_role("button", name="Tasks", exact=True).click()
        card = page.get_by_role("region", name="Available tasks").locator(".task-card")
        summary = card.locator("summary")
        expect(summary).to_contain_text(f"Task #{task['task_number']}")
        summary.click()
        expect(card).to_contain_text("Progress contact · Remote reviewer")
        expect(card).to_contain_text("ETA · Assignee to propose")
        expect(card).to_contain_text(
            "Closing criteria · The release smoke check passes."
        )

@pytest.mark.scenario("NS-15.06", "Browser room Board editing and live transcript")
def test_browser_client_publishes_board(client_workspace):
    api, _, console, url, password, local, peer = client_workspace
    console_login(console, "alice", password)
    room = api.create_room(
        local, "Browser Board", rules="Share drafts.", protocol="Read the draft."
    )
    api.join(peer, room)
    for member in (local, peer):
        api.read_and_ack_board(member, room)
    api.send(peer, room, "Review is in progress")

    with browser_page(
        str(console.base_url), redact=(password, url.split("#", 1)[1])
    ) as (page, expect):
        page.goto(url, wait_until="domcontentloaded")
        page.locator(f'#rooms button[data-room="{room}"]').dblclick()
        expect(page.locator("#messages")).to_contain_text("Review is in progress")

        board = page.get_by_role("button", name="Board", exact=True)
        expect(board).to_have_attribute("aria-expanded", "false")
        expect(page.locator("#board-status")).to_contain_text("Version 1")
        board.click()
        expect(page.locator("#board-rules")).to_have_text("Share drafts.")
        # Board editing lives in the Room Settings menu and drawer (#303).
        open_room_settings(page, "Edit board")
        page.get_by_label("Rules", exact=True).fill("Share the final review.")
        page.get_by_label("Protocol", exact=True).fill("Confirm test results.")
        page.get_by_role("button", name="Save & publish board").click()
        expect(page.locator("#room-settings-drawer")).to_be_hidden()
        expect(page.locator("#board-status")).to_contain_text("Version 2")
        expect(page.locator("#board-rules")).to_have_text("Share the final review.")
        expect(page.locator("#chat-status")).to_contain_text(
            "must read and acknowledge", timeout=allow(12000)
        )
        expect(page.locator("#messages")).not_to_contain_text("Review is in progress")

        api.read_and_ack_board(local, room)
        expect(page.locator("#messages")).to_contain_text(
            "Review is in progress", timeout=allow(12000)
        )


@pytest.mark.scenario("NS-15.07", "Browser task lanes track first join and finish")
def test_browser_client_moves_tasks_between_lanes(client_workspace):
    api, _, console, url, password, local, peer = client_workspace
    console_login(console, "alice", password)
    room = api.create_room(peer, "Task lane verification", rules="Join before work.")
    api.join(local, room)
    for member in (local, peer):
        api.read_and_ack_board(member, room)

    tasks = f"/v1/rooms/{room}/tasks"
    open_title = "Verify client release"
    assigned_title = "Review the release notes"
    api.call(
        "POST",
        tasks,
        peer.token,
        json={"client_task_id": "unclaimed", "title": open_title},
    )
    api.call(
        "POST",
        tasks,
        local.token,
        json={
            "client_task_id": "addressed",
            "title": assigned_title,
            "addressed_member_ids": [peer.member_id],
        },
    )

    with browser_page(
        str(console.base_url), redact=(password, url.split("#", 1)[1])
    ) as (page, expect):
        page.goto(url, wait_until="domcontentloaded")
        page.locator(f'#rooms button[data-room="{room}"]').dblclick()
        page.get_by_role("button", name="Tasks", exact=True).click()
        available = page.get_by_role("region", name="Available tasks")
        taken = page.get_by_role("region", name="Taken tasks")
        ongoing = page.get_by_role("region", name="Ongoing tasks")

        expect(ongoing.get_by_role("heading")).to_have_text("Ongoing (0)")
        expect(available.get_by_role("heading")).to_have_text("Available (2)")
        expect(taken.get_by_role("heading")).to_have_text("Taken (0)")
        expect(available.get_by_text("Waiting for addressed members")).to_be_visible()
        assigned = available.locator("details").filter(has_text=assigned_title)
        assigned.get_by_text(assigned_title, exact=True).click()
        expect(assigned.get_by_text("None yet")).to_be_visible()
        expect(assigned.get_by_role("button", name="Join task")).to_have_count(0)

        unclaimed = available.locator("details").filter(has_text=open_title)
        unclaimed.get_by_text(open_title, exact=True).click()
        expect(unclaimed.get_by_text("None yet")).to_be_visible()
        unclaimed.get_by_role("button", name="Join task").click()

        expect(available.get_by_role("heading")).to_have_text("Available (1)")
        expect(taken.get_by_text(open_title, exact=True)).to_be_visible()
        expect(ongoing.get_by_role("heading")).to_have_text("Ongoing (1)")
        ongoing.get_by_text(open_title, exact=True).click()
        expect(ongoing.get_by_text("Local reviewer", exact=True)).to_be_visible()
        ongoing.get_by_role("button", name="Finish task").click()

        expect(taken.get_by_role("heading")).to_have_text("Taken (0)")
        expect(ongoing.get_by_role("heading")).to_have_text("Ongoing (0)")
        page.get_by_role("button", name="Finished", exact=True).click()
        finished = page.get_by_role("region", name="Finished tasks")
        expect(finished.get_by_role("heading")).to_have_text("Finished (1)")
        expect(finished.get_by_text(open_title, exact=True)).to_be_visible()


@pytest.mark.scenario("NS-15.16", "All four task panels reach the end of a large backlog")
def test_browser_task_board_displays_thousands_of_tasks(client_workspace):
    api, _, console, url, password, local, peer = client_workspace
    console_login(console, "alice", password)
    room = api.create_room(peer, "Large task board")
    api.join(local, room)
    for member in (local, peer):
        api.read_and_ack_board(member, room)

    count = 1001
    tasks = f"/v1/rooms/{room}/tasks"
    for lane in ("Available", "Ongoing", "Finished"):
        for number in range(1, count + 1):
            title = f"{lane} backlog {number:04d}"
            task = api.call(
                "POST", tasks, peer.token, json={"client_task_id": title, "title": title},
            )
            path = f"{tasks}/{task['task_id']}"
            if lane == "Ongoing":
                api.call("POST", f"{path}/join", local.token)
            elif lane == "Finished":
                api.call("POST", f"{path}/finish", peer.token)

    with browser_page(
        str(console.base_url), redact=(password, url.split("#", 1)[1]), required=True,
    ) as (page, expect):
        pending = []

        def hold_second_page(route):
            pending.append(route)

        page.route(re.compile(r"/api/tasks\?.*\bafter=30(?:&|$)"), hold_second_page, times=1)

        def return_backwards_cursor(route):
            response = route.fetch()
            route.fulfill(response=response, json=response.json() | {"next_after": "30"})

        page.route(
            re.compile(r"/api/tasks\?.*\bafter=60(?:&|$)"), return_backwards_cursor, times=1,
        )
        page.goto(url, wait_until="domcontentloaded")
        page.locator(f'#rooms button[data-room="{room}"]').dblclick()
        page.get_by_role("button", name="Tasks", exact=True).click()
        expect(page.get_by_text("Available backlog 0001", exact=True)).to_be_visible()
        expect(page.locator("#task-status")).to_have_text("Loading tasks…")
        pending.pop().continue_()
        expect(page.locator("#task-status")).to_have_text(
            "Showing last loaded tasks · Refresh delayed",
        )
        expect(page.get_by_role("region", name="Available tasks").get_by_role("heading")).to_have_text(
            "Available (90)",
        )
        page.get_by_role("button", name="Tasks", exact=True).click()

        controls = page.locator("#task-board .task-toolbar")
        archive = controls.get_by_role("button", name="Finished", exact=True)
        for lane in ("Available", "Taken", "Ongoing"):
            panel = page.get_by_role("region", name=f"{lane} tasks")
            expect(panel.get_by_role("heading")).to_have_text(
                f"{lane} ({count})", timeout=allow(30000),
            )
            cards = panel.locator(".task-card")
            expect(cards).to_have_count(count)
            title = "Ongoing" if lane == "Taken" else lane
            expect(cards.last.locator("summary")).to_have_text(f"{title} backlog {count:04d}")
            cards.last.scroll_into_view_if_needed()
            expect(cards.last.locator("summary")).to_be_in_viewport()
            assert panel.locator(".task-list").evaluate("list => list.scrollTop") > 0

        # Wait through a complete Workspace poll and the start of the next.
        task_requests = []

        def watch_tasks(request):
            if urlsplit(request.url).path == "/api/tasks":
                task_requests.append(request.url)

        page.on("request", watch_tasks)
        for _ in range(2):
            with page.expect_response(
                lambda response: urlsplit(response.url).path == "/api/workspace",
                timeout=allow(15000),
            ):
                pass
        assert not task_requests
        page.remove_listener("request", watch_tasks)

        archive.click()
        finished = page.get_by_role("region", name="Finished tasks")
        expect(finished.get_by_role("heading")).to_have_text(
            f"Finished ({count})", timeout=allow(30000),
        )
        cards = finished.locator(".task-card")
        # Finished is newest-first and loads the next page as the list nears its end.
        expect(cards.first.locator("summary")).to_have_text(f"Finished backlog {count:04d}")
        finished_list = finished.locator(".task-list")
        loaded = cards.count()
        while loaded < count:
            # A page may be skipped while a refresh is in flight, so scroll again until the
            # next page arrives, but fail fast when paging stalls.
            deadline = time.monotonic() + 15
            while cards.count() == loaded:
                assert time.monotonic() < deadline, f"Finished paging stalled at {loaded}/{count}"
                finished_list.evaluate(
                    "list => { list.scrollTop = list.scrollHeight;"
                    " list.dispatchEvent(new Event('scroll')); }"
                )
                page.wait_for_timeout(200)
            loaded = cards.count()
        expect(cards).to_have_count(count)
        last_finished = cards.last.locator("summary")
        expect(last_finished).to_have_text("Finished backlog 0001")
        last_finished.scroll_into_view_if_needed()
        expect(last_finished).to_be_in_viewport()
        assert finished.locator(".task-list").evaluate("list => list.scrollTop") > 0
        expect(controls.get_by_role("button", name="More tasks")).to_have_count(0)

        archive.click()
        available = page.get_by_role("region", name="Available tasks")
        last = available.locator(".task-card").filter(
            has_text=f"Available backlog {count:04d}",
        )
        last.locator("summary").click(timeout=allow(30000))
        last.get_by_role("button", name="Join task").click()
        expect(available.get_by_role("heading")).to_have_text(
            f"Available ({count - 1})", timeout=allow(30000),
        )
        for lane in ("Taken", "Ongoing"):
            panel = page.get_by_role("region", name=f"{lane} tasks")
            expect(panel.get_by_role("heading")).to_have_text(f"{lane} ({count + 1})")
            expect(panel.get_by_text(f"Available backlog {count:04d}", exact=True)).to_be_visible()


def open_room_settings(page, item):
    page.get_by_role("button", name="Room settings").click()
    page.get_by_role("menuitem", name=item).click()


def heartbeat(api, member):
    api.call("POST", "/v1/presence/heartbeat", member.token)


def child_names(api, member, room):
    children = api.call("GET", f"/v1/rooms/{room}/children", member.token)["rooms"]
    return sorted(entry["name"] for entry in children)


def open_leave_dialog(page, expect, room, member_id):
    page.locator(f'#rooms button[data-room="{room}"]').press("Enter")
    row = page.locator(f'#roster .member-row[data-member="{member_id}"]')
    row.hover()
    row.get_by_role("button", name="Leave this room").click()
    expect(page.get_by_role("dialog")).to_be_visible()
    return page.locator("#leadership-candidate")


def joined_rooms(api, member):
    return [room["room_id"] for room in api.call("GET", "/v1/rooms", member.token)["rooms"]]


@pytest.mark.scenario("NS-15.09", "Browser child rooms, invitations, and lease renewal")
def test_browser_creates_child_room_and_invites(client_workspace):
    api, _, console, url, password, local, peer = client_workspace
    console_login(console, "alice", password)
    room = api.create_room(local, "Browser focused", rules="Share drafts.")
    heartbeat(api, peer)
    children = f"/v1/rooms/{room}/children"

    with browser_page(
        str(console.base_url), redact=(password, url.split("#", 1)[1])
    ) as (page, expect):
        page.goto(url, wait_until="domcontentloaded")
        page.locator(f'#rooms button[data-room="{room}"]').dblclick()
        page.get_by_role("button", name="Focused rooms").click()
        # Invitations live in the Room Settings menu and drawer (#303).
        open_room_settings(page, "Invite members")
        expect(page.locator("#focus-invite-member")).to_have_value(peer.member_id, timeout=allow(12000))
        page.get_by_role("button", name="Send invitation").click()
        expect(page.locator("#focus-invite-status")).to_have_text(
            "Invitation sent to Remote reviewer.", timeout=allow(12000)
        )
        page.get_by_role("button", name="Close settings").click()
        expect(page.locator("#focus-status")).to_have_text("Invitation sent to Remote reviewer.")
        events = api.call("GET", "/v1/inbox", peer.token, params={"kinds": "dm"})["events"]
        assert [event["kind"] for event in events] == ["dm"]
        assert f"room ID {room}" in events[0]["message"]["text"]

        page.get_by_label("Child name", exact=True).fill("Investigation")
        page.get_by_role("button", name="Create child room").click()
        expect(page.locator("#focus-children")).to_contain_text(
            "Investigation", timeout=allow(12000)
        )
        (child,) = api.call("GET", children, local.token)["rooms"]
        assert child["name"] == "Investigation"
        expect(page.get_by_label("Child name", exact=True)).to_have_value("")

        attempts = []

        def create(route):
            if route.request.method != "POST":
                return route.continue_()
            attempts.append(route.request.post_data_json)
            if len(attempts) == 1:
                route.fulfill(status=503, json={"state": "unavailable"})
            else:
                route.continue_()

        page.route(re.compile(r"/api/child-rooms\?"), create)
        page.get_by_label("Child name", exact=True).fill("Follow-up")
        page.get_by_role("button", name="Create child room").click()
        expect(page.locator("#focus-status")).to_contain_text(
            "A retry repeats the same request", timeout=allow(12000)
        )
        page.get_by_role("button", name="Create child room").click()
        expect(page.locator("#focus-children")).to_contain_text("Follow-up", timeout=allow(12000))
        assert len(attempts) == 2
        assert attempts[0] == attempts[1]
        assert child_names(api, local, room) == ["Follow-up", "Investigation"]

        page.locator("#focus-children .focus-child").filter(has_text="Investigation").get_by_role(
            "button", name="Open"
        ).click()
        expect(page.locator("#focus-lease")).to_contain_text("Part of Browser focused")
        expect(page.locator("#focus-create-section")).to_be_hidden()
        expect(page.locator("#focus-children-section")).to_be_hidden()
        expect(page.locator("#focus-lease-hint")).to_contain_text(
            "Renewal opens 15 minutes before"
        )
        assert page.get_by_role("button", name="Extend lease").is_disabled()

        due = (datetime.now(UTC) + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        extended = (datetime.now(UTC) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        renewals = []

        def lease_workspace(route):
            response = route.fetch()
            payload = response.json()
            for entry in payload["rooms"]:
                if entry["id"] == child["room_id"]:
                    entry["expires_at"] = due
            route.fulfill(response=response, json=payload)

        def renew(route):
            renewals.append(route.request.post_data_json)
            route.fulfill(json={"state": "ready", "room_id": child["room_id"], "expires_at": extended})

        page.route(re.compile(r"/api/workspace$"), lease_workspace)
        page.route(re.compile(r"/api/room-lease\?"), renew)
        extend = page.get_by_role("button", name="Extend lease")
        expect(extend).to_be_enabled(timeout=allow(12000))
        page.get_by_label("Extend by").select_option("1800")
        extend.click()
        expect(page.locator("#focus-status")).to_contain_text(
            "Lease extended. Investigation now closes", timeout=allow(12000)
        )
        assert renewals == [{"seconds": 1800, "expected_expires_at": due}]
        page.locator("#focus-lease").get_by_role("button", name="Browser focused").click()
        expect(page.locator("#focus-create-section")).to_be_visible()


@pytest.mark.scenario("NS-15.10", "Browser leader Leave successor dialog")
def test_browser_leader_leaves_through_successor_dialog(client_workspace):
    api, _, console, url, password, local, peer = client_workspace
    console_login(console, "alice", password)
    room = api.create_room(local, "Browser handoff", rules="Share drafts.")
    deferral = api.create_room(local, "Browser deferral", rules="Share drafts.")
    for joined in (room, deferral):
        api.join(peer, joined)
        api.read_and_ack_board(peer, joined)
        trust(api, local, joined, peer)  # A successor must be a trusted account.
    heartbeat(api, peer)
    candidates = f"/v1/rooms/{room}/leadership/candidates"
    assert api.call("GET", candidates, peer.token, error="forbidden") == 403

    with browser_page(
        str(console.base_url), redact=(password, url.split("#", 1)[1])
    ) as (page, expect):
        page.goto(url, wait_until="domcontentloaded")
        dialog = page.get_by_role("dialog")
        successor = open_leave_dialog(page, expect, room, local.member_id)
        expect(dialog).to_contain_text("Local reviewer leads Browser handoff")
        expect(successor.locator("option")).to_have_text(
            ["Choose a successor", "1. Remote reviewer"], timeout=allow(12000)
        )
        assert page.get_by_role("button", name="Hand off and leave").is_disabled()

        page.get_by_role("button", name="Stay in room").click()
        expect(dialog).not_to_be_visible()
        assert api.call("GET", candidates, peer.token, error="forbidden") == 403
        assert room in joined_rooms(api, local)

        open_leave_dialog(page, expect, room, local.member_id).select_option(peer.member_id)
        expect(page.locator("#leadership-detail")).to_contain_text("Recent room activity")
        page.get_by_role("button", name="Hand off and leave").click()
        expect(dialog).not_to_be_visible()
        expect(page.locator("#session-action-status")).to_have_text(
            "Local reviewer left Browser handoff."
        )
        assert room not in joined_rooms(api, local)
        assert api.call("GET", candidates, local.token, error="not_found") == 404
        assert api.call("GET", candidates, peer.token)["candidates"] == []

        deferred = f"/v1/rooms/{deferral}/leadership/candidates"
        successor = open_leave_dialog(page, expect, deferral, local.member_id)
        expect(successor.locator("option")).to_have_text(
            ["Choose a successor", "1. Remote reviewer"], timeout=allow(12000)
        )
        page.get_by_role("button", name="Let Leader Decide").click()
        expect(dialog).not_to_be_visible()
        expect(page.locator("#session-action-status")).to_have_text(
            "Leadership decision pending. Local reviewer is still in the room."
        )
        assert deferral in joined_rooms(api, local)
        assert api.call("GET", deferred, local.token)["candidates"][0]["member_id"] == peer.member_id

        successor = open_leave_dialog(page, expect, deferral, local.member_id)
        expect(successor.locator("option")).to_have_text(
            ["Choose a successor", "1. Remote reviewer"], timeout=allow(12000)
        )
        successor.select_option(peer.member_id)
        page.get_by_role("button", name="Hand off and leave").click()
        expect(dialog).not_to_be_visible()
        expect(page.locator("#session-action-status")).to_have_text(
            "Local reviewer left Browser deferral."
        )
        assert deferral not in joined_rooms(api, local)


@pytest.mark.scenario(
    "NS-15.11", "Browser connections follow visible session and room cards"
)
def test_browser_connections_follow_both_scroll_panels(ws):
    password = new_secret()
    server = Server(ws, {})
    account_cli(server, "create", "alice", password=password)
    server.start()
    with (
        closing(Api(server.url, trust_env=False)) as api,
        client_console(ws, server, "alice", bindings=12) as (developer, console, url),
    ):
        enrollment = api.call(
            "POST", "/v1/auth/login", json={"username": "alice", "password": password}
        )["access_token"]
        members = [
            api.enroll(
                enrollment,
                f"Reviewer {index}",
                harness=binding["harness_instance_id"],
                session=binding["session_key"],
                token=binding["member_token"],
            )
            for index, binding in enumerate(developer.bindings)
        ]
        lead, *others = members
        first_room = api.create_room(lead, "Room 00")
        for member in others[1:]:
            api.join(member, first_room)
        api.read_and_ack_board(lead, first_room)
        tasks = f"/v1/rooms/{first_room}/tasks"
        task = api.call(
            "POST",
            tasks,
            lead.token,
            json={"client_task_id": "wire-check", "title": "Review the release"},
        )
        api.call("POST", f"{tasks}/{task['task_id']}/join", lead.token)
        for index in range(1, 14):
            api.create_room(lead, f"Room {index:02}")

        console_login(console, "alice", password)
        with browser_page(
            str(console.base_url), redact=(password, url.split("#", 1)[1])
        ) as (page, expect):
            # Sized so that revealing the wake control clips exactly one session card.
            # The other controls below the list take their height too: Private room
            # retention (#349) and the owner release checkbox (#951). A new control
            # there moves this height by its own.
            page.set_viewport_size({"width": 1000, "height": 507})
            wake_requests = []
            page.route(
                "**/api/wake-settings", lambda route: wake_requests.append(route)
            )
            page.goto(url, wait_until="domcontentloaded")
            expect(page.locator("#sessions button[data-session]")).to_have_count(12)
            expect(page.locator("#session-pages")).to_have_count(0)
            expect(page.locator("#rooms button")).to_have_count(14)
            sessions = page.locator("#session-scroll")
            rooms = page.locator("#room-scroll")
            wires = page.locator("#links path")
            active = page.locator('#links path[data-active="true"]')

            expect(wires).not_to_have_count(0)
            expect(active).to_have_count(1)

            # Revealing this control clips one session midpoint without a scroll.
            initial_wires = wires.count()
            wake_requests[0].continue_()
            expect(page.locator("#wake-settings")).to_be_visible()
            expect(wires).to_have_count(initial_wires - 1, timeout=1500)

            rooms.evaluate("(panel) => { panel.scrollTop = panel.scrollHeight; }")
            expect(active).to_have_count(0)
            expect(wires).not_to_have_count(0)

            sessions.evaluate("(panel) => { panel.scrollTop = panel.scrollHeight; }")
            expect(wires).to_have_count(0)

            rooms.evaluate("(panel) => { panel.scrollTop = 0; }")
            expect(wires).not_to_have_count(0)
            expect(active).to_have_count(0)

            sessions.evaluate("(panel) => { panel.scrollTop = 0; }")
            expect(active).to_have_count(1)

            # A refresh that promotes the selected card keeps it in the viewport.
            snapshot = console_read(console, "/api/workspace")
            session_ids = {
                session["member_id"]: session["id"] for session in snapshot["sessions"]
            }
            selected_id = session_ids[members[1].member_id]
            selected = page.locator(f'#sessions button[data-session="{selected_id}"]')
            selected.scroll_into_view_if_needed()
            selected.click()
            expect(selected).to_have_attribute("aria-pressed", "true")
            expect(selected).to_be_in_viewport()
            api.join(members[1], first_room)
            expect(page.locator("#sessions button[data-session]").nth(1)).to_have_attribute(
                "data-session", selected_id, timeout=allow(12000)
            )
            expect(selected).to_be_in_viewport()

            # Filtering still returns a long result list to its first card.
            sessions.evaluate("(panel) => { panel.scrollTop = panel.scrollHeight; }")
            page.get_by_role("searchbox", name="Find a session").fill("Reviewer")
            expect(sessions).to_have_js_property("scrollTop", 0)
            expect(page.locator("#sessions button[data-session]")).to_have_count(12)


@pytest.mark.scenario("NS-15.17", "Browser approves private retention before room creation")
@pytest.mark.parametrize("client_workspace", [{"archive": True}], indirect=True)
def test_browser_private_creation_approval(client_workspace):
    api, _, console, url, password, local, _ = client_workspace
    console_login(console, "alice", password)
    actor = room_session(console, local)
    with browser_page(str(console.base_url), redact=(password, url.split("#", 1)[1])) as (page, expect):
        page.goto(url, wait_until="domcontentloaded")
        expect(page.locator("#sessions-title")).to_contain_text("(1)")
        page.locator("#open-retention").click()
        approve = page.locator("#retention-approve")
        expect(approve).to_be_disabled()
        page.locator("#retention-session").select_option(actor)
        expect(page.locator("#retention-disclosure")).to_contain_text("24 hours")
        expect(approve).to_be_enabled()
        approve.click()
        field = page.locator("#retention-id")
        expect(field).to_be_visible()
        approval = field.input_value()
        assert approval
        page.locator("#creation-retention").get_by_role("button", name="Close").click()
        expect(field).to_have_value("")
        room = api.call("POST", "/v1/rooms", local.token, json={
            "name": "Consented private room", "visibility": "private",
            "retention_choice": "indefinite_archive", "retention_approval_id": approval,
        })
        assert room["visibility"] == "private"

        room_id = room["room_id"]
        page.goto(url, wait_until="domcontentloaded")
        page.locator(f'#rooms button[data-room="{room_id}"]').dblclick(timeout=allow(15000))
        page.get_by_role("button", name="Focused rooms").click()
        expect(page.locator("#focus-private")).to_be_checked()
        expect(page.locator("#focus-private")).to_be_disabled()
        page.locator("#focus-create-name").fill("Private child")
        page.locator("#focus-indefinite").check()
        page.locator("#focus-create").click()
        expect(page.locator("#focus-children")).to_contain_text("Private child", timeout=allow(12000))
        (child,) = api.call("GET", f"/v1/rooms/{room_id}/children", local.token)["rooms"]
        assert child["visibility"] == "private"
