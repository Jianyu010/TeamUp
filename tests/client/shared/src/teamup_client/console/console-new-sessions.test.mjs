// What the page does with new chats and with Remove (docs/modules/joining.md, "Seeing who joined, and removing a
// chat", cases R5 and R6): the real console.js with its real imports, a small DOM and a Client of stubbed answers.
//
// The names that the page has to use: the number stands in #new-sessions beside Workspace in the menu, or in the
// menu entry itself. The question is #remove-dialog with #remove-title and #remove-description, answered with
// #confirm-removal or #cancel-removal. What came of it is said in #session-action-status.
import assert from "node:assert/strict";
import {mkdtemp, readFile, rm, writeFile} from "node:fs/promises";
import {tmpdir} from "node:os";
import {join} from "node:path";
import {test} from "node:test";
import {fileURLToPath, pathToFileURL} from "node:url";

const consoleDir = fileURLToPath(
  new URL("../../../../../../client/shared/src/teamup_client/console/", import.meta.url));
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

const old = (id, label) => ({id, label, name: label, harness: "codex", state: "ready", member_id: "m-" + id,
  joined_by_itself: false, joined_at: null, folder: null, member_name: label, member_description: "Helps.", new: false});
const fresh = (id, label, more = {}) => ({...old(id, label), joined_by_itself: true, joined_at: "2027-01-01T20:15:00+00:00",
  folder: "/work/" + id, new: true, ...more});
const unregistered = (id) => fresh(id, "Chat " + id, {name: undefined, state: "not_registered", member_id: null,
  member_name: null, member_description: null});

