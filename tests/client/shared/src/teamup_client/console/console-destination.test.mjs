import assert from "node:assert/strict";
import {test} from "node:test";
import {
  destinationPanel, destinationView, problemText, signInProblem,
} from "../../../../../../client/shared/src/teamup_client/console/console-destination.mjs";

const https = {profile_name: "Work", destination: {transport: "https", origin: "https://team.example.com:8765"}};
const ssh = {profile_name: "Pilot", destination: {transport: "ssh", host: "team-server", port: 8765}};
const local = {destination: {transport: "http", origin: "http://127.0.0.1:8765"}};

function element(tag = "div") {
  return {
    tag, textContent: "", hidden: false, children: [], attributes: {}, listeners: {}, capturing: {},
    setAttribute(name, value) { this.attributes[name] = String(value); },
    removeAttribute(name) { delete this.attributes[name]; },
    append(...nodes) { this.children.push(...nodes); },
    replaceChildren(...nodes) { this.children = [...nodes]; },
    addEventListener(type, handler, capture = false) {
      (this.listeners[type] ??= []).push(handler);
      (this.capturing[type] ??= []).push(capture);
    },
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
  const root = element("document");
  status.textContent = "Live";
  let next = first;
  let statusChanged = () => {};
  const reads = [];
  const view = destinationPanel({
    group, button, panel, status, root, create: element,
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
    group, button, panel, status, root, view, reads, settle,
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
  for (const reason of ["setup_required", "client_unavailable", "unauthorized", "unsupported", "invalid"]) {
    const view = destinationView({profile_name: "Work", destination: null, reason}, "Client unavailable");
    assert.deepEqual(view.rows, [["Profile", "Work"], ["Status", "Client unavailable"]]);
    assert.match(view.note, /^[A-Z].*\.$/);
    sentences.add(view.note);
  }
  assert.equal(sentences.size, 5);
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
  // A tooltip: the button is described by the panel and has no expanded state.
  assert.equal(button.attributes["data-open"], undefined);

  group.fire("mouseenter");
  assert.equal(panel.hidden, false);
  assert.equal(button.attributes["data-open"], "true");
  assert.equal(button.attributes["aria-expanded"], undefined);
  assert.deepEqual(shown(panel),
    ["Profile: Work", "Connection: HTTPS", "Server: https://team.example.com:8765", "Status: Live"]);
  group.fire("mouseleave");
  assert.equal(panel.hidden, true);

  button.fire("focus");
  assert.equal(panel.hidden, false);
  assert.equal(button.attributes["data-open"], "true");
  assert.equal(button.attributes["aria-expanded"], undefined);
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

test("a click that closes the panel keeps it closed through the next answer", async () => {
  const {group, button, panel, settle, setStatus} = fixture();
  await settle();
  // Focus is on the button and the pointer is over the group, as after a real click.
  group.fire("mouseenter");
  button.fire("focus");
  button.fire("click");
  assert.equal(panel.hidden, false);
  button.fire("click");
  assert.equal(panel.hidden, true);
  setStatus("Disconnected");
  await settle();
  assert.equal(panel.hidden, true, "a status change reopened a panel the user closed");
  // The next click opens it again.
  button.fire("click");
  assert.equal(panel.hidden, false);
});

test("Escape hides the panel, keeps focus and does not reopen on the next answer", async () => {
  const {root, group, button, panel, settle, setStatus} = fixture();
  await settle();
  // The page hears Escape first, wherever focus is, and nothing is on the group alone.
  assert.deepEqual(root.capturing.keydown, [true]);
  assert.equal(group.listeners.keydown, undefined);
  button.fire("focus");
  let stopped = false;
  root.fire("keydown", {key: "Escape", stopPropagation() { stopped = true; }});
  assert.equal(panel.hidden, true);
  assert.equal(stopped, true);
  await settle();
  setStatus("Connecting");
  await settle();
  assert.equal(panel.hidden, true, "a refresh must not bring a dismissed panel back");
  // Other keys, and Escape while closed, are left alone.
  root.fire("keydown", {key: "Escape", stopPropagation() { assert.fail("closed panel swallowed Escape"); }});
  button.fire("blur");
  button.fire("focus");
  assert.equal(panel.hidden, false);
  root.fire("keydown", {key: "a", stopPropagation() { assert.fail("swallowed a letter"); }});
  assert.equal(panel.hidden, false);
});

test("Escape closes a panel opened by hover while focus is somewhere else", async () => {
  const {root, group, button, panel, settle} = fixture();
  await settle();
  group.fire("mouseenter");
  assert.equal(panel.hidden, false);
  let stopped = false;
  root.fire("keydown", {key: "Escape", stopPropagation() { stopped = true; }});
  assert.equal(panel.hidden, true);
  assert.equal(stopped, true);
  assert.equal(button.attributes["data-open"], undefined);
  await settle();
  assert.equal(panel.hidden, true, "the answer to the read it started must not reopen it");
  // Leaving and hovering again shows it again.
  group.fire("mouseleave");
  group.fire("mouseenter");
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
  assert.deepEqual(shown(panel).at(-1),
    "The local TeamUp Client cannot be reached. This is the destination it last reported.");
  // Another profile's answer replaces everything the earlier one showed.
  answer({profile_name: "Pilot", destination: null, reason: "client_unavailable"});
  setStatus("Connecting");
  await settle();
  assert.equal(reads.length, 4);
  assert.deepEqual(shown(panel), ["Profile: Pilot", "Status: Connecting",
    "The local TeamUp Client cannot be reached, so its destination cannot be shown."]);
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

const failed = status => () => Promise.reject(Object.assign(new Error("unavailable"), {status}));

test("a host without the route gets no panel and no focus stop", async () => {
  for (const missing of [failed(404), failed(409), {state: "not_found"}, null]) {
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

test("a read that fails keeps the button, focus and the last destination, and says so", async () => {
  const {button, panel, settle, answer, setStatus} = fixture();
  await settle();
  button.fire("focus");
  answer(() => Promise.reject(new TypeError("Failed to fetch")));
  setStatus("Client unavailable");
  await settle();
  assert.equal(button.hidden, false, "hiding the button would drop keyboard focus");
  assert.equal(panel.hidden, false);
  assert.deepEqual(shown(panel), ["Profile: Work", "Connection: HTTPS", "Server: https://team.example.com:8765",
    "Status: Client unavailable",
    "The local TeamUp Client cannot be reached. This is the destination it last reported."]);
  // When the Client answers again the sentence goes.
  answer(https);
  setStatus("Live");
  await settle();
  assert.deepEqual(shown(panel),
    ["Profile: Work", "Connection: HTTPS", "Server: https://team.example.com:8765", "Status: Live"]);
});

test("a rejected launch credential is not worded as a Client that is not running", async () => {
  for (const status of [401, 403]) {
    const {button, panel, settle, answer, setStatus} = fixture(local);
    await settle();
    button.fire("focus");
    answer(failed(status));
    setStatus("Open a fresh console link");
    await settle();
    assert.equal(button.hidden, false);
    const lines = shown(panel);
    assert.deepEqual(lines.slice(0, 3),
      ["Connection: Local", "Server: http://127.0.0.1:8765", "Status: Open a fresh console link"]);
    assert.equal(lines[3],
      "This window can no longer read from the local TeamUp Client. This is the destination it last reported.");
    assert.doesNotMatch(lines.join("\n"), /not running/);
  }
  // The bridge's own answer for the same case, with nothing reported earlier.
  assert.deepEqual(destinationView({profile_name: "Work", destination: null, reason: "unauthorized"}, "Live"), {
    rows: [["Profile", "Work"], ["Status", "Live"]],
    note: "This window can no longer read from the local TeamUp Client, so its destination cannot be shown.",
  });
});

test("a first read that fails still gives a panel with the reason and the status", async () => {
  const {button, panel, settle} = fixture(() => Promise.reject(new TypeError("Failed to fetch")));
  await settle();
  assert.equal(button.hidden, false);
  button.fire("focus");
  assert.deepEqual(shown(panel), ["Status: Live",
    "The local TeamUp Client cannot be reached, so its destination cannot be shown."]);
});

test("the last destination is kept only for the same profile and only while the Client cannot be asked", () => {
  const down = {profile_name: "Work", destination: null, reason: "client_unavailable"};
  assert.deepEqual(destinationView(down, "Client unavailable", https).rows.slice(1, 3),
    [["Connection", "HTTPS"], ["Server", "https://team.example.com:8765"]]);
  // Another profile, or a reason that says the destination itself is unknown, shows no earlier value.
  for (const [answer, last] of [
    [{...down, profile_name: "Pilot"}, https],
    [{...down, reason: "setup_required"}, https],
    [{...down, reason: "invalid"}, https],
    [{...down, reason: "unsupported"}, https],
    [{destination: null, reason: "client_unavailable"}, https],
  ]) {
    const view = destinationView(answer, "Client unavailable", last);
    assert.doesNotMatch(JSON.stringify(view), /team\.example\.com/, JSON.stringify(answer));
  }
});

test("a bridge answer without a destination keeps the last one the same profile reported", async () => {
  const {button, panel, settle, answer, setStatus} = fixture();
  await settle();
  button.fire("focus");
  answer({profile_name: "Work", destination: null, reason: "client_unavailable"});
  setStatus("Client unavailable");
  await settle();
  assert.deepEqual(shown(panel).slice(0, 3),
    ["Profile: Work", "Connection: HTTPS", "Server: https://team.example.com:8765"]);
  answer({profile_name: "Work", destination: null, reason: "setup_required"});
  setStatus("Setup required");
  await settle();
  assert.deepEqual(shown(panel), ["Profile: Work", "Status: Setup required", "No connection has been set up yet."]);
});

test("an older destination is not called the last reported once a newer answer was unreadable", async () => {
  for (const newer of [
    {profile_name: "Work", destination: null, reason: "invalid"},
    {profile_name: "Work", destination: null, reason: "unsupported"},
    {profile_name: "Work", destination: null, reason: "setup_required"},
    {profile_name: "Work", destination: {transport: "carrier-pigeon"}},
    {profile_name: "Pilot", destination: null, reason: "client_unavailable"},
  ]) {
    const {button, panel, settle, answer, setStatus} = fixture();
    await settle();
    button.fire("focus");
    answer(newer);
    setStatus("Connecting");
    await settle();
    assert.doesNotMatch(shown(panel).join("\n"), /team\.example\.com/, JSON.stringify(newer));
    // The Client then stops answering, by the bridge's word and by a failed request.
    for (const down of [{profile_name: "Work", destination: null, reason: "client_unavailable"},
      () => Promise.reject(new TypeError("Failed to fetch")), failed(401)]) {
      answer(down);
      setStatus(shown(panel).length + " changes");
      await settle();
      const lines = shown(panel).join("\n");
      assert.doesNotMatch(lines, /team\.example\.com|last reported/, JSON.stringify(newer));
      assert.match(lines, /so its destination cannot be shown\.$/);
    }
  }
});

test("control and format characters are never shown, in the name or the destination", () => {
  for (const bad of ["A\u202Egnp.exe", "Work\nServer: https://evil.example", "Wo\u200Brk", "Work\u0000", "\u2066Work\u2069"]) {
    assert.deepEqual(destinationView({profile_name: bad, destination: https.destination}, "Live").rows,
      [["Connection", "HTTPS"], ["Server", "https://team.example.com:8765"], ["Status", "Live"]], JSON.stringify(bad));
    assert.deepEqual(destinationView({destination: {transport: "ssh", host: bad, port: 8765}}, "Live"),
      {rows: [["Status", "Live"]], note: "TeamUp could not read the destination."});
    assert.deepEqual(destinationView({destination: {transport: "https", origin: "https://" + bad}}, "Live"),
      {rows: [["Status", "Live"]], note: "TeamUp could not read the destination."});
  }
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
    'aria-describedby="connection-destination"', " hidden"]) {
    assert.ok(button.includes(attribute), attribute);
  }
  // One pattern: a tooltip that describes the button, with no disclosure state.
  assert.doesNotMatch(button, /aria-expanded|aria-controls|aria-haspopup/);
  // The panel is outside the live region, so opening it is not announced as a status change.
  assert.match(group, /<\/span>\s*<button[^>]*id="connection-details"[^>]*>[^<]*<\/button>\s*<div id="connection-destination"[^>]*role="tooltip"[^>]*hidden><\/div>/);
  assert.equal(html.match(/id="connection"/g).length, 1);
});

test("the page loads the panel with a read that cannot change sign-in state", async () => {
  const script = await readFile(new URL("console.js", consoleDirectory), "utf8");
  assert.match(script, /import \{destinationPanel[^}]*\} from "\/console-destination\.mjs";/);
  const wiring = /destinationPanel\(\{[\s\S]*?\n\}\);/.exec(script)?.[0];
  assert.ok(wiring);
  assert.match(wiring, /fetch\(new URL\("\/api\/destination", location\.href\)/);
  assert.match(wiring, /root: document,/);
  assert.match(wiring, /status: response\.status/);
  for (const id of ["connection-group", "connection-details", "connection-destination", "connection"]) {
    assert.ok(wiring.includes('get("' + id + '")'), id);
  }
  // It never goes through the shared read helper, Settings, or a profile's fields.
  assert.doesNotMatch(wiring, /\bread\("|\/api\/settings|\.fields\b/);
});

// Direct connection failures and the saved SSH connection offer (#572).
const CLASSES = ["connection_failed", "certificate_untrusted", "server_unavailable"];
const outage = (failure, answer = https) => ({...answer, failure});
const OFFICE = {id: "office", name: "Office SSH", transport: "ssh"};

function noticeFixture({first = https, alternatives, settings = true, withActions = true} = {}) {
  const base = fixture(first);
  const notice = element(), message = element("span"), actions = element("span");
  const note = element("small"), result = element("small");
  notice.hidden = true;
  note.id = "connection-problem-note";
  result.id = "connection-problem-result";
  const asked = [], selected = [], opened = [];
  const clock = {now: 0};
  let select = async () => {};
  const group = element(), button = element("button"), panel = element(), status = element("span");
  status.textContent = "Sign-in required";
  let next = first;
  const view = destinationPanel({
    group, button, panel, status, root: element("document"), create: element, observe: () => {},
    read: async () => next,
    problem: {
      notice, message, actions, note, result, now: () => clock.now,
      ...(withActions ? {
        alternatives: async () => { asked.push(1); return typeof alternatives === "function" ? alternatives() : alternatives; },
        select: async id => { selected.push(id); return select(id); },
        settings: () => settings ? () => opened.push(1) : null,
      } : {}),
    },
  });
  const labels = () => actions.children.map(child => child.textContent);
  return {
    ...base, view, panel, notice, message, actions, note, result, asked, selected, opened, labels, clock,
    async answer(value) { next = value; await view.refresh(); await base.settle(); },
    click(label) { actions.children.find(child => child.textContent === label).fire("click"); return base.settle(); },
    // Leaves the next switch unanswered; the function returned refuses it.
    holdSelect() {
      let refuse;
      const answer = new Promise((_, reject) => { refuse = code => reject(new Error(code)); });
      select = () => answer;
      return refuse;
    },
  };
}

test("each failure class has its own plain sentence that keeps the destination visible", () => {
  const sentences = new Set();
  for (const failure of CLASSES) {
    const sentence = problemText(outage(failure));
    assert.ok(sentence.includes("https://team.example.com:8765"), failure);
    sentences.add(sentence);
    assert.deepEqual(destinationView(outage(failure), "Sign-in required").rows.at(-1), ["Problem", sentence]);
    // Plain words: no code, no library or protocol text, and no advice to install or trust a certificate.
    assert.doesNotMatch(sentence, /_|SSL|TLS|errno|verify failed|\binstall\b|\btrust (it|this|the|a)\b|\baccept\b/i);
    assert.ok(signInProblem(failure));
    assert.doesNotMatch(signInProblem(failure), /above/);
    assert.equal(signInProblem(failure, true), signInProblem(failure) + " See the connection message above.");
  }
  assert.equal(sentences.size, 3);
  assert.match(problemText(outage("connection_failed")), /^TeamUp could not reach https:\/\/team\.example\.com:8765\. Check your network or VPN/);
  assert.match(problemText(outage("certificate_untrusted")), /could not confirm that .* is your team's Server, so it sent nothing\..*Try another network, or ask your team operator\.$/);
  assert.match(problemText(outage("server_unavailable")), /^https:\/\/team\.example\.com:8765 did not give a usable TeamUp answer\./);
  assert.match(problemText(outage("connection_failed", local)), /^TeamUp could not reach http:\/\/127\.0\.0\.1:8765\. Check that a TeamUp Server is running at this address\.$/);
  // Only the certificate line says the password stayed here; the other two make no such claim.
  assert.match(signInProblem("certificate_untrusted"), /your password was not sent/);
  assert.doesNotMatch(signInProblem("connection_failed") + signInProblem("server_unavailable"), /not sent/);
});

test("an answer without a class, with an unknown one, or for a profile that is not direct shows nothing", async () => {
  for (const answer of [
    https, outage(null), outage("unavailable"), outage("toString"), outage("[SSL: CERTIFICATE_VERIFY_FAILED]"),
    outage(["connection_failed"]), outage("connection_failed", ssh),
    outage("connection_failed", {destination: {...local.destination, private_socket: true}}),
    outage("certificate_untrusted", local),
    {profile_name: "Work", destination: null, reason: "client_unavailable", failure: "connection_failed"},
  ]) {
    assert.equal(problemText(answer), "", JSON.stringify(answer));
    assert.ok(!destinationView(answer, "Live").rows.some(([label]) => label === "Problem"));
    const fx = noticeFixture({first: answer, alternatives: [OFFICE]});
    await fx.settle();
    assert.equal(fx.notice.hidden, true);
    assert.deepEqual(fx.labels(), []);
    // An older Client or host: no notice, and the saved connections are not even asked for.
    assert.deepEqual(fx.asked, []);
  }
  assert.equal(signInProblem(undefined), "");
  assert.equal(signInProblem("constructor"), "");
});

test("a failed HTTPS destination with a saved SSH connection offers an explicit switch", async () => {
  const fx = noticeFixture({first: outage("connection_failed"), alternatives: [
    OFFICE, {id: "lab", name: "Lab", transport: "https"}, {id: "", name: "Nameless", transport: "ssh"},
    {id: "x", transport: "ssh"}, null,
  ]});
  await fx.settle();
  assert.equal(fx.notice.hidden, false);
  assert.equal(fx.message.textContent, problemText(outage("connection_failed")));
  assert.deepEqual(fx.labels(), ["Switch this window to \u201cOffice SSH\u201d (SSH)", "Open Settings"]);
  assert.equal(fx.note.textContent, "Only this window switches. Agents connected through \u201cWork\u201d stay on " +
    "that connection. \u201cOffice SSH\u201d uses its own sign-in, and TeamUp cannot check whether it leads to the same TeamUp Server.");
  // The warning describes the switch, and only the switch.
  assert.deepEqual(fx.actions.children.map(child => child.attributes["aria-describedby"]), [fx.note.id, undefined]);
  // Nothing is selected until the person clicks, however often the answer is read again.
  for (let i = 0; i < 4; i++) await fx.answer(outage("connection_failed"));
  await fx.answer(outage("certificate_untrusted"));
  assert.deepEqual(fx.selected, []);
  assert.deepEqual(fx.asked, [1], "the saved connections are asked for once per failure, not per poll");
  assert.equal(fx.message.textContent, problemText(outage("certificate_untrusted")));

  await fx.click("Switch this window to \u201cOffice SSH\u201d (SSH)");
  // The click passes on the saved connection's id and nothing else.
  assert.deepEqual(fx.selected, ["office"]);
  assert.equal(fx.result.textContent, "Opening \u201cOffice SSH\u201d\u2026");
  assert.ok(fx.actions.children.every(child => child.attributes["aria-disabled"] === "true"));
  await fx.click("Switch this window to \u201cOffice SSH\u201d (SSH)");
  assert.deepEqual(fx.selected, ["office"]);
});

test("without a saved SSH connection the notice has the message and a way to Settings, and no offer", async () => {
  for (const alternatives of [[], [{id: "lab", name: "Lab", transport: "https"}, {id: "loop", name: "Loop", transport: "http"}],
    () => { throw new Error("unavailable"); }, undefined, {alternatives: [OFFICE]}]) {
    const fx = noticeFixture({first: outage("server_unavailable"), alternatives});
    await fx.settle();
    assert.equal(fx.notice.hidden, false);
    assert.equal(fx.message.textContent, problemText(outage("server_unavailable")));
    assert.deepEqual(fx.labels(), ["Open Settings"]);
    assert.equal(fx.note.textContent, "");
    await fx.click("Open Settings");
    assert.deepEqual(fx.opened, [1]);
    assert.deepEqual(fx.selected, []);
  }
  // A browser Console, and a desktop without Settings: the message alone.
  for (const options of [{withActions: false}, {settings: false, alternatives: []}]) {
    const fx = noticeFixture({first: outage("connection_failed"), ...options});
    await fx.settle();
    assert.equal(fx.notice.hidden, false);
    assert.deepEqual(fx.labels(), []);
  }
});

test("a Local destination gets the message but never the SSH offer", async () => {
  const fx = noticeFixture({first: outage("connection_failed", local), alternatives: [OFFICE]});
  await fx.settle();
  assert.equal(fx.notice.hidden, false);
  assert.deepEqual(fx.labels(), ["Open Settings"]);
  assert.deepEqual(fx.asked, []);
});

test("the notice and the offer leave when the failure does, and are asked for again when it returns", async () => {
  const fx = noticeFixture({first: outage("connection_failed"), alternatives: [OFFICE]});
  await fx.settle();
  assert.equal(fx.view.problemShown, true);
  await fx.answer(https);
  assert.equal(fx.notice.hidden, true);
  assert.equal(fx.view.problemShown, false);
  assert.deepEqual(fx.labels(), []);
  assert.equal(fx.note.textContent, "");
  await fx.answer(outage("certificate_untrusted"));
  assert.deepEqual(fx.labels(), ["Switch this window to \u201cOffice SSH\u201d (SSH)", "Open Settings"]);
  assert.deepEqual(fx.asked, [1, 1]);
  assert.deepEqual(fx.selected, []);
});

test("the offer follows the saved connections after Settings closes, and no poll reads them", async () => {
  let saved = [];
  const fx = noticeFixture({first: outage("connection_failed"), alternatives: () => saved});
  await fx.settle();
  const offered = (...names) => [...names.map(name => "Switch this window to \u201c" + name + "\u201d (SSH)"), "Open Settings"];
  let reads = 1;
  // Added, renamed, a second one, and all removed, while the same failure stays up.
  for (const next of [[OFFICE], [{...OFFICE, name: "Lab SSH"}], [OFFICE, {id: "b", name: "B", transport: "ssh"}], []]) {
    const before = fx.labels();
    saved = next;
    fx.clock.now += 3_600_000;
    await fx.answer(outage("connection_failed"));
    assert.equal(fx.asked.length, reads);
    assert.deepEqual(fx.labels(), before);
    fx.view.refreshOffers();
    await fx.settle();
    assert.equal(fx.asked.length, ++reads);
    assert.deepEqual(fx.labels(), offered(...next.map(({name}) => name)));
  }
  assert.equal(fx.note.textContent, "");
  // Of two reads only the later one counts.
  const pending = [];
  saved = new Promise(resolve => pending.push(resolve));
  fx.view.refreshOffers();
  saved = [OFFICE];
  fx.view.refreshOffers();
  await fx.settle();
  pending[0]([]);
  await fx.settle();
  assert.deepEqual(fx.labels(), offered("Office SSH"));
  // Without a failure, or for a Local one, Settings can close as often as it likes.
  reads = fx.asked.length;
  for (const answer of [https, outage("connection_failed", local)]) {
    await fx.answer(answer);
    fx.view.refreshOffers();
  }
  assert.equal(fx.asked.length, reads);
  const script = await readFile(new URL("console.js", consoleDirectory), "utf8");
  assert.match(script, /get\("app-settings"\)\.addEventListener\("close", \(\) => destination\.refreshOffers\(\)\);/);
});

test("a failed read of the saved connections is repeated by a later poll, not by every poll", async () => {
  let fails = true;
  const fx = noticeFixture({first: outage("connection_failed"), alternatives: () => {
    if (fails) throw new Error("unavailable");
    return [OFFICE];
  }});
  await fx.settle();
  const poll = async at => { fx.clock.now = at; await fx.answer(outage("connection_failed")); return fx.asked.length; };
  assert.equal(await poll(29_999), 1);
  assert.equal(await poll(30_000), 2);
  assert.equal(await poll(59_999), 2);
  fails = false;
  assert.equal(await poll(60_000), 3);
  const offer = ["Switch this window to \u201cOffice SSH\u201d (SSH)", "Open Settings"];
  assert.deepEqual(fx.labels(), offer);
  assert.equal(await poll(900_000), 3);
  // An older read that fails after a newer one was answered asks for no repeat.
  let refuse;
  fails = false;
  const answers = [new Promise((_, reject) => { refuse = reject; }), [OFFICE]];
  const fy = noticeFixture({first: outage("connection_failed"), alternatives: () => answers.shift()});
  await fy.settle();
  fy.view.refreshOffers();
  await fy.settle();
  refuse(new Error("unavailable"));
  await fy.settle();
  fy.clock.now = 900_000;
  await fy.answer(outage("connection_failed"));
  assert.equal(fy.asked.length, 2);
  assert.deepEqual(fy.labels(), offer);
  // An error after Settings closed keeps the offer that is on screen.
  fails = true;
  fx.view.refreshOffers();
  await fx.settle();
  assert.deepEqual(fx.labels(), offer);
});

test("reading the offers again clears the line about an earlier refused switch, not a running one", async () => {
  const fx = noticeFixture({first: outage("connection_failed"), alternatives: [OFFICE]});
  await fx.settle();
  const refuse = fx.holdSelect();
  await fx.click("Switch this window to \u201cOffice SSH\u201d (SSH)");
  const running = fx.result.textContent;
  assert.match(running, /^Opening /);
  fx.view.refreshOffers();
  await fx.settle();
  assert.equal(fx.result.textContent, running);
  refuse("unavailable");
  await fx.settle();
  assert.match(fx.result.textContent, /could not switch/);
  await fx.answer(outage("connection_failed"));
  assert.match(fx.result.textContent, /could not switch/, "a poll keeps it");
  fx.view.refreshOffers();
  await fx.settle();
  assert.equal(fx.result.textContent, "");
});

test("a new offer keeps the keyboard focus in the notice", async () => {
  let saved = [OFFICE];
  const fx = noticeFixture({first: outage("connection_failed"), alternatives: () => saved});
  await fx.settle();
  const document = {};
  const focus = index => {
    for (const button of fx.actions.children) button.ownerDocument = document;
    document.activeElement = fx.actions.children[index];
  };
  const focused = [];
  const {replaceChildren} = fx.actions;
  fx.actions.replaceChildren = function(...nodes) {
    for (const node of nodes) node.focus = () => focused.push(node.textContent);
    replaceChildren.apply(this, nodes);
  };
  const update = async next => { saved = next; fx.view.refreshOffers(); await fx.settle(); };
  focus(1);
  await update([OFFICE, {id: "b", name: "B", transport: "ssh"}]);
  assert.deepEqual(focused, ["Open Settings"]);
  focus(1);  // The connection that is removed next.
  await update([OFFICE]);
  assert.deepEqual(focused, ["Open Settings", "Open Settings"]);
  document.activeElement = null;
  await update([]);
  assert.equal(focused.length, 2, "focus elsewhere is left alone");
});

test("a refused switch is reported and leaves the offer usable", async () => {
  for (const [code, text] of [["switching", "TeamUp is already opening a connection."],
    ["access_denied", "TeamUp could not switch connections. Open Settings to choose a connection."]]) {
    const fx = noticeFixture({first: outage("connection_failed"), alternatives: [OFFICE]});
    await fx.settle();
    // What a screen reader reads as the button's description.
    const described = () => {
      const id = fx.actions.children[0].attributes["aria-describedby"];
      return [fx.note, fx.result].find(line => line.id === id)?.textContent;
    };
    const warning = /TeamUp cannot check whether it leads to the same TeamUp Server\.$/;
    assert.match(described(), warning);
    assert.equal(fx.result.textContent, "");
    const refuse = fx.holdSelect();
    await fx.click("Switch this window to \u201cOffice SSH\u201d (SSH)");
    assert.equal(fx.result.textContent, "Opening \u201cOffice SSH\u201d\u2026");
    assert.match(described(), warning);
    refuse(code);
    await fx.settle();
    assert.equal(fx.result.textContent, text);
    assert.match(described(), warning);
    assert.ok(fx.actions.children.every(child => child.attributes["aria-disabled"] === "false"));
    assert.ok(!fx.result.textContent.includes(code) || code === "switching");
  }
});

test("a recheck asks again only on a host that publishes the route", async () => {
  const fx = fixture(https);
  await fx.settle();
  const before = fx.reads.length;
  await fx.view.recheck();
  assert.equal(fx.reads.length, before + 1);
  const absent = fixture(failed(404));
  await absent.settle();
  const asked = absent.reads.length;
  await absent.view.recheck();
  assert.equal(absent.reads.length, asked);
});

test("the page shows the notice under the Live status and rechecks after sign-in and Workspace answers", async () => {
  const html = await readFile(new URL("index.html", consoleDirectory), "utf8");
  const notices = /<div class="console-notices">([\s\S]*?)\n    <\/div>/.exec(html)?.[1];
  assert.match(notices, /<div id="connection-problem"[^>]* hidden>\s*<span id="connection-problem-text" role="status"><\/span>\s*<span id="connection-problem-actions"[^>]*><\/span>\s*<small id="connection-problem-note" role="status"><\/small>\s*<small id="connection-problem-result" role="status"><\/small>\s*<\/div>/);
  const script = await readFile(new URL("console.js", consoleDirectory), "utf8");
  const wiring = /destinationPanel\(\{[\s\S]*?\n\}\);/.exec(script)?.[0];
  // The offer uses the settings bridge's list and select, and only on a desktop with Settings.
  assert.match(wiring, /desktop && location\.hash !== "#no-host-settings" \? \{\s*alternatives: connectionAlternatives,\s*select: selectConnection,/);
  const submit = /get\("sign-in-form"\)\.addEventListener\("submit"[\s\S]*?\n\}\);/.exec(script)?.[0];
  // The line points at the notice only when the notice is on screen.
  assert.match(submit, /await destination\.recheck\(\);\s*status\.textContent = problem \? signInProblem\(result\.failure, destination\.problemShown\)/);
  assert.match(submit, /finally \{[\s\S]*destination\.recheck\(\)/);
  // The rejection line is still chosen by the state alone.
  assert.match(script, /wrong_credentials: "Wrong username or password\."/);
  assert.equal(script.match(/void destination\.recheck\(\);/g).length, 3);
});

test("the offer never says that the SSH connection leads to the same Server", async () => {
  // A saved SSH connection can belong to another team's Server, and TeamUp
  // compares nothing between the two, so the offer has to say so.
  const fx = noticeFixture({first: outage("connection_failed"), alternatives: [
    {id: "other", name: "Another team", transport: "ssh"}, OFFICE,
  ]});
  await fx.settle();
  assert.deepEqual(fx.labels(), ["Switch this window to \u201cAnother team\u201d (SSH)",
    "Switch this window to \u201cOffice SSH\u201d (SSH)", "Open Settings"]);
  assert.match(fx.note.textContent,
    /Each SSH connection uses its own sign-in, and TeamUp cannot check whether it leads to the same TeamUp Server\.$/);
  // The failed address is named only in the message about it, never beside the offer.
  assert.ok(!(fx.labels().join() + fx.note.textContent).includes("team.example.com"));
});

test("a poll with the same answer keeps the very same buttons, so the keyboard focus stays", async () => {
  const fx = noticeFixture({first: outage("connection_failed"), alternatives: [OFFICE]});
  await fx.settle();
  const before = [...fx.actions.children];
  assert.equal(before.length, 2);
  let announced = 0;
  let words = fx.message.textContent;
  Object.defineProperty(fx.message, "textContent", {get: () => words, set(value) { announced++; words = value; }});
  for (let i = 0; i < 3; i++) await fx.answer(outage("connection_failed"));
  assert.ok(fx.actions.children.every((button, index) => button === before[index]));
  assert.equal(announced, 0, "a screen reader hears the message once");
  // Another class changes the words, not the buttons.
  await fx.answer(outage("certificate_untrusted"));
  assert.equal(announced, 1);
  assert.ok(fx.actions.children.every((button, index) => button === before[index]));
  // Nor does a click: the buttons say that they are busy and stay focusable.
  await fx.click("Switch this window to \u201cOffice SSH\u201d (SSH)");
  assert.ok(fx.actions.children.every((button, index) => button === before[index] && !button.disabled));
  await fx.click("Open Settings");
  assert.deepEqual(fx.opened, []);
});

test("a failure at another address is a new failure with its own offer", async () => {
  const other = {profile_name: "Work", destination: {transport: "https", origin: "https://new.example.com"}};
  const fx = noticeFixture({first: outage("connection_failed", local), alternatives: [OFFICE]});
  await fx.settle();
  assert.deepEqual(fx.asked, []);
  await fx.answer(outage("connection_failed", other));
  assert.deepEqual(fx.asked, [1]);
  assert.deepEqual(fx.labels(), ["Switch this window to \u201cOffice SSH\u201d (SSH)", "Open Settings"]);
  await fx.answer(outage("connection_failed", local));
  assert.deepEqual(fx.labels(), ["Open Settings"]);
});

test("a late list of saved connections is dropped once its failure is over", async () => {
  const pending = [];
  const fx = noticeFixture({first: outage("connection_failed"), alternatives: () => new Promise(resolve => pending.push(resolve))});
  await fx.settle();
  await fx.answer(https);
  pending[0]([OFFICE]);
  await fx.settle();
  assert.deepEqual(fx.labels(), [], "nothing is offered after the recovery");
  assert.equal(fx.note.textContent, "");
  // Nor may the answer for one address appear under the next one's failure.
  await fx.answer(outage("connection_failed"));
  await fx.answer(outage("connection_failed", {...https, destination: {transport: "https", origin: "https://new.example.com"}}));
  pending[1]([{...OFFICE, id: "late", name: "Late"}]);
  await fx.settle();
  assert.deepEqual(fx.labels(), ["Open Settings"]);
  pending[2]([OFFICE]);
  await fx.settle();
  assert.deepEqual(fx.labels(), ["Switch this window to \u201cOffice SSH\u201d (SSH)", "Open Settings"]);
});

test("a refusal that arrives after its failure is over says nothing about the next one", async () => {
  const fx = noticeFixture({first: outage("connection_failed"), alternatives: [OFFICE]});
  await fx.settle();
  const refuse = fx.holdSelect();
  await fx.click("Switch this window to \u201cOffice SSH\u201d (SSH)");
  await fx.answer(https);
  assert.equal(fx.result.textContent, "");
  await fx.answer(outage("certificate_untrusted"));
  refuse("access_denied");
  await fx.settle();
  assert.equal(fx.result.textContent, "");
  assert.deepEqual(fx.labels(), ["Switch this window to \u201cOffice SSH\u201d (SSH)", "Open Settings"]);
});
