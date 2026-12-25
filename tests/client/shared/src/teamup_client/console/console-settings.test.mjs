import assert from "node:assert/strict";
import {test} from "node:test";

const CHAT_RECORD = {
  id: "chat-record", name: "Old chat", provider: "slack", mode: "chat",
  fields: {room: "C1"}, remembered: true,
};
const ORIGINAL = {id: "default", name: "Original TeamUp profile", mode: "native"};

function element(tag, text, className) {
  const el = {
    tag, className: className ?? "", textContent: text ?? "", children: [],
    dataset: {}, hidden: false, title: "", type: "", disabled: false,
    attributes: {}, listeners: {}, value: "",
    setAttribute(name, value) { this.attributes[name] = String(value); },
    getAttribute(name) { return this.attributes[name] ?? null; },
    append(...nodes) { this.children.push(...nodes); },
    replaceChildren(...nodes) { this.children = [...nodes]; },
    addEventListener(type, handler) { (this.listeners[type] ??= []).push(handler); },
    fire(type) { for (const handler of this.listeners[type] ?? []) handler(); },
    add(option) { (this.options ??= []).push(option); },
    querySelector(selector) { return this.children.find(child => child.tag === selector) ?? null; },
    removeAttribute() {},
  };
  for (const prop of ["onclick", "onsubmit", "oncancel", "onclose"]) {
    const event = prop.slice(2);
    Object.defineProperty(el, prop, {
      set(fn) { (el.listeners[event] ??= []).push(fn); },
      get() { return (el.listeners[event] || []).at(-1); },
    });
  }
  return el;
}

function documentFixture(listResponse) {
  const nodes = new Map();
  const ids = ["open-settings", "app-settings", "profile-status", "profile-inputs",
    "profile-actions", "profile-form", "host-actions", "profile-list", "add-profile",
    "profile-title", "profile-fields", "profile-help", "settings-close",
    "versions"];
  for (const id of ids) nodes.set(id, element("div"));
  const form = nodes.get("profile-form");
  form.elements = {namedItem: () => element("input")};
  form.reportValidity = () => true;
  const panel = nodes.get("app-settings");
  panel.showModal = () => { panel.open = true; };
  panel.close = () => { panel.open = false; };
  const requests = [];
  globalThis.document = {getElementById: id => nodes.get(id), createElement: tag => element(tag)};
  globalThis.window = {confirm: () => true};
  globalThis.Option = class { constructor(label, value) { this.label = label; this.value = value; } };
  const realFetch = globalThis.fetch;
  globalThis.fetch = async (path, options) => {
    requests.push({path, body: options?.body ? JSON.parse(options.body) : null});
    return Response.json(typeof listResponse === "function" ? listResponse(requests.length) : listResponse);
  };
  return {nodes, requests, form, async restore() {
    delete globalThis.document;
    delete globalThis.window;
    delete globalThis.Option;
    globalThis.fetch = realFetch;
  }};
}

const flush = () => new Promise(resolve => setTimeout(resolve, 0));

