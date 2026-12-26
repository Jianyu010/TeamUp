"""Drive the desktop renderer and real Client/Server with scripted concurrent writers."""

import asyncio
import json
import re
import time
import traceback
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from threading import Event
from urllib.parse import parse_qs, urlsplit

from tests.scenarios import _results, _stack
from tests.scenarios._desktop_offline import grant_header, sign_in
from tests.scenarios._desktop_renderer import (
    desktop_route,
    message_anchor,
    room_card,
    view_on_next_frame,
)
from tests.scenarios._room_sync import room_sync_stack
from tests.scenarios._scenario_browser import (
    browser_page,
    console_listener,
)
from tests.scenarios.perf.benchmarks import BenchmarkFailure, metric, ms

PROFILE = {
    "quick": (2, 2, 2),
    "nightly": (8, 6, 8),
    "weekly": (24, 16, 20),
}
# The Console follows new messages while less than this many pixels are below the view.
FOLLOWS_BELOW = 30
BROWSER_OBSERVER = """() => {
  const shown = new Map();
  const dead = new Map();
  const longTasks = [];
  const blankFrames = new Set();
  const nonLiveFrames = new Set();
  let watch = false;
  const clock = () => performance.timeOrigin + performance.now();
  new PerformanceObserver(list => longTasks.push(...list.getEntries().map(task => task.duration)))
    .observe({type: "longtask", buffered: true});
  function capture() {
    const room = document.querySelector("#room-id").value;
    const connection = document.querySelector("#connection").textContent;
    if (watch && connection !== "Live") nonLiveFrames.add(connection);
    const messages = document.querySelectorAll("#messages .message-title");
    for (const title of messages) {
      const key = title.textContent;
      if (!shown.has(key)) shown.set(key, clock());
    }
    const roster = Array.from(document.querySelectorAll("#roster .member-row"), row => ({
      member: row.dataset.member, state: row.querySelector(".presence").dataset.presence,
      deaf: row.querySelector(".presence").dataset.reachability === "deaf",
    }));
    const peers = roster.filter(row => row.member !== window.reader);
    for (const peer of peers) {
      if (peer.state === "online" && peer.deaf && !dead.has(peer.member)) dead.set(peer.member, clock());
    }
    if (watch && room && peers.length && peers.every(row => row.state === "unknown")) blankFrames.add(room);
  }
  let scheduled = false;
  const observer = new MutationObserver(() => {
    if (scheduled) return;
    scheduled = true;
    requestAnimationFrame(() => {scheduled = false; capture();});
  });
  for (const id of ["messages", "roster", "room-id", "connection"]) {
    observer.observe(document.getElementById(id), {subtree: true, childList: true, attributes: true});
  }
  const scroll = document.querySelector("#chat-scroll");
  const older = document.querySelector("#older");
  const historyState = () => ({
    top: Math.round(scroll.scrollTop), hidden: older.hidden,
    below: Math.round(scroll.scrollHeight - scroll.clientHeight - scroll.scrollTop),
    pending: older.getAttribute("aria-disabled") === "true",
    retry: Boolean(document.querySelector("#older-error").textContent),
    oldest: document.querySelector("#messages > [data-message]")?.dataset.message,
  });
  let lastAction = null;
  function recordAction(event) {
    lastAction = {gesture: event.type, ...historyState()};
  }
  scroll.addEventListener("wheel", recordAction, {capture: true, passive: true});
  older.addEventListener("click", recordAction, true);
  window.roomPressure = {
    beginHistory: () => {lastAction = null;},
    history: () => ({lastAction, current: historyState()}),
    start: () => {watch = true;},
    stop: () => {watch = false;},
    startPresenceSample: () => dead.clear(),
    read: () => ({shown: Object.fromEntries(shown), dead: Object.fromEntries(dead),
      longTasks, blankFrames: [...blankFrames], nonLiveFrames: [...nonLiveFrames]}),
  };
}"""


