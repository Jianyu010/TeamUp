// Integration regression for the read-only DM view through the real Console
// transition code (client-console.md#direct-messages-read-only). The harness
// loads the real console.js module with its real imports against a minimal DOM,
// drives the real transitions and asserts that no private DM data survives.

import assert from "node:assert/strict";
import {test} from "node:test";
import {mkdtemp, readFile, writeFile} from "node:fs/promises";
import {tmpdir} from "node:os";
import {dirname, join} from "node:path";
import {fileURLToPath, pathToFileURL} from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const consoleDir = join(here, "../../../../../../client/shared/src/teamup_client/console");

const DM = "5f2c1a0e-7c9b-4f2d-9a1e-3b6d5c8a2f41";
const OTHER_DM = "7c1d2e3f-4a5b-4c6d-8e9f-0a1b2c3d4e5f";
const PEER = "0f9b8c7d-6e5a-4b3c-8d2e-1f0a9b8c7d6e";
const SELF = "93e57f02-b2d7-4145-a968-9f0b60319c71";
const entry = (dm = DM) => ({
  dm_id: dm,
  peer_member_id: PEER,
  retained_message_count: 2,
  latest_message_id: 41,
  latest_message_at: "2026-12-01T10:00:00Z",
  expired_through_message_id: 17,
});
const message = {message_id: 41, dm_id: DM, sender_member_id: PEER, text: "Private hello"};

// A bounded stand-in for one DOM node. Every structural neighbour is a plain
// value, so a failing assertion can inspect the tree without expanding forever.
function element(tag = "div", id = "", {linked = true} = {}) {
  return {
    tag, id, dataset: {}, style: {}, attributes: {}, listeners: {}, children: [],
    hidden: false, disabled: false, open: false, inert: false, value: "", textContent: "",
    title: "", scrollTop: 0, offsetWidth: 0, offsetHeight: 0, clientWidth: 0, clientHeight: 0,
    parentElement: linked ? element("div", "", {linked: false}) : null,
    nextElementSibling: linked ? element("div", "", {linked: false}) : null,
    section: linked ? element("section", "", {linked: false}) : null,
    classList: {
      values: new Set(),
      add(...names) { for (const name of names) this.values.add(name); },
      remove(...names) { for (const name of names) this.values.delete(name); },
      toggle(name, force) {
        const on = force ?? !this.values.has(name);
        if (on) this.values.add(name); else this.values.delete(name);
        return on;
      },
      contains(name) { return this.values.has(name); },
    },
    setAttribute(name, value) { this.attributes[name] = String(value); },
    getAttribute(name) { return this.attributes[name] ?? null; },
    removeAttribute(name) { delete this.attributes[name]; },
    hasAttribute(name) { return name in this.attributes; },
    append(...nodes) { this.children.push(...nodes); },
    appendChild(node) { this.children.push(node); return node; },
    prepend(...nodes) { this.children.unshift(...nodes); },
    insertBefore(node, reference) {
      const index = reference ? this.children.indexOf(reference) : -1;
      if (index < 0) this.children.push(node); else this.children.splice(index, 0, node);
      return node;
    },
    replaceChildren(...nodes) { this.children = [...nodes]; },
    removeChild(node) { this.children = this.children.filter((child) => child !== node); },
    remove() {},
    addEventListener(type, handler) { (this.listeners[type] ??= []).push(handler); },
    removeEventListener() {},
    dispatchEvent() { return true; },
    fire(type, event = {}) {
      for (const handler of this.listeners[type] ?? []) {
        handler({target: this, currentTarget: this, preventDefault() {}, stopPropagation() {}, ...event});
      }
    },
    closest(selector) { return selector === "section" ? this.section : null; },
    matches() { return false; },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    getBoundingClientRect() { return {top: 0, left: 0, right: 0, bottom: 0, width: 0, height: 0}; },
    scrollIntoView() {},
    focus() {},
    reset() {
      if (id === "board-form") {
        document.getElementById("board-rules-input").value = "";
        document.getElementById("board-protocol-input").value = "";
      }
    },
    toggleAttribute(name, on) { if (on) this.setAttribute(name, ""); else this.removeAttribute(name); },
    blur() {},
    animate() { return {finished: Promise.resolve(), cancel() {}}; },
    showModal() { this.open = true; },
    close() { this.open = false; },
    contains() { return false; },
    cloneNode() { return element(tag, id, {linked: false}); },
    setPointerCapture() {},
    getRootNode() { return null; },
    get firstElementChild() { return this.children[0] ?? null; },
    get lastElementChild() { return this.children[this.children.length - 1] ?? null; },
    get selectedOptions() { return this.children; },
  };
}

