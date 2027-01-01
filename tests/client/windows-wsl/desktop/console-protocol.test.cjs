const assert = require("node:assert/strict");
const { once } = require("node:events");
const http = require("node:http");
const { resolve } = require("node:path");
const test = require("node:test");
const { CONSOLE_URL, createConsoleHandler, parseConsoleEndpoint } = require("../../../../client/windows-wsl/desktop/console-protocol.cjs");

const assets = resolve(__dirname, "../../../../client/shared/src/teamup_client/console");
const origin = "teamup://console";
const token = "a".repeat(43);

function consoleRequest(path, options, initiator = origin) {
  return Object.assign(new Request(origin + path, options), { initiatorOrigin: initiator });
}

test("serves the bundled console without a running Client", async () => {
  const handle = createConsoleHandler(assets, () => null);
  const response = await handle(new Request(CONSOLE_URL));
  assert.equal(response.status, 200);
  const html = await response.text();
  assert.match(html, /<title>TeamUp/);
  assert.match(html, /<footer[^>]*>[\s\S]*id="client-version"[\s\S]*id="server-version"[\s\S]*<\/footer>/);
  assert.match(response.headers.get("Content-Security-Policy"), /connect-src 'self'/);
  assert.match(html, /id="board-toggle"[^>]*aria-controls="board-panel"[^>]*aria-expanded="false"/);
  assert.match(html, /id="room-id"[\s\S]*id="board-panel"[^>]*hidden/);
  assert.doesNotMatch(html, /id="room-session-actions"/);
  for (const asset of ["/console-members.js", "/console-history.mjs", "/console-maintenance-notice.mjs", "/console-destination.mjs", "/console-sessions.mjs", "/console-board.js", "/console-sessions.js", "/console-focused-rooms.mjs", "/console-dms.mjs", "/console-room-share.mjs", "/console-hidden-rooms.mjs"]) {
    const script = await handle(new Request(origin + asset));
    assert.equal(script.status, 200);
    assert.equal(script.headers.get("Content-Type"), "text/javascript; charset=utf-8");
  }
  assert.equal((await handle(consoleRequest("/launch.py"))).status, 404);
  assert.equal((await handle(new Request("teamup://elsewhere/"))).status, 404);
});

test("accepts only the Client's loopback launch URL", () => {
  assert.deepEqual(parseConsoleEndpoint(`http://127.0.0.1:1234/#${token}\n`), {
    port: 1234,
    token,
  });
  for (const url of [
    `http://localhost:1234/#${token}`,
    `https://127.0.0.1:1234/#${token}`,
    `http://127.0.0.1:65536/#${token}`,
    `http://127.0.0.1:1234/extra#${token}`,
    "http://127.0.0.1:1234/",
  ]) {
    assert.throws(() => parseConsoleEndpoint(url), /Client console address/);
  }
});

