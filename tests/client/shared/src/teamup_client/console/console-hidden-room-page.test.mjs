// What the page around the hidden-room panes does (docs/modules/client-console.md#hidden-rooms-795):
// the real console.js with its real imports, a small DOM and a Server of stubbed answers.
import assert from "node:assert/strict";
import {mkdtemp, readFile, rm, writeFile} from "node:fs/promises";
import {createRequire} from "node:module";
import {tmpdir} from "node:os";
import {join} from "node:path";
import {test} from "node:test";
import {fileURLToPath, pathToFileURL} from "node:url";

const consoleDir = fileURLToPath(
  new URL("../../../../../../client/shared/src/teamup_client/console/", import.meta.url));
const {Workspaces} = createRequire(import.meta.url)("../../../../../../client/windows/native-desktop/workspaces.cjs");
const [HIDDEN, CHILD, PRIVATE, FOUND] = [1, 2, 3, 4].map((digit) => `247629c4-8e54-4d0e-8b25-7a8c43bf85b${digit}`);
const box = {top: 0, left: 0, right: 0, bottom: 0, width: 0, height: 0};

class Element {
  dataset = {};
  style = {};
  attributes = {};
  listeners = {};
  children = [];
  value = "";
  text = "";
  hidden = false;
  disabled = false;
  open = false;
  classList = {add() {}, remove() {}, toggle() {}, contains: () => false};
  constructor(tag = "div", linked = true) {
    this.tag = tag;
    if (linked) this.parentElement = this.nextElementSibling = this.section = new Element("div", false);
  }
  get textContent() { return this.text + this.children.map((child) => child.textContent).join(" "); }
  set textContent(value) { this.children = []; this.text = String(value); }
  get firstElementChild() { return this.children[0] ?? null; }
  get lastElementChild() { return this.children.at(-1) ?? null; }
  get options() { return this.children; }
  get selectedOptions() { return this.children.filter(({value}) => value === this.value); }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  getAttribute(name) { return this.attributes[name] ?? null; }
  removeAttribute(name) { delete this.attributes[name]; }
  toggleAttribute(name, on) { if (on) this.setAttribute(name, ""); else this.removeAttribute(name); }
  append(...items) { this.children.push(...items.map((item) => typeof item === "string" ? {textContent: item} : item)); }
  prepend(...items) { this.children.unshift(...items); }
  insertBefore(item) { this.children.push(item); return item; }
  replaceChildren(...items) { this.text = ""; this.children = items; }
  addEventListener(type, handler) { (this.listeners[type] ??= []).push(handler); }
  async fire(type, event = {}) {
    for (const handler of this.listeners[type] ?? []) {
      await handler({target: this, preventDefault() {}, stopPropagation() {}, ...event});
    }
    await settle();
  }
  closest() { return this.section; }
  contains(item) { return item === this || this.children.some((child) => child.contains?.(item)); }
  matches() { return false; }
  querySelector() { return null; }
  querySelectorAll() { return []; }
  getBoundingClientRect() { return box; }
  animate() { return {finished: Promise.resolve(), cancel() {}}; }
  focus() { globalThis.document.activeElement = this; }
  showModal() { this.open = true; }
  close() { this.open = false; for (const handler of this.listeners.close ?? []) handler({}); }
  remove() {}
  removeEventListener() {}
  scrollIntoView() {}
  reset() {}
  blur() {}
}

const nextTurn = globalThis.setImmediate;
async function settle() { for (let turn = 0; turn < 20; turn++) await new Promise(nextTurn); }