test("an unsupported record is listed with removal only, even with no connection types offered", async () => {
  const state = {removed: false};
  const fx = documentFixture(() => {
    if (state.removed) {
      return {providers: [], profiles: [ORIGINAL], active: "default", actions: [],
        noConnectionTypes: true};
    }
    return {providers: [], profiles: [ORIGINAL, CHAT_RECORD], active: "default", actions: [],
      noConnectionTypes: true};
  });
  const {startSettings} = await import(
    "../../../../../../client/shared/src/teamup_client/console/console-settings.mjs");
  try {
    startSettings();
    fx.nodes.get("open-settings").fire("click");
    await flush();
    // An app with no connection types hides the add entry.
    assert.equal(fx.nodes.get("add-profile").hidden, true);
    // Selecting the record from the list renders the unsupported view even
    // though no connection types are offered.
    const rows = fx.nodes.get("profile-list").children;
    assert.equal(rows.length, 2);
    rows[1].fire("click");
    const actions = fx.nodes.get("profile-actions");
    assert.equal(fx.nodes.get("profile-help").textContent,
      "This connection type is no longer supported. Remove it to delete its saved record.");
    // Removal is the only action offered for an unsupported record.
    assert.equal(actions.children.length, 1);
    assert.equal(actions.children[0].textContent, "Remove");
    assert.equal(fx.nodes.get("profile-title").textContent, "Old chat");
    actions.children[0].fire("click");
    await flush();
    state.removed = true;
    await flush();
    const remove = fx.requests.find(r => r.body?.op === "remove");
    assert.equal(remove.body.id, "chat-record");
    const list = fx.requests.filter(r => r.body?.op === "list");
    assert.ok(list.length >= 2);
    // After removal the active original profile is edited again; no
    // unsupported actions remain, and the dialog explains that this app
    // offers no connection types.
    assert.equal(fx.nodes.get("profile-actions").children.length, 0);
    assert.equal(fx.nodes.get("profile-help").textContent,
      "TeamUp finds the Clients on this computer automatically. There are no connection types to add here.");
  } finally {
    await fx.restore();
  }
});

test("cancelling removal sends no request and keeps the record", async () => {
  const fx = documentFixture({providers: [], profiles: [ORIGINAL, CHAT_RECORD],
    active: "default", actions: []});
  const {startSettings} = await import(
    "../../../../../../client/shared/src/teamup_client/console/console-settings.mjs");
  try {
    startSettings();
    fx.nodes.get("open-settings").fire("click");
    await flush();
    globalThis.window.confirm = () => false;
    fx.nodes.get("profile-list").children[1].fire("click");
    fx.nodes.get("profile-actions").children[0].fire("click");
    await flush();
    assert.equal(fx.requests.filter(r => r.body?.op === "remove").length, 0);
    assert.equal(fx.requests.filter(r => r.body?.op === "list").length, 1);
    // Cancelling asks first, so no working status is left behind.
    assert.equal(fx.nodes.get("profile-status").textContent, "");
    assert.equal(fx.nodes.get("profile-help").textContent,
      "This connection type is no longer supported. Remove it to delete its saved record.");
    assert.equal(fx.nodes.get("profile-actions").children[0].textContent, "Remove");
  } finally {
    await fx.restore();
  }
});

test("a refused select reloads the dialog into the unsupported view", async () => {
  const native = {id: "native-record", name: "Native", provider: "ssh", mode: "native",
    fields: {}, remembered: false};
  const fx = documentFixture({providers: [{id: "ssh", mode: "native", label: "SSH",
      fields: [], help: ""}],
    profiles: [ORIGINAL, native], active: "default", actions: []});
  const {startSettings} = await import(
    "../../../../../../client/shared/src/teamup_client/console/console-settings.mjs");
  const status = fx.nodes.get("profile-status");
  try {
    startSettings();
    fx.nodes.get("open-settings").fire("click");
    await flush();
    fx.nodes.get("profile-list").children[1].fire("click");
    const actions = fx.nodes.get("profile-actions");
    assert.equal(actions.children[0].textContent, "Connect");
    // The record became unsupported between the list and the request: the
    // refusal reloads the dialog instead of opening the connection.
    const refused = Response.json({error: "unsupported_connection"});
    const realFetch = globalThis.fetch;
    globalThis.fetch = async (path, options) => {
      const body = options?.body ? JSON.parse(options.body) : null;
      if (body?.op === "select") return refused;
      if (body?.op === "list") return Response.json({providers: [],
        profiles: [ORIGINAL, {...native, mode: "chat"}], active: "default", actions: []});
      return realFetch(path, options);
    };
    actions.children[0].fire("click");
    await flush();
    await flush();
    assert.equal(status.textContent, "This connection type is no longer supported. Remove it to delete its saved record.");
    assert.equal(status.dataset.error, "true");
    // The reloaded dialog shows the record as unsupported with removal only.
    fx.nodes.get("profile-list").children[1].fire("click");
    assert.equal(fx.nodes.get("profile-actions").children.length, 1);
    assert.equal(fx.nodes.get("profile-actions").children[0].textContent, "Remove");
  } finally {
    await fx.restore();
  }
});

