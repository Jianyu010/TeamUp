import assert from "node:assert/strict";
import {test} from "node:test";
import {
  destinationPanel, destinationView,
} from "../../../../../../client/shared/src/teamup_client/console/console-destination.mjs";

const https = {profile_name: "Work", destination: {transport: "https", origin: "https://team.example.com:8765"}};
const ssh = {profile_name: "Pilot", destination: {transport: "ssh", host: "team-server", port: 8765}};
const local = {destination: {transport: "http", origin: "http://127.0.0.1:8765"}};

function element(tag = "div") {
  return {
    tag, textContent: "", hidden: false, children: [], attributes: {}, listeners: {},
    setAttribute(name, value) { this.attributes[name] = String(value); },
    append(...nodes) { this.children.push(...nodes); },
    replaceChildren(...nodes) { this.children = [...nodes]; },
    addEventListener(type, handler) { (this.listeners[type] ??= []).push(handler); },
    fire(type, event = {}) { for (const handler of this.listeners[type] ?? []) handler(event); },
  };
}

// Text of the panel as a reader would see it, one row per line.
function shown(panel) {
  const lines = [];
  for (const node of panel.children) {
    if (node.tag === "dl") {
      for (let i = 0; i < node.children.length; i += 2) {
        lines.push(node.children[i].textContent + ": " + node.children[i + 1].textContent);
      }
    } else lines.push(node.textContent);
  }
  return lines;
}

function fixture(first = https) {
  const group = element(), button = element("button"), panel = element(), status = element("span");
  status.textContent = "Live";
  let next = first;
  let statusChanged = () => {};
  const reads = [];
  const view = destinationPanel({
    group, button, panel, status, create: element,
    observe: (_node, changed) => { statusChanged = changed; },
    read: () => {
      const answer = next;
      const pending = typeof answer === "function" ? answer() : Promise.resolve(answer);
      reads.push(answer);
      return pending;
    },
  });
  const settle = () => new Promise(resolve => setImmediate(resolve));
  return {
    group, button, panel, status, view, reads, settle,
    answer(value) { next = value; },
    setStatus(text) { status.textContent = text; statusChanged(); },
  };
}

test("each transport is worded plainly", () => {
  assert.deepEqual(destinationView(https, "Live"), {note: "", rows: [
    ["Profile", "Work"], ["Connection", "HTTPS"], ["Server", "https://team.example.com:8765"], ["Status", "Live"],
  ]});
  assert.deepEqual(destinationView(ssh, "Connecting"), {note: "", rows: [
    ["Profile", "Pilot"], ["Connection", "SSH tunnel"], ["Server", "team-server, TeamUp port 8765"],
    ["Status", "Connecting"],
  ]});
  assert.deepEqual(destinationView(local, "Client ready"), {note: "", rows: [
    ["Connection", "Local"], ["Server", "http://127.0.0.1:8765"], ["Status", "Client ready"],
  ]});
  assert.deepEqual(destinationView({destination: {...local.destination, private_socket: true}}, "Live").rows[0],
    ["Connection", "Local, through a private socket"]);
});

test("without a destination the panel names the profile and gives one plain reason", () => {
  const sentences = new Set();
  for (const reason of ["setup_required", "client_unavailable", "unsupported", "invalid"]) {
    const view = destinationView({profile_name: "Work", destination: null, reason}, "Client unavailable");
    assert.deepEqual(view.rows, [["Profile", "Work"], ["Status", "Client unavailable"]]);
    assert.match(view.note, /^[A-Z].*\.$/);
    sentences.add(view.note);
  }
  assert.equal(sentences.size, 4);
  // An unknown reason, transport or malformed field falls back to one sentence and shows no value.
  for (const answer of [
    {destination: null, reason: "later_code"},
    {destination: {transport: "carrier-pigeon", origin: "https://team.example.com"}},
    {destination: {transport: "https", origin: {toString: () => "x"}}},
    {destination: {transport: "ssh", host: "team-server", port: "8765"}},
    {destination: "https://team.example.com"},
  ]) {
    assert.deepEqual(destinationView(answer, "Live"),
      {rows: [["Status", "Live"]], note: "TeamUp could not read the destination."});
  }
});