const session = {id: "a", label: "Planner", harness: "codex", state: "ready", member_id: "m", owner_username: "alex", hidden_rooms: true};
const joined = [{session: "a", membership_id: "j", acknowledged: 1, current: 1}];
const workspace = () => ({
  sessions: [{...session}],
  rooms: [
    {id: HIDDEN, name: "Launch plan", visibility: "private", visible_to_enabled: true, memberships: joined},
    {id: CHILD, name: "Launch side room", visibility: "private", visible_to_enabled: true, parent_room_id: HIDDEN, memberships: joined},
    {id: PRIVATE, name: "Private room", visibility: "private", memberships: joined},
    {id: FOUND, name: "Found", visibility: "private", visible_to_enabled: true, memberships: []},
  ],
  directory_available: true,
  capabilities: ["archive", "board", "focused_rooms", "retention", "retirement", "room_settings", "server_version", "tasks"],
});

async function openConsole(t) {
  const ids = new Map();
  const get = (id) => ids.get(id) ?? ids.set(id, new Element()).get(id);
  const saved = Object.fromEntries(["setTimeout", "clearTimeout", "setInterval", "clearInterval", "fetch"].map((name) => [name, globalThis[name]]));
  const idle = {addEventListener() {}, removeEventListener() {}};
  const location = {protocol: "http:", href: "http://127.0.0.1:9/#k", hash: "#k", pathname: "/", host: "127.0.0.1:9", search: ""};
  class Observer { observe() {} unobserve() {} disconnect() {} }
  const fakes = {
    document: {
      ...idle, getElementById: get, createElement: (tag) => new Element(tag), createElementNS: (_space, tag) => new Element(tag),
      documentElement: new Element(), body: new Element(), activeElement: null, hidden: false, execCommand: () => true,
      querySelector: () => null, querySelectorAll: () => [],
    },
    location, window: {...idle, location, confirm: () => true, innerWidth: 1280, innerHeight: 800},
    sessionStorage: {getItem: () => null, setItem() {}, removeItem() {}}, history: {replaceState() {}},
    matchMedia: () => ({...idle, matches: true}), requestAnimationFrame: () => 0, cancelAnimationFrame() {},
    MutationObserver: Observer, ResizeObserver: Observer, CSS: {escape: String, supports: () => false},
    Option: function Option(label, value) { return Object.assign(new Element("option"), {textContent: label ?? "", value: value ?? ""}); },
    // Nothing runs in the background: the test drives every change.
    setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0, clearInterval() {},
  };
  Object.assign(globalThis, fakes);
  const html = await readFile(join(consoleDir, "index.html"), "utf8");
  for (const [tag] of html.matchAll(/<[a-zA-Z][^>]*>/g)) {
    const id = /\sid="([^"]+)"/.exec(tag);
    if (id && /\shidden(\s|=|>)/.test(tag)) get(id[1]).hidden = true;
  }
  const server = {workspace: workspace(), signedOut: false, down: false, planned: {}, requests: [], writes: []};
  globalThis.fetch = async (url, options) => {
    const {pathname, searchParams} = new URL(url);
    if (server.down) throw new TypeError("connection refused");
    const planned = server.planned[pathname];
    if (options?.method === "POST") server.writes.push([pathname, Object.fromEntries(searchParams), JSON.parse(options.body)]);
    server.requests.push(pathname + (searchParams.get("room") ? "?" + searchParams.get("room") : ""));
    if (planned) {  // The test decides when this answer arrives.
      const {status = 200, ...answer} = await planned;
      return {ok: status === 200, status, headers: {get: () => "application/json"}, json: async () => answer};
    }
    const refused = {state: "sign_in_required", reason: "session_revoked"};
    const answer = server.signedOut ? refused : {
      "/api/login": {state: "ready"},
      "/api/workspace": server.workspace,
      "/api/room-visible-to": server.lists ?? {state: "ready", accounts: [
        {username: "alex", source: "creator", fenced: false}, {username: "dana", source: "grant", fenced: false}]},
      "/api/room-archive": {state: "ready", next_after: null, members: [], messages: [], rooms: [
        {room_id: HIDDEN, name: "Old plan", archived_at: "2026-12-01T10:00:00Z", visible_to_enabled: true},
        {room_id: PRIVATE, name: "Old talk", archived_at: "2026-12-01T10:00:00Z"}]},
    }[pathname] ?? {state: "unavailable"};
    return {ok: !server.signedOut, status: server.signedOut ? 409 : 200,
      headers: {get: () => "application/json"}, json: async () => structuredClone(answer)};
  };
  const directory = await mkdtemp(join(tmpdir(), "teamup-hidden-page-"));
  t.after(async () => {
    for (const name of Object.keys(fakes)) delete globalThis[name];
    Object.assign(globalThis, saved);
    await rm(directory, {recursive: true, force: true});
  });
  const source = (await readFile(join(consoleDir, "console.js"), "utf8"))
    .replace(/from "\/([^"]+)"/g, (_match, name) => `from "${pathToFileURL(join(consoleDir, name)).href}"`);
  const file = join(directory, "console.mjs");
  await writeFile(file, source + "\nexport const page = {state, openRoom, openRoomSettingsDrawer, refresh, show};\n");
  const {page} = await import(pathToFileURL(file).href);
  await page.refresh();
  await settle();
  return {...page, get, server, async open(room, pane) {
    page.openRoom(room);
    await settle();
    if (pane) page.openRoomSettingsDrawer(pane);
    await settle();
  }, async update() {
    await page.refresh();
    await settle();
  }};
}

