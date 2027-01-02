// Regression for #1158: the Console keeps the keyboard focus on a card's
// second control ("Review blocked mentions") when the session list is rebuilt,
// and falls back to the card itself when that control is gone. The harness
// loads the real console.js module with its real imports against a minimal DOM.

import assert from "node:assert/strict";
import {test} from "node:test";
import {mkdtemp, readFile, writeFile} from "node:fs/promises";
import {tmpdir} from "node:os";
import {dirname, join} from "node:path";
import {fileURLToPath, pathToFileURL} from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const consoleDir = join(here, "../../../../../../client/shared/src/teamup_client/console");

const SELF = "93e57f02-b2d7-4145-a968-9f0b60319c71";

// A bounded stand-in for one DOM node. Focus follows the element, and removing
// the focused element from the page returns the focus to <body>, as a browser does.
function element(tag = "div", id = "", {linked = true} = {}) {
  const node = {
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
    appendChild(child) { this.children.push(child); return child; },
    prepend(...nodes) { this.children.unshift(...nodes); },
    insertBefore(child, reference) {
      const index = reference ? this.children.indexOf(reference) : -1;
      if (index < 0) this.children.push(child); else this.children.splice(index, 0, child);
      return child;
    },
    replaceChildren(...nodes) {
      const active = globalThis.document?.activeElement;
      const lost = active && active !== globalThis.document.body &&
        this.children.some((child) => typeof child === "object" && (child === active || child.contains(active)));
      this.children = [...nodes];
      if (lost) globalThis.document.activeElement = globalThis.document.body;
    },
    removeChild(child) { this.children = this.children.filter((item) => item !== child); },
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
    querySelectorAll(selector) {
      const match = /^([a-z]+)(?:\[data-([a-z-]+)\])?$/.exec(selector);
      if (!match) return [];
      const [, wantedTag, attribute] = match;
      const key = attribute?.replace(/-([a-z])/g, (_all, letter) => letter.toUpperCase());
      const found = [];
      const walk = (parent) => {
        for (const child of parent.children ?? []) {
          if (typeof child !== "object" || child === null) continue;
          if (child.tag === wantedTag && (attribute === undefined || child.dataset[key] !== undefined)) {
            found.push(child);
          }
          walk(child);
        }
      };
      walk(this);
      return found;
    },
    contains(target) {
      if (this === target) return true;
      return (this.children ?? []).some((child) =>
        typeof child === "object" && child !== null && child.contains(target));
    },
    getBoundingClientRect() { return {top: 0, left: 0, right: 0, bottom: 0, width: 0, height: 0}; },
    scrollIntoView() {},
    focus() { globalThis.document.activeElement = this; },
    blur() {
      if (globalThis.document.activeElement === this) globalThis.document.activeElement = globalThis.document.body;
    },
    reset() {},
    toggleAttribute(name, on) { if (on) this.setAttribute(name, ""); else this.removeAttribute(name); },
    animate() { return {finished: Promise.resolve(), cancel() {}}; },
    showModal() { this.open = true; },
    close() { this.open = false; },
    cloneNode() { return element(tag, id, {linked: false}); },
    setPointerCapture() {},
    getRootNode() { return null; },
    get firstElementChild() { return this.children.find((child) => typeof child === "object" && child !== null) ?? null; },
    get lastElementChild() {
      return [...this.children].reverse().find((child) => typeof child === "object" && child !== null) ?? null;
    },
    get selectedOptions() { return this.children.filter((child) => typeof child === "object" && child !== null); },
  };
  return node;
}

function descendants(node) {
  return (node.children ?? []).flatMap((child) => {
    if (typeof child !== "object" || child === null) return [];
    return [child, ...descendants(child)];
  });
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
  const body = element("body");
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
    body,
    activeElement: body,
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

const blocked = (id = "primary", label = "api") => ({
  id, label, harness: "codex", state: "ready", member_id: SELF,
  wake_delivery: {reason: "turn_uncertain", action: "Wake delivery is blocked."},
});
const room = (id = "room-1", name = "Release", memberships = []) => ({
  id, name, visibility: "public", memberships,
});
const workspace = (sessions, rooms = []) => ({
  sessions, rooms, directory_available: false,
  capabilities: ["archive", "board", "focused_rooms", "retention", "retirement", "room_settings", "server_version", "tasks"],
});

// Load the real console.js with its real imports and a stubbed transport.
async function loadConsole(answers) {
  const source = await readFile(join(consoleDir, "console.js"), "utf8");
  const page = await readFile(join(consoleDir, "index.html"), "utf8");
  // The stub DOM has no parser, so reproduce the page's initial hidden state.
  for (const tag of page.matchAll(/<[a-zA-Z][^>]*>/g)) {
    const id = /\sid="([^"]+)"/.exec(tag[0]);
    if (id && /\shidden(\s|=|>)/.test(tag[0])) document.getElementById(id[1]).hidden = true;
  }
  const rewritten = source.replace(/from "\/([^"]+)"/g, (_match, name) =>
    `from "${pathToFileURL(join(consoleDir, name)).href}"`);
  const directory = await mkdtemp(join(tmpdir(), "teamup-console-harness-"));
  const file = join(directory, "console-harness.mjs");
  await writeFile(file, `${rewritten}\nexport const harness = {state, refresh, get};\n`);
  globalThis.fetch = async (url) => {
    const target = new URL(url);
    const reply = answers(target.pathname);
    const {status, answer} = reply?.httpStatus ? {status: reply.httpStatus, answer: reply.body} : {status: 200, answer: reply};
    return {
      ok: status < 400,
      status,
      headers: {get: () => "application/json"},
      json: async () => answer,
    };
  };
  const module = await import(pathToFileURL(file).href);
  return {...module.harness};
}

