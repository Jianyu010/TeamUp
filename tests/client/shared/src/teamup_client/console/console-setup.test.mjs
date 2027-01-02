// First-run connection screen (#571).
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {createRequire} from "node:module";
import {test} from "node:test";
import {fileURLToPath} from "node:url";
import vm from "node:vm";

const consoleDirectory = new URL("../../../../../../client/shared/src/teamup_client/console/", import.meta.url);
const {startSetup} = await import(new URL("console-settings.mjs", consoleDirectory));

const PROVIDERS = [
  {id: "ssh", mode: "native", label: "SSH tunnel", help: "Use a known host or OpenSSH alias.", fields: [
    {id: "host", label: "SSH host or alias", placeholder: "team-server"},
    {id: "user", label: "Username", optional: true},
    {id: "ssh_port", label: "SSH port", type: "number", optional: true},
    {id: "remote_port", label: "TeamUp server port", type: "number", value: "8765"},
    {id: "identity_file", label: "Private key path", type: "file", optional: true},
  ]},
  {id: "https", mode: "native", label: "HTTPS", help: "Use an HTTPS origin.", fields: [
    {id: "url", label: "Server URL", placeholder: "https://team.example.com:8765"},
    {id: "ca_file", label: "Custom CA certificate path", type: "file", optional: true},
    // No shipped form has one; the screen must not render it if one appears.
    {id: "credential", label: "Token", type: "password", optional: true},
  ]},
  {id: "http", mode: "native", label: "Local HTTP", help: "Loopback addresses only.", fields: [
    {id: "url", label: "Server URL", value: "http://127.0.0.1:8765"},
  ]},
];
const ORIGINAL = {id: "default", name: "Original TeamUp profile", mode: "native"};
const WORK = {id: "work", name: "Work", provider: "ssh", mode: "native", remembered: false,
  fields: {host: "office", identity_file: "/Users/me/.ssh/id_work"}};
const LAB = {id: "lab", name: "Lab", provider: "https", mode: "native", remembered: false,
  fields: {url: "https://lab.example", ca_file: "/Users/me/lab-ca.pem"}};
const CHAT = {id: "chat", name: "Old chat", provider: "slack", mode: "chat", fields: {room: "C1"}, remembered: true};

let focused;
// A control inside a disabled fieldset cannot take focus.
let focusBlocked = () => false;
function element(tag, text) {
  const el = {
    tag, className: "", textContent: text ?? "", children: [], dataset: {}, hidden: false,
    type: "", disabled: false, attributes: {}, listeners: {}, value: "", name: "",
    setAttribute(name, value) { this.attributes[name] = String(value); },
    removeAttribute(name) { delete this.attributes[name]; },
    append(...nodes) { this.children.push(...nodes); },
    replaceChildren(...nodes) { this.children = [...nodes]; },
    addEventListener(type, handler) { (this.listeners[type] ??= []).push(handler); },
    fire(type, event) { for (const handler of this.listeners[type] ?? []) handler(event); },
    scrolls: 0,
    scrollIntoView() { this.scrolls++; },
    focus() { if (!focusBlocked(this)) focused = this; },
    contains(node) { return node === this || this.children.some(child => child.contains(node)); },
    querySelector(selector) {
      for (const child of this.children) {
        if (child.tag === selector) return child;
        const found = child.querySelector(selector);
        if (found) return found;
      }
      return null;
    },
    all(selector, found = []) {
      for (const child of this.children) {
        if (child.tag === selector) found.push(child);
        child.all(selector, found);
      }
      return found;
    },
    get text() { return [this.textContent, ...this.children.map(child => child.text)].join(" "); },
  };
  for (const prop of ["onclick", "onsubmit"]) {
    Object.defineProperty(el, prop, {set(fn) { el.listeners[prop.slice(2)] = [fn]; }});
  }
  return el;
}