function textOf(node) {
  return [node.textContent ?? "", ...(node.children ?? []).map(textOf)].join(" ");
}

const realSetTimeout = globalThis.setTimeout;
const flush = () => new Promise((resolve) => realSetTimeout(resolve, 0));
// A stalled transition must fail the test instead of hanging the run.
const within = (promise, label) => Promise.race([
  promise,
  new Promise((_, reject) => {
    const timer = realSetTimeout(() => reject(new Error(`${label}: the transition never settled`)), 4000);
    timer.unref?.();
  }),
]);

function installDom() {
  const nodes = new Map();
  const document = {
    getElementById(id) {
      if (!nodes.has(id)) nodes.set(id, element("div", id));
      return nodes.get(id);
    },
    createElement: (tag) => element(tag),
    createElementNS: (_namespace, tag) => element(tag),
    addEventListener() {},
    removeEventListener() {},
    documentElement: element("html"),
    body: element("body"),
    activeElement: null,
    hidden: false,
    execCommand: () => true,
    querySelector: () => null,
    querySelectorAll: () => [],
  };
  const location = {
    protocol: "http:", href: "http://127.0.0.1:9/", hash: "", pathname: "/",
    host: "127.0.0.1:9", search: "",
  };
  globalThis.document = document;
  globalThis.location = location;
  const keydown = [];
  globalThis.window = {
    location,
    addEventListener(type, callback) { if (type === "keydown") keydown.push(callback); },
    escape() { for (const f of keydown) f({key: "Escape", preventDefault() {}}); },
    removeEventListener() {},
    confirm: () => true,
    innerWidth: 1280,
    innerHeight: 800,
  };
  globalThis.sessionStorage = {getItem: () => null, setItem() {}, removeItem() {}};
  globalThis.history = {replaceState() {}};
  globalThis.matchMedia = (media) => ({matches: true, media, addEventListener() {}, removeEventListener() {}});
  globalThis.requestAnimationFrame = () => 0;
  globalThis.cancelAnimationFrame = () => {};
  globalThis.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} };
  globalThis.CSS = {escape: (value) => String(value), supports: () => false};
  globalThis.Option = function Option(label, value) {
    const node = element("option");
    node.textContent = label ?? "";
    node.value = value ?? "";
    return node;
  };
  // Nothing may run in the background: the harness drives every transition.
  globalThis.setTimeout = () => 0;
  globalThis.clearTimeout = () => {};
  globalThis.setInterval = () => 0;
  globalThis.clearInterval = () => {};
  return {document, nodes};
}

const session = {id: "primary", label: "api", harness: "codex", state: "ready", member_id: SELF, dm_index: true};
const liveWorkspace = () => ({
  sessions: [{...session}],
  rooms: [],
  directory_available: false,
  capabilities: ["archive", "board", "focused_rooms", "retention", "retirement", "room_settings", "server_version", "tasks"],
});

// Load the real console.js with its real imports and a stubbed transport.
async function loadConsole(answers) {
  const source = await readFile(join(consoleDir, "console.js"), "utf8");
  const rewritten = source.replace(/from "\/([^"]+)"/g, (_match, name) =>
    `from "${pathToFileURL(join(consoleDir, name)).href}"`);
  const directory = await mkdtemp(join(tmpdir(), "teamup-console-harness-"));
  const file = join(directory, "console-harness.mjs");
  await writeFile(file, `${rewritten}\nexport const harness = {state, show, openRoom, refresh, changeSessionView, dms, get};\n`);
  const requests = [];
  globalThis.fetch = async (url, init) => {
    const target = new URL(url);
    requests.push({path: target.pathname, query: target.search});
    const answer = answers(target.pathname, init);
    return {
      ok: true,
      status: 200,
      headers: {get: () => "application/json"},
      json: async () => answer,
    };
  };
  const module = await import(pathToFileURL(file).href);
  return {...module.harness, requests};
}

