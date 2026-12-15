import assert from "node:assert/strict";
import test from "node:test";
import {clearTeam, deafReason, renderTeam, roomMembers, teamRendered, toggleInactiveTeam} from "../../../../../../client/shared/src/teamup_client/console/console-members.js";

class Element {
  dataset = {};
  children = [];
  #text = "";

  get textContent() { return this.#text; }
  set textContent(value) {
    this.replaceChildren();
    this.#text = value;
  }

  get nextElementSibling() {
    const siblings = this.parentElement?.children;
    return siblings?.[siblings.indexOf(this) + 1] ?? null;
  }

  addEventListener() {}
  setAttribute(name, value) { this[name] = value; }

  matches(selector) {
    assert.equal(selector, ":popover-open");
    return false;
  }

  append(...items) {
    for (const item of items) item.parentElement = this;
    this.children.push(...items);
  }

  contains(item) {
    return this === item || this.children.some((child) => child.contains?.(item));
  }

  replaceChildren(...items) {
    for (const child of this.children) child.parentElement = null;
    for (const child of items) child.parentElement = this;
    this.children = items;
  }

  insertBefore(item, next) {
    if (document.activeElement === item) document.activeElement = null;
    const siblings = this.children.filter((child) => child !== item);
    siblings.splice(next ? siblings.indexOf(next) : siblings.length, 0, item);
    this.replaceChildren(...siblings);
  }

  querySelectorAll(selector) {
    assert.equal(selector, ".presence[data-deadline]");
    const descendants = (item) => (item.children ?? []).flatMap((child) => [child, ...descendants(child)]);
    return descendants(this).filter((badge) =>
      badge.className === "presence" && Object.hasOwn(badge.dataset, "deadline"));
  }

  remove() {
    this.parentElement.replaceChildren(...this.parentElement.children.filter((child) => child !== this));
  }

  removeAttribute(attribute) {
    delete this[attribute];
  }
}

function teamPage(t) {
  const elements = new Map(["team-list", "team-inactive", "team-inactive-heading", "team-inactive-toggle"]
    .map((id) => [id, new Element()]));
  globalThis.document = {getElementById: (id) => elements.get(id), createElement: () => new Element()};
  t.after(() => { delete globalThis.document; });
  return {
    list: elements.get("team-list"),
    inactive: elements.get("team-inactive"),
    heading: elements.get("team-inactive-heading"),
    toggle: elements.get("team-inactive-toggle"),
  };
}

function member(id, state, age_ms = 0) {
  return {id, role: id, presence: {state, age_ms}};
}

function message(id, sender_member_id, recipient_member_ids = []) {
  return {id, sender_member_id, recipient_member_ids, created_at: null};
}

function room(t, members, messages, options = {}) {
  const elements = new Map(["roster", "roster-title", "roster-status", "member-detail"]
    .map((id) => [id, new Element()]));
  const rail = elements.get("roster");
  globalThis.document = {
    getElementById: (id) => elements.get(id),
    createElement: () => new Element(),
    createElementNS: () => new Element(),
    createTextNode: (text) => ({textContent: text}),
    addEventListener() {},
  };
  globalThis.window = {addEventListener() {}};
  t.after(() => {
    delete globalThis.document;
    delete globalThis.window;
  });

  let now = 0;
  t.mock.method(performance, "now", () => now);
  t.mock.timers.enable({apis: ["setTimeout"]});
  let transcript = {state: "ready", messages};
  const roster = roomMembers({
    read: async () => ({state: "ready", members}),
    subject: () => ({room: "room", session: "session"}),
    chat: () => transcript,
    policyChanged() {},
    ...options,
  });
  return {
    refresh: roster.refresh,
    reset: roster.reset,
    markStale: roster.markStale,
    publish: roster.publish,
    orderedIds: () => rail.children.map((row) => row.dataset.member),
    action: (id) => rail.children.find((row) => row.dataset.member === id)?.children
      .find((child) => child.className === "member-action"),
    focus(id) {
      const row = rail.children.find((item) => item.dataset.member === id);
      document.activeElement = row.children[0];
    },
    focusedId: () => document.activeElement?.parentElement?.dataset.member,
    setTranscript(result) {
      transcript = result;
      roster.chatChanged();
    },
    advanceTime(ms) {
      now += ms;
      t.mock.timers.tick(ms);
    },
  };
}

test("room roster groups Online members and orders each group by visible communication", async (t) => {
  const roster = room(t, [
    member("a", "offline"), member("b", "online"), member("c", "offline"),
    member("d", "online"), member("e", "unknown"), member("f", "online"),
    member("g", "online"), member("h", "unknown"),
  ], [
    message("9007199254740992", "b"),
    message("9007199254740993", "c"),
    message("9007199254740994", "f", ["d"]),
    message("9007199254740995", "e", ["a"]),
  ]);

  await roster.refresh();
  assert.deepEqual(roster.orderedIds(), ["d", "f", "b", "g", "a", "e", "c", "h"]);
});

test("room roster updates as the authorized transcript changes", async (t) => {
  const messages = [message("1", "a")];
  const roster = room(t, [member("a", "online"), member("b", "online")], messages);
  await roster.refresh();
  assert.deepEqual(roster.orderedIds(), ["a", "b"]);

  roster.focus("b");
  roster.setTranscript({state: "ready", messages: [...messages, message("2", "b")]});
  assert.deepEqual(roster.orderedIds(), ["b", "a"]);
  assert.equal(roster.focusedId(), "b");

  roster.setTranscript({state: "board_ack_required", messages: []});
  assert.deepEqual(roster.orderedIds(), ["a", "b"]);

  roster.setTranscript({state: "ready"});
  assert.deepEqual(roster.orderedIds(), ["a", "b"]);
});

test("an expired Online badge moves its member into the remaining group", async (t) => {
  const roster = room(t, [member("a", "online", 44990), member("b", "offline")], [message("1", "b")]);
  await roster.refresh();
  assert.deepEqual(roster.orderedIds(), ["a", "b"]);

  roster.advanceTime(10);
  assert.deepEqual(roster.orderedIds(), ["b", "a"]);
});

test("room role labels reflect the current authorized roster and clear on reset", async (t) => {
  const reads = [];
  const updates = [];
  const roster = room(t, [], [], {
    read: () => new Promise((resolve) => reads.push(resolve)),
    namesChanged: (names) => updates.push(names),
  });
  const firstRead = roster.refresh();
  reads.shift()({state: "ready", members: [
    {id: "11111111-old", role: "Coordinator"},
    {id: "22222222-old", role: "Coordinator"},
    {id: "33333333-old", role: "Reviewer"},
  ]});
  await firstRead;
  assert.deepEqual(updates.at(-1), new Map([
    ["11111111-old", "Coordinator (11111111)"],
    ["22222222-old", "Coordinator (22222222)"],
    ["33333333-old", "Reviewer"],
  ]));

  const oldRead = roster.refresh();
  const oldResponse = reads.shift();
  roster.reset();
  assert.deepEqual(updates.at(-1), new Map());

  const nextRead = roster.refresh();
  reads.shift()({state: "ready", members: [{id: "44444444-new", role: "Editor"}]});
  await nextRead;
  oldResponse({state: "ready", members: [{id: "33333333-old", role: "Reviewer"}]});
  await oldRead;
  assert.deepEqual(updates.at(-1), new Map([["44444444-new", "Editor"]]));

  const deniedRead = roster.refresh();
  reads.shift()({state: "not_found", members: []});
  await deniedRead;
  assert.deepEqual(updates.at(-1), new Map());
});

test("a board refresh preserves known role labels while the roster reloads", async (t) => {
  const updates = [];
  const roster = room(t, [{id: "member", role: "Reviewer"}], [], {
    namesChanged: (names) => updates.push(names),
  });
  await roster.refresh();
  roster.reset({preserveNames: true});

  assert.deepEqual(updates, [new Map([["member", "Reviewer"]])]);
  assert.deepEqual(roster.orderedIds(), []);
});

test("the roster renders icon actions only on eligible rows", async (t) => {
  const called = [];
  const roster = room(t, [
    member("mine", "online"), member("target", "online"), member("other", "online"),
  ], [], {
    actionFor: ({id}) => ({
      mine: {kind: "leave", run: () => called.push("mine")},
      target: {kind: "remove", run: () => called.push("target")},
    })[id],
  });
  await roster.refresh();
  const leave = roster.action("mine");
  assert.equal(leave?.title, "Leave this room");
  assert.equal(leave["aria-label"], leave.title);
  assert.equal(leave.children.length, 1);
  assert.equal(roster.action("target")?.title, "Remove from room");
  assert.equal(roster.action("other"), undefined);
  leave.onclick();
  assert.deepEqual(called, ["mine"]);
});

test("Team lists Online members by name, collapses the rest, and clears uptime at local expiry", (t) => {
  const {list, inactive, heading, toggle} = teamPage(t);
  let now = 0;
  t.mock.method(performance, "now", () => now);
  t.mock.timers.enable({apis: ["setTimeout"]});
  const onlineSince = "2026-11-25T12:00:00Z";
  const online = (id, name, duration, age_ms = 0) => ({
    ...member(id, "online", age_ms),
    name,
    presence: {
      state: "online", age_ms, observed_at: onlineSince,
      online_since: onlineSince, online_for_ms: duration,
    },
  });
  const members = [
    member("alfa", "offline"), online("zed", "Zed", 59_000),
    online("beta", "Beta", 60_000, 44_000),
    online("room", "Room", 3_999_999), online("days", "Days", 262_800_000),
    online("old", "Old Server", undefined), member("AAA", "unknown"),
  ];
  const values = () => [...list.children, ...inactive.children].map(({children}) => [
    children[0].children[0].children[0].textContent,
    children[3]?.children[0]?.dateTime ?? children[3]?.textContent,
    children[4]?.textContent,
  ]);
  renderTeam({members}, now);
  assert.deepEqual(values(), [
    ["Beta", onlineSince, "1m 0s"], ["Days", onlineSince, "3d 1h"],
    ["Old Server", "—", "—"], ["Room", onlineSince, "1h 6m"],
    ["Zed", onlineSince, "59s"], ["AAA", "—", "—"], ["alfa", "—", "—"],
  ]);
  const names = (group) => group.children.map(({children}) => children[0].children[0].children[0].textContent);
  assert.deepEqual(names(inactive), ["AAA", "alfa"]);
  assert.equal(toggle.textContent, "Inactive members (2)");
  assert.deepEqual([heading.hidden, inactive.hidden, toggle["aria-expanded"]], [false, true, "false"]);
  toggleInactiveTeam();
  assert.deepEqual([inactive.hidden, toggle["aria-expanded"]], [false, "true"]);
  now += 1_000;
  t.mock.timers.tick(1_000);
  assert.deepEqual(names(inactive), ["AAA", "alfa", "Beta"]);
  assert.deepEqual(values().at(-1), ["Beta", "—", "—"]);
  assert.equal(toggle.textContent, "Inactive members (3)");
  assert.equal(inactive.hidden, false);
  toggleInactiveTeam();
  assert.equal(inactive.hidden, true);
  renderTeam({members: [...members.filter(({id}) => id !== "beta"),
    online("beta", "Beta", 62_000)]}, now);
  assert.deepEqual(values()[0], ["Beta", onlineSince, "1m 2s"]);
  assert.equal(toggle.textContent, "Inactive members (2)");
  renderTeam({members: [online("zed", "Zed", 1_000)]}, now);
  assert.deepEqual([names(list), heading.hidden, inactive.hidden], [["Zed"], true, true]);
  renderTeam({members: [member("alfa", "offline")]}, now);
  assert.deepEqual([names(list), names(inactive), heading.hidden, teamRendered()], [[], ["alfa"], false, true]);
  clearTeam();
  assert.deepEqual([names(inactive), heading.hidden, teamRendered()], [[], true, false]);
});

const reasons = {
  disabled: "Online, but wake is turned off for this session",
  no_driver: "Online, but nothing is attached that TeamUp could wake",
  restricted: "Online, but wake admits only selected senders",
  failing: "Online, but the last 3 wake attempts failed",
};

function reachable(id, reachability, state = "online", age_ms = 0) {
  return {id, role: id, presence: {state, age_ms, observed_at: "2026-11-29T00:00:00Z", reachability}};
}

const badgeOf = (row) => row.children[0].children[1];

test("deaf reasons follow the reported state and the room allowlist", () => {
  for (const [state, reason] of Object.entries(reasons)) {
    assert.equal(deafReason({state, rooms: null}, "room"), reason);
    assert.equal(deafReason({state, rooms: ["room"]}, "room"), reason);
  }
  assert.equal(deafReason({state: "ready", rooms: null}, "room"), null);
  assert.equal(deafReason({state: "ready", rooms: ["ROOM"]}, "room"), null);
  assert.equal(deafReason({state: "ready", rooms: ["other"]}, "room"),
    "Online, but wake is not permitted in this room");
  // Team view has no room, so only the state matters.
  assert.equal(deafReason({state: "ready", rooms: ["other"]}), null);
  for (const value of [null, undefined, "ready", {state: "toString"}, {state: "asleep", rooms: null}]) {
    assert.equal(deafReason(value, "room"), null);
  }
});

test("room roster shows orange for online but deaf members and keeps them online", async (t) => {
  const roster = room(t, [
    reachable("ready", {state: "ready", rooms: null}),
    reachable("old", undefined),
    reachable("off", {state: "disabled", rooms: []}),
    reachable("elsewhere", {state: "ready", rooms: ["other"]}),
    reachable("here", {state: "ready", rooms: ["room"]}),
    reachable("failing", {state: "failing", rooms: null}),
    reachable("gone", {state: "disabled", rooms: []}, "offline"),
  ], []);
  await roster.refresh();
  const rail = document.getElementById("roster");
  const badges = new Map(rail.children.map((row) => [row.dataset.member, badgeOf(row)]));
  const view = (id) => [badges.get(id).dataset.presence, badges.get(id).dataset.reachability,
    badges.get(id).title?.split(" · ")[0]];
  assert.deepEqual(view("ready"), ["online", undefined, "Online"]);
  assert.deepEqual(view("old"), ["online", undefined, "Online"]);
  assert.deepEqual(view("here"), ["online", undefined, "Online"]);
  assert.deepEqual(view("off"), ["online", "deaf", reasons.disabled]);
  assert.deepEqual(view("failing"), ["online", "deaf", reasons.failing]);
  assert.deepEqual(view("elsewhere"), ["online", "deaf", "Online, but wake is not permitted in this room"]);
  assert.equal(badges.get("off").textContent, "Online");
  assert.deepEqual(view("gone"), ["offline", undefined, "Last heartbeat 0s ago at refresh"]);
  assert.equal(roster.orderedIds().at(-1), "gone");

  roster.advanceTime(45_000);
  assert.deepEqual(view("off"), ["unknown", undefined, undefined]);
});

test("Team view marks deaf members from their reported state", (t) => {
  const {list} = teamPage(t);
  t.mock.method(performance, "now", () => 0);
  t.mock.timers.enable({apis: ["setTimeout"]});
  renderTeam({members: [
    reachable("a", {state: "restricted", rooms: ["r"]}),
    reachable("b", {state: "ready", rooms: ["r"]}),
    reachable("c", {state: "no_driver", rooms: null}),
  ]}, 0);
  const badges = new Map(list.children.map((row) => [row.children[0].children[0].children[0].textContent,
    row.children[0].children[1]]));
  assert.equal(badges.get("a").dataset.reachability, "deaf");
  assert.equal(badges.get("a").title.split(" · ")[0], reasons.restricted);
  assert.equal(badges.get("b").dataset.reachability, undefined);
  assert.equal(badges.get("b").title.split(" · ")[0], "Online");
  assert.equal(badges.get("c").title.split(" · ")[0], reasons.no_driver);
});

test("room roster rows carry the liveness flag and the last check-in", async (t) => {
  const flagged = {
    ...member("a", "online"),
    liveness: {
      stage: "flagged", cause: "no_reply", message_id: 6918, since: null,
      quiet_since: new Date(Date.now() - 17 * 60_000 - 1000).toISOString(),
      last_check_in: {status: "Parsing logs", eta: null, at: "2026-11-28T15:42:00Z"},
    },
  };
  const roster = room(t, [flagged, member("b", "online")], []);
  await roster.refresh();
  const button = (id) => document.getElementById("roster").children
    .find((row) => row.dataset.member === id).children[0];
  const marker = button("a").children.find((child) => child.className === "liveness-flag");
  assert.equal(marker.title, "No reply to msg-6918 for 17 min");
  const checkIn = button("a").children.find((child) => child.className === "member-check-in");
  assert.match(checkIn.textContent, /Parsing logs$/);
  assert.equal(button("b").children.some((child) => child.className === "liveness-flag"), false);
});


test("a transient roster failure preserves names and removes live actions until revalidation", async (t) => {
  const ready = {state: "ready", members: [member("reader", "online")]};
  let result = ready;
  const roster = room(t, [], [], {
    read: async () => result,
    actionFor: () => ({kind: "leave"}),
  });
  await roster.refresh();
  assert.ok(roster.action("reader"));

  result = {state: "unavailable"};
  await roster.refresh();
  assert.deepEqual(roster.orderedIds(), ["reader"]);
  assert.equal(roster.action("reader"), undefined);

  result = ready;
  await roster.refresh();
  assert.ok(roster.action("reader"));

  result = {state: "not_found", members: []};
  await roster.refresh();
  assert.deepEqual(roster.orderedIds(), []);
});

test("an authoritative denial clears the roster even when a connection change superseded the read", async (t) => {
  let respond;
  let result = {state: "ready", members: [member("reader", "online")]};
  const roster = room(t, [], [], {
    read: () => result ?? new Promise((resolve) => { respond = resolve; }),
  });
  await roster.refresh({preservePresence: true});
  assert.deepEqual(roster.orderedIds(), ["reader"]);

  result = null;
  roster.advanceTime(1);
  const pending = roster.refresh({preservePresence: true});
  roster.markStale({preservePresence: true});
  assert.deepEqual(roster.orderedIds(), ["reader"]);
  respond({state: "not_found", members: []});
  await pending;
  assert.deepEqual(roster.orderedIds(), []);
  assert.equal(document.getElementById("roster-status").textContent, "Room members unavailable.");
});

test("a superseded transient roster failure keeps the retained roster", async (t) => {
  let respond;
  let result = {state: "ready", members: [member("reader", "online")]};
  const roster = room(t, [], [], {
    read: () => result ?? new Promise((resolve) => { respond = resolve; }),
  });
  await roster.refresh({preservePresence: true});
  result = null;
  const pending = roster.refresh({preservePresence: true});
  roster.markStale({preservePresence: true});
  respond({state: "unavailable", members: []});
  await pending;
  assert.deepEqual(roster.orderedIds(), ["reader"]);
});

test("a superseded sign-out answer clears the roster", async (t) => {
  let respond;
  let result = {state: "ready", members: [member("reader", "online")]};
  const roster = room(t, [], [], {
    read: () => result ?? new Promise((resolve) => { respond = resolve; }),
  });
  await roster.refresh({preservePresence: true});
  result = null;
  const pending = roster.refresh({preservePresence: true});
  roster.markStale({preservePresence: true});
  respond({state: "sign_in_required", members: []});
  await pending;
  assert.deepEqual(roster.orderedIds(), []);
});

test("a superseded denial cannot replace a newer page loaded at the same instant", async (t) => {
  const replies = [];
  const roster = room(t, [], [], {
    read: () => new Promise((resolve) => replies.push(resolve)),
  });
  const first = roster.refresh();
  replies[0]({state: "ready", members: [member("reader", "online")]});
  await first;
  const older = roster.refresh();  // The clock does not move between these reads.
  roster.markStale();
  const newer = roster.refresh();
  replies[2]({state: "ready", members: [member("writer", "online")]});
  await newer;
  replies[1]({state: "not_found", members: []});
  await older;
  assert.deepEqual(roster.orderedIds(), ["writer"]);
});

test("a reset after markStale still cancels the read's late denial", async (t) => {
  let respond;
  let result = {state: "ready", members: [member("reader", "online")]};
  const roster = room(t, [], [], {
    read: () => result ?? new Promise((resolve) => { respond = resolve; }),
  });
  await roster.refresh();
  result = null;
  const pending = roster.refresh();
  roster.markStale();
  roster.reset();
  const status = document.getElementById("roster-status").textContent;
  respond({state: "not_found", members: []});
  await pending;
  assert.equal(document.getElementById("roster-status").textContent, status);
  assert.notEqual(status, "Room members unavailable.");
});

test("a denial read before a newer published page leaves that page", async (t) => {
  let respond;
  let result = {state: "ready", members: [member("reader", "online")]};
  const roster = room(t, [], [], {
    read: () => result ?? new Promise((resolve) => { respond = resolve; }),
  });
  await roster.refresh();
  result = null;
  roster.advanceTime(1);
  const pending = roster.refresh();
  roster.advanceTime(1);
  roster.publish({state: "ready", members: [member("writer", "online")]}, performance.now());
  assert.deepEqual(roster.orderedIds(), ["writer"]);
  respond({state: "not_found", members: []});
  await pending;
  assert.deepEqual(roster.orderedIds(), ["writer"]);
});

test("a denial still clears a page published from data older than the read", async (t) => {
  let respond;
  let result = {state: "ready", members: [member("reader", "online")]};
  const roster = room(t, [], [], {
    read: () => result ?? new Promise((resolve) => { respond = resolve; }),
  });
  await roster.refresh();
  roster.advanceTime(1);
  const older = performance.now();
  roster.advanceTime(1);
  result = null;
  const pending = roster.refresh();
  roster.publish({state: "ready", members: [member("writer", "online")]}, older);
  assert.deepEqual(roster.orderedIds(), ["writer"]);
  respond({state: "not_found", members: []});
  await pending;
  assert.deepEqual(roster.orderedIds(), []);
});

test("a superseded read with an unrecognized state keeps the retained roster", async (t) => {
  let respond;
  let result = {state: "ready", members: [member("reader", "online")]};
  const roster = room(t, [], [], {
    read: () => result ?? new Promise((resolve) => { respond = resolve; }),
  });
  await roster.refresh({preservePresence: true});
  result = null;
  const pending = roster.refresh({preservePresence: true});
  roster.markStale({preservePresence: true});
  respond({state: "retry_later", members: []});
  await pending;
  assert.deepEqual(roster.orderedIds(), ["reader"]);
});

test("a late denial from a read cancelled by reset leaves the reset roster alone", async (t) => {
  let respond;
  let result = {state: "ready", members: [member("reader", "online")]};
  const roster = room(t, [], [], {
    read: () => result ?? new Promise((resolve) => { respond = resolve; }),
  });
  await roster.refresh();
  result = null;
  const pending = roster.refresh();
  roster.reset();
  const status = document.getElementById("roster-status").textContent;
  respond({state: "not_found", members: []});
  await pending;
  assert.equal(document.getElementById("roster-status").textContent, status);
  assert.notEqual(status, "Room members unavailable.");
});

test("a warm roster retains a valid heartbeat through a transient refresh and expires on its original deadline", async (t) => {
  let result = {state: "ready", members: [member("reader", "online", 41_000)]};
  const roster = room(t, [], [], {read: async () => result});
  const badge = () => badgeOf(document.getElementById("roster").children[0]).dataset.presence;
  await roster.refresh({preservePresence: true});
  roster.advanceTime(1000);
  result = {state: "unavailable"};
  await roster.refresh({preservePresence: true});
  assert.equal(badge(), "online");
  roster.advanceTime(2999);
  assert.equal(badge(), "online");
  roster.advanceTime(1);
  assert.equal(badge(), "unknown");
});

test("room roster preserves last known presence across presence_as_of: null and still expires Online at 45s", async (t) => {
  let result = {
    state: "ready",
    presence_as_of: "2026-12-13T00:00:00Z",
    members: [member("alice", "online", 40_000), member("bob", "offline", 10_000)],
  };
  const roster = room(t, [], [], {read: async () => result});
  const badges = () => new Map(
    document.getElementById("roster").children.map((row) => [row.dataset.member, badgeOf(row).dataset.presence]),
  );

  await roster.refresh();
  assert.deepEqual(Object.fromEntries(badges()), {alice: "online", bob: "offline"});

  // Unobserved refresh (presence_as_of: null) preserves existing badges and safely renders new member as unknown.
  roster.advanceTime(2_000);
  result = {
    state: "ready",
    presence_as_of: null,
    members: [
      {id: "alice", role: "alice", presence: null},
      {id: "bob", role: "bob", presence: null},
      {id: "carol", role: "carol", presence: null},
    ],
  };
  await roster.refresh();
  assert.deepEqual(Object.fromEntries(badges()), {alice: "online", bob: "offline", carol: "unknown"});

  // Retained Online badge still expires on its original 45s lease (40_000 + 2_000 + 3_000 = 45_000).
  roster.advanceTime(2_999);
  assert.equal(badges().get("alice"), "online");
  roster.advanceTime(1);
  assert.equal(badges().get("alice"), "unknown");
  // Retained Offline stays Offline across unobserved refreshes.
  assert.equal(badges().get("bob"), "offline");

  // Authoritative observation with unknown transitions Bob immediately.
  result = {
    state: "ready",
    presence_as_of: "2026-12-13T00:01:00Z",
    members: [
      member("alice", "online", 0),
      {id: "bob", role: "bob", presence: {state: "unknown", observed_at: null, age_ms: null}},
    ],
  };
  await roster.refresh();
  assert.deepEqual(Object.fromEntries(badges()), {alice: "online", bob: "unknown"});

  // Reset clears retained presence so subsequent unobserved refresh shows unknown.
  roster.reset();
  result = {
    state: "ready",
    presence_as_of: null,
    members: [{id: "alice", role: "alice", presence: null}],
  };
  await roster.refresh();
  assert.deepEqual(Object.fromEntries(badges()), {alice: "unknown"});
});

test("a stale roster render hides presence without dropping the retained observation", async (t) => {
  let result = {
    state: "ready",
    presence_as_of: "2026-12-13T00:00:00Z",
    members: [member("alice", "online", 40_000)],
  };
  const roster = room(t, [], [], {read: async () => result});
  const badge = () => badgeOf(document.getElementById("roster").children[0]).dataset.presence;
  await roster.refresh();
  assert.equal(badge(), "online");

  // A failed refresh renders the last loaded roster as stale and hides presence.
  roster.advanceTime(1_000);
  result = {state: "unavailable"};
  await roster.refresh();
  assert.equal(badge(), "unknown");

  // The next unobserved refresh still has the retained observation and its original lease.
  roster.advanceTime(1_000);
  result = {state: "ready", presence_as_of: null, members: [{id: "alice", role: "alice", presence: null}]};
  await roster.refresh();
  assert.equal(badge(), "online");
  roster.advanceTime(2_999);
  assert.equal(badge(), "online");
  roster.advanceTime(1);
  assert.equal(badge(), "unknown");
});

test("Team view preserves last known presence across presence_as_of: null and still expires Online at 45s", (t) => {
  const {list, inactive} = teamPage(t);
  let now = 0;
  t.mock.method(performance, "now", () => now);
  t.mock.timers.enable({apis: ["setTimeout"]});
  const names = (group) => group.children.map(({children}) => children[0].children[0].children[0].textContent);

  renderTeam({
    presence_as_of: "2026-12-13T00:00:00Z",
    members: [member("alice", "online", 40_000), member("bob", "offline", 5_000)],
  }, now);
  assert.deepEqual([names(list), names(inactive)], [["alice"], ["bob"]]);

  now += 2_000;
  renderTeam({
    presence_as_of: null,
    members: [
      {id: "alice", role: "alice", presence: null},
      {id: "bob", role: "bob", presence: null},
    ],
  }, now);
  assert.deepEqual([names(list), names(inactive)], [["alice"], ["bob"]]);

  now += 3_000;
  t.mock.timers.tick(3_000);
  assert.deepEqual([names(list), names(inactive)], [[], ["alice", "bob"]]);

  clearTeam();
  renderTeam({
    presence_as_of: null,
    members: [{id: "alice", role: "alice", presence: null}],
  }, now);
  assert.deepEqual([names(list), names(inactive)], [[], ["alice"]]);
});