function answers(answersByPath) {
  return (path) => {
    if (path === "/api/workspace") return answersByPath.workspace();
    if (path === "/api/codex-owner-release") return {state: "ready", enabled: true};
    return {};
  };
}

function reviewButtons(harness) {
  return descendants(harness.get("sessions"))
    .filter((node) => node.tag === "button" && node.textContent === "Review blocked mentions");
}
function sessionCards(harness) {
  return harness.get("sessions").children
    .filter((node) => typeof node === "object" && node !== null && node.dataset.session !== undefined);
}

test("focus on a card's Review blocked mentions button returns to that control of the same card after a rebuild", async () => within((async () => {
  installDom();
  const answersByPath = {workspace: () => workspace([blocked()])};
  const harness = await loadConsole(answers(answersByPath));
  await harness.refresh();
  await flush();
  const [first] = reviewButtons(harness);
  assert.ok(first, "the blocked session shows its Review blocked mentions button");
  first.focus();
  assert.equal(document.activeElement, first);

  // A new room appears: the workspace changes and renderWorkspace rebuilds the list.
  answersByPath.workspace = () => workspace([blocked()], [room()]);
  await harness.refresh();
  await flush();

  const rows = harness.get("sessions").children;
  const focused = document.activeElement;
  const index = rows.indexOf(focused);
  assert.notEqual(index, -1, "the focus stays on a control inside the rebuilt session list");
  assert.equal(focused.textContent, "Review blocked mentions",
    "the focus returns to the same control rather than the card or the page");
  assert.notEqual(focused, first, "the rebuild replaced the button with a new one");
  assert.equal(rows[index - 1]?.dataset.session, "primary", "the control belongs to the same card");
})(), "focus returns to the Review blocked mentions button of the same card"));

test("the focus follows the control of the same card, not its old row position", async () => within((async () => {
  installDom();
  const answersByPath = {workspace: () => workspace([blocked("a", "alpha"), blocked("b", "beta")])};
  const harness = await loadConsole(answers(answersByPath));
  await harness.refresh();
  await flush();
  const reviews = reviewButtons(harness);
  assert.equal(reviews.length, 2, "both blocked sessions show their review button");
  const beta = reviews[1];
  beta.focus();

  // Joining a room promotes beta to the top: the rebuilt list changes order.
  answersByPath.workspace = () => workspace(
    [blocked("a", "alpha"), blocked("b", "beta")],
    [room("room-1", "Release", [{session: "b", membership_id: "m-1", current: 1, acknowledged: 1}])],
  );
  await harness.refresh();
  await flush();

  const rows = harness.get("sessions").children;
  const focused = document.activeElement;
  const index = rows.indexOf(focused);
  assert.equal(focused.textContent, "Review blocked mentions");
  assert.equal(rows[index - 1]?.dataset.session, "b", "the focus stays on beta's control after it moved");
  assert.deepEqual(sessionCards(harness).map((card) => card.dataset.session), ["b", "a"], "beta moved first");
})(), "focus follows the same card's control when the order changes"));

test("when the focused control is gone the focus returns to the same card", async () => within((async () => {
  installDom();
  const answersByPath = {workspace: () => workspace([blocked()])};
  const harness = await loadConsole(answers(answersByPath));
  await harness.refresh();
  await flush();
  const [first] = reviewButtons(harness);
  assert.ok(first, "the blocked session shows its Review blocked mentions button");
  first.focus();

  // The wake is no longer blocked for this session: the control disappears.
  answersByPath.workspace = () => workspace([{...blocked(), wake_delivery: undefined}], [room()]);
  await harness.refresh();
  await flush();

  assert.equal(reviewButtons(harness).length, 0, "no review button remains");
  const focused = document.activeElement;
  assert.equal(focused.dataset?.session, "primary", "the focus returns to the card itself");
  assert.ok(harness.get("sessions").children.includes(focused), "the focused card is the rendered one");
})(), "the focus falls back to the card when its control is gone"));

test("focus on a session card still returns to that card after a rebuild", async () => within((async () => {
  installDom();
  const answersByPath = {workspace: () => workspace([blocked()])};
  const harness = await loadConsole(answers(answersByPath));
  await harness.refresh();
  await flush();
  const [card] = sessionCards(harness);
  assert.ok(card);
  card.focus();

  answersByPath.workspace = () => workspace([blocked()], [room()]);
  await harness.refresh();
  await flush();

  const focused = document.activeElement;
  assert.equal(focused.dataset?.session, "primary", "the same session card keeps the focus");
  assert.ok(harness.get("sessions").children.includes(focused), "the focused card is the rendered one");
})(), "focus on a session card returns to the card after a rebuild"));