// The Client keeps what was seen and what was removed, as the contract says.
async function openConsole(t, sessions, {hidden = false} = {}) {
  // What the page starts with hidden decides what it does, for example in a hidden window.
  const tags = (await readFile(join(consoleDir, "index.html"), "utf8")).match(/<[a-z][^>]*>/g);
  const ids = new Map(tags.flatMap((tag) => {
    const id = / id="([^"]+)"/.exec(tag)?.[1];
    return id && / hidden(?=[\s>=])/.test(tag) ? [[id, Object.assign(new Element(), {hidden: true})]] : [];
  }));
  assert.ok(ids.has("client-startup"), "index.html was not read");
  const get = (id) => ids.get(id) ?? ids.set(id, new Element()).get(id);
  const saved = Object.fromEntries(["setTimeout", "clearTimeout", "setInterval", "clearInterval", "fetch"].map((name) => [name, globalThis[name]]));
  const idle = {addEventListener() {}, removeEventListener() {}};
  const location = {protocol: "http:", href: "http://127.0.0.1:9/#k", hash: "#k", pathname: "/", host: "127.0.0.1:9", search: ""};
  class Observer { observe() {} unobserve() {} disconnect() {} }
  const page = new Element();
  const fakes = {
    document: Object.assign(page, {
      getElementById: get, createElement: (tag) => new Element(tag), createElementNS: (_space, tag) => new Element(tag),
      documentElement: new Element(), body: new Element(), activeElement: null, hidden,
      visibilityState: hidden ? "hidden" : "visible", hasFocus: () => !page.hidden, execCommand: () => true,
    }),
    location, window: {...idle, location, confirm: () => true, innerWidth: 1280, innerHeight: 800},
    sessionStorage: {getItem: () => null, setItem() {}, removeItem() {}}, history: {replaceState() {}},
    matchMedia: () => ({...idle, matches: true}), requestAnimationFrame: () => 0, cancelAnimationFrame() {},
    MutationObserver: Observer, ResizeObserver: Observer, CSS: {escape: String, supports: () => false},
    Option: function Option(label, value) { return Object.assign(new Element("option"), {textContent: label ?? "", value: value ?? ""}); },
    // Nothing runs in the background: the test drives every change.
    setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0, clearInterval() {},
  };
  Object.assign(globalThis, fakes);
  const client = {sessions, seen: [], removals: [], answer: null};
  globalThis.fetch = async (url, options) => {
    const {pathname, searchParams} = new URL(url);
    let status = 200, answer = {state: "unavailable"};
    if (pathname === "/api/login") answer = {state: "ready"};
    if (pathname === "/api/workspace") {
      answer = {sessions: client.sessions, rooms: [], retired_sessions: [], directory_available: true,
        capabilities: ["retirement", "server_version", "tasks"]};
    }
    if (pathname === "/api/sessions/seen" && options?.method === "POST") {
      const shown = JSON.parse(options.body).sessions;
      client.seen.push(shown.toSorted());
      client.sessions = client.sessions.map((row) => shown.includes(row.id) ? {...row, new: false} : row);
      answer = {state: "ready"};
    }
    if (pathname === "/api/sessions/remove" && options?.method === "POST") {
      client.removals.push([Object.fromEntries(searchParams), options.body ?? ""]);
      ({status = 200, ...answer} = client.answer ?? {state: "rejected", server_release: "pending"});
      if (status === 200) client.sessions = client.sessions.filter(({id}) => id !== searchParams.get("session"));
    }
    answer = structuredClone(answer);
    return {ok: status === 200, status, headers: {get: () => "application/json"}, json: async () => answer};
  };
  const directory = await mkdtemp(join(tmpdir(), "teamup-new-sessions-"));
  t.after(async () => {
    for (const name of Object.keys(fakes)) delete globalThis[name];
    Object.assign(globalThis, saved);
    await rm(directory, {recursive: true, force: true});
  });
  const source = (await readFile(join(consoleDir, "console.js"), "utf8"))
    .replace(/from "\/([^"]+)"/g, (_match, name) => `from "${pathToFileURL(join(consoleDir, name)).href}"`);
  const file = join(directory, "console.mjs");
  await writeFile(file, source + "\nexport const page = {state, refresh, show};\n");
  const {page: {state, refresh, show}} = await import(pathToFileURL(file).href);
  const update = async () => { await refresh(); await settle(); };
  await update();

  const inside = (element) => [element, ...(element.children ?? []).flatMap(inside)];
  // Each card with what follows it up to the next card.
  const rows = () => {
    const found = new Map();
    let current;
    for (const child of get("sessions").children) {
      const card = inside(child).find(({dataset}) => dataset?.session && !/^Remove/.test(child.textContent));
      if (card && !found.has(card.dataset.session)) found.set(current = card.dataset.session, []);
      found.get(current)?.push(child);
    }
    return found;
  };
  const text = (id) => (rows().get(id) ?? []).map((part) => part.textContent).join(" ");
  return {
    client, get, state, update, text,
    async go(name) { show(name); await settle(); },
    async look(visible) {
      page.hidden = !visible;
      page.visibilityState = visible ? "visible" : "hidden";
      await page.fire("visibilitychange");
    },
    order: () => [...rows().keys()],
    marked: () => [...rows().keys()].filter((id) => /\bNew\b/.test(text(id))),
    number() {
      const own = get("new-sessions");
      const digits = /\d+/.exec(get("workspace-nav").textContent + " " + (own.hidden ? "" : own.textContent));
      return digits ? Number(digits[0]) : 0;
    },
    async pressRemove(id) {
      const button = (rows().get(id) ?? []).flatMap(inside).find((item) => item.tag === "button" && /^Remove/.test(item.textContent));
      assert.ok(button, "the row has no Remove");
      await button.fire("click");
      assert.equal(get("remove-dialog").open, true, "Remove asked nothing");
      return get("remove-title").textContent + " " + get("remove-description").textContent;
    },
  };
}

test("R5: two new chats are on top, and the number is beside Workspace until the list is opened", async (t) => {
  const c = await openConsole(t, [old("a", "Alpha"), old("b", "Beta")]);
  assert.equal(c.number(), 0);
  await c.go("team");
  c.client.sessions.push(fresh("y", "Yankee"), fresh("z", "Zulu"));
  await c.update();
  assert.equal(c.number(), 2);
  assert.deepEqual(c.client.seen.flat(), [], "nobody has looked yet");

  await c.go("workspace");
  await c.update();
  assert.deepEqual(c.order().slice(0, 2).toSorted(), ["y", "z"]);
  assert.deepEqual(c.marked().toSorted(), ["y", "z"]);
  assert.deepEqual(c.client.seen, [["y", "z"]]);
  assert.equal(c.number(), 0);

  await c.update();  // A refresh isn't a new opening, and the marks can still be read.
  assert.deepEqual(c.marked().toSorted(), ["y", "z"]);
  assert.equal(c.client.seen.length, 1);
  await c.go("team");
  await c.go("workspace");
  await c.update();
  assert.deepEqual(c.marked(), []);
  assert.deepEqual(c.order(), ["a", "b", "y", "z"]);
});

test("the first page after the start is an opening too", async (t) => {
  const c = await openConsole(t, [old("a", "Alpha"), fresh("z", "Zulu")]);
  await c.update();
  assert.deepEqual(c.client.seen, [["z"]]);
  assert.deepEqual([c.number(), c.order()[0], c.marked()], [0, "z", ["z"]]);
});

