import assert from "node:assert/strict";
import {test} from "node:test";
import {mkdtemp, readFile, writeFile} from "node:fs/promises";
import {tmpdir} from "node:os";
import {dirname, join} from "node:path";
import {fileURLToPath, pathToFileURL} from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const consoleDir = join(here, "../../../../../../client/shared/src/teamup_client/console");

function element(tag = "div", id = "", {linked = true} = {}) {
  return {
    tag, id, dataset: {}, style: {}, attributes: {}, listeners: {}, children: [],
    hidden: false, disabled: false, open: false, inert: false, value: "", textContent: "",
    title: "", scrollTop: 0, offsetWidth: 0, offsetHeight: 0, clientWidth: 0, clientHeight: 0,
    parentElement: linked ? element("div", "", {linked: false}) : null,
    nextElementSibling: linked ? element("div", "", {linked: false}) : null,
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
    replaceChildren(...nodes) { this.children = [...nodes]; },
    removeChild(node) { this.children = this.children.filter((child) => child !== node); },
    remove() {},
    addEventListener(type, handler) { (this.listeners[type] ??= []).push(handler); },
    removeEventListener() {},
    dispatchEvent() { return true; },
    // <select> choices expose the selected option to the members panel.
    get selectedOptions() {
      return this.children.filter((child) => child.tag === "option" && child.value === this.value);
    },
    fire(type, event = {}) {
      for (const handler of this.listeners[type] ?? []) {
        handler({target: this, currentTarget: this, preventDefault() {}, stopPropagation() {}, ...event});
      }
    },
    closest(selector) { return selector === "section" ? this.parentElement : null; },
    matches() { return false; },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    getBoundingClientRect() { return {top: 0, left: 0, right: 0, bottom: 0, width: 0, height: 0}; },
    scrollIntoView() {},
    focus() {},
    // <dialog> elements are closed when the signed-out page opens.
    close() {},
    showModal() { this.open = true; },
  };
}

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
    protocol: "http:", href: "http://127.0.0.1:9/#k", hash: "#k", pathname: "/",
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

const realSetTimeout = globalThis.setTimeout;
const flush = () => new Promise((resolve) => realSetTimeout(resolve, 0));

const SIGNED_OUT = {state: "sign_in_required", reason: "session_revoked", restore: "client_login"};
const WORKSPACE = {
  sessions: [{id: "primary", label: "api", harness: "codex", state: "ready"}],
  rooms: [], directory_available: false, capabilities: [],
};

// Load the real console.js with its real imports and a stubbed transport.
async function loadConsole(answers) {
  const source = await readFile(join(consoleDir, "console.js"), "utf8");
  const page = await readFile(join(consoleDir, "index.html"), "utf8");
  // The stub DOM has no parser, so reproduce the page's initial hidden state
  // (the sign-in section and the restore steps both ship hidden).
  for (const tag of page.matchAll(/<[a-zA-Z][^>]*>/g)) {
    const id = /\sid="([^"]+)"/.exec(tag[0]);
    if (id && /\shidden(\s|=|>)/.test(tag[0])) document.getElementById(id[1]).hidden = true;
  }
  const rewritten = source.replace(/from "\/([^"]+)"/g, (_match, name) =>
    `from "${pathToFileURL(join(consoleDir, name)).href}"`);
  const directory = await mkdtemp(join(tmpdir(), "teamup-restore-harness-"));
  const file = join(directory, "console-harness.mjs");
  await writeFile(file, `${rewritten}\nexport const harness = {get, refresh};\n`);
  globalThis.fetch = async (url) => {
    const target = new URL(url);
    const reply = answers(target.pathname);
    const {status, answer} = reply?.status ? reply : {status: 200, answer: reply};
    return {
      ok: status < 400, status,
      headers: {get: () => "application/json"},
      json: async () => answer,
    };
  };
  const module = await import(pathToFileURL(file).href);
  return module.harness;
}

test("a revoked headless Console shows the two restore steps instead of the form", async () => {
  installDom();
  const harness = await loadConsole((path) => {
    if (path === "/api/login") return SIGNED_OUT;
    if (path === "/api/workspace") return {status: 409, answer: SIGNED_OUT};
    return {state: "unavailable"};
  });
  await harness.refresh();
  await flush();
  assert.equal(harness.get("restore-steps").hidden, false, "the restore steps are shown");
  assert.equal(harness.get("sign-in-form").hidden, true, "the sign-in form is hidden");
  assert.equal(harness.get("sign-out-dialog").open, true, "the revocation dialog is shown");
});

test("an ordinary signed-out Console keeps the sign-in form", async () => {
  installDom();
  const signedOut = {state: "sign_in_required", reason: "session_revoked"};
  const harness = await loadConsole((path) => {
    if (path === "/api/login") return signedOut;
    if (path === "/api/workspace") return {status: 409, answer: signedOut};
    return {state: "unavailable"};
  });
  await harness.refresh();
  await flush();
  assert.equal(harness.get("sign-in-form").hidden, false, "the sign-in form is kept");
  assert.equal(harness.get("restore-steps").hidden, true, "the restore steps stay hidden");
});
