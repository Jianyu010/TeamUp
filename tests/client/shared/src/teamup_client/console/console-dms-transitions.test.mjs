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
  globalThis.MutationObserver = class { observe() {} disconnect() {} };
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
    const reply = answers(target.pathname, init);
    const {status, answer} = reply?.httpStatus ? {status: reply.httpStatus, answer: reply.body} : {status: 200, answer: reply};
    return {
      ok: status < 400,
      status,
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

const revoked = {httpStatus: 409, body: {state: "sign_in_required", reason: "session_revoked"}};

test("a revoked account session clears protected views and asks to sign in", async () => within((async () => {
    installDom();
    const answersByPath = {workspace: liveWorkspace, dm: DM};
    const harness = await loadConsole(answers(answersByPath));
    await harness.refresh();
    await flush();
    await openTranscript(harness);

    answersByPath.workspace = () => revoked;
    await harness.refresh();
    await flush();
    assertNoVisiblePrivateData(harness, "revoked account session");
    assert.deepEqual(harness.state.workspace, {sessions: [], rooms: []});
    assert.equal(harness.get("stage").hidden, true);
    assert.equal(harness.get("sign-in").hidden, false);
    assert.equal(harness.get("sign-out-title").textContent, "Session revoked");
    assert.equal(harness.get("sign-out-dialog").open, true);
})(), "a revoked account session clears protected views and asks to sign in"));

test("a write refused for a revoked session has Workspace clear the views at once", async () => within((async () => {
    installDom();
    const delays = [];
    globalThis.setTimeout = (_callback, delay) => { delays.push(delay); return 0; };
    let refusal = {httpStatus: 503, body: {state: "unavailable"}};
    const harness = await loadConsole((path, init) => {
      if (path === "/api/workspace") return liveWorkspace();
      if (path === "/api/wake-settings") return init.method === "POST" ? refusal : {state: "ready", enabled: true};
      return {};
    });
    await harness.refresh();
    await flush();
    delays.length = 0;
    const toggle = async () => { harness.get("wake-on-mention").fire("change"); await flush(); };
    await toggle();
    assert.equal(delays.includes(0), false, "an unreachable Server signs nobody out");
    refusal = revoked;
    await toggle();
    assert.equal(delays.includes(0), true, "the next Workspace poll has to run now");
})(), "a write refused for a revoked session has Workspace clear the views at once"));

// #1020 F6: the box shows the setting that the Client has saved, never a guess. ``client``
// holds the saved value, says how it answers a change, and whether it can still be read.
async function changeOwnerRelease(client) {
  installDom();
  document.getElementById("stage").hidden = true;  // as the page starts
  const asked = [];
  let readAgain = false;
  const {refresh, get} = await loadConsole((path, init) => {
    if (path === "/api/workspace") return liveWorkspace();
    if (path !== "/api/codex-owner-release") return {};
    if (init.method === "POST") {
      asked.push(JSON.parse(init.body));
      return client.change(asked.at(-1).enabled);
    }
    readAgain = asked.length > 0;
    if (client.unreadable) throw new TypeError("connection lost");
    return {state: "ready", enabled: client.saved};
  });
  await refresh();
  await flush();
  const box = get("codex-owner-release");
  assert.equal(get("release-option").hidden, false);
  assert.equal(box.checked, client.saved);
  const wanted = !client.saved;
  box.checked = wanted;
  box.fire("change");
  await flush();
  await flush();
  assert.deepEqual(asked, [{enabled: wanted}]);
  assert.equal(get("login-preference-status").hidden, false, "the owner is told nothing");
  assert.equal(box.disabled, false);
  return {box, readAgain, shown: !get("release-option").hidden};
}

for (const saved of [true, false]) {
  const before = saved ? "on" : "off";
  const after = saved ? "off" : "on";
  for (const [name, lost, change] of [
    [`a refused change leaves owner release shown as ${before}`, false,
      () => () => ({httpStatus: 503, body: {state: "unavailable"}})],
    [`owner release is shown as ${after} when only the answer to the change was lost`, true,
      (client) => (enabled) => { client.saved = enabled; throw new TypeError("connection lost"); }],
    [`owner release is shown as ${before} when the change itself was lost`, true,
      () => () => { throw new TypeError("connection lost"); }],
  ]) {
    test(name, async () => within((async () => {
      const client = {saved};
      client.change = change(client);
      const {box, readAgain, shown} = await changeOwnerRelease(client);
      if (lost) assert.equal(readAgain, true, "the page did not read the setting again");
      assert.equal(shown, true);
      assert.equal(box.checked, client.saved, "the box shows a value that the Client has not saved");
    })(), name));
  }
}

test("owner release is hidden when nobody knows whether the change was saved", async () => within((async () => {
  const client = {saved: true};
  client.change = () => { client.unreadable = true; throw new TypeError("connection lost"); };
  const {readAgain, shown} = await changeOwnerRelease(client);
  assert.equal(readAgain, true, "the page did not read the setting again");
  assert.equal(shown, false, "the box shows an unknown value");
})(), "an unknown owner release setting"));

// #1020 F8: what the owner reads when the review, or the release after a good review, is refused.
async function refusedRelease({review, release}) {
  installDom();
  document.getElementById("stage").hidden = true;
  const refusal = body => ({httpStatus: body.state === "blocked" ? 409 : 503, body});
  const sent = [];
  const {refresh, get} = await loadConsole((path, init) => {
    if (path === "/api/workspace") {
      return {...liveWorkspace(), sessions: [{...session, wake_delivery: {state: "ambiguous", reason: "turn_uncertain"}}]};
    }
    if (path === "/api/codex-owner-release") return {state: "ready", enabled: true};
    if (path === "/api/sessions/release-review") {
      return review ? refusal(review) : {state: "ready", eligible: true, queue: "empty", token: "e".repeat(64),
        mentions: [{event_id: "41", room_id: DM, message_id: "32", handled: true}]};
    }
    if (path !== "/api/sessions/release-chat") return {};
    sent.push(JSON.parse(init.body).token);
    return refusal(release);
  });
  await refresh();
  await flush();
  await refresh();  // the setting is known now, so the list offers the review
  const open = get("sessions").children.find(child => child.textContent === "Review blocked mentions");
  assert.ok(open, "the page offers no review");
  open.fire("click");
  await flush();
  if (!review) {
    get("release-idle").checked = true;
    get("release-checks").fire("change");
    assert.equal(get("release-confirm").disabled, false, "the release can't be confirmed");
    get("release-confirm").fire("click");
    await flush();
  }
  assert.equal(sent.length, review ? 0 : 1);
  assert.equal(get("release-refresh").hidden, false, "the owner can't review again");
  return get("release-status").textContent;
}

test("a refused release names the queue as the reason, as a refused review does", async () => within((async () => {
  const release = {state: "blocked", released: false};
  const general = await refusedRelease({release});
  assert.match(general, /Release could not be confirmed/);
  assert.equal(await refusedRelease({release: {state: "unavailable"}}), general);
  for (const [queue, advice] of [["pending", /queue/], ["unknown", /connection/]]) {
    const text = await refusedRelease({release: {...release, queue}});
    assert.match(text, advice);
    assert.notEqual(text, general, queue);
    assert.equal(text, await refusedRelease({review: {state: "blocked", eligible: false, queue}}), queue);
  }
})(), "a refused release"));

// The Board editor on Native: each outcome of a publication, as the page shows it.
async function openBoardEditor(publish) {
  installDom();
  const posts = [];
  const membership = {session: session.id, current: 1, membership_id: "membership", can_edit: true};
  const harness = await loadConsole((path, init) => {
    if (path === "/api/workspace") return {
      ...liveWorkspace(), rooms: [{id: DM, name: "Board", memberships: [membership]}],
    };
    if (path !== "/api/room-board") return {};
    if (init.method === "POST") {
      posts.push(JSON.parse(init.body));
      return publish(posts.length);
    }
    return {state: "ready", board: {version: 1, rules: "old", protocol: "old", can_edit: true}};
  });
  await harness.refresh();
  harness.openRoom(DM);
  const {get} = harness;
  get("settings-open-board").fire("click");
  await flush();
  assert.equal(get("board-form").hidden, false);
  assert.equal(get("board-rules-input").value, "old");
  get("board-rules-input").value = "draft";
  const submit = async () => { get("board-form").fire("submit"); await flush(); };
  return {...harness, posts, submit};
}

const boardDraft = {version: 1, rules: "draft", protocol: "old"};

test("a Board conflict keeps the draft and blocks a second publication", async () => {
  const {get, posts, submit} = await openBoardEditor(() => ({state: "conflict"}));
  await submit();
  assert.match(get("board-drawer-feedback").textContent, /newer version/);
  assert.equal(get("board-form").hidden, false);
  assert.equal(get("board-rules-input").value, "draft");
  assert.ok(get("board-publish").disabled);
  await submit();
  assert.deepEqual(posts, [boardDraft]);
});

test("a lost connection keeps the Board draft and lets the member publish again", async () => {
  const {get, posts, submit} = await openBoardEditor((attempt) => {
    if (attempt === 1) throw new Error("connection lost");
    return {state: "ready", board: {version: 2, rules: "draft", protocol: "old", can_edit: true}};
  });
  await submit();
  assert.match(get("board-drawer-feedback").textContent, /temporarily unavailable/);
  assert.equal(get("board-rules-input").value, "draft");
  assert.equal(get("board-rules-input").readOnly, false);
  assert.equal(get("board-publish").disabled, false);
  await submit();
  assert.deepEqual(posts, [boardDraft, boardDraft]);
  assert.ok(get("board-form").hidden);
  assert.equal(get("board-rules").textContent, "draft");
  assert.match(get("board-feedback").textContent, /Board published/);
});

test("closing the Board editor during a publication still shows the published version", async () => {
  let release;
  const reply = new Promise((resolve) => { release = resolve; });
  const {get, posts, submit} = await openBoardEditor(() => reply);
  await submit();
  assert.ok(get("board-publish").disabled && get("board-rules-input").readOnly);
  get("room-settings-close").fire("click");
  assert.ok(get("board-form").hidden);
  release({state: "ready", board: {version: 2, rules: "draft", protocol: "old", can_edit: true}});
  await flush();
  assert.deepEqual(posts, [boardDraft]);
  assert.ok(get("board-form").hidden);
  assert.equal(get("board-rules").textContent, "draft");
  assert.equal(get("board-rules-input").readOnly, false);
});
