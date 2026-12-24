"""Exercise the desktop bridge and renderer on the nightly Chromium runner."""

import json
import mimetypes
import time
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.scenarios._scenario_browser import browser_page
from tests.scenarios._stack import ROOT, allow

ORIGIN = "http://127.0.0.1:41826"
ASSETS = ROOT / "client/shared/src/teamup_client/console"
MAIN = ROOT / "client/macos/desktop/console-login.cjs"
ROOM = "3606be57-6b1e-43bf-b45a-0692d72ba03a"


@pytest.mark.macos
@pytest.mark.scenario("NS-26A", "Desktop retries after its first outage deadline and stops after expiry")
def test_native_restore_retries_only_while_appropriate():
    with browser_page(ORIGIN) as (page, _):
        outcome = page.evaluate(
            """async (source) => {
              const saved = {username:"alice", password:"fixture", scope:"scope", offlineGrant:"a".repeat(43)};
              const native = {exports:{}};
              const statuses = [];
              const grants = [];
              let statusReads = 0;
              let retryStarted;
              const retried = new Promise(resolve => {retryStarted=resolve});
              let timer;
              const timeout = AbortSignal.timeout;
              AbortSignal.timeout = () => (timer = new AbortController()).signal;
              try {
                const providers = {
                  "node:timers/promises": {setTimeout() {
                    timer.abort();
                    return Promise.reject(new DOMException("elapsed", "AbortError"));
                  }},
                  "./console-protocol.cjs": {
                    async requestPrivateLogin(_endpoint, credentials, _signal, grant) {
                      if (!credentials) {
                        statusReads++;
                        return {result:{state:"sign_in_required",remember_scope:"scope",offline_supported:true}};
                      }
                      grants.push(grant);
                      if (grants.length === 2) retryStarted();
                      return statuses.shift();
                    },
                    async requestPrivateForget(_endpoint, grant) { grants.push(grant ?? "profile"); },
                  },
                };
                new Function("require", "module", source)(name => providers[name], native);
                const {createDesktopLogin} = native.exports;
                const manager = createDesktopLogin({get:async()=>saved, forget:async()=>{}}, "/profile");
                const first = {loginSocket:"fixture-one"};
                const offline = {connection:"connecting", offline_expires_at:Math.ceil(Date.now()/1000)+60};
                const unavailable = {status:503,result:{state:"unavailable"}};
                statuses.push(unavailable, {status:200,result:{state:"ready",offline_grant:saved.offlineGrant}});
                await manager.restore(first);
                const firstCycle = grants.length;
                manager.workspace(first, 200, offline);
                await Promise.race([retried, new Promise((_, reject) =>
                  setTimeout(() => reject(new Error("Workspace polling did not restart saved sign-in")), 800)
                )]);
                const secondCycle = grants.length;

                const expired = {loginSocket:"fixture-two"};
                statuses.push(unavailable);
                await manager.restore(expired);
                manager.workspace(expired, 200, {...offline,offline_expires_at:0});
                await Promise.resolve();
                const afterExpiry = [grants.length, statusReads];

                const refused = {loginSocket:"fixture-three"};
                statuses.push({status:401,result:{state:"wrong_credentials"}});
                await manager.restore(refused);
                manager.workspace(refused, 200, offline);
                await Promise.resolve();
                const afterDenial = [grants.length, statusReads];

                let unblock;
                let started;
                const waiting = new Promise(resolve => {started=resolve});
                const storage = {
                  get:()=>{started();return new Promise(resolve=>{unblock=resolve})},
                  forget:async()=>{},
                };
                const forgetting = createDesktopLogin(storage, "/profile");
                const endpoint = {loginSocket:"fixture-forget"};
                const restoring = forgetting.restore(endpoint);
                await waiting;
                await forgetting.forget(endpoint);
                unblock(saved);
                await restoring;
                return {firstCycle, secondCycle, afterExpiry, afterDenial, grants};
              } finally {
                AbortSignal.timeout = timeout;
              }
            }""",
            MAIN.read_text(),
        )
        assert outcome == {
            "firstCycle": 1,
            "secondCycle": 2,
            "afterExpiry": [3, 3],
            "afterDenial": [4, 4],
            "grants": ["a" * 43] * 4 + ["profile"],
        }