test("a hidden room has its list where another room has the public/private switch", async (t) => {
  const c = await openConsole(t);
  await c.open(HIDDEN);
  assert.equal(c.get("settings-open-visibility").hidden, true);
  assert.equal(c.get("settings-open-visible-to").hidden, false);
  await c.open(PRIVATE);
  assert.equal(c.get("settings-open-visibility").hidden, false);
  assert.equal(c.get("settings-open-visible-to").hidden, true);
});

test("the Hidden label is on the card, in the room header and in Archived rooms", async (t) => {
  const c = await openConsole(t);
  const cards = Object.fromEntries(c.get("rooms").children.map((card) => [card.dataset.room, card.textContent]));
  assert.match(cards[HIDDEN], /Launch plan.*Hidden/);
  assert.doesNotMatch(cards[PRIVATE], /Hidden/);
  // The account can find this room, and no session here is in it.
  assert.match(cards[FOUND], /Visible to your account.*Hidden/);
  assert.doesNotMatch(cards[FOUND], /Invitation required/);
  await c.open(FOUND);
  assert.match(c.get("room-preview").textContent, /through your agent\. If your agent was removed from this room, it needs an invitation\./);
  await c.open(HIDDEN);
  for (const id of ["compact-room", "room-heading"]) assert.match(c.get(id).textContent, /Launch plan.*Hidden/, id);
  await c.open(PRIVATE);
  for (const id of ["compact-room", "room-heading"]) assert.doesNotMatch(c.get(id).textContent, /Hidden/, id);
  await c.get("open-room-archive").fire("click");
  c.get("room-archive-session").value = "a";
  await c.get("room-archive-session").fire("change");
  assert.deepEqual(c.get("room-archive-room").children.map(({textContent}) => /· Hidden ·/.test(textContent)), [true, false]);
});

test("leaving a room takes its name and ID out of the page", async (t) => {
  const c = await openConsole(t);
  await c.open(HIDDEN);
  assert.equal(c.get("room-id").value, HIDDEN);
  assert.equal(c.get("detail").attributes["aria-label"], "Launch plan");
  c.server.workspace.rooms = c.server.workspace.rooms.slice(2);  // The account was taken off the list.
  await c.update();
  assert.equal(c.state.page, "workspace");
  for (const id of ["compact-room", "room-heading"]) assert.equal(c.get(id).textContent, "", id);
  assert.equal(c.get("room-id").value, "");
  assert.equal(c.get("detail").attributes["aria-label"], "Room details");
});

test("a child room leads to its parent's list", async (t) => {
  const c = await openConsole(t);
  await c.open(CHILD, "visible-to");
  assert.equal(c.get("visible-to-parent").hidden, false);
  await c.get("visible-to-parent").fire("click");
  assert.equal(c.state.room, HIDDEN);
  assert.equal(c.get("settings-pane-visible-to").hidden, false);
  assert.equal(c.server.requests.filter((path) => path === "/api/room-visible-to?" + HIDDEN).length, 1);
  assert.match(c.get("visible-to-list").textContent, /dana/);
});