class DesktopBridge:
    """Relay Chromium's desktop requests to the production private Unix listener."""

    def __init__(self, console, grant):
        self.console = console
        self.grant = grant
        self.previews = {}
        self.preview_sizes = {}
        self.retained_bytes = []
        self.requests = Counter()
        self.older_requests = Counter()
        self.evictions = 0
        self.hold_older = False
        self.older_response = None
        self.older_view = None
        self.older_status = None
        self.workspace_state = None
        self.preview_state = None

    def __call__(self, route, url):
        request = route.request
        query = parse_qs(url.query)
        self.requests[url.path] += 1
        if url.path == "/api/room" and "before" in query:
            self.older_requests[query["room"][0]] += 1
        response = self.console.request(
            request.method,
            url.path,
            params=query,
            content=request.post_data_buffer,
            headers=grant_header(self.grant)
            | {
                key: val
                for key, val in request.headers.items()
                if key.lower() in {"origin", "content-type"}
            },
        )
        if url.path == "/api/workspace":
            self.workspace_state = (
                response.status_code,
                response.json().get("connection"),
                [session["state"] for session in response.json().get("sessions", [])],
            )
        if url.path == "/api/room-previews":
            self.preview_state = (response.status_code, response.json().get("state"))
        if url.path == "/api/room-previews" and response.is_success:
            body = response.json()
            if body["state"] == "ready":
                retained = {scope["room"] for scope in body["scopes"]}
                invalidated = {scope["room"] for scope in body.get("invalidated", [])}
                self.evictions += len(self.previews.keys() - retained - invalidated)
                if body["reset"]:
                    self.previews.clear()
                    self.preview_sizes.clear()
                for room in self.previews.keys() - retained:
                    del self.previews[room]
                    del self.preview_sizes[room]
                for preview in body["previews"]:
                    room = preview["room"]
                    self.previews[room] = preview
                    self.preview_sizes[room] = len(json.dumps(preview))
                self.retained_bytes.append(
                    sum(self.preview_sizes.values()) + len(json.dumps(body["scopes"]))
                )

        def finish():
            route.fulfill(
                status=response.status_code,
                body=response.content,
                content_type="application/json",
            )

        if url.path == "/api/room" and "before" in query and self.hold_older:
            assert self.older_response is None, (
                "A second older request started while the first was held"
            )
            self.older_response = finish
            self.older_view = response.json()
            self.older_status = response.status_code
        else:
            finish()


def _joined_fixtures(stack, count, writer_count, *, expanded_pressure):
    auth = stack.api.call(
        "POST",
        "/v1/auth/login",
        json={"username": stack.account, "password": stack.password},
    )["access_token"]
    writers = [
        stack.api.enroll(auth, f"Writer {index:02}", session=f"scripted-writer-{index}")
        for index in range(writer_count)
    ]
    padding = "\n\n" + "History pressure sample. " * 304 if expanded_pressure else ""
    rooms = {}
    for index in range(count):
        name = f"Pressure room {index:02}"
        room = stack.create_room(name=name, history_policy="retained")
        for writer in writers:
            stack.api.join(writer, room)
            stack.api.read_and_ack_board(writer, room)
        rows = 125 if index == 0 else 32
        for seq in range(rows):
            stack.api.send(
                stack.writer,
                room,
                f"{name} seeded {seq:03}{padding}",
                cid=f"seed-{index}-{seq}",
            )
        rooms[room] = f"{name} seeded {rows - 1:03}"
    for member in [stack.writer, *writers]:
        _heartbeat(stack.api, member, "ready")
    return rooms, writers


def _heartbeat(api, member, state):
    return api.call(
        "POST",
        "/v1/presence/heartbeat",
        member.token,
        json={"reachability": {"state": state, "rooms": None}},
    )


def _writes(server_url, room_ids, writers, mode, waves, stop, started):
    """Independent HTTP writer pool keeps the load active during browser I/O."""
    sent, beats = {}, []
    began = time.monotonic()

    def send(writer, room, wave):
        key = f"live-{writer.member_id}-{wave}"
        with closing(_stack.Api(server_url, trust_env=False)) as api:
            row = api.send(writer, room, f"Load message {room} {key}", cid=key)
        return str(row["message_id"]), datetime.fromisoformat(
            row["created_at"]
        ).timestamp() * 1000

    def heartbeat(writer, state):
        with closing(_stack.Api(server_url, trust_env=False)) as api:
            _heartbeat(api, writer, state)

    with ThreadPoolExecutor(max_workers=len(writers) * 2) as pool:
        wave = 0
        while wave < waves or not stop.is_set():
            pending = []
            heartbeats = []
            if mode in {"one-room", "multi-room", "mixed"}:
                for i, writer in enumerate(writers):
                    room = (
                        room_ids[0]
                        if mode == "one-room"
                        else room_ids[(wave * len(writers) + i) % len(room_ids)]
                    )
                    pending.append(pool.submit(send, writer, room, wave))
            if mode in {"same-member", "distinct-members", "mixed"}:
                observers = (
                    [writers[0]] * len(writers) if mode == "same-member" else writers
                )
                state = "ready" if wave % 2 == 0 else "disabled"
                heartbeats.extend(
                    pool.submit(heartbeat, writer, state) for writer in observers
                )
            if wave == 0:
                started.set()
            for result in pending:
                message_id, stamp = result.result()
                sent[f"msg-{message_id}"] = stamp
            for result in heartbeats:
                result.result()
                beats.append(time.monotonic())
            wave += 1
            stop.wait(0.25)
    return sent, len(beats), time.monotonic() - began


