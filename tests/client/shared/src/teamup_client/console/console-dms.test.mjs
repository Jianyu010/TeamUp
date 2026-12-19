import assert from "node:assert/strict";
import {test} from "node:test";

import {
  directMessages,
  dmAvailable,
  dmEntryLabels,
  dmMessage,
  dmSupported,
} from "../../../../../../client/shared/src/teamup_client/console/console-dms.mjs";

const DM = "5f2c1a0e-7c9b-4f2d-9a1e-3b6d5c8a2f41";
const PEER = "0f9b8c7d-6e5a-4b3c-8d2e-1f0a9b8c7d6e";
const SELF = "93e57f02-b2d7-4145-a968-9f0b60319c71";
const OTHER = "a4a4610b-42b2-45d3-9002-c4ee89fe3427";
const entry = {
  dm_id: DM,
  peer_member_id: PEER,
  retained_message_count: 2,
  latest_message_id: 41,
  latest_message_at: "2026-12-01T10:00:00Z",
  expired_through_message_id: 17,
};

function element(tag, text, className) {
  return {
    tag,
    className: className ?? "",
    textContent: text ?? "",
    children: [],
    dataset: {},
    hidden: false,
    title: "",
    attributes: {},
    listeners: {},
    setAttribute(name, value) { this.attributes[name] = String(value); },
    getAttribute(name) { return this.attributes[name] ?? null; },
    append(...nodes) { this.children.push(...nodes); },
    replaceChildren(...nodes) { this.children = [...nodes]; },
    addEventListener(type, handler) { (this.listeners[type] ??= []).push(handler); },
    fire(type, event) { for (const handler of this.listeners[type] ?? []) handler(event); },
    get firstElementChild() { return this.children[0] ?? null; },
  };
}

function panel(sessions) {
  const nodes = new Map();
  for (const id of ["dm-panel", "dm-list", "dm-transcript", "dm-status", "dm-back",
    "dm-list-more", "dm-transcript-more"]) nodes.set(id, element("div"));
  globalThis.document = {
    getElementById: (id) => nodes.get(id),
    createElement: (tag) => element(tag),
  };
  const card = (label, description) => {
    const button = element("button", undefined, "node");
    const text = element("span");
    text.append(element("strong", label), element("small", description));
    button.append(text);
    return button;
  };
  return {
    nodes,
    card,
    messageRow: (node, message) => node("article", message.sender + ": " + message.text, "message"),
    reader: () => sessions.selected,
  };
}

const flush = () => new Promise((resolve) => setTimeout(resolve, 0));
const ready = (member = SELF, id = "primary") => ({id, member_id: member, state: "ready", dm_index: true});

test("the DM entry requires a session that negotiated the index", () => {
  assert.equal(dmSupported({id: "primary", state: "ready", dm_index: true}), true);
  // An older Server, or a transport without a secure private path, leaves no entry.
  assert.equal(dmSupported({id: "primary", state: "ready"}), false);
  assert.equal(dmSupported({id: "primary", state: "ready", dm_index: false}), false);
  assert.equal(dmSupported({id: "primary", state: "not_registered", dm_index: true}), false);
  assert.equal(dmSupported(null), false);
  assert.equal(dmSupported(undefined), false);

  assert.equal(dmAvailable({sessions: [{id: "primary", state: "ready", dm_index: true}]}), true);
  assert.equal(dmAvailable({sessions: [{id: "primary", state: "ready"}]}), false);
  // The workspace-level array never advertises the index on its own.
  assert.equal(dmAvailable({capabilities: ["tasks", "board", "dm_index"], sessions: []}), false);
  assert.equal(dmAvailable({sessions: [], rooms: []}), false);
  assert.equal(dmAvailable(undefined), false);
});