const FORM = {id: "ssh", mode: "native", label: "SSH", fields: [], help: "Help."};
const NATIVE = {id: "native-record", name: "Work", provider: "ssh", mode: "native", fields: {}, remembered: false};

// Opens Settings on one saved connection. `answers` gives the host's answer to `remove`.
async function savedConnection(active, answer) {
  const fx = documentFixture();
  fx.controls = fx.nodes.get("profile-inputs");
  let present = true;
  globalThis.fetch = async (_path, options) => {
    const body = JSON.parse(options.body);
    fx.requests.push(body);
    if (body.op === "remove") {
      if (!answer.error) present = false;
      return Response.json(answer);
    }
    return Response.json({providers: [FORM], profiles: present ? [ORIGINAL, NATIVE] : [ORIGINAL],
      active: present ? active : "default", actions: []});
  };
  globalThis.window.confirm = question => { fx.question = question; return fx.confirmed ?? true; };
  // fieldInput wraps its box in a label; the select gets its value from the form.
  const {startSettings} = await import(
    "../../../../../../client/shared/src/teamup_client/console/console-settings.mjs");
  globalThis.document.createElement = tag => {
    const el = element(tag);
    if (tag === "select") el.value = "ssh";
    return el;
  };
  startSettings();
  fx.nodes.get("open-settings").fire("click");
  await flush();
  fx.nodes.get("profile-list").children[1].fire("click");
  fx.labels = () => fx.nodes.get("profile-actions").children.map(child => child.textContent);
  fx.remove = async () => {
    fx.nodes.get("profile-actions").children.find(child => child.textContent === "Remove").fire("click");
    await flush();
    await flush();
    return fx.nodes.get("profile-status");
  };
  return fx;
}

test("a saved connection offers removal and says what stays on the computer", async () => {
  const fx = await savedConnection("default", {state: "removed"});
  try {
    assert.deepEqual(fx.labels(), ["Connect", "Remove", "Test connection", "Save & connect"]);
    fx.confirmed = false;
    await fx.remove();
    assert.equal(fx.requests.some(body => body.op === "remove"), false);
    assert.match(fx.question, /only if its profile file is gone.*old messages, are not deleted/);
    fx.confirmed = true;
    const status = await fx.remove();
    assert.deepEqual(fx.requests.filter(body => body.op === "remove"), [{id: "native-record", op: "remove"}]);
    assert.equal(fx.nodes.get("profile-list").children.length, 1);
    assert.equal(status.textContent, "Connection removed. Other files it left on this computer were not deleted.");
    assert.equal(status.dataset.error, "false");
    // The original profile and a new connection have nothing to remove.
    assert.equal(fx.labels().includes("Remove"), false);
    fx.nodes.get("add-profile").fire("click");
    assert.deepEqual(fx.labels(), ["Test connection", "Save & connect"]);
  } finally {
    await fx.restore();
  }
});

test("each refused removal says what to do and keeps the connection", async () => {
  for (const [error, words] of [
    ["profile_present", /still on this computer/], ["profile_unconfirmed", /Connect the disk/],
    ["profile_in_use", /Restart this computer, then remove/], ["update_required", /Update the TeamUp Client runtime/],
  ]) {
    const fx = await savedConnection("native-record", {error});
    try {
      const status = await fx.remove();
      assert.match(status.textContent, words);
      assert.equal(status.dataset.error, "true");
      assert.equal(fx.nodes.get("profile-list").children.length, 2);
    } finally {
      await fx.restore();
    }
  }
});

test("removing the current connection waits for the original profile to open", async () => {
  const fx = await savedConnection("native-record", {state: "switching"});
  try {
    const lists = () => fx.requests.filter(body => body.op === "list").length;
    const before = lists();
    assert.equal((await fx.remove()).textContent, "Connection removed. Opening the original profile…");
    assert.equal(lists(), before);
  } finally {
    await fx.restore();
  }
});