function screen(answer, onConnected = async () => {}) {
  const nodes = new Map();
  for (const [id, tag] of Object.entries({
    "connection-setup": "section", "connection-setup-form": "form", "setup-controls": "fieldset",
    "setup-types": "fieldset", "setup-inputs": "div", "setup-status": "p", "setup-help": "p",
    "setup-retry": "button", "setup-saved": "fieldset", "setup-saved-list": "ul",
    "setup-test": "button", "setup-connect": "button",
  })) nodes.set(id, element(tag));
  const node = id => nodes.get(id);
  // The same nesting as index.html.
  node("connection-setup").append(node("connection-setup-form"));
  node("connection-setup-form").append(node("setup-saved"), node("setup-controls"), node("setup-retry"), node("setup-status"));
  node("setup-saved").append(node("setup-saved-list"));
  node("setup-controls").append(node("setup-types"), node("setup-help"), node("setup-inputs"), node("setup-test"), node("setup-connect"));
  node("connection-setup").hidden = node("setup-saved").hidden = true;
  node("setup-controls").hidden = node("setup-retry").hidden = true;
  node("connection-setup-form").reportValidity = () => true;
  const requests = [];
  let connected = 0;
  focused = undefined;
  focusBlocked = el => node("setup-controls").disabled && node("setup-controls").contains(el);
  globalThis.document = {getElementById: id => nodes.get(id), createElement: tag => element(tag),
    get activeElement() { return focused; }};
  globalThis.fetch = async (path, options) => {
    const body = JSON.parse(options.body);
    requests.push({path, body});
    const result = await answer(body, requests.length);
    return Response.json(result.body ?? result, {status: result.status ?? 200});
  };
  const setup = startSetup({onConnected: async () => { connected++; await onConnected(setup); }});
  const settle = async () => { for (let i = 0; i < 6; i++) await new Promise(resolve => setTimeout(resolve, 0)); };
  const choices = () => node("setup-types").all("label").map(label => ({
    radio: label.querySelector("input"), name: label.querySelector("span").textContent,
  }));
  const fields = () => node("setup-inputs").all("label").map(label => ({
    label: label.textContent, box: label.querySelector("input"),
  }));
  const pick = async id => {
    const {radio} = choices().find(choice => choice.radio.value === id);
    radio.fire("change");
    await settle();
  };
  const fill = values => {
    for (const [name, value] of Object.entries(values)) fields().find(field => field.box.name === name).box.value = value;
  };
  const connect = async () => {
    node("connection-setup-form").fire("submit", {preventDefault() {}});
    await settle();
  };
  const testConnection = async () => { node("setup-test").fire("click"); await settle(); };
  return {node, requests, setup, settle, choices, fields, pick, fill, connect, testConnection,
    get connected() { return connected; }};
}

const list = (overrides = {}) => ({providers: PROVIDERS, profiles: [ORIGINAL], active: "default",
  actions: ["browse"], ...overrides});

test("a clean profile is offered HTTPS, SSH and Local with each provider's own fields", async () => {
  const fx = screen(() => list());
  fx.setup.show();
  await fx.settle();
  assert.equal(fx.node("connection-setup").hidden, false);
  assert.equal(fx.node("setup-controls").hidden, false);
  assert.deepEqual(fx.choices().map(choice => [choice.radio.value, choice.name, choice.radio.type]),
    [["https", "HTTPS", "radio"], ["ssh", "SSH", "radio"], ["http", "Local", "radio"]]);
  assert.deepEqual(fx.choices().map(choice => choice.radio.checked), [true, false, false]);
  // The first choice has keyboard focus when the screen opens.
  assert.equal(focused, fx.choices()[0].radio);
  assert.equal(fx.node("setup-types").children[0].tag, "legend");
  // HTTPS: an origin and an optional private CA. No connection name on first run.
  assert.deepEqual(fx.fields().map(field => [field.box.name, field.label, field.box.required]), [
    ["url", "Server URL", true], ["ca_file", "Custom CA certificate path (optional)", false]]);
  await fx.pick("ssh");
  assert.deepEqual(fx.fields().map(field => [field.box.name, field.box.required, field.box.value]), [
    ["host", true, ""], ["user", false, ""], ["ssh_port", false, ""],
    ["remote_port", true, "8765"], ["identity_file", false, ""]]);
  await fx.pick("http");
  assert.deepEqual(fx.fields().map(field => [field.box.name, field.box.value]), [["url", "http://127.0.0.1:8765"]]);
  // No saved connection is offered, and nothing was tested or saved yet.
  assert.equal(fx.node("setup-saved").hidden, true);
  assert.deepEqual(fx.requests.map(request => request.body.op), ["list"]);
});

test("the screen never asks for a password and sends nothing to sign-in", async () => {
  const fx = screen(body => body.op === "list" ? list() : {state: "ready"});
  fx.setup.show();
  await fx.settle();
  for (const id of ["https", "ssh", "http"]) {
    await fx.pick(id);
    for (const box of fx.node("connection-setup").all("input")) {
      assert.notEqual(box.type, "password");
      assert.ok(!["credential", "password", "username"].includes(box.name), box.name);
    }
  }
  await fx.pick("https");
  fx.fill({url: " https://team.example ", ca_file: ""});
  await fx.testConnection();
  assert.equal(fx.node("setup-status").textContent, "Connection verified. Choose Connect to continue.");
  assert.equal(fx.connected, 0);
  await fx.connect();
  assert.deepEqual(fx.requests.map(request => request.path), ["/api/settings", "/api/settings", "/api/settings"]);
  // Test names the original entry, as Connect does, and saves nothing; Connect publishes the original profile.
  assert.deepEqual(fx.requests[1].body,
    {op: "test", id: "default", provider: "https", fields: {url: "https://team.example", ca_file: ""}});
  assert.deepEqual(fx.requests[2].body,
    {op: "save", id: "default", provider: "https", fields: {url: "https://team.example", ca_file: ""}});
  assert.equal(fx.connected, 1);
  assert.equal(fx.node("setup-status").textContent, "Connected. Opening sign-in…");
});