test("a chat that joins while the list is open is new until the next opening", async (t) => {
  const c = await openConsole(t, [old("a", "Alpha"), fresh("y", "Yankee")]);
  await c.update();
  c.client.sessions.push(fresh("z", "Zulu"));
  await c.update();
  await c.update();
  assert.deepEqual(c.client.seen, [["y"]], "the page marked a chat that joined after the opening");
  assert.equal(c.number(), 1);
  assert.equal(c.order()[0] === "z" || c.order()[1] === "z", true, "it isn't on top");
  assert.ok(c.marked().includes("z"));
  await c.go("team");
  assert.equal(c.number(), 1);
  await c.go("workspace");
  await c.update();
  assert.deepEqual(c.client.seen, [["y"], ["z"]]);
  assert.equal(c.number(), 0);
});

test("a hidden window marks nothing until it is visible", async (t) => {
  const c = await openConsole(t, [fresh("z", "Zulu")], {hidden: true});
  await c.update();
  assert.deepEqual(c.client.seen, []);
  assert.equal(c.number(), 1);
  await c.look(true);
  await c.update();
  assert.deepEqual(c.client.seen, [["z"]]);
  assert.equal(c.number(), 0);
  assert.deepEqual(c.marked(), ["z"]);
});

test("only the rows that the page showed are marked as seen", async (t) => {
  const c = await openConsole(t, [old("a", "Alpha")]);
  await c.go("team");
  c.client.sessions.push(fresh("y", "Yankee"), fresh("z", "Zulu"));
  c.state.sessionView.query = "Yankee";  // What the person typed into the search field before.
  await c.update();
  await c.go("workspace");
  await c.update();
  assert.deepEqual(c.client.seen, [["y"]]);
  assert.equal(c.number(), 1);
});

test("the row says how the chat joined, and a chat without a member is shown too", async (t) => {
  const c = await openConsole(t, [old("a", "Alpha"), fresh("y", "Yankee", {member_description: "Writes the notes."}),
    fresh("x", "Xray", {folder: null}), unregistered("z"), {...unregistered("w"), joined_by_itself: false, joined_at: null, folder: null, new: false}]);
  for (const part of [/by itself/i, /\d{1,2}[:.]\d{2}/, /codex/i, /Yankee/, /Writes the notes\./, /\/work\/y/]) assert.match(c.text("y"), part);
  assert.match(c.text("x"), /not known/i);
  assert.match(c.text("z"), /by itself/i);
  assert.deepEqual(c.marked().toSorted(), ["x", "y", "z"]);
  assert.doesNotMatch(c.text("a"), /by itself|not known/i);
  assert.equal(c.order().includes("w"), false, "a chat that is neither new nor registered belongs under All sessions");
});

test("R6: Remove asks one question that names the chat, and then the chat is out", async (t) => {
  for (const [id, name, chat] of [["z", "Zulu", fresh("z", "Zulu")], ["a", "Alpha", old("a", "Alpha")], ["u", "Chat u", unregistered("u")]]) {
    const c = await openConsole(t, [chat, old("b", "Beta")]);
    assert.match(await c.pressRemove(id), new RegExp(name));
    await c.get("cancel-removal").fire("click");
    assert.equal(c.get("remove-dialog").open, false);
    assert.deepEqual(c.client.removals, [], "Cancel removed it");

    await c.pressRemove(id);
    await c.get("confirm-removal").fire("click");
    assert.deepEqual(c.client.removals, [[{session: id}, ""]]);
    assert.equal(c.get("remove-dialog").open, false);
    assert.equal(c.order().includes(id), false, "the row is still there");
    // The release of its member was still open. That is no failure.
    const said = c.get("session-action-status").textContent;
    assert.match(said, new RegExp(name + ".*removed", "i"));
    assert.doesNotMatch(said, /could not|try again|error|fail/i);
  }
});

test("a failed Remove is said, and the row stays", async (t) => {
  const c = await openConsole(t, [fresh("z", "Zulu")]);
  c.client.answer = {status: 503, state: "unavailable"};
  await c.pressRemove("z");
  await c.get("confirm-removal").fire("click");
  assert.match(c.get("session-action-status").textContent, /could not|try again/i);
  assert.deepEqual(c.order(), ["z"]);
  c.client.answer = null;
  await c.pressRemove("z");  // It can be tried again.
  await c.get("confirm-removal").fire("click");
  assert.deepEqual(c.order(), []);
});