function answers(answersByPath) {
  return (path) => {
    if (path === "/api/dms") return {state: "ready", dms: [entry(answersByPath.dm)], next_after: null};
    if (path === "/api/dm-messages") {
      return {state: "ready", messages: [message], expired_through_message_id: 17, history_truncated: true};
    }
    if (path === "/api/workspace") return answersByPath.workspace();
    return {};
  };
}

// Select the session card the DM view reads through, exactly as a click does.
function focusSession(harness, id = "primary") {
  if (harness.state.focused === id) return;
  const card = harness.get("sessions").children.find((child) => child.dataset.session === id);
  assert.ok(card, "the session card did not render");
  harness.get("sessions").fire("click", {target: {closest: () => card}});
  assert.equal(harness.state.focused, id, "the session card did not take the focus");
}

// Open the DM page for the negotiated session and load one conversation.
async function openTranscript(harness) {
  focusSession(harness);
  harness.show("dms");
  await flush();
  const row = harness.get("dm-list").children.find((child) => child.dataset.dm === DM);
  assert.ok(row, "the conversation list did not render");
  harness.get("dm-list").fire("click", {target: {closest: () => row}});
  await flush();
  assert.ok(textOf(harness.get("dm-transcript")).includes("Private hello"), "the transcript did not render");
  assert.equal(harness.get("dm-panel").dataset.transcript, "true");
}

function assertNoVisiblePrivateData(harness, label) {
  assert.deepEqual(harness.get("dm-transcript").children, [], label);
  assert.deepEqual(harness.get("dm-list").children, [], label);
  assert.equal(harness.get("dm-panel").dataset.transcript, undefined, label);
  assert.equal(harness.get("dm-back").hidden, true, label);
  assert.equal(harness.get("dm-list-more").hidden, true, label);
  assert.equal(harness.get("dm-transcript-more").hidden, true, label);
}

// Module state: an authorized re-entry starts a new read and shows only the
// new answer, so nothing of the previous scope survived the transition.
async function assertModuleStateEmpty(harness, answersByPath, label) {
  answersByPath.workspace = liveWorkspace;
  answersByPath.dm = OTHER_DM;
  // Restore an unfiltered session view, then an authorized live workspace.
  harness.changeSessionView({query: "", all: false});
  await harness.refresh();
  await flush();
  focusSession(harness);
  const before = harness.requests.filter((request) => request.path === "/api/dms").length;
  harness.show("dms");
  await flush();
  const after = harness.requests.filter((request) => request.path === "/api/dms").length;
  assert.equal(after, before + 1, `${label}: re-entry must start a new read`);
  assert.deepEqual(harness.get("dm-transcript").children, [], `${label}: stale transcript`);
  assert.deepEqual(
    harness.get("dm-list").children.map((child) => child.dataset.dm).filter(Boolean),
    [OTHER_DM], `${label}: stale conversations`,
  );
}

test("an offline transition clears the DM transcript and module state", async () => within((async () => {
    installDom();
    const answersByPath = {workspace: liveWorkspace, dm: DM};
    const harness = await loadConsole(answers(answersByPath));
    await harness.refresh();
    await flush();
    await openTranscript(harness);

    // The Server becomes unreachable: the workspace reports no live connection.
    answersByPath.workspace = () => ({...liveWorkspace(), connection: "connecting", offline_expires_at: 0});
    await harness.refresh();
    await flush();
    assertNoVisiblePrivateData(harness, "offline");
    assert.equal(harness.get("dm-nav").hidden, true, "an offline view offers no DM entry");
    await assertModuleStateEmpty(harness, answersByPath, "offline");
})(), "an offline transition clears the DM transcript and module state"));

test("a read-only transition clears the DM transcript and module state", async () => within((async () => {
    installDom();
    const answersByPath = {workspace: liveWorkspace, dm: DM};
    const harness = await loadConsole(answers(answersByPath));
    await harness.refresh();
    await flush();
    await openTranscript(harness);

    // The same authorized account goes read-only while the transcript is visible.
    answersByPath.workspace = () => ({...liveWorkspace(), connection: "connecting", authority: "authorized"});
    await harness.refresh();
    await flush();
    assertNoVisiblePrivateData(harness, "read-only");
    assert.equal(harness.state.page, "workspace", "a read-only view leaves the private page");
    assert.equal(harness.get("dm-nav").hidden, true, "a read-only view offers no DM entry");
    await assertModuleStateEmpty(harness, answersByPath, "read-only");
})(), "a read-only transition clears the DM transcript and module state"));