test("a computer that can run its own Server offers it, without a field to fill in", async () => {
  const personal = {id: "personal", mode: "native", label: "On this computer", help: "A private Server.", fields: []};
  let answer = {error: "personal_server_unproven"};
  const fx = screen(body => body.op === "list" ? list({providers: [...PROVIDERS, personal]}) : answer);
  fx.setup.show();
  await fx.settle();
  assert.deepEqual(fx.choices().map(choice => choice.name), ["HTTPS", "SSH", "Local", "On this computer"]);
  // It is a choice of the person, never the one that is preselected.
  assert.deepEqual(fx.choices().map(choice => choice.radio.checked), [true, false, false, false]);
  await fx.pick("personal");
  assert.deepEqual(fx.fields(), []);
  await fx.connect();
  assert.match(fx.node("setup-status").textContent, /^Another program answered .* sent it nothing/);
  assert.equal(fx.connected, 0);
  answer = {state: "ready"};
  await fx.connect();
  assert.deepEqual(fx.requests.at(-1).body, {op: "save", id: "default", provider: "personal", fields: {}});
  assert.equal(fx.connected, 1);
  assert.equal(fx.node("setup-status").textContent, "Your Server is ready. Opening TeamUp…");
});

test("a failed check is reported in plain words and can be retried", async () => {
  let reachable = false;
  const fx = screen(body => body.op === "list" ? list()
    : reachable ? {state: "ready"} : {error: "server_unavailable"});
  fx.setup.show();
  await fx.settle();
  await fx.pick("http");
  focused = undefined;
  await fx.connect();
  const status = fx.node("setup-status");
  assert.equal(status.textContent, "This address did not give a usable TeamUp answer. Check the address and that the Server is running.");
  assert.equal(status.dataset.error, "true");
  assert.equal(status.scrolls, 1);
  assert.equal(fx.connected, 0);
  // The controls work again. With focus nowhere on the screen, it goes to the button that was used.
  assert.equal(fx.node("setup-controls").disabled, false);
  assert.equal(focused, fx.node("setup-connect"));
  assert.equal(fx.node("connection-setup").attributes["aria-busy"], undefined);
  // Focus returns to the field the person was in when they pressed Enter.
  const url = fx.fields()[0].box;
  url.focus();
  await fx.connect();
  assert.equal(focused, url);
  await fx.pick("ssh");
  fx.fill({host: "office"});
  await fx.connect();
  assert.match(status.textContent, /^SSH connected, but that port did not give a usable TeamUp answer\./);
  await fx.pick("https");
  fx.fill({url: "https://team.example"});
  await fx.connect();
  assert.equal(status.textContent, "This address did not give a usable TeamUp answer. Check the address and port with your team operator.");
  await fx.pick("http");
  reachable = true;
  await fx.connect();
  assert.equal(fx.connected, 1);
  assert.equal(status.dataset.error, "false");
  for (const [code, text] of [
    ["profile_exists", /already exists/], ["client_running", /still running in the background.*Restart this computer/],
    ["profile_location_unusable", /cannot use the place where it keeps its profile/],
    ["update_required", /Update the TeamUp Client runtime/],
    ["host_verification_failed", /host key/], ["file_unavailable", /missing or inaccessible/],
    ["some_new_code", /Could not complete the request/],
  ]) {
    const failing = screen(body => body.op === "list" ? list() : {error: code});
    failing.setup.show();
    await failing.settle();
    await failing.connect();
    assert.match(failing.node("setup-status").textContent, text);
    // A code is never shown raw.
    assert.ok(!failing.node("setup-status").textContent.includes(code));
    // Test connection reports the same refusal, and never says to choose Connect.
    await failing.testConnection();
    assert.match(failing.node("setup-status").textContent, text);
    assert.equal(failing.node("setup-status").dataset.error, "true");
  }
});

