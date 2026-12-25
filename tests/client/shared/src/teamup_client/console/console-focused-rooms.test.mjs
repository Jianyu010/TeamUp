import assert from "node:assert/strict";
import test from "node:test";
import {
  creationRetentionDialog, focusedRoomPanel, invitationActionParams, isRoomLeader, leadershipDialog, leadershipKnown,
  leaseWindow, privateAcceptParams,
} from "../../../../../../client/shared/src/teamup_client/console/console-focused-rooms.mjs";

const room = {id: "room", name: "Release"};
const leader = {id: "leader-session", label: "Release lead", member_id: "lead"};
const candidates = [
  {member_id: "a", membership_id: "first-join", role_description: "First", reason: "leadership_terms"},
  {member_id: "b", membership_id: "second-join", role_description: "Second", reason: "recent_work"},
];

class Element {
  children = [];
  listeners = new Map();
  value = "";
  open = false;
  disabled = false;
  addEventListener(name, fn) { this.listeners.set(name, fn); }
  setAttribute() {}
  replaceChildren(...children) { this.children = children; }
  showModal() { this.open = true; }
  close() { this.open = false; this.listeners.get("close")?.(); }
  click() {
    assert.equal(this.disabled, false);
    return this.listeners.get("click")();
  }
}

function dialog(handoff, list = {state: "ready", leadership_epoch: 4, candidates}) {
  const elements = new Map();
  const requests = [];
  const departures = [];
  let refreshes = 0;
  const get = (id) => {
    if (!elements.has(id)) elements.set(id, new Element());
    return elements.get(id);
  };
  const ready = leadershipDialog({
    get,
    node: (_tag, label) => Object.assign(new Element(), {textContent: label}),
    request: async (path, params, action) => {
      requests.push({path, params, action});
      if (action) return handoff;
      if (typeof list === "function") return list();
      return list;
    },
    departed: (...args) => { departures.push(args); },
    refresh: async () => { refreshes++; },
  });
  return {
    ...ready, get, requests, departures, refreshes: () => refreshes,
    open: () => ready.open(leader, room, "leader-join"),
    writes: () => requests.filter(({action}) => action).map(({action}) => action.body),
  };
}

test("opening and dismissing leader Leave never writes", async () => {
  const controls = dialog(null);
  await controls.open();
  assert.equal(controls.get("leadership-dialog").open, true);
  assert.deepEqual(controls.get("leadership-candidate").children.map(({textContent}) => textContent),
    ["Choose a successor", "1. First", "2. Second"]);
  controls.get("leadership-dismiss").click();
  assert.equal(controls.get("leadership-dialog").open, false);
  assert.deepEqual(controls.writes(), []);
  assert.deepEqual(controls.requests.map(({path, params}) => [path, params]), [
    ["/api/room-leadership", {room: room.id, session: leader.id}],
  ]);
});

test("choosing a successor submits the selected membership and candidate epoch", async () => {
  const receipt = {state: "ready", pending: false, left: true};
  const controls = dialog(receipt);
  await controls.open();
  const choice = controls.get("leadership-candidate");
  choice.value = "b";
  choice.listeners.get("change")();
  await controls.get("leadership-choose").click();
  assert.deepEqual(controls.writes(), [{
    leadership_epoch: 4, mode: "choose", leave: true, member_id: "b", membership_id: "second-join",
  }]);
  assert.deepEqual(controls.departures, [[leader, room, receipt, "leader-join"]]);
});