test("a grant and a revoke name the room and the account, and no session", async (t) => {
  // The signed-in human makes the change. Only the list is read as a member.
  const c = await openConsole(t);
  c.server.lists = {state: "ready", can_grant: true, accounts: [
    {username: "alex", source: "creator", fenced: false}, {username: "dana", source: "grant", fenced: false}]};
  await c.open(HIDDEN, "visible-to");
  c.server.writes.length = 0;
  c.get("visible-to-username").value = "sam";
  await c.get("visible-to-form").fire("submit");
  await settle();
  const labelled = (element) => (element.ariaLabel ?? element.getAttribute?.("aria-label"))?.startsWith("Remove dana") ? element :
    (element.children ?? []).map(labelled).find(Boolean);
  const remove = () => labelled(c.get("visible-to-list"));
  await remove().fire("click");
  await settle();
  await remove().fire("click");  // Asked once more.
  await settle();
  assert.deepEqual(c.server.writes, [
    ["/api/room-visible-to/grant", {room: HIDDEN}, {username: "sam"}],
    ["/api/room-visible-to/revoke", {room: HIDDEN}, {username: "dana"}],
  ]);
});

test("the list is not read with a session that has left the room", async (t) => {
  const c = await openConsole(t);
  await c.open(HIDDEN, "visible-to");
  assert.match(c.get("visible-to-list").textContent, /dana/);
  const reads = () => c.server.requests.filter((path) => path.startsWith("/api/room-visible-to")).length;
  const before = reads();
  c.server.workspace.rooms[0] = {...c.server.workspace.rooms[0], memberships: []};  // The account still finds it.
  await c.update();
  assert.equal(c.state.room, HIDDEN);
  assert.equal(reads(), before);
  assert.equal(c.get("visible-to-list").textContent, "");
});

test("another account and a sign-out clear the list of accounts and what was typed", async (t) => {
  const c = await openConsole(t);
  await c.open(HIDDEN, "visible-to");
  assert.match(c.get("visible-to-list").textContent, /dana/);
  c.get("visible-to-username").value = "bo";
  // Another account in the same room: nothing of the first one stays while the list is read again.
  c.server.workspace.room_history_epoch = "another";
  c.server.lists = {state: "unavailable"};
  await c.update();
  assert.equal(c.state.page, "room");
  assert.equal(c.get("visible-to-list").textContent, "");
  assert.equal(c.get("visible-to-username").value, "");
  delete c.server.lists;
  await c.update();
  assert.match(c.get("visible-to-list").textContent, /dana/);
  c.get("visible-to-username").value = "bo";
  c.server.signedOut = true;
  await c.update();
  assert.equal(c.get("visible-to-list").textContent, "");
  assert.equal(c.get("visible-to-username").value, "");
  assert.equal(c.get("room-id").value, "");
});

async function typed(c, session = "a") {
  await c.get("open-hidden-room").fire("click");
  c.get("hidden-room-session").value = session;
  await c.get("hidden-room-session").fire("change");
  c.get("hidden-room-name").value = "Quiet work";
  assert.equal(c.get("hidden-room-dialog").open, true);
}

test("the native Windows Workspace, which names no capabilities, offers hidden rooms too", async (t) => {
  const c = await openConsole(t);
  delete c.server.workspace.capabilities;
  c.server.workspace.native_shell = true;
  await c.update();
  assert.equal(c.get("open-hidden-room").hidden, false);
  await typed(c);
});