def _browser_until(page, test, *, timeout=35, message):
    deadline = time.monotonic() + _stack.allow(timeout)
    while time.monotonic() < deadline:
        if test():
            return
        page.wait_for_timeout(50)
    raise _stack.WaitTimeout(message() if callable(message) else message)


def _switch(page, room, *, first=False):
    painted = view_on_next_frame(room_card(page, room), entering=first)
    assert painted["displayedRoom"] == room and painted["page"] == "room", (
        f"Switch to {room} left {painted['displayedRoom']} open on the {painted['page']} page "
        f"({painted['connection']})"
    )
    assert painted["messages"] and painted["members"], (
        f"Empty first frame for {room} ({painted['connection']}, {painted['messageCount']} messages, "
        f"{len(painted['members'])} members)"
    )
    return painted


def _scroll_to_older(page):
    """Scroll to the oldest loaded message the way a person does.

    A pane at the bottom follows new messages. Chromium scrolls before the page
    knows about it, so messages rendered in that moment first move the bottom
    down and the gesture then ends short of the top by their height. A person
    scrolls on. This can happen only once: away from the bottom the pane no
    longer follows, so the next gesture has to reach the top. At the top there
    is no further gesture, and the Console has to load by itself.

    The page can receive the wheel before the pane moves, so each gesture is
    judged by where the pane went, never by time. The caller holds the older
    response, so a request that was sent stays pending here.
    """

    def view():
        return page.evaluate("window.roomPressure.history()")["current"]

    def arrived(current):
        return current["pending"] or current["top"] <= 8

    def gesture(done):
        page.mouse.wheel(0, -1000000)
        seen = []

        def finished():
            seen.append(view())
            return done(seen[-1])

        try:
            _browser_until(page, finished, timeout=8, message="")
        except _stack.WaitTimeout:
            raise AssertionError(
                f"The scroll to older messages did not take effect: {before} to {seen[-1]}"
            ) from None
        return seen[-1]

    page.locator("#chat-scroll").hover()
    before = view()
    follows = before["below"] < FOLLOWS_BELOW
    after = gesture(
        lambda current: (
            arrived(current) or (follows and current["below"] >= FOLLOWS_BELOW)
        )
    )
    if arrived(after):
        return
    # The gesture moved the pane by at least before["top"], from the new bottom.
    added = after["top"] + after["below"] - before["top"] - before["below"]
    assert after["top"] <= added + before["below"] + 2, (
        f"New messages do not explain why the scroll missed the top: {before} to {after}"
    )
    current = view()
    assert abs(current["top"] - after["top"]) <= 2, (
        f"The view moved after the scroll to older messages: {after} to {current}"
    )
    gesture(arrived)


def _read_older(page, bridge, room, *, scroll):
    from playwright.sync_api import TimeoutError as BrowserTimeout

    previous = bridge.older_requests[room]
    page.evaluate("window.roomPressure.beginHistory()")
    bridge.hold_older = True
    bridge.older_view = None
    try:
        with page.expect_request(
            lambda req: "/api/room?" in req.url
            and "before=" in req.url
            and parse_qs(urlsplit(req.url).query).get("room") == [room]
        ) as capture:
            if scroll:
                _scroll_to_older(page)
            else:
                page.locator("#older").evaluate("button => button.click()")
        _browser_until(
            page,
            lambda: bridge.older_response is not None,
            message="Older response did not arrive",
        )
        anchor = message_anchor(page)
        rows = _visible_ids(page)
    except BrowserTimeout:
        state = page.evaluate("window.roomPressure.history()")
        raise AssertionError(
            f"Older request timed out (scroll={scroll}, "
            f"bridge={previous}->{bridge.older_requests[room]}, state={state})"
        ) from None
    finally:
        bridge.hold_older = False
        if bridge.older_response is not None:
            bridge.older_response()
            bridge.older_response = None
    query = parse_qs(urlsplit(capture.value.url).query)
    assert query["limit"] == ["20"]
    return query["before"][0], anchor, rows, bridge.older_view