test("a focus or search change away from the DM page keeps no private data", async () => within((async () => {
    installDom();
    const answersByPath = {workspace: liveWorkspace, dm: DM};
    const harness = await loadConsole(answers(answersByPath));
    await harness.refresh();
    await flush();
    await openTranscript(harness);

    // The operator leaves the DM page and then changes the session view.
    harness.show("workspace");
    await flush();
    harness.get("session-search").fire("input", {target: {value: "review"}});
    await flush();
    assertNoVisiblePrivateData(harness, "search change");

    // A focus change on the workspace page keeps the private view empty too.
    harness.changeSessionView({all: true});
    await flush();
    assertNoVisiblePrivateData(harness, "focus change");
    await assertModuleStateEmpty(harness, answersByPath, "search and focus change");
})(), "a focus or search change away from the DM page keeps no private data"));

test("a search change while the DM page is open clears the transcript and module state", async () => within((async () => {
    installDom();
    const answersByPath = {workspace: liveWorkspace, dm: DM};
    const harness = await loadConsole(answers(answersByPath));
    await harness.refresh();
    await flush();
    await openTranscript(harness);

    // The session search drops the focused card while the transcript is visible.
    harness.get("session-search").fire("input", {target: {value: "review"}});
    await flush();
    assert.equal(harness.state.focused, null, "the search must clear the session focus");
    assertNoVisiblePrivateData(harness, "search on the DM page");
    await assertModuleStateEmpty(harness, answersByPath, "search on the DM page");
})(), "a search change while the DM page is open clears the transcript and module state"));

test("a session removed from the workspace clears the DM transcript and module state", async () => within((async () => {
  installDom();
  const answersByPath = {workspace: liveWorkspace, dm: DM};
  const harness = await loadConsole(answers(answersByPath));
  await harness.refresh();
  await flush();
  await openTranscript(harness);

  // The session is revoked while the view is open: the next inventory has no
  // entry for it and no negotiated index.
  answersByPath.workspace = () => ({sessions: [], rooms: [], directory_available: false});
  await harness.refresh();
  await flush();
  assertNoVisiblePrivateData(harness, "revoked session");
  assert.equal(harness.state.focused, null, "the revoked session keeps no focus");
  assert.equal(harness.get("dm-nav").hidden, true, "a revoked session offers no DM entry");
  await assertModuleStateEmpty(harness, answersByPath, "revoked session");
})(), "a session removed from the workspace clears the DM transcript and module state"));