test("a session whose binding is pending keeps the dialog; one that ended closes it", async (t) => {
  const c = await openConsole(t);
  const other = {...session, id: "b", member_id: "n", owner_username: "sam"};
  for (const others of [[], [other]]) {  // Alone, or beside a session that is ready.
    c.server.workspace = workspace();
    c.server.workspace.sessions.push(...others);
    await c.update();
    await typed(c);
    c.server.workspace.sessions = others;
    c.server.workspace.bindings_pending = true;
    await c.update();
    assert.equal(c.get("hidden-room-dialog").open, true);
    assert.equal(c.get("hidden-room-name").value, "Quiet work");
    assert.equal(c.get("hidden-room-create").disabled, true);
    assert.match(c.get("hidden-room-connection").textContent,
      others.length ? /^This session is not ready\. Your entries stay/ : /^TeamUp is not connected\. Your entries stay/);
    c.server.workspace.sessions = [{...session}, ...others];
    delete c.server.workspace.bindings_pending;
    await c.update();
    assert.equal(c.get("hidden-room-create").disabled, false);
    assert.equal(c.get("hidden-room-name").value, "Quiet work");
    c.server.workspace.sessions = others;  // The connection is back and the session is not.
    await c.update();
    assert.equal(c.get("hidden-room-dialog").open, false);
    assert.equal(c.get("hidden-room-name").value, "");
  }
});

// Two profiles behind the merged Workspace of the native Windows desktop.
async function nativeDesktop(t) {
  const c = await openConsole(t);
  const answers = Object.fromEntries(["lead", "worker"].map((key) => [key, {
    ...workspace(), rooms: [], room_history_epoch: key + "-1",
    sessions: [{...session, id: "s", label: key, member_id: key, owner_username: key === "lead" ? "alex" : "sam"}],
  }]));
  const workspaces = new Workspaces(["lead", "worker"].map((key) => ({key, name: key, secret: key})), async (profile) => {
    if (!answers[profile.key]) throw new Error("unavailable");
    return Response.json(answers[profile.key]);
  });
  const update = async () => {
    try {
      c.server.workspace = await workspaces.workspace();
      c.server.down = false;
    } catch { c.server.down = true; }
    await c.update();
  };
  await update();
  const chosen = c.server.workspace.sessions.find(({label}) => label === "lead").id;
  await typed(c, chosen);
  const kept = (ready, why) => {
    assert.equal(c.get("hidden-room-dialog").open, true, why);
    assert.equal(c.get("hidden-room-name").value, "Quiet work", why);
    assert.equal(c.get("hidden-room-create").disabled, !ready, why);
  };
  const discarded = (why) => {
    assert.equal(c.get("hidden-room-dialog").open, false, why);
    assert.equal(c.get("hidden-room-name").value, "", why);
  };
  return {...c, answers, update, reload: c.update, chosen, kept, discarded, marker: () => c.server.workspace.room_history_epoch};
}

test("on native Windows a lost connection changes the history marker and keeps the dialog", async (t) => {
  const d = await nativeDesktop(t);
  const {lead, worker} = d.answers;
  let marker = d.marker();
  const moved = async () => {
    const before = marker;
    await d.update();
    marker = d.marker();
    return before !== marker;
  };
  d.answers.worker = null;  // Another profile cannot be read for one poll.
  assert.equal(await moved(), true);
  d.kept(true, "another profile is unreadable");
  d.answers.worker = worker;
  assert.equal(await moved(), true);
  d.kept(true, "another profile is back");
  // The profile's own Client loses its bindings, and a Client then starts a new marker.
  d.answers.lead = {...lead, sessions: [], bindings_pending: true, room_history_epoch: "lead-2"};
  assert.equal(await moved(), true);
  d.kept(false, "the bindings are lost");
  d.answers.lead = {...lead, room_history_epoch: "lead-3"};
  assert.equal(await moved(), true);
  d.kept(true, "the bindings are back");
  d.answers.lead = d.answers.worker = null;
  await d.update();
  d.kept(false, "nothing can be read");
  Object.assign(d.answers, {lead: {...lead, room_history_epoch: "lead-4"}, worker});
  assert.equal(await moved(), true);
  d.kept(true, "everything is back");
});