test("only documented fields reach the panel", () => {
  const view = destinationView({
    profile_name: "Work", config: "/Users/me/.config/teamup/client.json",
    fields: {identity_file: "/Users/me/.ssh/id_ed25519", ca_file: "/Users/me/ca.pem", user: "deploy"},
    destination: {transport: "ssh", host: "team-server", port: 8765, identity_file: "/Users/me/.ssh/id_ed25519",
      ssh_port: 2222, user: "deploy", error: "later"},
  }, "Live");
  assert.doesNotMatch(JSON.stringify(view), /Users|id_ed25519|deploy|2222|ca\.pem|later/);
});

test("pointer hover and keyboard focus both show the destination", async () => {
  const {group, button, panel, settle} = fixture();
  await settle();
  assert.equal(button.hidden, false);
  assert.equal(panel.hidden, true);
  assert.equal(button.attributes["aria-expanded"], "false");

  group.fire("mouseenter");
  assert.equal(panel.hidden, false);
  assert.equal(button.attributes["aria-expanded"], "true");
  assert.deepEqual(shown(panel),
    ["Profile: Work", "Connection: HTTPS", "Server: https://team.example.com:8765", "Status: Live"]);
  group.fire("mouseleave");
  assert.equal(panel.hidden, true);

  button.fire("focus");
  assert.equal(panel.hidden, false);
  assert.equal(button.attributes["aria-expanded"], "true");
  button.fire("blur");
  assert.equal(panel.hidden, true);
});

test("the panel stays while hovered or focused, and a click pins and unpins it", async () => {
  const {group, button, panel, settle} = fixture();
  await settle();
  button.fire("focus");
  group.fire("mouseenter");
  group.fire("mouseleave");
  assert.equal(panel.hidden, false, "focus keeps it open after the pointer leaves");
  button.fire("blur");
  assert.equal(panel.hidden, true);

  button.fire("click");
  group.fire("mouseleave");
  assert.equal(panel.hidden, false, "a click keeps it open without hover");
  button.fire("click");
  assert.equal(panel.hidden, true);
});

test("Escape hides the panel, keeps focus and does not reopen on the next answer", async () => {
  const {group, button, panel, settle, setStatus} = fixture();
  await settle();
  button.fire("focus");
  let stopped = false;
  group.fire("keydown", {key: "Escape", stopPropagation() { stopped = true; }});
  assert.equal(panel.hidden, true);
  assert.equal(stopped, true);
  await settle();
  setStatus("Connecting");
  await settle();
  assert.equal(panel.hidden, true, "a refresh must not bring a dismissed panel back");
  // Other keys, and Escape while closed, are left alone.
  group.fire("keydown", {key: "Escape", stopPropagation() { assert.fail("closed panel swallowed Escape"); }});
  button.fire("blur");
  button.fire("focus");
  assert.equal(panel.hidden, false);
  group.fire("keydown", {key: "a", stopPropagation() { assert.fail("swallowed a letter"); }});
  assert.equal(panel.hidden, false);
});

test("the state line follows the Live status and is available offline", async () => {
  const {button, panel, settle, setStatus} = fixture(ssh);
  await settle();
  button.fire("focus");
  for (const state of ["Connecting", "Disconnected", "Updating", "Sign-in required", "Live"]) {
    setStatus(state);
    assert.equal(shown(panel).at(-1), "Status: " + state);
    assert.deepEqual(shown(panel).slice(0, 3),
      ["Profile: Pilot", "Connection: SSH tunnel", "Server: team-server, TeamUp port 8765"]);
    await settle();
  }
});