def _visible_ids(page):
    return set(
        page.locator("#messages > [data-message]").evaluate_all(
            "rows => rows.map(row => row.dataset.message)"
        )
    )


def _same_anchor(page, anchor):
    assert anchor is not None
    current = message_anchor(page, anchor[0])
    assert current is not None and abs(current[1] - anchor[1]) <= 2, (
        f"History moved {anchor!r} to {current!r}"
    )


def _page_older(page, stack, bridge, room, samples, *, scroll=False):
    if not page.locator("#older").is_visible():
        return
    path = f"/v1/rooms/{room}"

    def server_pages():
        return [
            call
            for call in stack.relay.calls(f"{path}/messages")
            if "before" in call.query
        ]

    def details(view, cursor):
        history = [
            (call.query.get("before"), call.status) for call in server_pages()[-3:]
        ]
        sync = [call.status for call in stack.relay.calls(f"{path}/sync")[-3:]]
        return (
            f"Room {room} older cursor {cursor}: HTTP {bridge.older_status}, {view['state']}, "
            f"cached={view.get('cached', False)}, {page.locator('#connection').text_content()}, "
            f"workspace {bridge.workspace_state}, history (cursor, status) {history}, sync {sync}"
        )

    original_cursor = None
    started = time.perf_counter()
    for attempt in range(3):
        network_before = len(server_pages())
        console_before = bridge.older_requests[room]
        cursor, anchor, rows, view = _read_older(
            page, bridge, room, scroll=scroll and attempt == 0
        )
        assert view is not None
        original_cursor = original_cursor or cursor
        assert cursor == original_cursor, (
            f"Retry replaced cursor {original_cursor} with {cursor}"
        )
        network_pages = sum(
            call.query["before"] == cursor and call.query.get("limit") == "20"
            for call in server_pages()[network_before:]
        )
        assert network_pages in {0, 1}, (
            f"One older read fetched {network_pages} Server pages"
        )
        assert bridge.older_requests[room] == console_before + 1, (
            "Duplicate private older request"
        )
        if view["state"] == "ready":
            break
        assert view["state"] == "unavailable" and attempt < 2, details(view, cursor)
        _browser_until(
            page,
            lambda: (
                page.locator("#connection").text_content() != "Live"
                or "temporarily unavailable"
                in page.locator("#older-error").text_content()
            ),
            timeout=8,
            message=lambda view=view, cursor=cursor: details(view, cursor),
        )
        assert page.locator("#connection").text_content() == "Live", details(
            view, cursor
        )
        assert rows <= _visible_ids(page), (
            f"Unavailable older page discarded current messages in {room}"
        )
        _same_anchor(page, anchor)
        samples["older_retry_attempt"].append(ms(time.perf_counter() - started))

    if view["messages"]:
        returned = {message["id"] for message in view["messages"]}
        assert all(int(identifier) < int(cursor) for identifier in returned), details(
            view, cursor
        )
        _browser_until(
            page,
            lambda: returned <= _visible_ids(page),
            timeout=8,
            message=lambda: (
                f"Returned page did not render {returned - _visible_ids(page)}. {details(view, cursor)}"
            ),
        )
    else:
        assert view["older"] is None, "Empty history returned a continuation"
        _browser_until(
            page,
            lambda: not page.locator("#older").is_visible(),
            timeout=8,
            message=f"Room {room} kept the older control at exhaustion",
        )
    samples["older_server_miss" if network_pages else "older_sqlite_hit"].append(
        ms(time.perf_counter() - started)
    )
    _same_anchor(page, anchor)


def _authorized_messages(api, member, room):
    cursor = 0
    messages = []
    while True:
        page = api.history(member, room, after=cursor)
        if not page:
            return messages
        messages.extend(row for row in page if not row.get("system"))
        cursor = page[-1]["message_id"]