test("a path that is too long names the socket, the bytes and what to do", async () => {
  for (const [answer, text] of [
    [{socket: "client", over: 14}, /path of the Client's private socket would be 14 bytes too long/],
    [{socket: "server", over: 1}, /path of the SSH forward's private socket would be 1 byte too long/],
    [{socket: "<b>", over: "<b>"}, /private socket would be too long/],
    [{}, /private socket would be too long/],
  ]) {
    const fx = screen(body => body.op === "list" ? list() : {error: "profile_path_too_long", ...answer});
    fx.setup.show();
    await fx.settle();
    for (const act of [fx.connect, fx.testConnection]) {
      await act();
      const shown = fx.node("setup-status").textContent;
      assert.match(shown, text);
      assert.match(shown, /TEAMUP_DESKTOP_CONFIG.*separate list of connections.*shorter home folder/);
      assert.ok(!shown.includes("<b>") && !shown.includes("profile_path_too_long"));
    }
  }
});

test("a second click while a check runs sends nothing more", async () => {
  let release;
  const fx = screen(body => body.op === "list" ? list() : new Promise(resolve => { release = resolve; }));
  fx.setup.show();
  await fx.settle();
  fx.fill({url: "https://team.example"});
  await fx.connect();
  assert.equal(fx.node("setup-controls").disabled, true);
  assert.equal(fx.node("connection-setup").attributes["aria-busy"], "true");
  await fx.connect();
  await fx.testConnection();
  assert.equal(fx.requests.length, 2);
  release({state: "ready"});
  await fx.settle();
  assert.equal(fx.connected, 1);
});

test("with a deleted named profile the saved connections are offered by name only", async () => {
  const fx = screen(body => body.op === "list"
    ? list({profiles: [ORIGINAL, WORK, LAB, CHAT], active: "work"})
    : body.op === "select" ? {state: "switching"} : {state: "switching"});
  fx.setup.show();
  await fx.settle();
  const rows = fx.node("setup-saved-list").children;
  assert.equal(fx.node("setup-saved").hidden, false);
  // Keyboard focus starts on the first control in reading order.
  assert.equal(focused, rows[0].querySelector("button"));
  // The entry whose file is missing and the unsupported record are not offered.
  assert.deepEqual(rows.map(row => row.querySelector("span").textContent), ["Original TeamUp profile", "Lab"]);
  assert.deepEqual(rows.map(row => row.querySelector("button").attributes["aria-label"]),
    ["Connect to Original TeamUp profile", "Connect to Lab"]);
  // No saved field, such as a key or certificate path, reaches the screen.
  assert.ok(!/id_work|lab-ca|lab\.example|office/.test(fx.node("connection-setup").text));
  rows[1].querySelector("button").fire("click");
  await fx.settle();
  assert.deepEqual(fx.requests.at(-1).body, {op: "select", id: "lab"});
  assert.equal(fx.connected, 0);
  // A new connection here is a named one; the original profile is not published, and a test names no entry.
  fx.fill({name: "Work 2", url: "https://team.example"});
  await fx.testConnection();
  assert.deepEqual(fx.requests.at(-1).body,
    {op: "test", provider: "https", fields: {url: "https://team.example", ca_file: ""}});
  assert.deepEqual(fx.fields().map(field => field.box.name), ["name", "url", "ca_file"]);
  fx.fill({name: "Work 2", url: "https://team.example"});
  await fx.connect();
  assert.deepEqual(fx.requests.at(-1).body,
    {op: "save", name: "Work 2", provider: "https", fields: {url: "https://team.example", ca_file: ""}});
  assert.equal(fx.node("setup-status").textContent, "Connected. Opening sign-in…");
  assert.equal(fx.connected, 0);
});

test("with the original profile missing, named connections are offered and the original is not", async () => {
  const fx = screen(() => list({profiles: [ORIGINAL, WORK]}));
  fx.setup.show();
  await fx.settle();
  assert.deepEqual(fx.node("setup-saved-list").children.map(row => row.querySelector("span").textContent), ["Work"]);
  assert.deepEqual(fx.fields().map(field => field.box.name), ["url", "ca_file"]);
});

test("without a Client runtime the screen says so and can try again", async () => {
  let installed = false;
  const fx = screen(() => list({providers: installed ? PROVIDERS : []}));
  fx.setup.show();
  await fx.settle();
  assert.equal(fx.node("setup-controls").hidden, true);
  assert.equal(fx.node("setup-retry").hidden, false);
  assert.match(fx.node("setup-status").textContent, /Install or update the TeamUp Client runtime/);
  installed = true;
  fx.node("setup-retry").fire("click");
  await fx.settle();
  assert.equal(fx.node("setup-controls").hidden, false);
  assert.equal(fx.node("setup-retry").hidden, true);
  assert.equal(fx.choices().length, 3);

  const broken = screen(() => ({status: 503, body: {error: "unavailable"}}));
  broken.setup.show();
  await broken.settle();
  assert.equal(broken.node("setup-retry").hidden, false);
  assert.equal(broken.node("setup-status").dataset.error, "true");
});

test("after profile_exists, Try again reads the setup state and keeps what was typed (#831)", async () => {
  let found = false;
  const fx = screen(body => body.op === "list" ? list() : {error: "profile_exists"},
    async setup => { if (found) setup.hide(); });
  fx.setup.show();
  await fx.settle();
  const retry = fx.node("setup-retry"), status = fx.node("setup-status");
  // The button must already be there when the message is scrolled into view.
  status.scrollIntoView = () => assert.equal(retry.hidden, false);
  for (const submit of [fx.connect, fx.testConnection]) {
    fx.fill({url: "https://team.example"});
    assert.equal(retry.hidden, true);
    await submit();
    assert.equal(retry.hidden, false);
    assert.match(status.textContent, /already exists.*Choose Try again/);
    const [asked, read] = [fx.requests.length, fx.connected];
    // Still nothing there: the form and its values stay.
    retry.fire("click");
    await fx.settle();
    assert.equal(fx.connected, read + 1);
    assert.equal(fx.requests.length, asked);
    assert.equal(fx.fields()[0].box.value, "https://team.example");
    assert.equal(status.textContent, "");
    assert.equal(retry.hidden, true);
  }
  await fx.connect();
  const asked = fx.requests.length;
  found = true;
  retry.fire("click");
  await fx.settle();
  assert.equal(fx.node("connection-setup").hidden, true);
  assert.equal(fx.requests.length, asked);
});

// #831: refresh(), the setup rendering and the focus listener, run from the
// Console source with the real setup screen. `host` answers each request.
function consoleOn(host) {
  const source = readFileSync(new URL("console.js", consoleDirectory), "utf8");
  const cut = (from, to) => {
    const start = source.indexOf(from), end = source.indexOf(to, start);
    assert.ok(start > 0 && end > start, from);
    return source.slice(start, end);
  };
  const fx = screen(body => body.op === "list" ? list() : {error: "profile_exists"}, () => context.refresh());
  const polls = [], reads = [], nodes = new Map();
  for (const id of ["connection-setup", "setup-retry"]) nodes.set(id, fx.node(id));
  const node = id => nodes.get(id) ?? nodes.set(id, Object.assign(element("div"), {id})).get(id);
  const answer = (path, limit) => { reads.push(path === "/api/connection" ? `${path} ${limit}` : path); return host(path); };
  let focus, timer;
  const documentListeners = {};
  const body = element("body");
  const context = {
    URL, location: {href: "teamup://console/"}, AbortSignal: {timeout: limit => limit},
    fetch: async (url, {signal}) => answer(url.pathname, signal),
    clearTimeout() {}, changingConnection: false, clientStartup: node("client-startup"),
    document: {hidden: false, body, get activeElement() { return focused ?? body; },
      addEventListener(type, listener) { (documentListeners[type] ??= []).push(listener); }},
    listOpening: true, seenHere: new Set(), markedNew: new Set(), renderWorkspace() {},
    sessionPage: workspace => ({sessions: workspace.sessions ?? []}),
    desktop: true, connectionUnsupported: false, managedConnection: undefined, connectionMessages: {},
    signOutReason: "", state: {workspace: {}}, stage: {hidden: true}, signIn: {hidden: true},
    refreshInterval: 5000, readOnly: () => true, shouldRefreshOnFocus: startupHidden => !startupHidden,
    connectionSetup: fx.setup, setTimeout: (run, delay) => { polls.push(delay); timer = run; },
    read: async path => {
      const response = await answer(path);
      const {state, ...snapshot} = await response.json();
      if (response.ok) return snapshot;
      throw new Error(state === "client_startup_failed" ? state : "connection");
    },
    destination: {recheck() {}}, showAdminEntry() {}, showConnection() {}, setConnection() {},
    clearCachedViews() {}, show() {}, displayWorkspace() {}, applyWorkspace() {}, currentAuthority: null, lastAuthorizedAt: null, noGrantMaxViewAgeMs: 0,
    get: node, window: {addEventListener: (_type, listener) => { focus = listener; }},
  };
  context.clientStartup.hidden = true;
  vm.runInNewContext(cut('get("client-startup-retry").addEventListener', "const adminEntry =") +
    cut("async function connectionRequest(", "async function changeConnection(") +
    cut("async function refresh(", "let copyFeedback;") +
    cut("function openList()", "function renderNewCount()") +
    cut('window.addEventListener("focus"', 'window.addEventListener("blur"'), context);
  const step = async action => {
    reads.length = polls.length = 0;
    await action();
    await fx.settle();
    return [[...reads], [...polls]];
  };
  return {fx, node, step, context, tick: () => step(() => timer()),
    retry: () => step(() => node("client-startup-retry").fire("click")), focus: () => step(() => focus()),
    visible: () => step(() => { for (const listener of documentListeners.visibilitychange) listener(); }),
    refresh: () => step(() => context.refresh()), again: () => step(() => fx.node("setup-retry").fire("click"))};
}
const SETUP = () => Response.json({state: "setup_required", intent: "disconnected"});
const noAnswer = () => { throw new DOMException("too slow", "TimeoutError"); };

// What each host's own request handler answers when its launcher fails.
const requireHost = createRequire(import.meta.url);
const hosts = Object.entries({"macos": "macOS", "windows-wsl": "WSL"}).map(([folder, label]) => {
  const {createConsoleHandler} = requireHost(`../../../../../../client/${folder}/desktop/console-protocol.cjs`);
  const launch = async () => { throw new Error("the launcher failed"); };
  const directory = fileURLToPath(consoleDirectory);
  const handle = folder === "macos"
    ? createConsoleHandler(directory, launch, undefined, undefined, undefined, {status: endpoint => endpoint.setupStatus})
    : createConsoleHandler(directory, launch, undefined, {});
  return [label, path => handle(Object.assign(new Request("teamup://console" + path), {initiatorOrigin: "teamup://console"}))];
});

test("the setup screen reads on focus and is not polled", async () => {
  let host = SETUP;
  const page = consoleOn(path => host(path));
  assert.deepEqual(await page.refresh(), [["/api/connection 6500"], []]);
  assert.equal(page.fx.node("connection-setup").hidden, false);
  assert.deepEqual(await page.focus(), [["/api/connection 6500"], []]);
  // The profile is there now: the window goes on to the Workspace.
  host = path => path === "/api/connection" ? Response.json({state: "not_found"}, {status: 404})
    : Response.json({state: "unavailable"}, {status: 503});
  assert.deepEqual((await page.focus())[0], ["/api/connection 6500", "/api/workspace"]);
  assert.equal(page.fx.node("connection-setup").hidden, true);
  // Outside setup the focus rule is unchanged.
  assert.deepEqual(await page.focus(), [[], []]);
});

test("a window that becomes visible marks nothing as seen and reads nothing while the setup screen is shown", async () => {
  const page = consoleOn(SETUP);
  await page.refresh();
  assert.equal(page.fx.node("connection-setup").hidden, false);
  // Everything else would allow it: a new chat is in the list that the page still holds.
  Object.assign(page.context, {currentAuthority: "authorized", readOnly: () => false});
  Object.assign(page.context.state, {page: "workspace", workspace: {sessions: [{id: "chat-1", new: true}]}});
  assert.deepEqual(await page.visible(), [[], []]);
  assert.equal(page.context.seenHere.size + page.context.markedNew.size, 0);
  // The same page does mark it once the list can be seen.
  page.context.stage.hidden = false;
  assert.deepEqual(await page.visible(), [["/api/sessions/seen"], []]);
});

for (const [label, failed] of hosts) {
  test(`a profile whose Client cannot be started leaves the setup screen (${label})`, async () => {
    let host = SETUP;
    const page = consoleOn(path => host(path));
    await page.refresh();
    page.fx.fill({url: "https://team.example"});
    await page.fx.connect();
    assert.match(page.fx.node("setup-status").textContent, /Choose Try again/);
    page.fx.node("setup-retry").focus();
    host = failed;
    const startup = page.node("client-startup");
    assert.deepEqual(await page.again(), [["/api/connection 6500"], [5000]]);
    assert.equal(page.fx.node("connection-setup").hidden, true);
    assert.equal(startup.hidden, false);
    assert.equal(focused, page.node("client-startup-retry"));

    // The broken profile was removed: back to the form.
    host = SETUP;
    await page.refresh();
    assert.equal(startup.hidden, true);
    assert.equal(page.fx.node("connection-setup").hidden, false);
    assert.equal(page.fx.fields()[0].box.name, "url");
  });

  test(`a slow launch keeps the setup screen and says so (${label})`, async () => {
    const status = page => page.fx.node("setup-status").textContent;
    for (const [last, hidden, startupHidden] of [[SETUP, false, true], [failed, true, false], [noAnswer, true, false]]) {
      let host = SETUP;
      const page = consoleOn(path => host(path));
      await page.refresh();
      page.fx.fill({url: "https://team.example"});
      await page.fx.connect();
      let release;
      const held = new Promise(resolve => { release = resolve; });
      const answers = [noAnswer, async path => { await held; return last(path); }];
      host = path => answers.shift()(path);
      // One longer read joins the launch; nothing starts another.
      assert.deepEqual(await page.again(), [["/api/connection 6500", "/api/connection 60000"], []]);
      assert.match(status(page), /still checking/);
      assert.equal(page.fx.node("connection-setup").hidden, false);
      assert.equal(page.node("client-startup").hidden, true);
      release();
      await page.fx.settle();
      assert.equal(page.fx.node("connection-setup").hidden, hidden);
      assert.equal(page.node("client-startup").hidden, startupHidden);
      if (!hidden) {
        assert.equal(status(page), "");
        assert.equal(page.fx.fields()[0].box.value, "https://team.example");
      }
    }
  });
}

// The delays until the slow interval, following the timers alone.
async function delays(page, first) {
  const seen = [...first];
  while (seen.at(-1) !== 60000 && seen.length < 9) seen.push(...(await page.tick())[1]);
  return seen;
}
const FAILED = path => Response.json({state: path === "/api/workspace" ? "client_startup_failed" : "unavailable"}, {status: 503});
const READY = path => Response.json(path === "/api/workspace" ? {connection: "connecting"} : {state: "ready", intent: "connected"});
const quick = [5000, 5000, 5000, 60000];

test("a launch that succeeds later is picked up without a focus or a click", async () => {
  let attempts = 0;
  const page = consoleOn(path => {
    if (path === "/api/connection") attempts++;
    return (attempts < 5 ? FAILED : READY)(path);
  });
  const startup = page.node("client-startup");
  assert.deepEqual(await delays(page, (await page.refresh())[1]), quick);
  assert.equal(attempts, 4);
  assert.equal(startup.hidden, false);
  await page.tick();
  assert.equal(attempts, 5);
  assert.equal(startup.hidden, true);
});

test("a failed launch keeps being repeated slowly, and only while the window is visible", async () => {
  const page = consoleOn(FAILED);
  await delays(page, (await page.refresh())[1]);
  for (let i = 0; i < 3; i++) assert.deepEqual((await page.tick())[1], [60000]);
  page.context.document.hidden = true;
  for (let i = 0; i < 3; i++) assert.deepEqual(await page.tick(), [[], [60000]]);
  page.context.document.hidden = false;
  assert.deepEqual(await page.tick(), [["/api/connection 6500", "/api/workspace"], [60000]]);
});

test("the quick repeats are available again after a success, after setup, and when the person asks", async () => {
  let host = FAILED;
  const page = consoleOn(path => host(path));
  const startup = page.node("client-startup");
  // After a success, although only some were used.
  await page.refresh();
  await page.tick();
  host = READY;
  await page.tick();
  assert.equal(startup.hidden, true);
  host = FAILED;
  assert.deepEqual(await delays(page, (await page.tick())[1]), quick);
  // When the person asks after they were used up.
  for (const ask of [page.focus, page.retry]) assert.deepEqual(await delays(page, (await ask())[1]), quick);
  // Asking before that adds none.
  await page.retry();
  await page.focus();
  assert.deepEqual((await page.focus())[1], [5000]);
  assert.deepEqual((await page.tick())[1], [60000]);
  // After the setup screen was shown, although only some were used.
  await page.retry();
  await page.tick();
  host = SETUP;
  await page.tick();
  assert.equal(page.fx.node("connection-setup").hidden, false);
  host = FAILED;
  assert.deepEqual(await delays(page, (await page.focus())[1]), quick);
});

test("outside setup a slow or failed connection read changes nothing", async () => {
  for (const answer of [noAnswer, FAILED]) {
    const page = consoleOn(path => (path === "/api/connection" ? answer : READY)(path));
    assert.deepEqual((await page.refresh())[0], ["/api/connection 6500", "/api/workspace"]);
    assert.equal(page.node("client-startup").hidden, true);
    assert.equal(page.fx.node("setup-status").textContent, "");
  }
});

test("a longer read that a newer read overtook changes nothing", async () => {
  let release, host = SETUP;
  const held = new Promise(resolve => { release = resolve; });
  const page = consoleOn(path => host(path));
  await page.refresh();
  const answers = [noAnswer, async path => { await held; return FAILED(path); }, SETUP];
  host = path => answers.shift()(path);
  assert.deepEqual((await page.focus())[0], ["/api/connection 6500", "/api/connection 60000"]);
  assert.deepEqual((await page.focus())[0], ["/api/connection 6500"]);
  release();
  await page.fx.settle();
  assert.equal(page.fx.node("connection-setup").hidden, false);
  assert.equal(page.node("client-startup").hidden, true);
});

test("a slow read while Connect runs does not replace what Connect says", async () => {
  let release;
  const held = new Promise(resolve => { release = resolve; });
  const fx = screen(body => body.op === "list" ? list() : held.then(() => ({error: "connection_failed"})));
  fx.setup.show();
  await fx.settle();
  await fx.connect();
  fx.setup.checking();
  assert.equal(fx.node("setup-status").textContent, "Checking connection…");
  fx.setup.show();
  assert.equal(fx.node("setup-status").textContent, "Checking connection…");
  // Hidden and shown again meanwhile: the form comes back when Connect ends.
  fx.setup.hide();
  fx.setup.show();
  assert.equal(fx.fields().length, 0);
  release();
  await fx.settle();
  await fx.settle();
  assert.deepEqual(fx.fields().map(field => field.box.name), ["url", "ca_file"]);
});

test("Try again that a newer read overtook leaves the slow message to that read", async () => {
  const fx = screen(body => body.op === "list" ? list() : {error: "profile_exists"}, async setup => setup.checking());
  fx.setup.show();
  await fx.settle();
  await fx.connect();
  fx.node("setup-retry").fire("click");
  await fx.settle();
  assert.match(fx.node("setup-status").textContent, /still checking/);
  assert.equal(fx.node("setup-retry").hidden, false);
  // Once for the refusal, once for this: the line is below the fold otherwise.
  assert.equal(fx.node("setup-status").scrolls, 2);
  // The newer read is answered: still nothing there.
  fx.setup.show();
  assert.equal(fx.node("setup-status").textContent, "");
  assert.equal(fx.node("setup-retry").hidden, true);
});

test("after Try again the focus goes to the form, not to the hidden button", async () => {
  const fx = screen(body => body.op === "list" ? list() : {error: "profile_exists"});
  fx.setup.show();
  await fx.settle();
  await fx.connect();
  fx.node("setup-retry").focus();
  fx.node("setup-retry").fire("click");
  await fx.settle();
  assert.equal(fx.node("setup-retry").hidden, true);
  assert.equal(focused, fx.choices()[0].radio);
});

test("showing the screen again does not reload it, and hiding clears what was typed", async () => {
  const fx = screen(() => list());
  fx.setup.show();
  await fx.settle();
  fx.fill({url: "https://team.example"});
  fx.setup.show();
  await fx.settle();
  assert.equal(fx.requests.length, 1);
  assert.equal(fx.fields()[0].box.value, "https://team.example");
  fx.setup.hide();
  assert.equal(fx.node("connection-setup").hidden, true);
  assert.equal(fx.fields().length, 0);
});

// The Console script has no module harness, so the function that decides
// when the screen appears is run from its source.
test("only the setup state shows the screen; an existing profile never does", () => {
  const source = readFileSync(new URL("console.js", consoleDirectory), "utf8");
  const start = source.indexOf("function renderManagedConnection(snapshot) {");
  const end = source.indexOf("async function changeConnection(intent)");
  assert.ok(start > 0 && end > start);
  const nodes = new Map();
  const context = {
    calls: [],
    get: id => nodes.get(id) ?? nodes.set(id, {hidden: false, textContent: ""}).get(id),
    connectionMessages: {ssh_unavailable: "OpenSSH could not reach the host."},
    connectionSetup: {show: () => context.calls.push("show"), hide: () => context.calls.push("hide")},
    clientStartup: {hidden: false}, signIn: {hidden: false}, state: {workspace: {}},
    setConnection: () => {}, showConnection: () => {},
    managedConnection: undefined, connectionUnsupported: false, changingConnection: false,
  };
  vm.runInNewContext(source.slice(start, end), context);
  for (const snapshot of [
    {state: "unmanaged"}, {state: "ready", intent: "connected"}, {state: "connecting", intent: "connected"},
    {state: "disconnected", intent: "disconnected"}, {state: "connecting", intent: "connected", error: "ssh_unavailable"},
  ]) {
    context.calls.length = 0;
    context.signIn.hidden = false;
    context.renderManagedConnection(snapshot);
    assert.deepEqual(context.calls, ["hide"], snapshot.state);
    assert.equal(context.signIn.hidden, false);
  }
  context.calls.length = 0;
  context.renderManagedConnection({state: "setup_required", intent: "disconnected"});
  assert.deepEqual(context.calls, ["show"]);
  assert.equal(context.signIn.hidden, true);
  assert.equal(context.clientStartup.hidden, true);
});

test("the first-run markup has labelled groups, a status region and no password field", () => {
  const html = readFileSync(new URL("index.html", consoleDirectory), "utf8");
  const section = html.slice(html.indexOf('<section id="connection-setup"'), html.indexOf('<section id="sign-in"'));
  assert.match(section, /<section id="connection-setup"[^>]*aria-labelledby="connection-setup-title"[^>]*hidden>/);
  assert.match(section, /<h2 id="connection-setup-title">Connect to TeamUp<\/h2>/);
  assert.match(section, /<p id="setup-status" role="status">/);
  assert.match(section, /<legend>Use a saved connection<\/legend>/);
  assert.doesNotMatch(section, /type="password"|username|Password/i);
  // Enter in a field submits the form's only submit button, Connect; Test comes before it in tab order.
  assert.deepEqual([...section.matchAll(/<button id="([^"]+)" type="([^"]+)"/g)].map(match => [match[1], match[2]]),
    [["setup-test", "button"], ["setup-connect", "submit"], ["setup-retry", "button"]]);
  assert.doesNotMatch(html, /id="ssh-setup"|id="setup-options"/);
});

// Connection failure classes (#572).
test("a failed check says whether the network, the certificate or the Server was the problem", async () => {
  const {checkMessage} = await import(new URL("console-settings.mjs", consoleDirectory));
  let code;
  const fx = screen(body => body.op === "list" ? list() : {error: code});
  fx.setup.show();
  await fx.settle();
  const status = fx.node("setup-status");
  const seen = new Set();
  for (const [type, error, text] of [
    ["https", "connection_failed", /^TeamUp could not reach this address\. Check the address and your network or VPN\.$/],
    ["https", "certificate_untrusted", /could not confirm that this address is your team's Server, so it sent nothing\. If your team operator gave you a CA certificate file, choose it under Custom CA certificate path\./],
    ["https", "server_unavailable", /^This address did not give a usable TeamUp answer\./],
    ["http", "connection_failed", /could not reach this address\. Check the address and that a TeamUp Server is running there\.$/],
    ["http", "server_unavailable", /^This address did not give a usable TeamUp answer\./],
    ["ssh", "server_unavailable", /^SSH connected, but that port did not give a usable TeamUp answer\./],
  ]) {
    code = error;
    await fx.pick(type);
    fx.fill(type === "ssh" ? {host: "office"} : {url: type + "://team.example"});
    await fx.testConnection();
    assert.match(status.textContent, text, type + " " + error);
    assert.equal(status.dataset.error, "true");
    // Settings words the same code the same way for the same connection type.
    assert.equal(checkMessage(error, type), status.textContent);
    assert.doesNotMatch(status.textContent, /_|SSL|TLS|\binstall\b/);
    seen.add(status.textContent);
  }
  assert.equal(seen.size, 6);
  // A code with no wording for the type, and a type the form does not name, fall back to a general line.
  assert.match(checkMessage("certificate_untrusted", "ssh"), /could not confirm that this address is your team's Server/);
  assert.match(checkMessage("connection_failed", undefined), /could not reach this address/);
  assert.match(checkMessage("connection_failed", "constructor"), /could not reach this address/);
  assert.match(checkMessage("some_new_code", "https"), /^Could not complete the request/);
});

test("a connection that could not be opened is named, and a saved one is offered instead of saved twice (#575)", async () => {
  let saved = false;
  const fx = screen(body => {
    if (body.op === "list") return list({profiles: [ORIGINAL, WORK, LAB, ...(saved ? [{...LAB, id: "new", name: "Work 2"}] : [])], active: "work"});
    if (body.op === "select") return {error: "runtime_missing"};
    saved = true;
    return {error: "client_startup_failed", saved: true, id: "new"};
  });
  fx.setup.show();
  await fx.settle();
  const names = () => fx.node("setup-saved-list").children.map(row => row.querySelector("span").textContent);
  fx.node("setup-saved-list").children[1].querySelector("button").fire("click");
  await fx.settle();
  assert.match(fx.node("setup-status").textContent, /^\u201cLab\u201d could not be opened\. The TeamUp Client runtime is missing/);
  assert.equal(fx.node("setup-status").dataset.error, "true");
  fx.fill({name: "Work 2", url: "https://team.example"});
  await fx.connect();
  assert.equal(fx.node("setup-status").textContent,
    "\u201cWork 2\u201d is saved, but TeamUp could not open it. TeamUp could not start its local Client.");
  assert.deepEqual(names(), ["Original TeamUp profile", "Lab", "Work 2"]);
});
