import assert from "node:assert/strict";
import test from "node:test";
import {
  canInviteToRoom, deputyAppointmentBody, deputyAppointmentMessage, hasRoomAuthority, isRoomLeader,
  leadershipRole, offersMakeDeputy, offersRemoval, renderLeadershipHeader,
} from "../../../../../../client/shared/src/teamup_client/console/console-focused-rooms.mjs";
import {leadershipRank, roomMembers} from "../../../../../../client/shared/src/teamup_client/console/console-members.js";
import {roomBoard} from "../../../../../../client/shared/src/teamup_client/console/console-board.js";

class Element {
  dataset = {};
  children = [];
  hidden = false;
  selectedOptions = [];
  #text = "";
  #sibling = null;
  get nextElementSibling() { return this.#sibling ??= new Element(); }
  get textContent() { return this.#text || this.children.map((child) => child.textContent ?? "").join(" "); }
  set textContent(value) {
    this.children = [];
    this.#text = value;
  }
  addEventListener() {}
  setAttribute(name, value) { this[name] = value; }
  removeAttribute(name) { delete this[name]; }
  matches() { return false; }
  append(...items) {
    for (const item of items) item.parentElement = this;
    this.children.push(...items);
  }
  replaceChildren(...items) {
    for (const item of items) item.parentElement = this;
    this.children = items;
  }
  insertBefore(item, next) {
    const siblings = this.children.filter((child) => child !== item);
    siblings.splice(next ? siblings.indexOf(next) : siblings.length, 0, item);
    this.replaceChildren(...siblings);
  }
  contains(item) { return this === item || this.children.some((child) => child.contains?.(item)); }
  querySelectorAll() { return []; }
  remove() { this.parentElement?.replaceChildren(...this.parentElement.children.filter((c) => c !== this)); }
  reset() {}
}

function dom(t) {
  const elements = new Map();
  globalThis.document = {
    getElementById: (id) => {
      if (!elements.has(id)) elements.set(id, new Element());
      return elements.get(id);
    },
    createElement: () => new Element(),
    createElementNS: () => new Element(),
    addEventListener() {},
  };
  globalThis.window = {addEventListener() {}};
  globalThis.CSS = {supports: () => false};
  globalThis.Option = class extends Element {
    constructor(label, value) {
      super();
      this.textContent = label;
      this.value = value;
    }
  };
  t.after(() => {
    delete globalThis.document;
    delete globalThis.window;
    delete globalThis.CSS;
    delete globalThis.Option;
  });
  return document.getElementById;
}

const holder = (member_id, available, extra = {}) => ({
  member_id, role_description: member_id.toUpperCase(), description: null, available, ...extra,
});

function roomWith({leader = true, deputy = false, emergency = null} = {}) {
  return {
    id: "room",
    memberships: [],
    leadership: {
      leadership_epoch: 3,
      leader: holder("lead", leader),
      deputy: deputy === null ? null : holder("dep", deputy, {source: "appointed"}),
      emergency_deputy: emergency === null ? null : holder("emer", emergency),
      acting_member_id: leader ? "lead" : deputy ? "dep" : emergency ? "emer" : "lead",
    },
  };
}

const session = (member_id) => ({id: member_id + "-session", label: member_id, member_id});
const membership = {session: "s"};

test("privileged authority belongs only to the acting trusted leader or deputy, never emergency deputy", () => {
  const cases = [
    [{leader: true, deputy: true, emergency: null}, ["lead"]],
    [{leader: false, deputy: true, emergency: null}, ["dep"]],
    [{leader: false, deputy: false, emergency: true}, ["lead"]],
    [{leader: true, deputy: false, emergency: true}, ["lead"]],
    [{leader: false, deputy: false, emergency: false}, ["lead"]],
  ];
  for (const [roles, holders] of cases) {
    const room = roomWith(roles);
    for (const id of ["lead", "dep", "emer", "other"]) {
      assert.equal(hasRoomAuthority(room, session(id), membership), holders.includes(id), JSON.stringify([roles, id]));
    }
    assert.equal(isRoomLeader(room, session("dep"), membership), false);
    assert.equal(isRoomLeader(room, session("lead"), membership), true);
    assert.equal(canInviteToRoom(room, session("lead"), membership), true);
    assert.equal(canInviteToRoom(room, session("dep"), membership), true);
    assert.equal(canInviteToRoom(room, session("emer"), membership), false);
    assert.equal(canInviteToRoom(room, session("other"), membership), false);
  }
  assert.equal(leadershipRole(roomWith({emergency: true}), "emer"), "emergency_deputy");
  // Older Servers: no projection, fall back to leader_member_id.
  const legacy = {leadership_epoch: 2, leader_member_id: "lead", memberships: []};
  assert.equal(hasRoomAuthority(legacy, session("lead"), membership), true);
  assert.equal(hasRoomAuthority(legacy, session("dep"), membership), false);
});

test("the leadership header names leader, deputy and emergency deputy with presence dots", (t) => {
  dom(t);
  const container = new Element();
  renderLeadershipHeader(container, roomWith({leader: false, deputy: false, emergency: true}));
  assert.equal(container.hidden, false);
  const entries = container.children.map((entry) => ({
    role: entry.dataset.role,
    title: entry.children[0].textContent,
    presence: entry.children[1].dataset.presence,
    name: entry.children[2].textContent,
    acting: entry.children[3]?.textContent ?? null,
  }));
  assert.deepEqual(entries, [
    {role: "leader", title: "Leader:", presence: "offline", name: "LEAD", acting: null},
    {role: "deputy", title: "Deputy:", presence: "offline", name: "DEP", acting: null},
    {role: "emergency_deputy", title: "Emergency deputy:", presence: "online", name: "EMER", acting: "acting"},
  ]);
  // Without an emergency deputy the header omits it, and shows an empty deputy slot.
  renderLeadershipHeader(container, roomWith({deputy: null}));
  assert.deepEqual(container.children.map((entry) => entry.dataset.role), ["leader", "deputy"]);
  assert.equal(container.children[1].children[1].textContent, "None");
  // An older Server: only the leader, named from local sessions when possible.
  renderLeadershipHeader(container, {leader_member_id: "lead"}, () => "Local lead");
  assert.equal(container.children.length, 1);
  assert.equal(container.children[0].children[1].textContent, "Local lead");
  renderLeadershipHeader(container, {});
  assert.equal(container.hidden, true);
});

test("the member list pins leader, deputy and emergency deputy first with role labels", async (t) => {
  const get = dom(t);
  t.mock.method(performance, "now", () => 0);
  const members = [
    {id: "online", role: "online", presence: {state: "online", age_ms: 0}},
    {id: "emer", role: "emer", leadership_role: "emergency_deputy", presence: {state: "offline", age_ms: 0}},
    {id: "dep", role: "dep", leadership_role: "deputy", presence: {state: "offline", age_ms: 0}},
    {id: "lead", role: "lead", leadership_role: "leader", presence: {state: "offline", age_ms: 0}},
  ];
  const roster = roomMembers({
    read: async () => ({state: "ready", members}),
    subject: () => ({room: "room", session: "s"}),
    chat: () => ({state: "ready", messages: [{sender_member_id: "online"}]}),
    policyChanged() {},
  });
  await roster.refresh();
  const rows = get("roster").children;
  assert.deepEqual(rows.map((row) => row.dataset.member), ["lead", "dep", "emer", "online"]);
  const labels = rows.map((row) => row.children[0].children.find((child) => child.className === "leadership-role")
    ?.textContent ?? null);
  assert.deepEqual(labels, ["Leader", "Deputy", "Emergency deputy", null]);
  assert.deepEqual(["leader", "deputy", "emergency_deputy", null].map(leadershipRank), [0, 1, 2, 3]);
});

test("the Board status shows version and acknowledgment without a Viewing as label", (t) => {
  const get = dom(t);
  const board = roomBoard({get, request: async () => ({state: "unavailable"}), roomCommandError: () => null});
  board.setRoom("room", [{id: "s1", label: "Reviewer", current: 2, acknowledged: 2}], "s1");
  const status = get("board-status").textContent;
  assert.equal(status, "Version 2 · Acknowledged");
  assert.doesNotMatch(status, /Viewing as|lead/i);
  assert.equal(get("board-session-label").hidden, true);
});

test("a deputy appointment conflict names no single cause and asks for a retry after reload", () => {
  assert.equal(deputyAppointmentMessage("ready", "QA"), "QA is now the deputy.");
  const conflict = deputyAppointmentMessage("conflict", "QA");
  assert.match(conflict, /Leadership changed/);
  assert.match(conflict, /reloaded; try again/);
  assert.doesNotMatch(conflict, /account/);
  assert.equal(deputyAppointmentMessage("forbidden", "QA"), null);
});

// Rows exactly as /api/room-members returns them (_console_data._member_with_presence):
// `id`, not `member_id`, plus membership_id and leadership_role.
const rosterRow = (id, extra = {}) => ({
  id, role: id.toUpperCase(), acknowledged: 3, membership_id: id.padEnd(32, "0"),
  presence: {state: "online", age_ms: 0}, tasks: [], ...extra,
});

test("Make deputy uses the roster row's id and membership in the request body", () => {
  const room = roomWith({deputy: true});
  const row = rosterRow("worker");
  assert.equal(offersMakeDeputy(room, "lead", row), true);
  assert.deepEqual(deputyAppointmentBody(room, row), {
    leadership_epoch: 3, member_id: "worker", membership_id: "worker".padEnd(32, "0"),
  });
  // Never on the leader's own row, the leader, the current deputy, or a row without membership.
  assert.equal(offersMakeDeputy(room, "lead", rosterRow("lead", {leadership_role: "leader"})), false);
  assert.equal(offersMakeDeputy(room, "other", rosterRow("lead")), false);
  assert.equal(offersMakeDeputy(room, "lead", rosterRow("dep")), false);
  assert.equal(offersMakeDeputy(room, "lead", {...rosterRow("worker"), membership_id: undefined}), false);
  assert.equal(offersMakeDeputy({id: "room"}, "lead", row), false);  // Older Server: no projection.
});

test("an acting deputy is not offered removal of the leader or the deputy", () => {
  const room = roomWith({leader: false, deputy: true, emergency: true});
  assert.equal(offersRemoval(room, false, rosterRow("lead")), false);
  assert.equal(offersRemoval(room, false, rosterRow("dep")), false);
  assert.equal(offersRemoval(room, false, rosterRow("worker")), true);
  assert.equal(offersRemoval(room, true, rosterRow("dep")), true);  // The acting leader may.
});