test("relays named reads and writes with the main process credential", async (t) => {
  const received = [];
  const server = http.createServer(async (request, response) => {
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    received.push({
      url: request.url,
      method: request.method,
      auth: request.headers.authorization,
      origin: request.headers.origin,
      cookie: request.headers.cookie,
      body: Buffer.concat(chunks).toString(),
    });
    if (request.url === "/api/team?session=redirect") {
      response.writeHead(302, { Location: "/unexpected" });
      response.end();
      return;
    }
    response.writeHead(request.method === "POST" ? 409 : 200, {
      "Content-Type": "application/json; charset=utf-8",
      "Set-Cookie": "unexpected=1",
    });
    response.end(JSON.stringify({ state: request.method === "POST" ? "conflict" : "ready" }));
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(() => server.close());
  const { port } = server.address();
  const handle = createConsoleHandler(assets, () => ({ port, token }));

  const read = await handle(consoleRequest("/api/team?session=local", {
    headers: { Authorization: "untrusted", Cookie: "untrusted" },
  }));
  assert.equal(read.status, 200);
  assert.deepEqual(await read.json(), { state: "ready" });
  assert.equal(read.headers.get("Set-Cookie"), null);

  const roomMembers = "/api/room-members?room=01234567-89ab-4cde-8123-456789abcdef&session=local";
  const roster = await handle(consoleRequest(roomMembers));
  assert.equal(roster.status, 200);
  assert.deepEqual(await roster.json(), { state: "ready" });
  assert.equal((await handle(consoleRequest(roomMembers, { method: "POST" }))).status, 404);
  assert.equal((await handle(consoleRequest(roomMembers, {}, "https://example.com"))).status, 403);

  // Direct messages are read-only: the bridge forwards the named reads and no DM write.
  const dms = "/api/dms?session=local";
  const dmMessages = "/api/dm-messages?dm=01234567-89ab-4cde-8123-456789abcdef&session=local";
  for (const route of [dms, dmMessages]) {
    assert.equal((await handle(consoleRequest(route))).status, 200);
    assert.equal((await handle(consoleRequest(route, { method: "POST" }))).status, 404);
    assert.equal((await handle(consoleRequest(route, {}, "https://example.com"))).status, 403);
  }

  const versions = await handle(consoleRequest("/api/versions"));
  assert.equal(versions.status, 200);
  assert.deepEqual(await versions.json(), { state: "ready" });
  assert.equal((await handle(consoleRequest("/api/versions", {}, "https://example.com"))).status, 403);

  const notice = "/api/maintenance-notice";
  assert.equal((await handle(consoleRequest(notice))).status, 200);
  assert.equal((await handle(consoleRequest(notice, { method: "POST" }))).status, 404);
  assert.equal((await handle(consoleRequest(notice, {}, "https://example.com"))).status, 403);

  const archive = "/api/retired?session=retired";
  const leave = "/api/sessions/leave?session=local&room=room";
  const retire = "/api/sessions/retire?session=local";
  assert.equal((await handle(consoleRequest(archive))).status, 200);
  // Without these two, Remove and the New marks work in a browser but not in the app (joining.md).
  const removal = "/api/sessions/remove?session=local";
  const seen = "/api/sessions/seen";
  for (const action of [leave, retire, removal, seen]) {
    assert.equal((await handle(consoleRequest(action, { method: "POST" }))).status, 409);
    assert.equal((await handle(consoleRequest(action))).status, 404);
    assert.equal((await handle(consoleRequest(action, { method: "POST" }, "https://example.org"))).status, 403);
  }

  const board = "/api/room-board?room=01234567-89ab-4cde-8123-456789abcdef&session=local";
  const boardBody = JSON.stringify({ version: 1, rules: "Rules", protocol: "Protocol" });
  assert.equal((await handle(consoleRequest(board))).status, 200);
  const publish = { method: "POST", headers: { "Content-Type": "application/json" }, body: boardBody };
  const conflict = await handle(consoleRequest(board, publish));
  assert.equal(conflict.status, 409);
  assert.deepEqual(await conflict.json(), { state: "conflict" });
  assert.equal((await handle(consoleRequest(board, publish, "https://example.com"))).status, 403);
  assert.equal((await handle(consoleRequest(board, { method: "DELETE" }))).status, 404);

  const remove = "/api/room-members/remove?room=room&session=local&member=target";
  const membership = JSON.stringify({ membership_id: "a".repeat(32) });
  const removeAction = { ...publish, body: membership };
  assert.equal((await handle(consoleRequest(remove, removeAction))).status, 409);
  assert.equal((await handle(consoleRequest(remove, removeAction, "https://example.com"))).status, 403);
  assert.equal((await handle(consoleRequest(remove))).status, 404);

  const focusedScope = "?room=01234567-89ab-4cde-8123-456789abcdef&session=local";
  const focusedReads = ["/api/child-rooms", "/api/room-leadership", "/api/room-visible-to"].map(path => path + focusedScope);
  const focusedActions = ["/api/child-rooms", "/api/room-leadership", "/api/room-invitations", "/api/room-lease"].map(path => path + focusedScope)
    .concat("/api/hidden-rooms?session=local", ["grant", "revoke", "enable", "disable"].map(action => `/api/room-visible-to/${action}?room=01234567-89ab-4cde-8123-456789abcdef`));
  for (const route of focusedReads) {
    assert.equal((await handle(consoleRequest(route))).status, 200);
    assert.equal((await handle(consoleRequest(route, {}, "https://example.com"))).status, 403);
  }
  const focusedAction = { ...publish, body: JSON.stringify({ sample: "unchanged payload" }) };
  for (const route of focusedActions) {
    assert.equal((await handle(consoleRequest(route, focusedAction))).status, 409);
    assert.equal((await handle(consoleRequest(route, focusedAction, "https://example.com"))).status, 403);
  }

  const task = "/api/tasks/01234567-89ab-4cde-8123-456789abcdef/progress?room=room&session=local";
  const body = JSON.stringify({ client_progress_id: "progress-1", note: "In review" });
  const write = await handle(consoleRequest(task, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body,
  }));
  assert.equal(write.status, 409);
  assert.deepEqual(await write.json(), { state: "conflict" });

  assert.equal((await handle(consoleRequest("/api/workspace", {}, "https://example.com"))).status, 403);
  assert.equal((await handle(new Request(origin + "/api/workspace"))).status, 403);
  assert.equal((await handle(consoleRequest("/api/unknown"))).status, 404);
  const redirect = await handle(consoleRequest("/api/team?session=redirect"));
  assert.equal(redirect.status, 502);
  assert.equal(redirect.headers.get("Location"), null);

  assert.deepEqual(received, [
    ["/api/team?session=local", "GET", ""],
    [roomMembers, "GET", ""],
    [dms, "GET", ""],
    [dmMessages, "GET", ""],
    ["/api/versions", "GET", ""],
    [notice, "GET", ""],
    [archive, "GET", ""],
    [leave, "POST", ""],
    [retire, "POST", ""], [removal, "POST", ""], [seen, "POST", ""],
    [board, "GET", ""],
    [board, "POST", boardBody],
    [remove, "POST", membership],
    ...focusedReads.map(route => [route, "GET", ""]),
    ...focusedActions.map(route => [route, "POST", focusedAction.body]),
    [task, "POST", body],
    ["/api/team?session=redirect", "GET", ""],
  ].map(([url, method, body]) => ({
    url,
    method,
    auth: `Bearer ${token}`,
    origin: `http://127.0.0.1:${port}`,
    cookie: undefined,
    body,
  })));
});

test("forwards login, wake settings and archives through the authenticated loopback contract", async (t) => {
  const received = [];
  const server = http.createServer(async (request, response) => {
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    received.push({ path: request.url, method: request.method,
      auth: request.headers.authorization, origin: request.headers.origin,
      body: Buffer.concat(chunks).toString() });
    response.writeHead(200, { "Content-Type": "application/json" });
    response.end(JSON.stringify({ state: "ready" }));
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(() => server.close());
  const { port } = server.address();
  const handle = createConsoleHandler(assets, () => ({ port, token }));
  const login = { username: "alice", password: "local test password", remember: false };
  const routes = [
    ["/api/login", "GET", undefined],
    ["/api/login", "POST", login],
    ["/api/wake-settings", "GET", undefined],
    ["/api/wake-settings", "POST", { enabled: false }],
    // Owner release of interrupted Codex mentions (#951): the setting and the two session routes.
    ["/api/codex-owner-release", "GET", undefined],
    ["/api/codex-owner-release", "POST", { enabled: true }],
    ["/api/sessions/release-review?session=local&expected_member=01234567-89ab-4cde-8123-456789abcdef", "POST", {}],
    ["/api/sessions/release-chat?session=local&expected_member=01234567-89ab-4cde-8123-456789abcdef", "POST",
      { token: "e".repeat(64), no_turn_running: true, responsibility: true }],
    ["/api/room-archive?session=creator&after=room", "GET", undefined],
    ["/api/room-archive?session=creator&room=room", "POST", {}],
  ];
  for (const [path, method, payload] of routes) {
    const options = { method, ...(payload ? { headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload) } : {}) };
    assert.equal((await handle(consoleRequest(path, options, "https://example.com"))).status, 403);
    assert.equal((await handle(consoleRequest(path, options))).status, 200);
  }
  assert.deepEqual(received, routes.map(([path, method, payload]) => ({
    path, method, auth: `Bearer ${token}`, origin: `http://127.0.0.1:${port}`,
    body: payload ? JSON.stringify(payload === login ? { username: login.username, password: login.password } : payload) : "",
  })));
  const invalid = ["not JSON", "null", "[]", JSON.stringify({ ...login, remember: true }),
    JSON.stringify({ ...login, remember_scope: "a".repeat(64) }), JSON.stringify({ username: "alice" })];
  for (const body of invalid) {
    assert.equal((await handle(consoleRequest("/api/login", { method: "POST",
      headers: { "Content-Type": "application/json" }, body }))).status, 400);
  }
  assert.equal(received.length, routes.length);
  assert.equal((await handle(consoleRequest("/api/admin/session", { method: "POST" }))).status, 404);
});

for (const route of ["/api/workspace", "/api/versions"]) {
  test(`reacquires the console endpoint for ${route} after a stale launch credential`, async (t) => {
    let accepted = false;
    const server = http.createServer((_request, response) => {
      response.writeHead(accepted ? 200 : 401, { "Content-Type": "application/json" });
      response.end("{}");
    });
    server.listen(0, "127.0.0.1");
    await once(server, "listening");
    t.after(() => server.close());
    const first = Promise.resolve({ port: server.address().port, token });
    let endpoint = first;
    const handle = createConsoleHandler(assets, () => endpoint, (stale) => {
      assert.equal(stale, first);
      accepted = true;
      endpoint = Promise.resolve({ port: server.address().port, token: "b".repeat(43) });
    });

    assert.equal((await handle(consoleRequest(route))).status, 503);
    assert.equal((await handle(consoleRequest(route))).status, 200);
  });
}

test("room share operations preserve session and actor, with secrets only in the body", async t => {
  const received = [];
  const server = http.createServer(async (req, res) => {
    let body = "";
    for await (const chunk of req) body += chunk;
    received.push([req.method, req.url, body]);
    res.writeHead(200, {"Content-Type": "application/json"});
    res.end('{"state":"ready"}');
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(() => server.close());
  const handle = createConsoleHandler(assets, () => ({port: server.address().port, token}));
  const path = "/api/room-share-tokens";
  const query = "?session=local&room=247629c4-8e54-4d0e-8b25-7a8c43bf85b2&expected_member=93e57f02-b2d7-4145-a968-9f0b60319c71";
  const id = "daa42a57-731d-4772-8365-a995b5f26922";
  for (const [suffix, payload] of [
    [""], ["", {client_request_id: id, username: "account"}],
    ["/revoke", {share_id: id}], ["/redeem", {share_token: "synthetic"}],
  ]) {
    const method = payload ? "POST" : "GET";
    const url = path + suffix + query;
    const body = JSON.stringify(payload);
    const options = {method, body, headers: {"Content-Type": "application/json"}};
    assert.equal((await handle(consoleRequest(url, options, "https://example.org"))).status, 403);
    assert.equal((await handle(consoleRequest(url, options))).status, 200);
    assert.deepEqual(received.shift(), [method, url, body ?? ""]);
  }
  assert.equal((await handle(consoleRequest(path + "/redeem" + query))).status, 404);
  assert.equal(received.length, 0);
});

// First run (#571): the WSL bridge reports an absent profile so the shared
// renderer can show the connection screen.
test("the launcher's setup answer is accepted only in its exact shape", () => {
  const { parseLaunch } = require("../../../../client/windows-wsl/desktop/console-protocol.cjs");
  assert.deepEqual(parseLaunch('{"state": "setup_required", "intent": "disconnected"}\n'),
    {setupStatus: {state: "setup_required", intent: "disconnected"}});
  assert.deepEqual(parseLaunch(`http://127.0.0.1:1234/#${token}\n`), {port: 1234, token});
  for (const value of ['{"state":"ready","intent":"connected"}', '{"state":"setup_required"}',
    '{"state":"setup_required","intent":"disconnected","port":1}', "{broken", "[]"]) {
    assert.throws(() => parseLaunch(value), /setup result|valid Client console address/);
  }
});

test("an absent profile is reported as setup, and nothing is forwarded while it lasts", async () => {
  const settings = {
    handle: () => assert.fail("not a settings request"),
    destination: async read => ({profile_name: "Original TeamUp profile", destination: null, ...(await read())}),
  };
  const setup = {setupStatus: {state: "setup_required", intent: "disconnected"}};
  let endpoint = setup;
  let failing = false;
  const handle = createConsoleHandler(assets, async () => {
    if (failing) throw new Error("launcher failed");
    return endpoint;
  }, undefined, settings);
  const connection = (path = "/api/connection", initiator) => handle(consoleRequest(path, undefined, initiator));

  let response = await connection();
  assert.equal(response.status, 200);
  assert.deepEqual(await response.json(), {state: "setup_required", intent: "disconnected"});
  assert.equal(response.headers.get("Cache-Control"), "no-store");
  assert.equal((await connection("/api/connection", "https://elsewhere.test")).status, 403);
  // No Client is running: the Workspace read does not raise the startup banner.
  response = await handle(consoleRequest("/api/workspace"));
  assert.equal(response.status, 503);
  assert.deepEqual(await response.json(), {state: "unavailable"});
  assert.equal((await handle(consoleRequest("/api/login", {method: "POST"}))).status, 503);
  assert.equal((await (await handle(consoleRequest("/api/destination"))).json()).reason, "setup_required");
  // Only the exact read exists: no write, no setup operation, no query string.
  assert.equal((await handle(consoleRequest("/api/connection", {method: "POST"}))).status, 404);
  assert.equal((await handle(consoleRequest("/api/connection/setup", {method: "POST"}))).status, 404);
  assert.equal((await connection("/api/connection?profile=other")).status, 404);
  assert.equal((await connection("/api/connection?")).status, 404);

  // A failed launch can be asked again; it is not mistaken for "unmanaged".
  failing = true;
  assert.equal((await connection()).status, 503);
  failing = false;
  endpoint = null;
  assert.equal((await connection()).status, 503);
  // With a Client endpoint the route stays unpublished, as before.
  endpoint = {port: 1, token};
  response = await connection();
  assert.equal(response.status, 404);
  assert.deepEqual(await response.json(), {state: "not_found"});
});

test("with a Client endpoint the connection read answers 404 itself and the Client is not asked", async t => {
  // The WSL host has never forwarded this route: it is not among the reads it
  // proxies, and the managed-connection controls belong to the macOS host.
  // First run (#571) adds the setup answer only; a signed-in Client's Console
  // gets the same local 404 as before, which the renderer reads as "no
  // managed connection" and goes on to the Workspace.
  const received = [];
  const client = http.createServer((request, response) => {
    received.push(request.url);
    response.writeHead(200, {"Content-Type": "application/json"});
    response.end("{}");
  });
  client.listen(0, "127.0.0.1");
  await once(client, "listening");
  t.after(() => new Promise(done => client.close(done)));
  const endpoint = {port: client.address().port, token};
  for (const settings of [undefined, {handle: () => assert.fail("not a settings request")}]) {
    const handle = createConsoleHandler(assets, async () => endpoint, undefined, settings);
    const response = await handle(consoleRequest("/api/connection"));
    assert.equal(response.status, 404);
    assert.deepEqual(await response.json(), {state: "not_found"});
    // The reads it does proxy still reach the Client.
    assert.equal((await handle(consoleRequest("/api/workspace"))).status, 200);
  }
  assert.deepEqual(received, ["/api/workspace", "/api/workspace"]);
});

test("without the settings host the connection route does not exist", async () => {
  const handle = createConsoleHandler(assets, () => assert.fail("no launch"));
  assert.equal((await handle(consoleRequest("/api/connection"))).status, 404);
});