test("provider boards refresh on open and version change, with only board settings", async () => {
  installDom();
  let version = 1, editable = true, publication = "outcome_unknown";
  const requests = [];
  const harness = await loadConsole((path, init) => {
    if (path === "/api/workspace") return {
      ...liveWorkspace(), capabilities: ["board", "room_settings", "provider_board"],
      rooms: [{id: DM, name: "Board", memberships: [{session: session.id, current: version,
        acknowledged: null, membership_id: "membership", can_edit: editable}]}],
    };
    if (path !== "/api/room-board") return {};
    requests.push(init);
    if (init.method === "POST") return {state: publication};
    return {state: "ready", board: {version, rules: "rules " + version, protocol: "protocol", can_edit: editable}};
  });
  const {get, refresh, openRoom} = harness;
  await refresh();
  openRoom(DM);
  for (const id of ["pool", "invite", "visibility"]) assert.ok(get("settings-open-" + id).hidden);
  assert.equal(get("settings-open-board").hidden, false);
  assert.equal(get("room-settings-btn").hidden, false);
  assert.ok(get("board-edit").hidden);
  assert.match(get("board-status").textContent, /Last refresh: unknown/);
  const click = async (id) => { get(id).fire("click"); await flush(); };
  await click("board-toggle");
  assert.equal(get("board-rules").textContent, "rules 1");
  for (let i = 0; i < 3; ++i) await refresh();
  assert.equal(requests.length, 1);
  version++;
  await refresh();
  await refresh();
  assert.equal(requests.length, 2);
  assert.equal(get("board-rules").textContent, "rules 2");
  // A stale response may not reuse the cached, editable version.
  version = 1;
  await click("settings-open-board");
  assert.ok(get("board-form").hidden);
  await click("room-settings-close");
  version = 2;
  editable = false;
  await click("settings-open-board");
  assert.equal(requests.length, 4);
  assert.ok(get("board-form").hidden);
  await click("room-settings-close");
  editable = true;
  version++;
  await click("settings-open-board");
  assert.equal(get("board-rules-input").value, "rules 3");
  get("board-rules-input").value = "new draft";
  for (const [state, hint] of [["outcome_unknown", /unconfirmed/], ["pending", /earlier operation/],
    ["too_large", /Shorten/], ["conflict", /newer version/]]) {
    publication = state;
    get("board-form").fire("submit");
    await flush();
    assert.match(get("board-drawer-feedback").textContent, hint);
    assert.equal(get("board-rules-input").value, "new draft");
    assert.equal(JSON.parse(requests.at(-1).body).version, 3);
  }
  assert.ok(get("board-publish").disabled);
  await click("room-settings-close");
  await click("settings-open-board");
  publication = "member_identity_changed";
  get("board-form").fire("submit");
  await flush();
  assert.ok(get("board-form").hidden);
  assert.equal(get("board-rules").textContent, "");
  assert.equal(harness.requests.some(({path}) => ["/api/room", "/api/room-members"].includes(path)), false);
  harness.show("workspace");
  assert.ok(get("board-form").hidden);
  assert.equal(get("board-rules").textContent, "");
});

for (const close of ["room-settings-close", "room-settings-backdrop", "Escape", "leave"]) {
  test("provider publication survives " + close + " during dispatch and after a lost reply", async () => {
    installDom();
    const posts = [];
    let release;
    const waiting = new Promise((resolve) => { release = resolve; });
    let membership = "joined";
    const harness = await loadConsole((path, init) => {
      if (path === "/api/workspace") return {
        ...liveWorkspace(), capabilities: ["board", "room_settings", "provider_board"],
        rooms: [{id: DM, name: "Board", memberships: [{session: session.id, current: 1,
          membership_id: membership, can_edit: true}]}],
      };
      if (path !== "/api/room-board") return {};
      if (init.method === "POST") {
        posts.push(init.body);
        return posts.length === 1 ? waiting : {state: "outcome_unknown"};
      }
      return {state: "ready", board: {version: posts.length ? 2 : 1,
        rules: "old", protocol: "old", can_edit: true}};
    });
    const {get, refresh, openRoom, show} = harness;
    await refresh();
    openRoom(DM);
    const open = async () => {
      openRoom(DM);
      get("settings-open-board").fire("click");
      await flush();
      assert.equal(get("board-form").hidden, false);
    };
    const dismiss = () => {
      if (close === "leave") show("workspace");
      else if (close === "Escape") window.escape();
      else get(close).fire("click");
      assert.ok(get("room-settings-drawer").hidden);
      assert.ok(get("board-form").hidden);
    };
    await open();
    get("board-rules-input").value = "preserved";
    get("board-protocol-input").value = "original";
    get("board-form").fire("submit");
    dismiss();
    await open();
    assert.ok(get("board-publish").disabled);
    dismiss();
    release({state: "outcome_unknown"});
    await flush();
    await open();
    assert.match(get("board-drawer-feedback").textContent, /unconfirmed/);
    dismiss();
    await open();
    assert.equal(get("board-rules-input").value, "preserved");
    assert.equal(get("board-protocol-input").value, "original");
    assert.ok(get("board-rules-input").readOnly && get("board-protocol-input").readOnly);
    assert.equal(get("board-publish").textContent, "Retry publication");
    get("board-rules-input").value = "different";
    get("board-form").fire("submit");
    await flush();
    assert.deepEqual(JSON.parse(posts[0]), {version: 1, rules: "preserved", protocol: "original"});
    assert.deepEqual(posts, [posts[0], posts[0]]);
    dismiss();
    membership = "rejoined";
    await refresh();
    await open();
    assert.equal(get("board-rules-input").value, "old");
    assert.equal(get("board-rules-input").readOnly, false);
  });
}