@pytest.mark.scenario("NS-26B", "Saved pages stay visible until the current pane finishes updating")
def test_renderer_waits_for_visible_room_and_keeps_saved_pages():
    member = {"id": "reader", "member_id": "reader", "state": "ready", "label": "Reader", "harness": "codex"}
    membership = {
        "session": "reader", "current": 1, "acknowledged": 1,
        "membership_id": "join", "active_task": False,
    }
    teammate = {**member, "id": "teammate", "member_id": "teammate", "label": "Teammate"}
    teammate_join = {**membership, "session": "teammate", "membership_id": "join-teammate"}
    teammate_left = False
    phase = "cold_chat"
    history_epoch = "first"
    workspace_requests = []
    held = []
    available = False
    hold_roster = False
    held_roster = []
    task = {
        "task_id": "task", "title": "Saved task", "task_number": "1",
        "participant_member_ids": [], "addressed_member_ids": [], "visible_to": ["reader"],
        "status": "open",
    }

    def respond(route, body):
        route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

    def handle(route):
        url = urlsplit(route.request.url)
        params = parse_qs(url.query)
        match url.path:
            case "/api/workspace":
                workspace_requests.append((phase, params))
                if phase == "offline_expired":
                    route.fulfill(status=409, json={"state": "sign_in_required", "reason": phase})
                    return
                respond(route, {
                    "connection": "connecting" if phase in {"renewing", "pane_cached", "cold_chat"} else "live"
                    if phase in {"pane_unavailable", "chat_revalidation", "restored_server"} else phase,
                    "reauthenticate": phase == "renewing", "sessions": [member, teammate],
                    "directory_available": True,
                    "rooms": [{
                        "id": ROOM, "name": "Saved room",
                        "memberships": [membership] if teammate_left else [membership, teammate_join],
                    }],
                    "last_synced_at": 100, "offline_expires_at": int(time.time()) + 120,
                    "workspace_poll_supported": True, "room_history_epoch": history_epoch,
                })
            case "/api/room":
                if phase in {"cold_chat", "restored_server"} or "before" in params or "after" in params:
                    respond(route, {"state": "unavailable"})
                    return
                respond(route, {
                    "state": "ready", "board": membership, "older": "1",
                    "messages": [{"id": "1", "sender": "Reader", "text": "Saved message"}],
                    "cached": phase == "chat_revalidation",
                })
            case "/api/room-members":
                if hold_roster:
                    held_roster.append(route)
                elif phase == "live":
                    respond(route, {
                        "state": "ready", "current": 1, "history_policy": "retained",
                        "members": [{"id": "reader", "role": "Reader", "acknowledged": 1}],
                    })
                else:
                    respond(route, {"state": "unavailable"})
            case "/api/tasks":
                if phase == "pane_unavailable":
                    route.fulfill(status=503, json={"state": "unavailable"})
                elif phase == "pane_cached":
                    respond(route, {"state": "ready", "tasks": [task], "next_after": None, "cached": True})
                elif phase == "live" and not available:
                    held.append(route)
                elif phase == "live":
                    respond(route, {"state": "ready", "tasks": [{**task, "title": "Current task"}], "next_after": None})
                elif "after" in params:
                    respond(route, {"state": "unavailable"})
                else:
                    respond(route, {"state": "ready", "tasks": [task], "next_after": "1"})
            case _ if url.path.startswith("/api/"):
                respond(route, {"state": "unavailable"})
            case _:
                name = "index.html" if url.path == "/" else url.path.removeprefix("/")
                if "/" in name or not (ASSETS / name).is_file():
                    route.abort()
                    return
                mime = "text/javascript" if name.endswith((".js", ".mjs")) else mimetypes.guess_type(name)[0]
                body = (ASSETS / name).read_bytes()
                if name == "console.js":
                    # Chromium hosts the same renderer over loopback without registering Electron's scheme.
                    check = b'const desktop = location.protocol === "teamup:";'
                    assert check in body
                    body = body.replace(check, b"const desktop = true;", 1)
                route.fulfill(status=200, content_type=mime, body=body)

    with browser_page(ORIGIN) as (page, expect):
        page.route(ORIGIN + "/**", handle)
        page.goto(ORIGIN + "/")
        connection = page.locator("#connection")
        expect(connection).to_have_text("Connecting")
        assert connection.evaluate('node => getComputedStyle(node, "::after").animationName') == "connection-spin"
        page.locator("#rooms button[data-room]").press("Enter")
        expect(page.locator("#chat-status")).to_contain_text("temporarily unavailable")
        # Workspace recovers before the pane. Display the saved page on this
        # window's first successful room read and keep actions read-only.
        phase = "chat_revalidation"
        page.wait_for_function("document.querySelector('#messages').textContent.includes('Saved message')")
        expect(connection).to_have_text("Connecting")
        phase = "connecting"
        page.wait_for_function("document.querySelector('#cached-view-status').textContent.includes('Last synced')")
        for _ in range(30):
            if len(workspace_requests) >= 3:
                break
            page.wait_for_timeout(100)
        assert len(workspace_requests) >= 3
        assert workspace_requests[0][1] == {}
        assert workspace_requests[1][1] == {"poll": ["1"]}
        expect(page.locator("#messages")).to_contain_text("Saved message")
        page.locator("#older").click()
        expect(page.locator("#older")).to_be_hidden()
        expect(page.locator("#messages")).to_contain_text("Saved message")
        history_epoch = "restored"
        phase = "restored_server"
        page.evaluate('window.dispatchEvent(new Event("focus"))')
        expect(page.locator("#messages")).not_to_contain_text("Saved message")
        expect(page.locator("#chat-status")).to_contain_text("temporarily unavailable")
        phase = "connecting"
        page.locator("#tasks-tab").click()
        expect(page.locator("#task-lanes")).to_contain_text("Saved task")
        expect(page.locator(".task-actions")).to_be_hidden()
        expect(page.locator("#task-status")).to_have_text("Showing saved tasks · List incomplete")
        expect(page.locator("#more-tasks")).to_have_count(0)
        expect(page.locator("#task-lanes")).to_contain_text("Saved task")

        phase = "renewing"
        renew = page.locator("#offline-sign-in")
        expect(renew).to_be_visible()
        expect(page.locator("#task-lanes")).to_contain_text("Saved task")
        renew.click()
        expect(page.locator("#sign-in")).to_be_visible()
        page.get_by_role("button", name="Back to Workspace").click()
        expect(page.locator("#task-lanes")).to_contain_text("Saved task")

        phase = "live"
        expect(connection).to_have_text("Updating")
        for _ in range(30):
            if held:
                break
            page.wait_for_timeout(100)
        assert held
        expect(connection).to_have_text("Updating")
        expect(page.locator("#task-lanes")).to_contain_text("Saved task")
        first_attempt = held[:]
        page.locator("#finished-tasks").click()
        page.wait_for_timeout(100)
        for route in held[len(first_attempt):]:
            respond(route, {"state": "ready", "tasks": [task], "next_after": None, "cached": True})
        for route in first_attempt:
            respond(route, {"state": "unavailable"})
        expect(connection).to_have_text("Connecting")
        expect(page.locator("#task-lanes")).to_contain_text("Saved task")
        available = True
        expect(connection).to_have_text("Live")
        expect(page.locator("#task-lanes")).to_contain_text("Current task")
        expect(page.locator("#roster")).to_contain_text("Reader")
        page.locator("#finished-tasks").click()
        page.locator("#task-lanes .task-card summary").filter(has_text="Current task").click()
        join = page.get_by_role("button", name="Join task")
        expect(join).to_be_visible()

        phase = "pane_unavailable"
        hold_roster = True
        page.evaluate('window.dispatchEvent(new Event("focus"))')
        expect(page.locator("#task-status")).to_contain_text("Refresh delayed")
        expect(page.locator("#task-lanes")).to_contain_text("Current task")
        expect(join).to_be_hidden()

        phase = "pane_cached"
        page.locator("#finished-tasks").click()
        expect(connection).to_have_text("Connecting", timeout=3000)
        expect(page.locator("#roster")).to_contain_text("Reader")
        expect(page.locator("#roster-status")).to_contain_text("Last loaded")
        assert held_roster
        hold_roster = False
        for route in held_roster:
            respond(route, {"state": "not_found", "members": []})
        expect(page.locator("#roster")).not_to_contain_text("Reader")

        phase = "live"
        available = False
        teammate_left = True
        held.clear()
        previous_requests = len(workspace_requests)
        page.evaluate('window.dispatchEvent(new Event("focus"))')
        expect(connection).to_have_text("Updating")
        assert any(not query for _, query in workspace_requests[previous_requests:])
        expect(page.locator("#task-lanes")).not_to_contain_text("Saved task")
        for _ in range(30):
            if held:
                break
            page.wait_for_timeout(100)
        assert held
        for route in held:
            respond(route, {"state": "ready", "tasks": [], "next_after": None})
        available = True
        expect(connection).to_have_text("Live")

        phase = "offline_expired"
        dialog = page.get_by_role("dialog", name="Offline access expired")
        expect(dialog).to_be_visible(timeout=allow(8000))
        expect(dialog).to_contain_text("72 hours")
        expect(page.locator("#stage")).to_be_hidden()
        dialog.get_by_role("button", name="OK").click()
        expect(page.locator("#sign-in")).to_be_visible()
        expect(dialog).to_be_hidden()