test("an index entry shows the peer, retained count, latest activity and legacy expiry", () => {
  const labels = dmEntryLabels(entry);
  // No authorized name is held, so the stable peer member ID is shown.
  assert.equal(labels.peer, PEER);
  assert.equal(labels.title, PEER);
  assert.match(labels.summary, /^2 retained messages · Latest #41 · /);
  assert.equal(labels.expired, "Expired through #17");

  // An authorized display name the Console already holds replaces the ID.
  const named = dmEntryLabels(entry, (member) => member === PEER ? "Backend" : null);
  assert.equal(named.peer, "Backend");
  assert.equal(named.title, PEER);
  // A name is never synthesized for a member the Console cannot name.
  assert.equal(dmEntryLabels(entry, () => null).peer, PEER);
  assert.equal(dmEntryLabels(entry, () => "   ").peer, PEER);

  assert.equal(dmEntryLabels({...entry, expired_through_message_id: null}).expired, null);
  assert.match(
    dmEntryLabels({...entry, retained_message_count: 1}).summary,
    /^1 retained message · Latest #41 · /,
  );
  assert.match(
    dmEntryLabels({...entry, latest_message_id: null, latest_message_at: null}).summary,
    /No retained activity$/,
  );
  assert.match(
    dmEntryLabels({...entry, latest_message_at: null}).summary,
    /Latest #41 · time unknown$/,
  );
});

test("a DM message projects the reading member as You and never a recipient", () => {
  const message = {message_id: 41, dm_id: DM, sender_member_id: SELF, text: "Mine", created_at: null};
  assert.deepEqual(dmMessage(message, SELF), {id: "41", sender: "You", text: "Mine", created_at: null});
  assert.equal(dmMessage({...message, sender_member_id: PEER}, SELF).sender, PEER);
  assert.equal(dmMessage({...message, sender_member_id: PEER}, SELF, (member) =>
    member === PEER ? "Backend" : null).sender, "Backend");
  assert.equal(dmMessage({message_id: 1}, SELF).sender, "Unknown member");
});

test("the view reads the selected session with its expected member and renders retained fields", async () => {
  const sessions = {selected: ready()};
  const view = panel(sessions);
  const calls = [];
  const read = async (path, params, action) => {
    calls.push({path, params, action});
    return path === "/api/dms"
      ? {state: "ready", dms: [entry], next_after: null}
      : {state: "ready", messages: [{message_id: 41, sender_member_id: PEER, text: "Private hello"}],
         expired_through_message_id: 17, history_truncated: true};
  };
  const dms = directMessages({...view, read, nameFor: () => null});
  dms.enter();
  await flush();

  assert.deepEqual(calls, [{
    path: "/api/dms", params: {session: "primary", expected_member: SELF}, action: undefined,
  }]);
  const rows = view.nodes.get("dm-list").children;
  assert.equal(rows.length, 1);
  assert.equal(rows[0].dataset.dm, DM);
  assert.equal(rows[0].getAttribute("aria-pressed"), "false");
  assert.equal(rows[0].firstElementChild.children.length, 3);
  assert.equal(rows[0].firstElementChild.children[0].textContent, PEER);
  assert.equal(rows[0].firstElementChild.children[2].textContent, "Expired through #17");
  assert.equal(view.nodes.get("dm-list-more").hidden, true);
  assert.equal(view.nodes.get("dm-status").textContent, "");

  view.nodes.get("dm-list").fire("click", {target: {closest: () => rows[0]}});
  await flush();

  assert.deepEqual(calls[1], {
    path: "/api/dm-messages",
    params: {session: "primary", expected_member: SELF, dm: DM, limit: 100},
    action: undefined,
  });
  const transcript = view.nodes.get("dm-transcript");
  assert.equal(transcript.hidden, false);
  assert.equal(transcript.children[0].textContent, "Messages through #17 have expired.");
  assert.equal(transcript.children[1].textContent, "Earlier history is no longer available.");
  assert.equal(transcript.children[2].textContent, PEER + ": Private hello");
  assert.equal(view.nodes.get("dm-list").hidden, true);
  // Read-only: no composer, no creation and no send path exists in this module.
  assert.ok(calls.every((call) => call.action === undefined));
  assert.ok(!Object.keys(view.nodes).some((id) => /composer|send|new-dm/i.test(id)));
});

test("a session that did not negotiate the index is never read", async () => {
  const sessions = {selected: {id: "primary", member_id: SELF, state: "ready"}};
  const view = panel(sessions);
  const calls = [];
  const read = async (path, params) => {
    calls.push({path, params});
    return {state: "ready", dms: [entry], next_after: null};
  };
  const dms = directMessages({...view, read});

  dms.enter();
  await flush();
  assert.deepEqual(calls, []);
  assert.deepEqual(view.nodes.get("dm-list").children, []);
  assert.match(view.nodes.get("dm-status").textContent, /Select an approved session/);
});

test("a delayed answer is discarded when the selected session or its member changes", async () => {
  const sessions = {selected: ready()};
  const view = panel(sessions);
  const pending = [];
  const read = (path, params) => new Promise((resolve) => pending.push({path, params, resolve}));
  const dms = directMessages({...view, read});
  dms.enter();
  assert.equal(pending.length, 1);
  assert.equal(pending[0].params.expected_member, SELF);

  // The selection changes before the first answer lands.
  sessions.selected = ready(PEER, "review");
  dms.refresh();
  assert.equal(pending.length, 2);
  pending[0].resolve({state: "ready", dms: [entry], next_after: null});
  await flush();
  // The stale answer for the previous session never reaches the view.
  assert.ok(view.nodes.get("dm-list").children.every((child) => child.dataset.dm === undefined));

  pending[1].resolve({state: "ready", dms: [{...entry, peer_member_id: SELF}], next_after: null});
  await flush();
  assert.equal(view.nodes.get("dm-list").children.length, 1);
  assert.equal(view.nodes.get("dm-list").children[0].title, SELF);
  assert.deepEqual(pending.map((call) => call.params.session), ["primary", "review"]);
});

test("a same-tab late answer for a rebound member is discarded", async () => {
  const sessions = {selected: ready()};
  const view = panel(sessions);
  const pending = [];
  const read = (path, params) => new Promise((resolve) => pending.push({path, params, resolve}));
  const dms = directMessages({...view, read});
  dms.enter();
  assert.equal(pending.length, 1);

  // The same local session card now answers for another member; the in-flight
  // answer was requested for the member that is no longer selected.
  sessions.selected = ready(OTHER);
  pending[0].resolve({state: "ready", dms: [entry], next_after: null});
  await flush();
  assert.ok(view.nodes.get("dm-list").children.every((child) => child.dataset.dm === undefined));
  assert.equal(pending[0].params.expected_member, SELF);

  // A fresh read for the new member is accepted.
  dms.refresh();
  assert.equal(pending.length, 2);
  assert.equal(pending[1].params.expected_member, OTHER);
  pending[1].resolve({state: "ready", dms: [entry], next_after: null});
  await flush();
  assert.equal(view.nodes.get("dm-list").children.length, 1);
});

test("every answer that is not an authorized read clears the private view", async () => {
  const sessions = {selected: ready()};
  const view = panel(sessions);
  let answer = {state: "ready", dms: [entry], next_after: null};
  const read = async () => answer;
  const dms = directMessages({...view, read});

  dms.enter();
  await flush();
  assert.equal(view.nodes.get("dm-list").children.length, 1);

  // A definitive denial, a failed revalidation and a transport error all clear it.
  for (const state of ["not_found", "not_registered", "unauthorized", "member_identity_changed",
    "private_transport_unavailable", "sign_in_required", "unavailable"]) {
    answer = {state: "ready", dms: [entry], next_after: null};
    dms.refresh();
    await flush();
    assert.equal(view.nodes.get("dm-list").children.length, 1, state);
    answer = {state};
    dms.refresh();
    await flush();
    assert.deepEqual(view.nodes.get("dm-list").children, [], state);
    assert.deepEqual(view.nodes.get("dm-transcript").children, [], state);
  }
});

test("an authority loss or a transport failure clears the private view", async () => {
  const sessions = {selected: ready()};
  const view = panel(sessions);
  let failure = null;
  const read = async () => {
    if (failure) throw failure;
    return {state: "ready", dms: [entry], next_after: null};
  };
  const dms = directMessages({...view, read});

  for (const error of [new Error("connection"), new Error("authority_changed"),
    new Error("access"), new Error("request")]) {
    dms.enter();
    await flush();
    assert.equal(view.nodes.get("dm-list").children.length, 1, error.message);
    failure = error;
    dms.refresh();
    await flush();
    assert.deepEqual(view.nodes.get("dm-list").children, [], error.message);
    assert.deepEqual(view.nodes.get("dm-transcript").children, [], error.message);
    failure = null;
  }
});

test("a session change, release, displacement or failed revalidation clears the loaded conversations", async () => {
  const sessions = {selected: ready()};
  const view = panel(sessions);
  const read = async () => ({state: "ready", dms: [entry], next_after: null});
  const dms = directMessages({...view, read});

  dms.enter();
  await flush();
  assert.equal(view.nodes.get("dm-list").children.length, 1);

  // A displaced or rebound session keeps the same local id with another member.
  sessions.selected = ready(PEER);
  dms.revalidate();
  assert.deepEqual(view.nodes.get("dm-list").children, []);
  assert.match(view.nodes.get("dm-status").textContent, /session changed/);

  // A released session is no longer approved.
  dms.enter();
  await flush();
  assert.equal(view.nodes.get("dm-list").children.length, 1);
  sessions.selected = {id: "primary", member_id: SELF, state: "not_registered", dm_index: true};
  dms.revalidate();
  assert.deepEqual(view.nodes.get("dm-list").children, []);
  assert.match(view.nodes.get("dm-status").textContent, /Select an approved session/);

  // A failed revalidation: the session stops advertising the negotiated index.
  sessions.selected = ready();
  dms.enter();
  await flush();
  assert.equal(view.nodes.get("dm-list").children.length, 1);
  sessions.selected = {id: "primary", member_id: SELF, state: "ready"};
  dms.revalidate();
  assert.deepEqual(view.nodes.get("dm-list").children, []);
  assert.match(view.nodes.get("dm-status").textContent, /Select an approved session/);

  // A cleared focus, a read-only view and an offline fallback keep no DM data.
  sessions.selected = ready();
  dms.enter();
  await flush();
  assert.equal(view.nodes.get("dm-list").children.length, 1);
  sessions.selected = null;
  dms.revalidate();
  assert.deepEqual(view.nodes.get("dm-list").children, []);
  assert.deepEqual(view.nodes.get("dm-transcript").children, []);
  assert.equal(view.nodes.get("dm-list-more").hidden, true);
  assert.equal(view.nodes.get("dm-transcript-more").hidden, true);
  assert.match(view.nodes.get("dm-status").textContent, /Select an approved session/);

  // Re-entering without a subject makes no request at all.
  const calls = [];
  const guarded = directMessages({...view, read: async (path, params) => {
    calls.push({path, params});
    return {state: "ready", dms: [entry], next_after: null};
  }});
  guarded.enter();
  await flush();
  assert.deepEqual(calls, []);

  sessions.selected = ready();
  dms.enter();
  await flush();
  dms.reset();
  assert.deepEqual(view.nodes.get("dm-list").children, []);
  assert.equal(view.nodes.get("dm-transcript").hidden, true);
});