for (const [what, change] of [
  ["a restored Server", ({lead}) => { lead.room_history_epoch = "lead-2"; }],
  ["another account", ({lead}) => Object.assign(lead.sessions[0], {member_id: "other", owner_username: "bo"})],
  ["another account with a new marker", ({lead}) => {
    lead.room_history_epoch = "lead-2";
    Object.assign(lead.sessions[0], {member_id: "other", owner_username: "bo"});
  }],
  ["the end of the session", ({lead}) => { lead.sessions = []; }],
]) {
  for (const worker of ["ready", "unreadable", "pending"]) {
    test(`on native Windows ${what} discards the entries at once while another profile is ${worker}`, async (t) => {
      const d = await nativeDesktop(t);
      if (worker === "unreadable") d.answers.worker = null;
      if (worker === "pending") Object.assign(d.answers.worker, {sessions: [], bindings_pending: true});
      await d.update();
      d.kept(true, "only the other profile changed");
      change(d.answers);
      await d.update();
      d.discarded(what);
    });
  }
}

test("on native Windows a shell that names no profiles behaves as with nothing pending", async (t) => {
  const d = await nativeDesktop(t);
  delete d.server.workspace.profiles;
  for (const item of d.server.workspace.sessions) delete item.profile;
  await d.reload();
  await typed(d, d.chosen);
  d.server.workspace.sessions = d.server.workspace.sessions.filter(({id}) => id !== d.chosen);
  await d.reload();
  d.discarded("the session is missing");
});

test("a sign-out and another account close the creation dialog and discard its entries", async (t) => {
  const c = await openConsole(t);
  for (const change of [
    () => { c.server.workspace.sessions = [{...session, member_id: "n", owner_username: "sam"}]; },
    () => { c.server.workspace.sessions = []; },  // A successful refresh: the only session has ended.
    () => { c.server.workspace.room_history_epoch = "another"; },
    () => { c.server.signedOut = true; },
  ]) {
    c.server.workspace = workspace();
    await c.update();
    await typed(c);
    change();
    await c.update();
    assert.equal(c.get("hidden-room-dialog").open, false, String(change));
    assert.equal(c.get("hidden-room-name").value, "", String(change));
  }
});

test("a lost connection keeps the creation dialog and its entries", async (t) => {
  const c = await openConsole(t);
  await typed(c);
  for (const [lose, restore] of [
    [() => { c.server.down = true; }, () => { c.server.down = false; }],
    [() => { c.server.workspace.connection = "connecting"; }, () => { delete c.server.workspace.connection; }],
    [() => { c.server.workspace.sessions[0].state = "unavailable"; }, () => { c.server.workspace.sessions[0].state = "ready"; }],
  ]) {
    lose();
    await c.update();
    assert.equal(c.get("hidden-room-dialog").open, true, String(lose));
    assert.equal(c.get("hidden-room-name").value, "Quiet work", String(lose));
    assert.equal(c.get("hidden-room-create").disabled, true, String(lose));
    restore();
    await c.update();
    assert.equal(c.get("hidden-room-create").disabled, false, String(restore));
  }
});

// NS-47 lost the answer this way (#909): the chat of a new room is refused until its Board is
// read, and that refusal arrived while a change was under way.
const later = () => { let answer; const promise = new Promise((resolve) => { answer = resolve; }); return {promise, answer}; };
async function refuseChatDuring(page, path, begin) {
  const [write, chat] = [later(), later()];
  page.server.planned = {[path]: write.promise, "/api/room": chat.promise};
  const seen = page.server.requests.length;
  void page.refresh();
  await settle();
  assert(page.server.requests.slice(seen).includes("/api/room?" + HIDDEN), "the chat is being read");
  void begin();
  await settle();
  assert.equal(page.server.writes.at(-1)?.[0], path, "the write is under way");
  chat.answer({state: "board_ack_required"});
  await settle();
  return write;
}