def _room_presence(stack, room, roster):
    presence = stack.api.call("GET", "/v1/presence", stack.reader.token)["members"]
    by_member = {entry["member_id"]: entry for entry in presence}
    states = {
        row["member_id"]: by_member.get(row["member_id"], {}).get("state", "unknown")
        for row in roster
    }
    unreachable = {"disabled", "no_driver", "restricted", "failing"}
    deaf = {
        member
        for member, observation in by_member.items()
        if states.get(member) == "online"
        and (
            (reachability := observation.get("reachability") or {}).get("state")
            in unreachable
            or (
                reachability.get("state") == "ready"
                and reachability.get("rooms") is not None
                and room not in reachability["rooms"]
            )
        )
    }
    return states, deaf


def _verify_room(page, stack, room, *, required_online):
    expected = _authorized_messages(stack.api, stack.reader, room)
    expected_titles = [f"msg-{row['message_id']}" for row in expected]
    room_path = f"/v1/rooms/{room}/members"
    roster = stack.api.call("GET", room_path, stack.reader.token)["members"]
    # Verifying all rooms can outlast a lease. Renew only the active
    # writers, preserving the final disabled state from _confirm_presence.
    for writer in required_online.values():
        _heartbeat(stack.api, writer, "disabled")
    latest = page.locator("#messages .message-title").last
    initial = None

    def converged():
        nonlocal initial
        # A heartbeat can expire while the browser switches rooms. Only the
        # Server knows whether an observation is still current.
        states, deaf = _room_presence(stack, room, roster)
        if initial is None:
            initial = Counter(states.values())
        return (
            all(states.get(member) == "online" for member in required_online)
            and latest.text_content() == expected_titles[-1]
            and _badge_states(page) == states
            and _deaf_members(page) == deaf
        )

    def failure():
        states, deaf = _room_presence(stack, room, roster)
        missing = {m for m in required_online if states.get(m) != "online"}
        return (
            f"{room} did not converge: latest {latest.text_content()} expected {expected_titles[-1]}, "
            f"badges {Counter(_badge_states(page).values())} initial Server {initial} "
            f"latest Server {Counter(states.values())}, missing online {missing}, "
            f"deaf {_deaf_members(page)} expected {deaf}"
        )

    _browser_until(page, converged, message=failure)
    observed = page.locator("#messages .message-title").all_text_contents()
    assert len(observed) == len(set(observed)), f"Duplicate messages in {room}"
    assert observed == expected_titles[-len(observed) :], (
        f"Transcript differs from Server order in {room}"
    )


def _badge_states(page):
    return page.evaluate("""() => Object.fromEntries(
      [...document.querySelectorAll("#roster .member-row")].map(
        row => [row.dataset.member, row.querySelector(".presence")?.dataset.presence]
      )
    )""")


def _deaf_members(page):
    return set(
        page.evaluate("""() => [...document.querySelectorAll("#roster .member-row")]
      .filter(row => row.querySelector('[data-reachability="deaf"]'))
      .map(row => row.dataset.member)
    """)
    )


def _client_usage(proc):
    result = _stack.run_process(
        ["ps", "-o", "time=", "-o", "rss=", "-p", str(proc.child.pid)],
        capture_output=True,
        text=True,
        timeout=5,
    )
    if result.returncode != 0 or not result.stdout.strip():
        return {}
    fields = result.stdout.split()
    holders = re.split(r"[-:]", fields[0])
    scales = [1, 60, 3600, 86400]
    return {
        "client_cpu_time": sum(
            float(piece) * scale for piece, scale in zip(reversed(holders), scales)
        ),
        "client_rss": int(fields[1]) * 1024,
    }


def _renderer_usage(session):
    usage = session.send("Runtime.getHeapUsage")
    clocks = {
        field["name"]: field["value"]
        for field in session.send("Performance.getMetrics")["metrics"]
    }
    return {
        "renderer_js_heap": usage["usedSize"],
        "renderer_main_thread_task_time": clocks["TaskDuration"],
    }


def _report(benchmark, labels, samples, counts):
    results = []
    for name, values in samples.items():
        if values:
            unit = "bytes" if name.endswith(("_bytes", "_heap", "_rss")) else "ms"
            results.append(
                metric(benchmark, name, unit, labels, _results.stats(values))
            )
    for name, count in counts.items():
        unit = "ops/s" if name.endswith("_rate") else "count"
        results.append(metric(benchmark, name, unit, labels, _results.single(count)))
    return results