test("selecting a candidate shows their account, responsibility and latest work", async () => {
  const candidate = {
    ...candidates[0], reason: "leader_profile", owner_username: "alice",
    description: "Verifies releases.", recent_work: {
      kind: "task", task_number: 4, title: "Check smoke results", event: "finished",
      created_at: "2026-11-28T03:00:00Z",
    },
  };
  const controls = dialog(null, {state: "ready", leadership_epoch: 4, candidates: [candidate]});
  await controls.open();
  const choice = controls.get("leadership-candidate");
  choice.value = candidate.member_id;
  choice.listeners.get("change")();
  const detail = controls.get("leadership-detail").textContent;
  assert.match(detail, /Leadership role/);
  assert.match(detail, /alice/);
  assert.match(detail, /Verifies releases\./);
  assert.match(detail, /Task #4 Check smoke results finished/);
});

test("automatic selection uses ranking even when the candidate list is empty", async () => {
  const controls = dialog({state: "ready", pending: false, left: true},
    {state: "ready", leadership_epoch: 4, candidates: []});
  await controls.open();
  assert.equal(controls.get("leadership-choose").disabled, true);
  await controls.get("leadership-auto").click();
  assert.deepEqual(controls.writes(), [{leadership_epoch: 4, mode: "auto", leave: true}]);
});

test("deferring keeps the membership visible and refreshes the server outcome", async () => {
  const controls = dialog({state: "ready", pending: true, left: false});
  await controls.open();
  await controls.get("leadership-defer").click();
  assert.deepEqual(controls.writes(), [{leadership_epoch: 4, mode: "defer", leave: true}]);
  assert.deepEqual(controls.departures, []);
  assert.equal(controls.refreshes(), 1);
  assert.match(controls.get("session-action-status").textContent, /still in the room/);
});

test("a stale successor forces a fresh read and clears the previous selection", async () => {
  let reads = 0;
  const controls = dialog({state: "conflict"}, () => ({
    state: "ready", leadership_epoch: 4 + reads++, candidates,
  }));
  await controls.open();
  const choice = controls.get("leadership-candidate");
  choice.value = "a";
  choice.listeners.get("change")();
  await controls.get("leadership-choose").click();
  assert.equal(controls.get("leadership-dialog").open, true);
  assert.equal(controls.get("leadership-choose").disabled, true);
  assert.match(controls.get("leadership-status").textContent, /changed/);
  assert.equal(reads, 2);
  assert.deepEqual(controls.departures, []);
});

test("a pending decision ends when a refreshed workspace no longer lists the leader", async () => {
  const controls = dialog({state: "ready", pending: true, left: false});
  await controls.open();
  assert.equal(controls.get("leadership-session").textContent, leader.label);
  assert.equal(controls.get("leadership-room-name").textContent, room.name);
  await controls.get("leadership-defer").click();
  const joined = {sessions: [{id: leader.id, state: "ready"}], rooms: [{id: room.id, memberships: [{session: leader.id}]}]};
  controls.observe(joined);
  controls.observe({sessions: [], rooms: []});
  assert.match(controls.get("session-action-status").textContent, /still in the room/);
  controls.observe({...joined, rooms: [{id: room.id, memberships: []}]});
  assert.equal(controls.get("session-action-status").textContent, "Release lead is no longer in Release.");
  controls.observe(joined);
  assert.equal(controls.get("session-action-status").textContent, "Release lead is no longer in Release.");

  const unavailable = dialog({state: "ready", pending: true, left: false});
  await unavailable.open();
  await unavailable.get("leadership-defer").click();
  unavailable.observe({...joined, sessions: [{id: leader.id, state: "not_registered"}]});
  assert.match(unavailable.get("session-action-status").textContent, /still in the room/);
  unavailable.observe({sessions: [], rooms: joined.rooms});
  assert.equal(unavailable.get("session-action-status").textContent,
    "Release lead is no longer available. Check its membership in Release.");
});

test("leadership follows the published epoch and lease renewal opens fifteen minutes early", () => {
  const session = {id: "leader-session", member_id: "lead"};
  assert.equal(isRoomLeader({leadership_epoch: 4, leader_member_id: "lead"}, session, {}), true);
  assert.equal(isRoomLeader({leadership_epoch: 4, leader_member_id: "other"}, session, {can_remove_members: true}), false);
  assert.equal(isRoomLeader({memberships: []}, session, {can_remove_members: true}), true);
  assert.equal(isRoomLeader({memberships: []}, session, {}), false);
  assert.equal(isRoomLeader({leadership_epoch: 4, leader_member_id: "lead"}, null, {}), false);
  assert.equal(isRoomLeader({leadership_epoch: 4, leader_member_id: "lead"}, session, undefined), false);
  assert.equal(leadershipKnown({leadership_epoch: 4}), true);
  assert.equal(leadershipKnown({memberships: [{can_remove_members: true}]}), true);
  assert.equal(leadershipKnown({memberships: [{session: "leader-session"}]}), false);

  const now = Date.parse("2026-11-28T12:00:00Z");
  const at = (offset) => new Date(now + offset).toISOString();
  assert.deepEqual([16 * 60_000, 15 * 60_000, 1, 0, -1].map((offset) => leaseWindow(at(offset), now)),
    ["open", "due", "due", "expired", "expired"]);
  assert.equal(leaseWindow(undefined, now), "unknown");
});

const peer = {id: "peer-session", label: "Release peer", member_id: "peer", state: "ready"};
const root = {
  id: "room", name: "Release", leadership_epoch: 4, leader_member_id: "lead",
  memberships: [{session: leader.id, membership_id: "leader-join", acknowledged: 1, current: 1, can_remove_members: true}],
};
const empty = {state: "ready", rooms: [], next_after: null};
const future = (minutes) => new Date(Date.now() + minutes * 60_000).toISOString();
const past = (minutes) => new Date(Date.now() - minutes * 60_000).toISOString();

class Control {
  children = [];
  listeners = new Map();
  dataset = {};
  value = "";
  text = "";
  hidden = false;
  disabled = false;

  get textContent() { return this.text + this.children.map((child) => child.textContent).join(""); }
  set textContent(value) {
    this.children = [];
    this.text = String(value);
  }
  addEventListener(name, fn) { this.listeners.set(name, fn); }
  append(...items) {
    this.children.push(...items.map((item) => typeof item === "string" ? {textContent: item} : item));
  }
  replaceChildren(...children) { this.children = children; }
  contains(item) { return this === item || this.children.some((child) => child.contains?.(item)); }
  focus() { globalThis.document.activeElement = this; }
  click() {
    assert.equal(this.disabled, false);
    return this.listeners.get("click")();
  }
  submit() { return this.listeners.get("submit")({preventDefault() {}}); }
}

function panel(t, {room = root, rooms, sessions = [leader, peer], respond, nativeShell = false} = {}) {
  const elements = new Map();
  const get = (id) => {
    if (!elements.has(id)) elements.set(id, new Control());
    return elements.get(id);
  };
  const state = {room, actor: leader};
  const requests = [];
  const events = {changed: 0, opened: []};
  globalThis.document = {activeElement: null};
  t.after(() => { delete globalThis.document; });
  const api = focusedRoomPanel({
    get,
    node: (tag, textContent, className) => Object.assign(new Control(), {tag, text: textContent ?? "", className}),
    request: async (path, params, action) => {
      requests.push({path, params, action});
      return respond ? respond(path, params, action) : empty;
    },
    room: () => state.room,
    actor: () => state.actor,
    rooms: () => rooms ?? [state.room],
    sessions: () => sessions,
    active: () => true,
    nativeShell: () => nativeShell,
    openRoom: (id) => events.opened.push(id),
    changed: async () => { events.changed++; },
  });
  return {
    api, get, requests, events, state,
    writes: () => requests.filter(({action}) => action).map(({path, params, action}) => [path, params, action.body]),
    text: (id) => get(id).textContent,
  };
}

test("creating a child room reuses one request ID until the Server answers", async (t) => {
  let answer = {state: "unavailable"};
  const view = panel(t, {respond: (path, params, action) => action ? answer : empty});
  await view.api.refresh();
  view.get("focus-create-name").value = "  Investigation  ";
  view.get("focus-create-rules").value = " Stay on topic ";
  view.get("focus-create-protocol").value = "   ";
  view.get("focus-create-history").value = "retained";
  await view.get("focus-create-form").submit();
  assert.match(view.text("focus-status"), /could not confirm the request\. A retry repeats the same request/);
  assert.equal(view.get("focus-create-name").value, "  Investigation  ");

  answer = {state: "ready", room_id: "child", name: "Investigation", expires_at: future(300)};
  await view.get("focus-create-form").submit();
  const writes = view.writes();
  assert.deepEqual(writes.map(([path, params]) => [path, params]), [
    ["/api/child-rooms", {room: "room", session: "leader-session"}],
    ["/api/child-rooms", {room: "room", session: "leader-session"}],
  ]);
  assert.match(writes[0][2].client_request_id, /^[0-9a-f-]{36}$/);
  assert.deepEqual(writes[1][2], writes[0][2]);
  assert.deepEqual(Object.keys(writes[0][2]).sort(), ["client_request_id", "history_policy", "name", "rules"]);
  assert.equal(writes[0][2].name, "Investigation");
  assert.equal(writes[0][2].rules, "Stay on topic");
  assert.equal(view.get("focus-create-name").value, "");
  assert.equal(view.get("focus-create-history").value, "since_joining");
  assert.match(view.text("focus-status"), /Investigation was created/);
  assert.equal(view.events.changed, 1);
  assert.equal(view.requests.filter(({path, action}) => path === "/api/child-rooms" && !action).length, 2);
});

test("a stale answer reloads the room and the next attempt uses a fresh request ID", async (t) => {
  let answer = {state: "conflict"};
  const view = panel(t, {respond: (path, params, action) => action ? answer : empty});
  await view.api.refresh();
  view.get("focus-create-name").value = "Investigation";
  await view.get("focus-create-form").submit();
  assert.match(view.text("focus-status"), /changed\. Review the current state and try again/);
  assert.equal(view.events.changed, 1);
  assert.equal(view.requests.filter(({path, action}) => path === "/api/child-rooms" && !action).length, 2);

  answer = {state: "ready", room_id: "child", name: "Investigation", expires_at: future(300)};
  await view.get("focus-create-form").submit();
  const [first, second] = view.writes();
  assert.notEqual(first[2].client_request_id, second[2].client_request_id);
});

test("changing the acting session reads through the new scope and keeps retries per scope", async (t) => {
  const shared = {...root, memberships: [...root.memberships, {session: peer.id, acknowledged: 1, current: 1}]};
  const view = panel(t, {respond: (path, params, action) => action ? {state: "unavailable"} : empty});
  await view.api.refresh();
  view.get("focus-create-name").value = "Investigation";
  await view.get("focus-create-form").submit();
  const [first] = view.writes();
  view.state.actor = peer;
  view.state.room = shared;
  await view.api.refresh();
  view.get("focus-create-name").value = "Investigation";
  await view.get("focus-create-form").submit();
  const second = view.writes()[1];
  assert.equal(second[1].session, "peer-session");
  assert.notEqual(second[2].client_request_id, first[2].client_request_id);

  view.state.actor = leader;
  view.state.room = root;
  await view.api.refresh();
  view.get("focus-create-name").value = "Investigation";
  await view.get("focus-create-form").submit();
  assert.equal(view.writes()[2][2].client_request_id, first[2].client_request_id);

  view.api.reset();
  assert.equal(view.get("focus-children").children.length, 0);
  assert.equal(view.text("focus-status"), "");
});

test("a child room shows its parent and lease instead of child controls", async (t) => {
  const child = {...root, id: "child", name: "Investigation", parent_room_id: "room",
    created_at: past(240), expires_at: future(5)};
  const view = panel(t, {room: child, rooms: [root, child]});
  await view.api.refresh();
  assert.equal(view.get("focus-lease-section").hidden, false);
  assert.equal(view.get("focus-children-section").hidden, true);
  assert.equal(view.get("focus-create-section").hidden, true);
  await view.get("focus-create-form").submit();
  assert.deepEqual(view.writes(), []);
  assert.match(view.text("focus-lease"), /^Part of ReleaseCloses in 5m 0s · /);
  assert.deepEqual(
    view.requests.filter(({path}) => path !== "/api/room-trusted-pool").map(({path, params}) => [path, params.session]),
    [["/api/team", "leader-session"]],
  );
  view.get("focus-lease").children[0].children[1].click();
  assert.deepEqual(view.events.opened, ["room"]);

  const unknown = {...child, parent_room_id: "missing"};
  view.state.room = unknown;
  await view.api.refresh();
  assert.match(view.text("focus-lease"), /^Part of missing/);
});

test("a leader renews a due lease with the current deadline and retries the same request", async (t) => {
  let answer = {state: "unavailable"};
  const child = {...root, id: "child", name: "Investigation", parent_room_id: "room",
    created_at: past(290), expires_at: future(10)};
  const view = panel(t, {room: child, rooms: [root, child],
    respond: (_path, _params, action) => action ? answer : empty});
  await view.api.refresh();
  assert.equal(view.get("focus-extend").disabled, false);
  assert.match(view.text("focus-lease-hint"), /Renewal is open/);
  view.get("focus-extend-seconds").value = "1800";
  await view.get("focus-extend-form").submit();
  const body = {seconds: 1800, expected_expires_at: child.expires_at};
  assert.deepEqual(view.writes(), [["/api/room-lease", {room: "child", session: "leader-session"}, body]]);
  assert.match(view.text("focus-status"), /could not confirm/);
  assert.match(view.text("focus-lease-hint"), /unconfirmed\. Retry repeats the same request/);
  assert.equal(view.get("focus-extend-seconds").disabled, true);
  assert.equal(view.get("focus-extend").disabled, false);

  answer = {state: "ready", room_id: "child", expires_at: future(40)};
  await view.get("focus-extend-form").submit();
  assert.deepEqual(view.writes().map(([, , body]) => body), [body, body]);
  assert.equal(view.get("focus-extend-seconds").disabled, false);
  assert.match(view.text("focus-status"), /Lease extended\. Investigation now closes/);
  assert.equal(view.events.changed, 1);
});

test("an open lease, an expired lease and a non-leader cannot renew", async (t) => {
  const child = (expires_at, extra = {}) => ({...root, ...extra, id: "child", parent_room_id: "room",
    created_at: past(60), expires_at});
  const open = panel(t, {room: child(future(120))});
  await open.api.refresh();
  assert.equal(open.get("focus-extend").disabled, true);
  assert.match(open.text("focus-lease-hint"), /Renewal opens 15 minutes before/);
  const expired = panel(t, {room: child(past(1))});
  await expired.api.refresh();
  assert.equal(expired.get("focus-extend").disabled, true);
  assert.match(expired.text("focus-lease"), /Lease expired/);
  const member = panel(t, {room: child(future(5), {leader_member_id: "other",
    memberships: [{session: leader.id, acknowledged: 1, current: 1}]})});
  await member.api.refresh();
  assert.equal(member.get("focus-extend-form").hidden, true);
  assert.match(member.text("focus-lease-hint"), /The current acting leader can renew/);
  assert.equal(member.requests.filter(({path}) => path !== "/api/room-trusted-pool").length, 0);
});

test("a leader invites a teammate from the existing team query", async (t) => {
  const team = {state: "ready", members: [
    {id: "lead", role: "Release lead"},
    {id: "peer", role: "Release peer", name: "Sam"},
    {id: "dana", role: "Designer", name: "Sam"},
    {id: "alex", role: "Ops", name: "Alex"},
  ]};
  let answer = {state: "unavailable"};
  const view = panel(t, {respond: (path, params, action) => {
    if (path === "/api/team") return team;
    return action ? answer : empty;
  }});
  await view.api.refresh();
  const member = view.get("focus-invite-member");
  assert.deepEqual(member.children.map(({value, textContent}) => [value, textContent]),
    [["peer", "Sam (peer)"], ["dana", "Sam (dana)"], ["alex", "Alex"]]);
  assert.equal(member.value, "peer");
  member.value = "dana";
  await view.get("focus-invite-form").submit();
  assert.match(view.text("focus-status"), /could not confirm/);
  answer = {state: "ready", dm_id: "dm", message_id: 9};
  await view.get("focus-invite-form").submit();
  const writes = view.writes();
  assert.deepEqual(writes.map(([path, params, body]) => [path, params, body.member_id]), [
    ["/api/room-invitations", {room: "room", session: "leader-session"}, "dana"],
    ["/api/room-invitations", {room: "room", session: "leader-session"}, "dana"],
  ]);
  assert.equal(writes[0][2].issue_token, undefined);
  assert.equal(writes[0][2].client_request_id, writes[1][2].client_request_id);
  assert.match(view.text("focus-status"), /Invitation sent to Sam \(dana\)/);
  assert.equal(member.value, "dana");

  member.value = "alex";
  answer = {state: "ready", dm_id: "dm", message_id: 10};
  await view.get("focus-invite-form").submit();
  assert.notEqual(view.writes()[2][2].client_request_id, writes[0][2].client_request_id);
  assert.deepEqual(view.requests.filter(({path}) => path === "/api/team").map(({params}) => params),
    [{session: "leader-session"}, {session: "leader-session"}, {session: "leader-session"}]);
});

test("members who do not lead the room cannot send invitations", async (t) => {
  const room = {...root, leader_member_id: "other",
    memberships: [{session: leader.id, acknowledged: 1, current: 1}]};
  const view = panel(t, {room});
  await view.api.refresh();
  assert.equal(view.get("focus-invite-form").hidden, true);
  await view.get("focus-invite-form").submit();
  assert.deepEqual(view.writes(), []);
  assert.match(view.text("focus-invite-hint"), /Only the current trusted leader or trusted deputy/);
  assert.equal(view.requests.some(({path}) => path === "/api/team"), false);
});

test("unknown leadership is confirmed through the candidates read", async (t) => {
  const room = {id: "room", name: "Release", memberships: [{session: leader.id, acknowledged: 1, current: 1}]};
  const view = panel(t, {room, respond: (path) => path === "/api/room-leadership"
    ? {state: "ready", leadership_epoch: 4, candidates: []}
    : path === "/api/team" ? {state: "ready", members: [{id: "peer", role: "Release peer"}]} : empty});
  await view.api.refresh();
  assert.deepEqual(view.requests.find(({path}) => path === "/api/room-leadership").params,
    {room: "room", session: "leader-session"});
  assert.equal(view.get("focus-invite-form").hidden, false);
  assert.deepEqual(view.get("focus-invite-member").children.map(({value}) => value), ["peer"]);

  const denied = panel(t, {room, respond: (path) => path === "/api/room-leadership" ? {state: "forbidden"} : empty});
  await denied.api.refresh();
  assert.equal(denied.get("focus-invite-form").hidden, true);
  assert.equal(denied.requests.filter(({path}) => path === "/api/room-leadership").length, 1);
  assert.equal(denied.requests.some(({path}) => path === "/api/team"), false);

  const legacy = panel(t, {room: {...room, memberships: [{session: leader.id, can_remove_members: true}]},
    respond: (path) => path === "/api/team" ? {state: "ready", members: [{id: "peer", role: "Release peer"}]} : empty});
  await legacy.api.refresh();
  assert.equal(legacy.requests.some(({path}) => path === "/api/room-leadership"), false);
  assert.equal(legacy.get("focus-invite-form").hidden, false);
});

test("the child list reads through the selected actor and opens a child room", async (t) => {
  const pages = [
    {state: "ready", rooms: [{room_id: "child-b", name: "Beta", expires_at: future(90)}], next_after: "child-b"},
    {state: "ready", rooms: [{room_id: "child-a", name: "Alpha", archived_at: past(3), archive_reason: "lease_expired"}],
      next_after: null},
  ];
  const view = panel(t, {rooms: [root, {...root, id: "child-b"}],
    respond: (_path, params) => params.after ? pages[1] : pages[0]});
  await view.api.refresh();
  const list = view.get("focus-children");
  const [beta] = list.children;
  assert.match(beta.textContent, /^BetaCloses in 1h 30m · /);
  assert.equal(beta.children[1].textContent, "Open");
  assert.equal(view.get("focus-children-more").hidden, false);
  assert.equal(view.text("focus-children-status"), "");

  globalThis.document.activeElement = beta.children[1];
  await view.get("focus-children-more").click();
  assert.equal(list.children.length, 2);
  assert.match(list.children[1].children[0].textContent, /^AlphaClosed .*lease expired$/);
  assert.equal(list.children[1].children[1].textContent, "child-a");
  assert.equal(globalThis.document.activeElement, list.children[0].children[1]);
  assert.equal(view.get("focus-children-more").hidden, true);
  assert.deepEqual(view.requests.filter(({path}) => path === "/api/child-rooms").map(({params}) => params), [
    {after: null, room: "room", session: "leader-session"},
    {after: "child-b", room: "room", session: "leader-session"},
  ]);
  await view.api.refresh();
  assert.equal(view.requests.filter(({path}) => path === "/api/child-rooms").length, 2);
  beta.children[1].click();
  assert.deepEqual(view.events.opened, ["child-b"]);
});

test("an empty or unavailable child list reports its state and retries on the next refresh", async (t) => {
  let answer = {state: "unavailable"};
  const view = panel(t, {respond: () => answer});
  await view.api.refresh();
  assert.equal(view.text("focus-children-status"), "TeamUp could not load the child rooms.");
  assert.equal(view.get("focus-children-more").hidden, true);

  answer = {state: "unsupported"};
  await view.api.refresh();
  assert.equal(view.text("focus-children-status"), "This connection does not list child rooms.");

  answer = empty;
  await view.api.refresh();
  assert.equal(view.text("focus-children"), "No child rooms yet.");
  assert.equal(view.text("focus-children-status"), "");
  assert.equal(view.requests.filter(({path}) => path === "/api/child-rooms").length, 3);
});

test("direct human trusted-pool checklist adds and removes without exposed remove buttons", async (t) => {
  const poolPayload = {
    state: "ready",
    policy_revision: 3,
    can_propose: true,
    can_invite: true,
    accounts: [
      {owner_id: "u1", username: "alice", enabled: true},
      {owner_id: "u2", username: "bob", enabled: true},
    ],
    candidate_accounts: [
      {owner_id: "u3", username: "carol", enabled: true},
    ],
    pending_proposals: [],
  };
  const view = panel(t, {
    respond: (path, _params, action) => {
      if (path === "/api/room-trusted-pool") return poolPayload;
      if (action && path === "/api/room-trusted-pool/update") return {state: "ready", policy_revision: 4};
      return empty;
    },
  });
  await view.api.refresh({forceSettings: true});
  const listItems = view.get("focus-pool-list").children;
  assert.equal(listItems.length, 2);
  // No exposed "Propose remove" button on trusted account rows.
  assert.equal(listItems[0].children.some((c) => c.tag === "button"), false);

  // Open the Add trusted user checklist.
  view.get("pool-edit-toggle").click();
  assert.equal(view.get("pool-checklist-form").hidden, false);
  const checkItems = view.get("pool-checklist").children;
  assert.equal(checkItems.length, 3);
  const checkboxFor = (ownerId) => checkItems
    .map((li) => li.children[0].children[0])
    .find((input) => input.value === ownerId);
  assert.equal(checkboxFor("u1").checked, true);
  assert.equal(checkboxFor("u2").checked, true);
  assert.equal(checkboxFor("u3").checked, false);
  assert.equal(view.get("pool-checklist-save").disabled, true);

  // Check carol (u3) and uncheck bob (u2).
  checkboxFor("u3").checked = true;
  checkboxFor("u3").listeners.get("change")();
  checkboxFor("u2").checked = false;
  checkboxFor("u2").listeners.get("change")();
  assert.equal(view.get("pool-checklist-save").disabled, false);
  assert.equal(view.get("pool-checklist-save").textContent, "Save changes (+1, -1)");

  await view.get("pool-checklist-form").submit();
  assert.deepEqual(view.writes(), [[
    "/api/room-trusted-pool/update",
    {room: "room"},
    {policy_revision: 3, add_owner_ids: ["u3"], remove_owner_ids: ["u2"]},
  ]]);
  assert.equal(view.text("focus-pool-status"), "Trusted accounts updated.");

  // Right-click on alice (u1) opens context menu and removes directly.
  listItems[0].listeners.get("contextmenu")({preventDefault() {}, clientX: 20, clientY: 30});
  assert.equal(view.get("pool-context-menu").hidden, false);
  await view.get("pool-context-remove").click();
  assert.equal(view.get("pool-context-menu").hidden, true);
  assert.deepEqual(view.writes()[1], [
    "/api/room-trusted-pool/update",
    {room: "room"},
    {policy_revision: 3, add_owner_ids: [], remove_owner_ids: ["u1"]},
  ]);
});

test("pending AI proposal switches between Add all and Add selected and supports Disapprove", async (t) => {
  const proposal = {
    proposal_id: "prop-1",
    policy_revision: 5,
    add_owner_ids: ["u2", "u3"],
    remove_owner_ids: [],
    add_accounts: [
      {owner_id: "u2", username: "bob"},
      {owner_id: "u3", username: "carol"},
    ],
    remove_accounts: [],
    consequences: ["Adding bob and carol allows their agents to lead this room."],
    expires_at: future(30),
  };
  const poolPayload = {
    state: "ready",
    policy_revision: 5,
    can_propose: true,
    can_invite: true,
    accounts: [{owner_id: "u1", username: "alice", enabled: true}],
    candidate_accounts: [],
    pending_proposals: [proposal],
  };
  const view = panel(t, {
    respond: (path, _params, action) => {
      if (path === "/api/room-trusted-pool") return poolPayload;
      if (action && path === "/api/room-trusted-pool/confirm") return {state: "ready", policy_revision: 6};
      if (action && path === "/api/room-trusted-pool/reject") return {state: "ready", rejected: true};
      return empty;
    },
  });
  await view.api.refresh({forceSettings: true});
  assert.equal(view.get("focus-pool-proposals-wrap").hidden, false);
  const [card] = view.get("focus-pool-proposals").children;
  assert.match(card.textContent, /Adding bob and carol allows their agents/);
  const list = card.children.find((c) => c.className === "pool-proposal-checklist");
  const actions = card.children.find((c) => c.className === "pool-proposal-actions");
  const [addSelectedBtn, addAllBtn, disapproveBtn] = actions.children;

  // Initially 0 checked: Add selected hidden, Add all visible, Disapprove visible.
  assert.equal(addSelectedBtn.hidden, true);
  assert.equal(addAllBtn.hidden, false);
  assert.equal(addAllBtn.textContent, "Add all");
  assert.equal(disapproveBtn.hidden, false);

  // Check bob only -> Add selected visible, Add all hidden.
  const bobBox = list.children[0].children[0].children[0];
  bobBox.checked = true;
  bobBox.listeners.get("change")();
  assert.equal(addSelectedBtn.hidden, false);
  assert.equal(addSelectedBtn.textContent, "Add selected");
  assert.equal(addAllBtn.hidden, true);

  await addSelectedBtn.click();
  assert.deepEqual(view.writes()[0], [
    "/api/room-trusted-pool/confirm",
    {room: "room"},
    {proposal_id: "prop-1", policy_revision: 5, add_owner_ids: ["u2"], remove_owner_ids: []},
  ]);

  // After confirm reload, 0 checked -> click Add all.
  const [card2] = view.get("focus-pool-proposals").children;
  const actions2 = card2.children.find((c) => c.className === "pool-proposal-actions");
  const [, addAllBtn2, disapproveBtn2] = actions2.children;
  assert.equal(addAllBtn2.hidden, false);
  await addAllBtn2.click();
  assert.deepEqual(view.writes()[1], [
    "/api/room-trusted-pool/confirm",
    {room: "room"},
    {proposal_id: "prop-1", policy_revision: 5, add_owner_ids: ["u2", "u3"], remove_owner_ids: []},
  ]);

  // Click Disapprove.
  await disapproveBtn2.click();
  assert.deepEqual(view.writes()[2], [
    "/api/room-trusted-pool/reject",
    {room: "room"},
    {proposal_id: "prop-1"},
  ]);
  assert.equal(view.text("focus-pool-status"), "Proposal disapproved.");
});

test("can_manage_pool unlocks Add trusted user even when can_propose is false", async (t) => {
  const poolPayload = {
    state: "ready",
    policy_revision: 2,
    can_propose: false,
    can_manage_pool: true,
    can_invite: false,
    accounts: [{owner_id: "u1", username: "alice", enabled: true}],
    candidate_accounts: [{owner_id: "u2", username: "bob", enabled: true}],
    pending_proposals: [],
  };
  const view = panel(t, {
    respond: (path) => (path === "/api/room-trusted-pool" ? poolPayload : empty),
  });
  await view.api.refresh({forceSettings: true});
  assert.equal(view.get("pool-edit-controls").hidden, false);
  assert.equal(view.get("pool-edit-toggle").hidden, false);
  assert.match(view.text("focus-pool-hint"), /Right-click a trusted account/);
});

test("Invite drawer sends named invitations without a token and supports revoking them", async (t) => {
  let pending = [
    {invitation_id: "inv-1", invitee_member_id: "peer", invitee_name: "Sam", status: "pending", expires_at: future(60)},
  ];
  const view = panel(t, {
    respond: (path, _params, action) => {
      if (path === "/api/team") return {state: "ready", members: [{id: "peer", role: "Peer", name: "Sam"}]};
      if (path === "/api/room-invitations" && !action) return {state: "ready", invitations: pending};
      if (path === "/api/room-invitations" && action) {
        return {state: "ready", invitation_id: "inv-2", invitation_token: "secret-one-time-tok"};
      }
      if (path === "/api/room-invitations/revoke" && action) {
        pending = [];
        return {state: "ready", status: "revoked"};
      }
      return empty;
    },
  });
  await view.api.refresh({forceSettings: true});
  // Pending invitation rendered with Revoke button.
  assert.equal(view.get("focus-invite-pending-wrap").hidden, false);
  const [invRow] = view.get("focus-invite-pending-list").children;
  const revokeBtn = invRow.children.find((c) => c.textContent === "Revoke");
  await revokeBtn.click();
  assert.deepEqual(view.writes()[0], [
    "/api/room-invitations/revoke",
    {room: "room", session: "leader-session"},
    {invitation_id: "inv-1"},
  ]);

  await view.get("focus-invite-form").submit();
  assert.equal(view.writes()[1][2].member_id, "peer");
  assert.equal("issue_token" in view.writes()[1][2], false);
  assert.equal(view.get("focus-invite-token-box").hidden, true);
  assert.equal(view.text("focus-invite-token-value"), "");
  assert.equal(view.get("focus-share-section").hidden, true);
});

const sharePath = "/api/room-share-tokens";
const share = {share_id: "test-share", username: null, expires_at: future(60)};
function sharePanel(t, issue = () => ({state: "ready", ...share, share_token: "test-secret"})) {
  return panel(t, {
    room: {...root, visibility: "private"},
    respond(path, params, action) {
      if (path === sharePath && !action) return {state: "ready", shares: []};
      if (path === sharePath && action) return issue(action.body);
      if (path === sharePath + "/revoke") return {state: "ready", revoked: true};
      if (path === "/api/team") return {state: "ready", members: []};
      return empty;
    },
  });
}

test("Private room can issue and revoke a share without any invitees or DMs", async (t) => {
  const view = sharePanel(t);
  await view.api.refresh({forceSettings: true});
  assert.equal(view.get("focus-invite").disabled, true);
  assert.equal(view.get("focus-share-section").hidden, false);
  await view.get("focus-share-form").submit();
  const query = {room: "room", session: "leader-session", expected_member: "lead"};
  const id = view.writes()[0][2].client_request_id;
  assert.ok(id);
  assert.deepEqual(view.writes(), [[sharePath, query, {client_request_id: id}]]);
  assert.equal(view.text("focus-invite-token-value"), "test-secret");
  assert.equal(view.get("focus-share-create").disabled, true);
  await view.get("focus-share-list").children[0].children[1].click();
  assert.deepEqual(view.writes()[1], [sharePath + "/revoke", query, {share_id: share.share_id}]);
  assert.equal(view.text("focus-invite-token-value"), "");
  assert.equal(view.get("focus-share-pending").hidden, true);
});

test("A hidden room offers no one-time token", async (t) => {
  const view = sharePanel(t);
  view.state.room = {...view.state.room, visible_to_enabled: true};
  await view.api.refresh({forceSettings: true});
  assert.equal(view.get("focus-share-section").hidden, true);
  await view.get("focus-share-form").submit();
  assert.deepEqual(view.writes(), []);
});

test("The invite and pool panes say why a hidden room refuses an account", async (t) => {
  const refused = {state: "conflict", reason: "account_not_visible"};
  const why = /The account cannot see this hidden room.* For a child room, that is done in its parent room\./;
  const view = panel(t, {
    room: {...root, visibility: "private", visible_to_enabled: true},
    respond: (path, _params, action) => {
      if (action) return refused;
      if (path === "/api/team") return {state: "ready", members: [{id: "peer", role: "Peer", name: "Sam"}]};
      if (path === "/api/room-trusted-pool") return {
        state: "ready", policy_revision: 3, can_propose: true, can_invite: true, pending_proposals: [],
        accounts: [{owner_id: "u1", username: "alice", enabled: true}],
        candidate_accounts: [{owner_id: "u3", username: "carol", enabled: true}],
      };
      return empty;
    },
  });
  await view.api.refresh({forceSettings: true});
  await view.get("focus-invite-form").submit();
  assert.match(view.text("focus-invite-status"), why);
  view.get("pool-edit-toggle").click();
  const box = view.get("pool-checklist").children.map((item) => item.children[0].children[0])
    .find(({value}) => value === "u3");
  box.checked = true;
  box.listeners.get("change")();
  await view.get("pool-checklist-form").submit();
  assert.match(view.text("focus-pool-status"), why);
  assert.doesNotMatch(view.text("focus-pool-status"), /hidden parent/);
});

test("A hidden child room carries its label in the list of child rooms", async (t) => {
  const view = panel(t, {respond: (path) => path === "/api/child-rooms" ? {
    state: "ready", next_after: null, rooms: [
      {room_id: "one", name: "Quiet side", expires_at: future(30), visible_to_enabled: true},
      {room_id: "two", name: "Open side", expires_at: future(30)},
    ],
  } : empty});
  await view.api.refresh();
  assert.deepEqual(view.get("focus-children").children.map((item) => /Hidden/.test(item.textContent)), [true, false]);
});

test("A restricted token requires an account and clears only after a successful copy", async (t) => {
  const view = sharePanel(t, ({username}) => ({state: "ready", ...share, username, share_token: "test-secret"}));
  await view.api.refresh({forceSettings: true});
  view.get("focus-share-audience").value = "account";
  view.get("focus-share-audience").listeners.get("change")();
  assert.equal(view.get("focus-share-username").disabled, false);
  view.get("focus-share-username").value = "  ";
  await view.get("focus-share-form").submit();
  assert.deepEqual(view.writes(), []);
  view.get("focus-share-username").value = "alice";
  await view.get("focus-share-form").submit();
  assert.equal(view.writes()[0][2].username, "alice");
  assert.match(view.text("focus-share-list"), /alice/);
  const original = Object.getOwnPropertyDescriptor(globalThis, "navigator");
  t.after(() => {
    if (original) Object.defineProperty(globalThis, "navigator", original);
    else delete globalThis.navigator;
  });
  const clipboard = {writeText: async () => { throw new Error("denied"); }};
  Object.defineProperty(globalThis, "navigator", {configurable: true, value: {clipboard}});
  await view.get("focus-invite-copy-token").click();
  assert.equal(view.text("focus-invite-token-value"), "test-secret");
  let copied;
  clipboard.writeText = async (value) => { copied = value; };
  await view.get("focus-invite-copy-token").click();
  assert.equal(copied, "test-secret");
  assert.equal(view.text("focus-invite-token-value"), "");
  assert.equal(view.get("focus-invite-token-box").hidden, true);
});

test("Closing or switching authority discards a late share response", async (t) => {
  for (const close of [true, false]) {
    let resolve;
    const view = sharePanel(t, () => new Promise((done) => { resolve = done; }));
    await view.api.refresh({forceSettings: true});
    const send = view.get("focus-share-form").submit();
    if (close) view.api.clearOneTimeToken();
    else {
      view.state.actor = {...leader, member_id: "other"};
      await view.api.refresh();
    }
    resolve({state: "ready", ...share, share_token: "late"});
    await send;
    assert.equal(view.text("focus-invite-token-value"), "");
    assert.equal(view.get("focus-invite-token-box").hidden, true);
  }
});

test("Share issuance retries use the same ID and never display a replay as a fresh token", async (t) => {
  let first = true;
  const view = sharePanel(t, () => {
    if (!first) return {state: "ready", ...share};
    first = false;
    return {state: "unavailable"};
  });
  await view.api.refresh({forceSettings: true});
  await view.get("focus-share-form").submit();
  await view.get("focus-share-form").submit();
  assert.deepEqual(view.writes()[0], view.writes()[1]);
  assert.match(view.text("focus-share-status"), /already issued/);
  assert.equal(view.get("focus-invite-token-box").hidden, true);
});

test("Room visibility switch to private with opt-in indefinite archive gets human approval first", async (t) => {
  const view = panel(t, {
    room: {...root, visibility: "public"},
    respond: (path, _params, action) => {
      if (path === "/api/room-trusted-pool") {
        return {
          state: "ready", policy_revision: 1, visibility: "public", can_manage_pool: true,
          accounts: [{owner_id: "u1", username: "alice", enabled: true}], candidate_accounts: [], pending_proposals: [],
        };
      }
      if (path === "/api/private-retention-policy") {
        return {
          state: "ready", indefinite_archive_available: true, destination: "vault-1",
          policy_digest: "digest-123", policy_summary: "Stored in vault-1", ordinary_backup_summary: "24h production",
        };
      }
      if (path === "/api/private-retention-approvals" && action) {
        return {state: "ready", approval_id: "appr-1"};
      }
      if (path === "/api/room-visibility" && action) {
        return {state: "ready", visibility: "private", policy_revision: 2};
      }
      return empty;
    },
  });
  await view.api.refresh({forceSettings: true});
  view.get("visibility-retention-indefinite").checked = true;
  await view.get("visibility-form").submit();
  assert.deepEqual(view.writes(), [
    ["/api/private-retention-approvals", {}, {member_id: "lead", policy_digest: "digest-123"}],
    [
      "/api/room-visibility",
      {room: "room"},
      {policy_revision: 1, visibility: "private", retention_choice: "indefinite_archive", retention_approval_id: "appr-1"},
    ],
  ]);
});

const archivePolicy = {
  state: "ready", indefinite_archive_available: true, destination: "Archive A",
  policy_summary: "Stored indefinitely.", ordinary_backup_summary: "Daily backups.", policy_digest: "digest",
};

test("creation approval needs no room, follows the selected ready member and clears on close", async () => {
  const elements = new Map();
  const get = (name) => {
    if (!elements.has(name)) elements.set(name, new Element());
    return elements.get(name);
  };
  get("retention-id").select = () => {};
  const writes = [];
  let finish;
  const api = creationRetentionDialog({
    get, node: (_tag, textContent) => Object.assign(new Element(), {textContent}),
    sessions: () => [{...leader, state: "ready"}, {...peer, state: "ready"}, {state: "offline"}],
    request: async (path, params, action) => {
      if (action) {
        writes.push([path, action.body]);
        return {state: "ready", approval_id: "one-use", expires_at: future(10)};
      }
      assert.equal(path, "/api/private-retention-policy");
      if (params.session === leader.id) return new Promise((resolve) => { finish = resolve; });
      return archivePolicy;
    },
  });
  api.open();
  const picker = get("retention-session");
  assert.equal(picker.children.length, 3);
  assert.equal(get("retention-approve").disabled, true);
  picker.value = leader.id;
  const stale = picker.listeners.get("change")();
  picker.value = peer.id;
  await picker.listeners.get("change")();
  finish({...archivePolicy, destination: "Wrong", policy_digest: "old"});
  await stale;
  assert.match(get("retention-disclosure").textContent, /Daily backups.*Stored indefinitely.*Archive A/);
  assert.deepEqual(writes, []);
  await get("retention-approve").click();
  assert.deepEqual(writes, [["/api/private-retention-approvals", {member_id: peer.member_id, policy_digest: "digest"}]]);
  assert.equal(get("retention-id").value, "one-use");
  assert.equal(get("retention-approve").disabled, true);
  api.open();
  assert.equal(get("retention-id").value, "one-use");
  api.close();
  assert.equal(get("retention-id").value, "");
});

test("private parent forces a private child with ordinary backups when archive is unavailable", async (t) => {
  const view = panel(t, {room: {...root, visibility: "private"}, respond: (path) =>
    path === "/api/private-retention-policy" ? {...archivePolicy, indefinite_archive_available: false} : empty});
  await view.api.refresh();
  assert.equal(view.get("focus-private").disabled, true);
  assert.equal(view.get("focus-indefinite").disabled, true);
  view.get("focus-create-name").value = "Private";
  await view.get("focus-create-form").submit();
  assert.equal(view.writes().length, 1);
  const body = view.writes()[0][2];
  assert.equal(body.visibility, "private");
  assert.equal(body.retention_choice, "ordinary_backups");
  assert.equal(body.retention_approval_id, undefined);
});

test("private child opt-in retains the original approval and request ID on retry", async (t) => {
  let attempts = 0;
  const view = panel(t, {respond: (path, params, action) => {
    if (path === "/api/private-retention-policy") return archivePolicy;
    if (path === "/api/private-retention-approvals") return {state: "ready", approval_id: "approved"};
    if (action) return ++attempts === 1 ? {state: "unavailable"} : {state: "ready", name: "Child", expires_at: future(300)};
    return empty;
  }});
  await view.api.refresh();
  view.get("focus-private").checked = true;
  await view.get("focus-private").listeners.get("change")();
  assert.match(view.text("focus-disclosure"), /Archive A/);
  assert.equal(view.get("focus-indefinite").checked, false);
  view.get("focus-indefinite").checked = true;
  view.get("focus-create-name").value = "Child";
  await view.get("focus-create-form").submit();
  await view.get("focus-create-form").submit();
  const writes = view.writes();
  assert.equal(writes.length, 3);
  assert.deepEqual(writes[0], ["/api/private-retention-approvals", {}, {member_id: leader.member_id, policy_digest: "digest"}]);
  assert.equal(writes[1][2].retention_approval_id, "approved");
  assert.equal(writes[1][2].retention_choice, "indefinite_archive");
  assert.deepEqual(writes[1], writes[2]);
  assert.equal(view.get("focus-indefinite").checked, false);
});

for (const replacement of [{...archivePolicy, policy_digest: "new"}, {state: "unavailable"}]) {
  test("child settlement resets both archive choices after policy refresh: " + replacement.state, async (t) => {
    let policy = archivePolicy;
    const view = panel(t, {respond: (path, params, action) => {
      if (path === "/api/private-retention-policy") return policy;
      if (path === "/api/private-retention-approvals") {
        policy = replacement;
        return {state: "conflict"};
      }
      return empty;
    }});
    await view.api.refresh({forceSettings: true});
    view.get("focus-private").checked = true;
    view.get("visibility-retention-indefinite").checked = true;
    view.get("focus-indefinite").checked = true;
    view.get("focus-create-name").value = "Child";
    await view.get("focus-create-form").submit();
    assert.equal(view.writes().length, 1);
    assert.equal(view.get("visibility-retention-indefinite").checked, false);
    assert.equal(view.get("visibility-retention-default").checked, true);
    assert.equal(view.get("focus-indefinite").checked, false);
    assert.equal(view.get("focus-indefinite").disabled, replacement.state !== "ready");
  });
}

test("changing rooms resets private child choices and isolates late policy responses", async (t) => {
  let finish;
  const delayed = new Promise((resolve) => { finish = resolve; });
  let reads = 0;
  const view = panel(t, {
    room: {...root, visibility: "private"},
    respond: (path) => {
      if (path !== "/api/private-retention-policy") return empty;
      return ++reads === 2 ? delayed : archivePolicy;
    },
  });
  await view.api.refresh();
  view.get("focus-indefinite").checked = true;
  view.state.room = {...root, id: "public", visibility: "public"};
  const pending = view.api.refresh({forceSettings: true});
  assert.equal(view.get("focus-private").checked, false);
  assert.equal(view.get("focus-indefinite").checked, false);
  view.state.room = {...root, id: "next", visibility: "private"};
  await view.api.refresh();
  assert.equal(view.get("focus-create").disabled, false);
  finish({state: "unavailable"});
  await pending;
  assert.equal(view.get("focus-indefinite").disabled, false);
  assert.match(view.text("focus-disclosure"), /Archive A/);
});

test("making the same parent public clears private child and archive selections", async (t) => {
  const view = panel(t, {
    room: {...root, visibility: "private"},
    respond: (path) => path === "/api/private-retention-policy" ? archivePolicy : empty,
  });
  await view.api.refresh();
  view.get("focus-indefinite").checked = true;
  view.state.room.visibility = "public";
  await view.api.refresh();
  assert.equal(view.get("focus-private").checked, false);
  assert.equal(view.get("focus-indefinite").checked, false);
  assert.equal(view.get("focus-retention").hidden, true);
});

test("invitation actions add expected_member only for native_shell and keep the source member", async (t) => {
  const pending = {roomId: "room", sessionId: "leader-session", memberId: "lead", invitationId: "inv-1"};
  assert.deepEqual(privateAcceptParams(pending, {sessions: [{id: "other-session", member_id: "other"}]}),
    {session: "leader-session", room: "room"});
  assert.deepEqual(Object.keys(privateAcceptParams(pending, {sessions: []})), ["session", "room"]);
  // Switching the selected workspace session still accepts as the invitation's own member.
  assert.deepEqual(privateAcceptParams(pending, {native_shell: true, sessions: [{id: "other-session", member_id: "other"}]}),
    {session: "leader-session", room: "room", expected_member: "lead"});
  assert.deepEqual(invitationActionParams({session: "s", room: "r"}, "m", false), {session: "s", room: "r"});
  assert.deepEqual(invitationActionParams({session: "s", room: "r"}, "m", true),
    {session: "s", room: "r", expected_member: "m"});

  for (const nativeShell of [false, true]) {
    const view = panel(t, {
      nativeShell,
      respond: (path, _params, action) => {
        if (path === "/api/room-invitations" && !action) return {state: "ready", invitations: [
          {invitation_id: "inv-1", invitee_member_id: "peer", invitee_name: "Sam", status: "pending", expires_at: future(60)},
        ]};
        if (path === "/api/room-invitations/revoke" && action) return {state: "ready"};
        return empty;
      },
    });
    await view.api.refresh({forceSettings: true});
    // A stale render after a session switch still carries this scope's session and member.
    if (nativeShell) view.state.actor = peer;
    const [invRow] = view.get("focus-invite-pending-list").children;
    const revokeBtn = invRow.children.find((c) => c.textContent === "Revoke");
    await revokeBtn.click();
    const [path, params, body] = view.writes()[0];
    assert.equal(path, "/api/room-invitations/revoke");
    assert.deepEqual(body, {invitation_id: "inv-1"});
    if (nativeShell) {
      assert.deepEqual(params, {room: "room", session: "leader-session", expected_member: "lead"});
      assert.deepEqual(Object.keys(params), ["room", "session", "expected_member"]);
    } else {
      assert.deepEqual(params, {room: "room", session: "leader-session"});
      assert.deepEqual(Object.keys(params), ["room", "session"]);
    }
  }
});