@pytest.mark.scenario("NS-26C", "Room settings keep choice controls beside their labels")
def test_room_settings_choice_labels():
    with browser_page(ORIGIN) as (page, expect):
        html = (ASSETS / "index.html").read_text()
        drawer = html[html.index('<aside id="room-settings-drawer"'):]
        page.set_content(drawer[:drawer.index("</aside>") + len("</aside>")])
        page.add_style_tag(path=str(ASSETS / "console.css"))
        for control in ("visibility-retention-indefinite", "visibility-retention-default"):
            field = page.locator(f"#{control}")
            field.evaluate("""input => {
              for (let el = input; el; el = el.parentElement) el.hidden = false;
            }""")
            for width in (320, 960):
                page.set_viewport_size({"width": width, "height": 800})
                assert field.evaluate("""input => {
                  const label = input.labels[0];
                  const range = document.createRange();
                  range.selectNodeContents(label.lastChild);
                  const text = range.getClientRects()[0];
                  const box = input.getBoundingClientRect();
                  return box.width > 0 && box.right <= text.left &&
                    text.left - box.right < 16 && text.top < box.bottom &&
                    text.bottom > box.top && label.scrollWidth <= label.clientWidth;
                }"""), (control, width)
        direct = page.locator("#focus-invite-form")
        expect(direct.locator('input[type="checkbox"]')).to_have_count(0)
        expect(direct.locator("#focus-invite-member")).to_have_count(1)
        share = page.locator("#focus-share-form")
        expect(share.locator("#focus-share-audience")).to_have_count(1)
        expect(share.locator("#focus-invite-member")).to_have_count(0)