def _recovery(page, stack, room, samples):
    # The Client can't reach Server but the scripted writer can still commit.
    stack.relay.online.clear()
    started = time.perf_counter()
    try:
        page.evaluate('window.dispatchEvent(new Event("focus"))')
        _browser_until(
            page,
            lambda: (
                page.locator("#connection").text_content() in {"Connecting", "Updating"}
            ),
            message="The renderer did not observe the broken Server transport",
        )
        for i in range(16):
            stack.api.send(
                stack.writer,
                room,
                f"Queued while disconnected {i:02}",
                cid=f"queued-{i}",
            )
    finally:
        stack.relay.online.set()
    _browser_until(
        page,
        lambda: page.locator("#connection").text_content() == "Live",
        message="The renderer did not recover after Server transport resumed",
    )
    _browser_until(
        page,
        lambda: page.get_by_text(
            "Queued while disconnected 15", exact=True
        ).is_visible(),
        message="The Console did not display the queued deltas",
    )
    samples["transport_and_queued_delta_recovery"].append(
        ms(time.perf_counter() - started)
    )


def _membership_change(page, stack, room, peer):
    """Release a real, previously authorized roster reply after one member leaves."""
    path = f"/v1/rooms/{room}/members"
    with stack.relay.pause_exchange(path) as pause:
        _browser_until(
            page,
            pause.reached.is_set,
            message="No in-flight roster response for membership check",
        )
        stack.api.call("POST", f"/v1/rooms/{room}/leave", peer.token)
    _browser_until(
        page,
        lambda: peer.member_id not in _badge_states(page),
        message="Departed membership persisted after the held roster completed",
    )


def _confirm_presence(page, stack, writers, samples, expires=False):
    peers = {writer.member_id for writer in writers}
    for writer in writers:
        _heartbeat(stack.api, writer, "ready")
    _browser_until(
        page,
        lambda: (
            not peers.intersection(_deaf_members(page))
            and all(_badge_states(page).get(member) == "online" for member in peers)
        ),
        message="Baseline reachability did not settle before the timed update",
    )
    page.evaluate("window.roomPressure.startPresenceSample()")
    # Finish with a visible change in reachability using actual heartbeats.
    changed = {}
    for writer in writers:
        _heartbeat(stack.api, writer, "disabled")
        changed[writer.member_id] = time.time() * 1000
    _browser_until(
        page,
        lambda: peers.issubset(_deaf_members(page)),
        message="Final reachability update did not fan out to the roster",
    )
    page.wait_for_function(
        "members => members.every(member => Object.hasOwn(window.roomPressure.read().dead, member))",
        arg=sorted(peers),
    )
    observed = page.evaluate("window.roomPressure.read()")["dead"]
    samples["presence_ack_to_frame"].extend(
        max(0, observed[member] - stamp)
        for member, stamp in changed.items()
        if member in observed
    )
    if expires:
        page.evaluate("window.roomPressure.stop()")
        _browser_until(
            page,
            lambda: all(
                _badge_states(page).get(member) == "offline" for member in peers
            ),
            timeout=62,
            message="Expired real heartbeats did not become Offline",
        )
        expected = stack.api.call("GET", "/v1/presence", stack.reader.token)["members"]
        assert all(
            row["state"] == "offline" for row in expected if row["member_id"] in peers
        )