for (const [answer, expected] of [
  [{status: 422, state: "invalid_request"}, /Check the spelling/],
  [{state: "ready"}, /dana can now see this room|dana can see this room/],
]) test(`a grant keeps its answer ${answer.state} when a room read is refused meanwhile`, async (t) => {
  const page = await openConsole(t);
  await page.open(HIDDEN, "visible-to");
  page.get("visible-to-username").value = "dana";
  const write = await refuseChatDuring(page, "/api/room-visible-to/grant", () => page.get("visible-to-form").fire("submit"));
  write.answer(answer);
  await settle();
  assert.match(page.get("visible-to-status").textContent, expected);
});

test("a revoke keeps its answer when a room read is refused meanwhile", async (t) => {
  const page = await openConsole(t);
  page.server.lists = {state: "ready", can_grant: true, accounts: [
    {username: "alex", source: "creator", fenced: false}, {username: "dana", source: "grant", fenced: false}]};
  await page.open(HIDDEN, "visible-to");
  const labelled = (element) => (element.ariaLabel ?? element.getAttribute?.("aria-label"))?.startsWith("Remove dana") ? element :
    (element.children ?? []).map(labelled).find(Boolean);
  const remove = () => labelled(page.get("visible-to-list")).fire("click");
  await remove();
  const write = await refuseChatDuring(page, "/api/room-visible-to/revoke", remove);  // Asked once more.
  write.answer({state: "ready"});
  await settle();
  assert.match(page.get("visible-to-status").textContent, /dana can no longer see this room/);
});

test("a creation keeps its answer when a room read is refused meanwhile", async (t) => {
  const page = await openConsole(t);
  await page.open(HIDDEN);
  await typed(page);
  const write = await refuseChatDuring(page, "/api/hidden-rooms", () => page.get("hidden-room-form").fire("submit"));
  write.answer({status: 422, state: "invalid_request"});
  await settle();
  assert.match(page.get("hidden-room-status").textContent, /Check that every username exists/);
});

test("another account still discards the answer of a grant under way, also after a refused room read", async (t) => {
  const page = await openConsole(t);
  await page.open(HIDDEN, "visible-to");
  page.get("visible-to-username").value = "dana";
  const write = await refuseChatDuring(page, "/api/room-visible-to/grant", () => page.get("visible-to-form").fire("submit"));
  page.server.planned = {};
  page.server.workspace = {...workspace(), sessions: [{...session, member_id: "other", owner_username: "sam"}], room_history_epoch: "another"};
  await page.refresh();
  await settle();
  write.answer({state: "ready"});
  await settle();
  assert.doesNotMatch(page.get("visible-to-status").textContent, /dana/);
});

test("a lost connection still leaves a creation under way unconfirmed", async (t) => {
  const page = await openConsole(t);
  await page.open(HIDDEN);
  await typed(page);
  const write = await refuseChatDuring(page, "/api/hidden-rooms", () => page.get("hidden-room-form").fire("submit"));
  page.server.planned = {};
  page.server.down = true;
  await page.update();
  page.server.down = false;
  await page.update();
  assert.equal(page.get("hidden-room-dialog").open, true);
  write.answer({state: "ready", room_id: FOUND});
  await settle();
  assert.match(page.get("hidden-room-status").textContent, /could not confirm the result. Create it again/);
  assert.notEqual(page.state.room, FOUND);
});

test("a refused room read still discards the answer of another read under way", async (t) => {
  const page = await openConsole(t);
  await page.open(HIDDEN, "visible-to");
  assert.match(page.get("visible-to-list").textContent, /dana/);
  const [list, chat] = [later(), later()];
  page.server.planned = {"/api/room-visible-to": list.promise, "/api/room": chat.promise};
  void page.refresh();
  await settle();
  chat.answer({state: "board_ack_required"});
  await settle();
  list.answer({state: "ready", accounts: [{username: "zoe", source: "grant", fenced: false}]});
  await settle();
  assert.doesNotMatch(page.get("visible-to-list").textContent, /zoe/);
});