test("it asks again when it opens and when the status changes, and drops the previous answer", async () => {
  const {button, panel, settle, setStatus, answer, reads} = fixture();
  await settle();
  assert.equal(reads.length, 1);
  button.fire("focus");
  await settle();
  assert.equal(reads.length, 2);
  answer({profile_name: "Work", destination: null, reason: "client_unavailable"});
  setStatus("Client unavailable");
  await settle();
  assert.equal(reads.length, 3);
  assert.deepEqual(shown(panel), ["Profile: Work", "Status: Client unavailable",
    "The local TeamUp Client is not running, so its destination cannot be shown."]);
  assert.doesNotMatch(shown(panel).join("\n"), /team\.example\.com/);
});

test("a slow earlier answer cannot replace a newer one", async () => {
  let release;
  const slow = () => new Promise(resolve => { release = () => resolve(https); });
  const {button, panel, settle, answer} = fixture(slow);
  answer(ssh);
  button.fire("focus");
  await settle();
  assert.deepEqual(shown(panel).slice(0, 2), ["Profile: Pilot", "Connection: SSH tunnel"]);
  release();
  await settle();
  assert.deepEqual(shown(panel).slice(0, 2), ["Profile: Pilot", "Connection: SSH tunnel"]);
});

test("a host without the route gets no panel and no focus stop", async () => {
  for (const missing of [
    () => Promise.reject(new Error("not_found")),
    () => Promise.reject(new Error("access")),
    {state: "not_found"},
    null,
  ]) {
    const {group, button, panel, settle} = fixture(missing);
    await settle();
    assert.equal(button.hidden, true);
    group.fire("mouseenter");
    button.fire("click");
    await settle();
    assert.equal(panel.hidden, true);
    assert.deepEqual(panel.children, []);
  }
});

test("a route that disappears takes the panel and the last destination with it", async () => {
  const {button, panel, settle, answer, setStatus} = fixture();
  await settle();
  button.fire("click");
  answer(() => Promise.reject(new Error("connection")));
  setStatus("Reconnecting…");
  await settle();
  assert.equal(button.hidden, true);
  assert.equal(panel.hidden, true);
  assert.deepEqual(panel.children, []);
});

// --- The Console page (#573) ---

import {readFile} from "node:fs/promises";

const consoleDirectory = new URL("../../../../../../client/shared/src/teamup_client/console/", import.meta.url);

test("the page keeps the Live status as it was and adds a labelled details button beside it", async () => {
  const html = await readFile(new URL("index.html", consoleDirectory), "utf8");
  const group = /<span id="connection-group"[^>]*>([\s\S]*?)<\/span>\s*<\/div>/.exec(html)?.[1];
  assert.ok(group, "the status, button and panel share one hover group");
  // Unchanged: scenario tests and screen readers rely on this exact element.
  assert.match(group, /<span id="connection" role="status">Connecting<\/span>/);
  const button = /<button[^>]*id="connection-details"[^>]*>/.exec(group)?.[0];
  assert.ok(button);
  for (const attribute of ['type="button"', 'aria-label="Connection details"',
    'aria-describedby="connection-destination"', 'aria-expanded="false"', " hidden"]) {
    assert.ok(button.includes(attribute), attribute);
  }
  // The panel is outside the live region, so opening it is not announced as a status change.
  assert.match(group, /<\/span>\s*<button[^>]*id="connection-details"[^>]*>[^<]*<\/button>\s*<div id="connection-destination"[^>]*role="tooltip"[^>]*hidden><\/div>/);
  assert.equal(html.match(/id="connection"/g).length, 1);
});

test("the page loads the panel with a read that cannot change sign-in state", async () => {
  const script = await readFile(new URL("console.js", consoleDirectory), "utf8");
  assert.match(script, /import \{destinationPanel\} from "\/console-destination\.mjs";/);
  const wiring = /destinationPanel\(\{[\s\S]*?\n\}\);/.exec(script)?.[0];
  assert.ok(wiring);
  assert.match(wiring, /fetch\(new URL\("\/api\/destination", location\.href\)/);
  for (const id of ["connection-group", "connection-details", "connection-destination", "connection"]) {
    assert.ok(wiring.includes('get("' + id + '")'), id);
  }
  // It never goes through the shared read helper, Settings, or a profile's fields.
  assert.doesNotMatch(wiring, /\bread\("|\/api\/settings|\.fields\b/);
});