def _exercise(ws, quick, profile, benchmark, mode):
    room_count, writer_count, waves = PROFILE["quick" if quick else profile]
    labels = {
        "profile": profile,
        "smoke": quick,
        "workload": mode,
        "rooms": room_count,
        "concurrent_writers": writer_count,
        "distinct_heartbeat_members": 1
        if mode == "same-member"
        else writer_count
        if mode in {"distinct-members", "mixed"}
        else 0,
    }
    samples, counts = defaultdict(list), {}
    try:
        with room_sync_stack(ws, desktop=True, forward_events=True) as stack:
            rooms, writers = _joined_fixtures(
                stack,
                room_count,
                writer_count,
                expanded_pressure=mode == "mixed" and not quick,
            )
            room_ids = list(rooms)
            with console_listener(stack.first_reader, desktop=True) as (console, _):
                grant = sign_in(console, stack)["offline_grant"]
                proc = ws.procs[-1]
                origin = str(console.base_url).rstrip("/")
                bridge = DesktopBridge(console, grant)
                with browser_page(origin, required=True) as (page, _):
                    desktop_route(page, origin, bridge)
                    page.goto(origin + "/")
                    page.evaluate(
                        "(reader) => {window.reader = reader}", stack.reader.member_id
                    )
                    page.evaluate(BROWSER_OBSERVER)
                    devtools = page.context.new_cdp_session(page)
                    devtools.send("Performance.enable")
                    _browser_until(
                        page,
                        lambda: (
                            set(bridge.previews) == rooms.keys()
                            and all(
                                {"chat", "members"} <= preview.keys()
                                for preview in bridge.previews.values()
                            )
                        ),
                        timeout=20 if quick else 50,
                        message=lambda: (
                            f"Client did not warm all joined rooms: {bridge.workspace_state}, "
                            f"{bridge.preview_state}, requests {bridge.requests}, "
                            f"panes {[sorted(view.keys()) for view in bridge.previews.values()]}"
                        ),
                    )
                    assert all(
                        len(view["chat"]["messages"]) <= 20
                        for view in bridge.previews.values()
                    )
                    usage_before = _client_usage(proc) | _renderer_usage(devtools)
                    for room in room_ids:
                        assert rooms[room] in str(
                            bridge.previews[room]["chat"]["messages"]
                        )
                    first = _switch(page, room_ids[0], first=True)
                    samples["warm_switch_to_frame"].append(first["milliseconds"])
                    page.evaluate("window.roomPressure.start()")
                    before_presence_requests = len(stack.relay.calls("/v1/presence"))
                    stop, started = Event(), Event()
                    with ThreadPoolExecutor(max_workers=1) as pool:
                        load = pool.submit(
                            _writes,
                            stack.api.base,
                            room_ids,
                            writers,
                            mode,
                            waves,
                            stop,
                            started,
                        )
                        try:
                            assert started.wait(8), "Scripted write pool did not start"
                            deadline = time.monotonic() + (
                                0 if quick else 18 if profile == "weekly" else 5
                            )
                            expanded = {}
                            short_revisits = 0
                            missing_expansions = 0
                            first_pass = True
                            while first_pass or time.monotonic() < deadline:
                                order = [*room_ids[1:], room_ids[0]]
                                for room in order:
                                    frame = _switch(page, room)
                                    samples["warm_switch_to_frame"].append(
                                        frame["milliseconds"]
                                    )
                                    assert (
                                        rooms[room].rsplit(" seeded ", 1)[0]
                                        in frame["messages"]
                                        or f"Load message {room}" in frame["messages"]
                                    )
                                    assert {
                                        writer.member_id for writer in writers
                                    } <= frame["members"].keys()
                                    if (
                                        room in expanded
                                        and time.monotonic() - expanded[room] < 29
                                    ):
                                        short_revisits += 1
                                        missing_expansions += (
                                            frame["messageCount"] <= 20
                                        )
                                    _page_older(
                                        page,
                                        stack,
                                        bridge,
                                        room,
                                        samples,
                                        scroll=first_pass,
                                    )
                                    if page.locator("#messages > article").count() > 20:
                                        expanded[room] = time.monotonic()
                                    for name, value in (
                                        _client_usage(proc) | _renderer_usage(devtools)
                                    ).items():
                                        if name.endswith(("_heap", "_rss")):
                                            samples[name].append(value)
                                first_pass = False
                            counts["expanded_room_short_revisits"] = short_revisits
                            counts["expanded_window_missing_on_short_revisit"] = (
                                missing_expansions
                            )
                            # The high-history room crosses the 100-row SQLite window with
                            # successive cursors. Other rooms start with one local older page.
                            _switch(page, room_ids[0])
                            for _ in range(7):
                                _page_older(page, stack, bridge, room_ids[0], samples)
                        finally:
                            stop.set()
                        sent, beats, elapsed = load.result()
                    counts["workload_message_count"] = len(sent)
                    counts["workload_heartbeat_count"] = beats
                    counts["workload_message_rate"] = len(sent) / elapsed
                    counts["workload_heartbeat_rate"] = beats / elapsed
                    counts["client_presence_requests_during_workload"] = (
                        len(stack.relay.calls("/v1/presence"))
                        - before_presence_requests
                    )
                    assert samples["older_sqlite_hit"], (
                        "No older page used local SQLite coverage"
                    )
                    assert samples["older_server_miss"], (
                        "No older page crossed the local coverage window"
                    )
                    required_online = {}
                    if mode in {"same-member", "distinct-members", "mixed"}:
                        peers = writers[:1] if mode == "same-member" else writers
                        # _confirm_presence refreshes the shared writer (NP-24)
                        # or every distinct writer (NP-25) immediately before
                        # verification. NP-26 deliberately waits for expiry.
                        if mode != "mixed":
                            required_online = {writer.member_id: writer for writer in peers}
                        _confirm_presence(
                            page, stack, peers, samples, expires=mode == "mixed"
                        )
                        assert samples["presence_ack_to_frame"], (
                            "No observed outcome for a presence update"
                        )
                    if mode == "mixed":
                        _recovery(page, stack, room_ids[0], samples)
                        _membership_change(page, stack, room_ids[0], writers[-1])
                    for room in room_ids:
                        if page.locator("#room-id").input_value() != room:
                            _switch(page, room)
                        _verify_room(page, stack, room, required_online=required_online)
                    samples["client_preview_payload_bytes"].extend(
                        bridge.retained_bytes
                    )
                    assert max(bridge.retained_bytes) <= 8 * 1024 * 1024, (
                        f"Retained preview payload exceeded 8 MiB ({max(bridge.retained_bytes)} bytes)"
                    )
                    visible = page.evaluate("window.roomPressure.read()")
                    assert not visible["nonLiveFrames"], (
                        f"Healthy workload left Live: {visible['nonLiveFrames']}"
                    )
                    counts["older_page_retries"] = len(samples["older_retry_attempt"])
                    assert not visible["blankFrames"], (
                        f"Unexpected all-Unknown frames: {visible['blankFrames']}"
                    )
                    samples["browser_long_task"].extend(visible["longTasks"])
                    counts["browser_long_task_count"] = len(visible["longTasks"])
                    samples["server_message_timestamp_to_frame"].extend(
                        max(0, visible["shown"][key] - stamp)
                        for key, stamp in sent.items()
                        if key in visible["shown"]
                    )
                    counts["chat_commits_matching_frame_samples"] = len(
                        samples["server_message_timestamp_to_frame"]
                    )
                    if sent:
                        assert samples["server_message_timestamp_to_frame"], (
                            "No delivered chat commit was observed"
                        )
                    for name, value in (
                        _client_usage(proc) | _renderer_usage(devtools)
                    ).items():
                        if name in usage_before and name.endswith(
                            ("_cpu_time", "_task_time")
                        ):
                            samples[name].append(ms(value - usage_before[name]))
                    counts["client_presence_requests"] = len(
                        stack.relay.calls("/v1/presence")
                    )
                    counts["console_previews_requests"] = bridge.requests[
                        "/api/room-previews"
                    ]
                    counts["console_history_requests"] = bridge.requests["/api/room"]
                    counts["console_roster_requests"] = bridge.requests[
                        "/api/room-members"
                    ]
                    counts["client_preview_scope_drops"] = bridge.evictions
    except AssertionError as exc:
        message = str(exc) or traceback.format_exc(limit=3)[-1400:]
        raise BenchmarkFailure(
            message, _report(benchmark, labels, samples, counts)
        ) from exc
    return _report(benchmark, labels, samples, counts)


