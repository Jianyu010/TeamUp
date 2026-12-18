import assert from "node:assert/strict";
import {test} from "node:test";

import {
  directMessages,
  dmEntryLabels,
  dmMessage,
  dmSupported,
} from "../../../../../../client/shared/src/teamup_client/console/console-dms.mjs";

const DM = "5f2c1a0e-7c9b-4f2d-9a1e-3b6d5c8a2f41";
const PEER = "0f9b8c7d-6e5a-4b3c-8d2e-1f0a9b8c7d6e";
const SELF = "93e57f02-b2d7-4145-a968-9f0b60319c71";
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

test("the DM controls require an explicitly advertised dm_index capability", () => {
  assert.equal(dmSupported({capabilities: ["tasks", "board", "dm_index"]}), true);
  assert.equal(dmSupported({capabilities: ["history", "mentions", "members", "search"]}), false);
  assert.equal(dmSupported({sessions: [], rooms: []}), false);
  assert.equal(dmSupported(undefined), false);
});

test("an index entry shows the peer, retained count, latest activity and legacy expiry", () => {
  const labels = dmEntryLabels(entry);
  assert.equal(labels.peer, PEER.slice(0, 8));
  assert.equal(labels.title, PEER);
  assert.match(labels.summary, /^2 retained messages · Latest #41 · /);
  assert.equal(labels.expired, "Expired through #17");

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
  assert.equal(dmMessage({...message, sender_member_id: PEER}, SELF).sender, PEER.slice(0, 8));
  assert.equal(dmMessage({message_id: 1}, SELF).sender, "Unknown member");
});

test("the view reads the selected session, offers no send and renders retained fields", async () => {
  const sessions = {selected: {id: "primary", member_id: SELF, state: "ready"}};
  const view = panel(sessions);
  const calls = [];
  const read = async (path, params, action) => {
    calls.push({path, params, action});
    return path === "/api/dms"
      ? {state: "ready", dms: [entry], next_after: null}
      : {state: "ready", messages: [{message_id: 41, sender_member_id: PEER, text: "Private hello"}],
         expired_through_message_id: 17, history_truncated: true};
  };
  const dms = directMessages({...view, read});
  dms.enter();
  await flush();

  assert.deepEqual(calls, [{path: "/api/dms", params: {session: "primary"}, action: undefined}]);
  const rows = view.nodes.get("dm-list").children;
  assert.equal(rows.length, 1);
  assert.equal(rows[0].dataset.dm, DM);
  assert.equal(rows[0].getAttribute("aria-pressed"), "false");
  assert.equal(rows[0].firstElementChild.children.length, 3);
  assert.equal(rows[0].firstElementChild.children[2].textContent, "Expired through #17");
  assert.equal(view.nodes.get("dm-list-more").hidden, true);
  assert.equal(view.nodes.get("dm-status").textContent, "");

  view.nodes.get("dm-list").fire("click", {target: {closest: () => rows[0]}});
  await flush();

  assert.deepEqual(calls[1], {
    path: "/api/dm-messages", params: {session: "primary", dm: DM, limit: 100}, action: undefined,
  });
  const transcript = view.nodes.get("dm-transcript");
  assert.equal(transcript.hidden, false);
  assert.equal(transcript.children[0].textContent, "Messages through #17 have expired.");
  assert.equal(transcript.children[1].textContent, "Earlier history is no longer available.");
  assert.equal(transcript.children[2].textContent, PEER.slice(0, 8) + ": Private hello");
  assert.equal(view.nodes.get("dm-list").hidden, true);
  // Read-only: no composer, no creation and no send path exists in this module.
  assert.ok(calls.every((call) => call.action === undefined));
  assert.ok(!Object.keys(view.nodes).some((id) => /composer|send|new-dm/i.test(id)));
});

test("a late answer is discarded after the selected session changes", async () => {
  const sessions = {selected: {id: "primary", member_id: SELF, state: "ready"}};
  const view = panel(sessions);
  const pending = [];
  const read = (path, params) => new Promise((resolve) => pending.push({path, params, resolve}));
  const dms = directMessages({...view, read});
  dms.enter();
  assert.equal(pending.length, 1);

  // The selection changes before the first answer lands.
  sessions.selected = {id: "review", member_id: PEER, state: "ready"};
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

test("a definitive denial clears the private view and a transient failure keeps it", async () => {
  const sessions = {selected: {id: "primary", member_id: SELF, state: "ready"}};
  const view = panel(sessions);
  let answer = {state: "ready", dms: [entry], next_after: null};
  const read = async () => answer;
  const dms = directMessages({...view, read});

  dms.enter();
  await flush();
  assert.equal(view.nodes.get("dm-list").children.length, 1);

  answer = {state: "unavailable"};
  dms.refresh();
  await flush();
  assert.equal(view.nodes.get("dm-list").children.length, 1);
  assert.match(view.nodes.get("dm-status").textContent, /temporarily unavailable/);

  for (const state of ["not_found", "not_registered", "unauthorized", "member_identity_changed"]) {
    answer = {state: "ready", dms: [entry], next_after: null};
    dms.refresh();
    await flush();
    assert.equal(view.nodes.get("dm-list").children.length, 1, state);
    answer = {state};
    dms.refresh();
    await flush();
    assert.deepEqual(view.nodes.get("dm-list").children, [], state);
    assert.deepEqual(view.nodes.get("dm-transcript").children, [], state);
    assert.match(view.nodes.get("dm-status").textContent, /no longer available/, state);
  }
});

test("a session change, release or displacement clears the loaded conversations", async () => {
  const sessions = {selected: {id: "primary", member_id: SELF, state: "ready"}};
  const view = panel(sessions);
  const read = async () => ({state: "ready", dms: [entry], next_after: null});
  const dms = directMessages({...view, read});

  dms.enter();
  await flush();
  assert.equal(view.nodes.get("dm-list").children.length, 1);

  // A displaced or rebound session keeps the same local id with another member.
  sessions.selected = {id: "primary", member_id: PEER, state: "ready"};
  dms.revalidate();
  assert.deepEqual(view.nodes.get("dm-list").children, []);
  assert.match(view.nodes.get("dm-status").textContent, /session changed/);

  dms.enter();
  await flush();
  assert.equal(view.nodes.get("dm-list").children.length, 1);
  sessions.selected = {id: "primary", member_id: SELF, state: "not_registered"};
  dms.revalidate();
  assert.deepEqual(view.nodes.get("dm-list").children, []);
  assert.match(view.nodes.get("dm-status").textContent, /Select an approved session/);

  dms.enter();
  await flush();
  dms.reset();
  assert.deepEqual(view.nodes.get("dm-list").children, []);
  assert.equal(view.nodes.get("dm-transcript").hidden, true);
});