async def one_room(ws, quick, profile):
    return await asyncio.to_thread(_exercise, ws, quick, profile, "NP-22", "one-room")


async def multi_room(ws, quick, profile):
    return await asyncio.to_thread(_exercise, ws, quick, profile, "NP-23", "multi-room")


async def same_member(ws, quick, profile):
    return await asyncio.to_thread(
        _exercise, ws, quick, profile, "NP-24", "same-member"
    )


async def distinct_members(ws, quick, profile):
    return await asyncio.to_thread(
        _exercise, ws, quick, profile, "NP-25", "distinct-members"
    )


async def mixed_recovery(ws, quick, profile):
    return await asyncio.to_thread(_exercise, ws, quick, profile, "NP-26", "mixed")


WARM_ROOM_BENCHMARKS = {
    "NP-22": ("Desktop warm switches and history under one-room chat load", one_room),
    "NP-23": (
        "Desktop warm switches and history under simultaneous multi-room chat load",
        multi_room,
    ),
    "NP-24": ("Desktop presence churn from the same member across rooms", same_member),
    "NP-25": (
        "Desktop presence churn from distinct members across rooms",
        distinct_members,
    ),
}
WARM_ROOM_RECOVERY = {
    "NP-26": (
        "Desktop mixed chat and presence load with transport and roster recovery",
        mixed_recovery,
    ),
}
