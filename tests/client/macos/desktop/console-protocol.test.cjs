const assert = require("node:assert/strict");
const { once } = require("node:events");
const { mkdtemp, rm } = require("node:fs/promises");
const http = require("node:http");
const { join, resolve } = require("node:path");
const test = require("node:test");
const { CONSOLE_URL, createConsoleHandler, parseConsoleEndpoint, requestPrivateConnection } = require("../../../../client/macos/desktop/console-protocol.cjs");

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

  const scoped = "?room=01234567-89ab-4cde-8123-456789abcdef&session=local";
  const leadership = "/api/room-leadership" + scoped;
  assert.equal((await handle(consoleRequest(leadership))).status, 200);
  assert.equal((await handle(consoleRequest(leadership, { method: "POST" }))).status, 409);
  assert.equal((await handle(consoleRequest(leadership, { method: "POST" }, "https://example.com"))).status, 403);
  const children = "/api/child-rooms" + scoped;
  assert.equal((await handle(consoleRequest(children))).status, 200);
  assert.equal((await handle(consoleRequest(children, { method: "POST" }))).status, 409);
  for (const write of ["/api/room-invitations" + scoped, "/api/room-lease" + scoped]) {
    assert.equal((await handle(consoleRequest(write))).status, write.startsWith("/api/room-invitations?") ? 200 : 404);
    assert.equal((await handle(consoleRequest(write, { method: "POST" }, "https://example.com"))).status, 403);
    assert.equal((await handle(consoleRequest(write, { method: "DELETE" }))).status, 404);
    assert.equal((await handle(consoleRequest(write, { method: "POST" }))).status, 409);
  }
  // Hidden rooms (client-console.md#hidden-rooms-795): one read and three writes.
  const visibleTo = "/api/room-visible-to" + scoped;
  assert.equal((await handle(consoleRequest(visibleTo))).status, 200);
  assert.equal((await handle(consoleRequest(visibleTo, { method: "POST" }))).status, 404);
  const listed = "?room=01234567-89ab-4cde-8123-456789abcdef";
  for (const write of ["/api/hidden-rooms?session=local", "/api/room-visible-to/grant" + listed, "/api/room-visible-to/revoke" + listed,
    "/api/room-visible-to/enable" + listed, "/api/room-visible-to/disable" + listed]) {
    assert.equal((await handle(consoleRequest(write))).status, 404);
    assert.equal((await handle(consoleRequest(write, { method: "POST" }, "https://example.com"))).status, 403);
    assert.equal((await handle(consoleRequest(write, { method: "POST" }))).status, 409);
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

  // Owner release of interrupted Codex mentions (#951): the setting is read and written, the two
  // session routes are written only. Every one is relayed like the other named routes, with the
  // expected member beside the session, and refused from another origin.
  const expectedMember = "expected_member=01234567-89ab-4cde-8123-456789abcdef";
  const releaseReview = `/api/sessions/release-review?session=local&${expectedMember}`;
  const releaseChat = `/api/sessions/release-chat?session=local&${expectedMember}`;
  const json = (payload) => ({ method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) });
  const releaseRoutes = [
    ["/api/codex-owner-release", {}],
    ["/api/codex-owner-release", json({ enabled: true })],
    [releaseReview, json({})],
    [releaseChat, json({ token: "e".repeat(64), no_turn_running: true, responsibility: true })],
  ];
  for (const [path, options] of releaseRoutes) {
    assert.equal((await handle(consoleRequest(path, options, "https://example.org"))).status, 403, path);
    // The stub Client answers 409 to every write it receives (line 71 above); a read answers 200.
    const relayed = (await handle(consoleRequest(path, options))).status;
    assert.equal(relayed, options.method === "POST" ? 409 : 200, path);
    assert.ok(received.some((r) => r.url === path && r.method === (options.method || "GET")), path);
  }
  for (const path of [releaseReview, releaseChat]) {
    assert.equal((await handle(consoleRequest(path))).status, 404, path);  // never a read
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
    [leadership, "GET", ""],
    [leadership, "POST", ""],
    [children, "GET", ""],
    [children, "POST", ""],
    ["/api/room-invitations" + scoped, "GET", ""],
    ["/api/room-invitations" + scoped, "POST", ""],
    ["/api/room-lease" + scoped, "POST", ""],
    [visibleTo, "GET", ""],
    ["/api/hidden-rooms?session=local", "POST", ""],
    ["/api/room-visible-to/grant" + listed, "POST", ""],
    ["/api/room-visible-to/revoke" + listed, "POST", ""],
    ["/api/room-visible-to/enable" + listed, "POST", ""],
    ["/api/room-visible-to/disable" + listed, "POST", ""],
    ["/api/versions", "GET", ""],
    [notice, "GET", ""],
    [archive, "GET", ""],
    [leave, "POST", ""],
    [retire, "POST", ""], [removal, "POST", ""], [seen, "POST", ""],
    ["/api/codex-owner-release", "GET", ""],
    ["/api/codex-owner-release", "POST", JSON.stringify({ enabled: true })],
    [releaseReview, "POST", "{}"],
    [releaseChat, "POST", JSON.stringify({ token: "e".repeat(64), no_turn_running: true, responsibility: true })],
    [board, "GET", ""],
    [board, "POST", boardBody],
    [remove, "POST", membership],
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

test("relays sign-in from the local console to the private socket only", async (t) => {
  let calls = 0;
  const directory = await mkdtemp("/tmp/teamup-console-");
  const loginSocket = join(directory, "login.sock");
  const server = http.createServer((request, response) => {
    assert.equal(request.url, "/api/login");
    assert.equal(request.method, "GET");
    response.setHeader("Content-Type", "application/json");
    response.end(JSON.stringify({state: "sign_in_required"}));
  });
  const login = http.createServer(async (request, response) => {
    calls += 1;
    assert.equal(request.url, "/api/login");
    assert.equal(request.headers.authorization, `Bearer ${token}`);
    assert.equal(request.headers.origin, `http://127.0.0.1:${server.address().port}`);
    response.setHeader("Content-Type", "application/json");
    assert.equal(request.method, "POST");
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    assert.equal(Buffer.concat(chunks).toString(), body);
    response.writeHead(401);
    response.end(JSON.stringify({state: "wrong_credentials"}));
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  login.listen(loginSocket);
  await once(login, "listening");
  t.after(async () => {
    server.close();
    login.close();
    await rm(directory, {recursive: true});
  });
  const handle = createConsoleHandler(assets, () => ({port: server.address().port, token, loginSocket}));
  const body = JSON.stringify({username: "alice", password: "example password"});
  const options = {method: "POST", headers: {"Content-Type": "application/json"}, body};

  assert.equal((await handle(consoleRequest("/api/login", options, "https://example.com"))).status, 403);
  assert.deepEqual(await (await handle(consoleRequest("/api/login"))).json(), {state: "sign_in_required"});
  const rejected = await handle(consoleRequest("/api/login", options));
  assert.equal(rejected.status, 401);
  assert.deepEqual(await rejected.json(), {state: "wrong_credentials"});
  assert.equal(calls, 1);
});

test("relays room previews only to the private Client listener", async (t) => {
  const directory = await mkdtemp("/tmp/teamup-console-");
  const loginSocket = join(directory, "login.sock");
  const route = "/api/room-previews?after=epoch-2";
  const login = http.createServer((request, response) => {
    assert.equal(request.url, route);
    assert.equal(request.headers.authorization, `Bearer ${token}`);
    response.writeHead(200, {"Content-Type": "application/json"});
    response.end(JSON.stringify({state: "ready", revision: "epoch-3", scopes: [], previews: []}));
  });
  login.listen(loginSocket);
  await once(login, "listening");
  t.after(async () => {
    login.close();
    await rm(directory, {recursive: true});
  });
  const endpoint = () => ({port: 1, token, loginSocket});
  const handle = createConsoleHandler(assets, endpoint, undefined, {grant: () => undefined});
  assert.equal((await handle(consoleRequest(route, {}, "https://example.com"))).status, 403);
  assert.equal((await handle(consoleRequest(route, {method: "POST"}))).status, 404);
  assert.equal((await createConsoleHandler(assets, endpoint)(consoleRequest(route))).status, 404);
  const result = await handle(consoleRequest(route));
  assert.equal(result.status, 200);
  assert.equal((await result.json()).revision, "epoch-3");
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

test("remembered sign-in stays on the desktop side of the bridge", async (t) => {
  const nativeLogin = require("../../../../client/macos/desktop/console-login.cjs");
  const profile = "/private/test/teamup.json";
  let remember_scope = "b".repeat(64);
  const credentials = {username: "alice", password: "desktop test password"};
  const writes = [];
  let saved = null;
  const store = {
    get: async (path) => {
      assert.equal(path, profile);
      return saved;
    },
    put: async (path, value) => {
      assert.equal(path, profile);
      writes.push("put");
      saved = value;
    },
    forget: async (path) => {
      assert.equal(path, profile);
      writes.push("forget");
      saved = null;
    },
  };
  let state = "sign_in_required";
  let loginStatus = 401;
  const calls = [];
  const directory = await mkdtemp("/tmp/teamup-console-");
  const loginSocket = join(directory, "login.sock");
  const login = http.createServer(async (request, response) => {
    response.setHeader("Content-Type", "application/json");
    assert.equal(request.headers.authorization, `Bearer ${token}`);
    if (request.method === "GET") {
      response.end(JSON.stringify({state, remember_scope}));
      return;
    }
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    calls.push(JSON.parse(Buffer.concat(chunks)));
    response.writeHead(loginStatus);
    if (loginStatus === 200 && state === "sign_in_required") {
      state = "ready";
      response.end(JSON.stringify({state, authenticated_scope: remember_scope}));
    } else {
      response.end(JSON.stringify({state: loginStatus === 401 ? "wrong_credentials" : state}));
    }
  });
  login.listen(loginSocket);
  await once(login, "listening");
  t.after(async () => {
    login.close();
    await rm(directory, {recursive: true});
  });
  const endpoint = {port: 1234, token, loginSocket};
  const manager = nativeLogin.createDesktopLogin(store, profile);
  const handle = createConsoleHandler(assets, () => endpoint, undefined, manager);
  const submit = (remember, initiator) => handle(consoleRequest("/api/login", {
    method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({...credentials, remember}),
  }, initiator));

  assert.equal((await submit(true, "https://untrusted.example")).status, 403);
  assert.equal((await submit(true)).status, 401);
  assert.deepEqual(writes, []);
  loginStatus = 200;
  const accepted = await submit(true);
  assert.equal(accepted.status, 200);
  assert.deepEqual(await accepted.json(), {state: "ready"});
  assert.deepEqual(saved, {...credentials, scope: remember_scope});
  assert.deepEqual(calls, [credentials, credentials]);
  await submit(false); // An active Client did not authenticate this submission.
  assert.deepEqual(writes, ["put"]);

  state = "sign_in_required";
  saved = {...credentials, scope: "c".repeat(64)};
  const attemptCount = calls.length;
  await manager.restore(endpoint);
  assert.equal(calls.length, attemptCount);
  assert.equal((await manager.status(endpoint)).result.remember_issue, "scope_changed");
  saved = {...credentials, scope: remember_scope};
  const scope = remember_scope;
  remember_scope = null;
  await manager.restore(endpoint);
  assert.equal(calls.length, attemptCount);
  const unavailable = await handle(consoleRequest("/api/login"));
  assert.deepEqual(await unavailable.json(), {state, remember_available: false});
  remember_scope = scope;
  const pending = await handle(consoleRequest("/api/login"));
  assert.deepEqual(await pending.json(), {state, remember_available: true});
  await manager.restore(endpoint);
  assert.deepEqual(calls.at(-1), {...credentials, remember_scope});
  assert.equal(state, "ready");

  state = "sign_in_required";
  loginStatus = 401;
  await manager.restore(endpoint);
  assert.equal(saved, null);

  loginStatus = 200;
  await submit(true);
  await manager.forget();
  assert.equal(saved, null);

  state = "sign_in_required";
  saved = {...credentials, scope};
  remember_scope = null;
  const manual = await submit(false);
  assert.deepEqual(await manual.json(), {state: "ready"});
  assert.equal(saved, null);
});

test("opens only the current operator's configured console and forwards no renderer URL", async (t) => {
  let destination = "https://teamup.example/console/";
  let launchFails = false;
  const server = http.createServer((request, response) => {
    assert.equal(request.url, "/api/access");
    assert.equal(request.method, "GET");
    assert.equal(request.headers.authorization, `Bearer ${token}`);
    response.writeHead(200, {"Content-Type": "application/json"});
    response.end(JSON.stringify(destination ? {admin_url: destination} : {}));
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(() => server.close());
  const opened = [];
  const visibility = [];
  const handle = createConsoleHandler(assets, () => ({port: server.address().port, token}),
    undefined, undefined, {
      show: (visible) => visibility.push(visible),
      open: async ({url}) => {
        if (launchFails) throw new Error("Server Console did not load");
        opened.push(url);
      },
    });
  const open = {method: "POST"};
  assert.equal((await handle(consoleRequest("/api/admin/session", open))).status, 404);
  assert.equal((await handle(consoleRequest("/api/open-admin", open, "https://example.com"))).status, 403);
  assert.equal((await handle(consoleRequest("/api/open-admin", {...open, body: "{}"}))).status, 400);
  assert.deepEqual(await (await handle(consoleRequest("/api/access"))).json(), {admin_url: destination});
  assert.deepEqual(await (await handle(consoleRequest("/api/open-admin", open))).json(), {state: "opened"});
  assert.deepEqual(opened, [destination]);
  launchFails = true;
  assert.equal((await handle(consoleRequest("/api/open-admin", open))).status, 503);
  assert.equal(visibility.at(-1), true);
  destination = "http://not-loopback.example/console/";
  assert.equal((await handle(consoleRequest("/api/open-admin", open))).status, 403);
  destination = undefined;
  assert.deepEqual(await (await handle(consoleRequest("/api/access"))).json(), {});
  assert.deepEqual(visibility, [true, true, true, false, false]);
});

test("cached Workspace is available while saved sign-in waits for the tunnel", async (t) => {
  const {createDesktopLogin} = require("../../../../client/macos/desktop/console-login.cjs");
  const scope = "b".repeat(64);
  const grant = "c".repeat(43);
  let answerLogin;
  let announceLogin;
  let workspaceStatus = 200;
  let workspaceSnapshot = {connection: "connecting", rooms: [], sessions: []};
  const loginStarted = new Promise((resolve) => { announceLogin = resolve; });
  const directory = await mkdtemp("/tmp/teamup-console-");
  const loginSocket = join(directory, "login.sock");
  const server = http.createServer(async (request, response) => {
    response.setHeader("Content-Type", "application/json");
    if (request.url === "/api/workspace") {
      assert.equal(request.headers["x-teamup-offline-grant"], grant);
      response.writeHead(workspaceStatus);
      response.end(JSON.stringify(workspaceSnapshot));
    } else if (request.method === "GET") {
      response.end(JSON.stringify({state: "sign_in_required", remember_scope: scope, offline_supported: true}));
    } else {
      const body = [];
      for await (const chunk of request) body.push(chunk);
      const credentials = JSON.parse(Buffer.concat(body));
      assert.equal(request.headers["x-teamup-offline-grant"], grant);
      assert.equal(credentials.remember_offline, true);
      answerLogin = () => response.end(JSON.stringify({state: "ready", offline_grant: grant}));
      announceLogin();
    }
  });
  server.listen(loginSocket);
  await once(server, "listening");
  t.after(async () => {
    answerLogin?.();
    server.closeAllConnections();
    server.close();
    await rm(directory, {recursive: true});
  });
  const endpoint = {port: 1234, token, loginSocket};
  const credentials = {username: "alice", password: "fixture", scope, offlineGrant: grant};
  const login = createDesktopLogin({get: async () => credentials}, "/profile.json");
  const handle = createConsoleHandler(assets, () => endpoint, undefined, login);
  const restoring = login.restore(endpoint);
  await Promise.race([loginStarted, new Promise((_, reject) => {
    const timer = setTimeout(() => reject(new Error("No automatic sign-in request")), 1_000);
    timer.unref();
  })]);
  const response = await handle(consoleRequest("/api/workspace", {
    headers: {"X-TeamUp-Offline-Grant": "renderer-supplied"},
  }));
  assert.deepEqual(await response.json(), {connection: "connecting", rooms: [], sessions: []});
  workspaceStatus = 409;
  workspaceSnapshot = {state: "sign_in_required", reason: "offline_expired"};
  const expired = await handle(consoleRequest("/api/workspace"));
  assert.equal(expired.status, 409);
  assert.deepEqual(await expired.json(), workspaceSnapshot);
  answerLogin();
  await restoring;
});


test("a rejected renewal keeps the scoped offline grant across app restarts", async (t) => {
  const {createDesktopLogin} = require("../../../../client/macos/desktop/console-login.cjs");
  const scope = "b".repeat(64);
  const grant = "c".repeat(43);
  let saved = {username: "alice", password: "fixture", scope, offlineGrant: grant};
  let state = "ready";
  let attempts = 0;
  let resolveSaved;
  const rewritten = new Promise((resolve) => { resolveSaved = resolve; });
  const directory = await mkdtemp("/tmp/teamup-console-");
  const loginSocket = join(directory, "login.sock");
  const server = http.createServer(async (request, response) => {
    response.setHeader("Content-Type", "application/json");
    if (request.url === "/api/workspace") {
      assert.equal(request.headers["x-teamup-offline-grant"], grant);
      response.end(JSON.stringify({
        connection: "connecting", reauthenticate: true,
        offline_expires_at: Math.floor(Date.now() / 1000) + 60,
        rooms: [{id: "cached-room"}], sessions: [],
      }));
    } else if (request.method === "GET") {
      response.end(JSON.stringify({state, remember_scope: scope, offline_supported: true}));
    } else {
      for await (const _chunk of request) { /* Drain the fixture request. */ }
      attempts++;
      response.writeHead(401);
      response.end(JSON.stringify({state: "wrong_credentials"}));
    }
  });
  server.listen(loginSocket);
  await once(server, "listening");
  t.after(async () => {
    server.closeAllConnections();
    server.close();
    await rm(directory, {recursive: true});
  });
  const keychain = {
    get: async () => saved,
    put: async (_profile, record) => { saved = record; resolveSaved(); },
    forget: async () => { saved = null; },
  };
  const endpoint = {port: 1234, token, loginSocket};
  const login = createDesktopLogin(keychain, "/profile.json");
  const handle = createConsoleHandler(assets, () => endpoint, undefined, login);
  await login.restore(endpoint);
  state = "sign_in_required";
  const response = await handle(consoleRequest("/api/workspace"));
  assert.equal(response.status, 200);
  assert.deepEqual((await response.json()).rooms, [{id: "cached-room"}]);
  await Promise.race([rewritten, new Promise((_, reject) => {
    const deadline = setTimeout(() => reject(new Error("Saved renewal did not preserve the grant")), 1000);
    deadline.unref();
  })]);
  assert.deepEqual(saved, {scope, offlineGrant: grant});
  const reopened = createDesktopLogin(keychain, "/profile.json");
  await reopened.restore(endpoint);
  assert.equal(reopened.grant(endpoint), grant);
  assert.equal(attempts, 1);
});

test("connection actions require the console origin and forward only named validated data", async () => {
  const endpoint = { setupRequired: true };
  const requests = [];
  const handle = createConsoleHandler(assets, () => endpoint, undefined, undefined, undefined, {
    status: async (attached) => {
      assert.equal(attached, endpoint);
      return {state: "setup_required", intent: "disconnected"};
    },
    setIntent: async (value) => { requests.push(value); return {state: "disconnected", intent: value}; },
    setup: async (settings) => { requests.push(settings); return {state: "connecting", intent: "connected"}; },
  });
  const setup = (body, initiator) => handle(consoleRequest("/api/connection/setup", {
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body),
  }, initiator));
  assert.deepEqual(await (await handle(consoleRequest("/api/connection"))).json(),
    {state: "setup_required", intent: "disconnected"});
  assert.equal((await setup({host: "team", remote_port: 8765}, "https://elsewhere.test")).status, 403);
  assert.equal((await setup({host: "team", remote_port: 8765, socket: "/tmp/other"})).status, 400);
  assert.equal((await setup({host: "-oBad", remote_port: 8765})).status, 400);
  assert.equal((await setup({host: "team", remote_port: 8765})).status, 200);
  assert.equal((await handle(consoleRequest("/api/connection?profile=other"))).status, 404);
  assert.deepEqual(requests, [{host: "team", remote_port: 8765}]);
});

test("legacy Client stays unmanaged and connection status omits private transport details", async (t) => {
  const directory = await mkdtemp("/tmp/teamup-console-");
  const loginSocket = join(directory, "login.sock");
  const endpoint = {port: 8765, token, loginSocket};
  let legacy = true;
  const listener = http.createServer((request, response) => {
    assert.equal(request.url, "/api/connection");
    assert.equal(request.headers.authorization, `Bearer ${token}`);
    assert.equal(request.headers.origin, "http://127.0.0.1:8765");
    response.writeHead(legacy ? 409 : 200, {"Content-Type": "application/json"});
    response.end(JSON.stringify(legacy ? {state: "sign_in_required"} : {
      state: "connecting",
      intent: "connected",
      error: "sanitized by the bridge",
      pid: 42,
      socket: "/tmp/private.sock",
    }));
  });
  listener.listen(loginSocket);
  await once(listener, "listening");
  t.after(async () => {
    listener.close();
    await rm(directory, {recursive: true});
  });

  assert.deepEqual(await requestPrivateConnection(endpoint), {state: "unmanaged"});
  legacy = false;
  assert.deepEqual(await requestPrivateConnection(endpoint), {state: "connecting", intent: "connected"});
});

test("password changes use only the private socket and clear Keychain after success", async (t) => {
  const {createDesktopLogin} = require("../../../../client/macos/desktop/console-login.cjs");
  const directory = await mkdtemp("/tmp/teamup-console-");
  const endpoint = {port: 1234, token, loginSocket: join(directory, "login.sock")};
  const forgotten = [];
  const manager = createDesktopLogin({forget: async (profile) => forgotten.push(profile)}, "profile");
  const server = http.createServer(async (request, response) => {
    assert.equal(request.url, "/api/password");
    assert.equal(request.method, "POST");
    assert.equal(request.headers.authorization, "Bearer " + token);
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    const body = JSON.parse(Buffer.concat(chunks));
    assert.deepEqual(Object.keys(body).sort(), ["current_password", "new_password"]);
    assert.equal(body.new_password, "new test password");
    const ok = body.current_password === "old test password";
    response.writeHead(ok ? 200 : 401, {"Content-Type": "application/json"});
    response.end(JSON.stringify({state: ok ? "ready" : "wrong_credentials"}));
  });
  server.listen(endpoint.loginSocket);
  await once(server, "listening");
  t.after(async () => {
    server.close();
    await rm(directory, {recursive: true});
  });
  const handle = createConsoleHandler(assets, () => endpoint, undefined, manager);
  assert.equal((await handle(consoleRequest("/api/password", {method: "POST"}))).status, 404);
  assert.equal(await manager.changePassword(endpoint, "wrong", "new test password"), "wrong_credentials");
  assert.deepEqual(forgotten, []);
  assert.equal(await manager.changePassword(endpoint, "old test password", "new test password"), "ready");
  assert.deepEqual(forgotten, ["profile"]);
});

for (const success of [true, false]) {
  test(`a pending restore is ${success ? "discarded after success" : "resumed after failure"}`, {timeout: 5000}, async (t) => {
    const {createDesktopLogin} = require("../../../../client/macos/desktop/console-login.cjs");
    const directory = await mkdtemp("/tmp/teamup-console-");
    const endpoint = {port: 1234, token, loginSocket: join(directory, "login.sock")};
    const events = [];
    const restored = Promise.withResolvers();
    const manager = createDesktopLogin({
      get: async () => { events.push("read"); restored.resolve(); },
      forget: async () => events.push("forget"),
    }, "profile");
    const pending = Promise.withResolvers();
    const server = http.createServer((request, response) => {
      response.setHeader("Content-Type", "application/json");
      if (request.url === "/api/password") {
        request.resume();
        pending.resolve(response);
      } else {
        response.end(JSON.stringify({state: "sign_in_required", remember_scope: "scope"}));
      }
    });
    server.listen(endpoint.loginSocket);
    await once(server, "listening");
    t.after(async () => {
      server.close();
      await rm(directory, {recursive: true});
    });
    const change = manager.changePassword(endpoint, "old test password", "new test password");
    const response = await pending.promise;
    await manager.restore(endpoint);
    assert.deepEqual(events, []);
    response.writeHead(success ? 200 : 401);
    response.end(JSON.stringify({state: success ? "ready" : "wrong_credentials"}));
    assert.equal(await change, success ? "ready" : "wrong_credentials");
    if (success) await manager.restore(endpoint);
    else await restored.promise;
    assert.deepEqual(events, success ? ["forget"] : ["read"]);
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

test("blocked saved sign-in does not hide a live session, leak diagnostics or retry on poll", async (t) => {
  const {createDesktopLogin} = require("../../../../client/macos/desktop/console-login.cjs");
  const directory = await mkdtemp("/tmp/teamup-upgrade-");
  const loginSocket = join(directory, "login.sock");
  const scope = "a".repeat(64);
  let state = "sign_in_required";
  const server = http.createServer((request, response) => {
    assert.equal(request.method, "GET");
    response.setHeader("Content-Type", "application/json");
    response.end(JSON.stringify({state, remember_scope: scope}));
  });
  server.listen(loginSocket);
  await once(server, "listening");
  t.after(async () => {
    server.closeAllConnections();
    server.close();
    await rm(directory, {recursive: true});
  });
  const endpoint = {port: 1234, token, loginSocket};
  for (const issue of ["timeout", "denied", "locked", "unknown", "scope_changed", null]) {
    let reads = 0;
    const pending = Promise.withResolvers();
    const started = Promise.withResolvers();
    const manager = createDesktopLogin({get() { reads++; started.resolve(); return pending.promise; }}, "/profile");
    const restoring = manager.restore(endpoint);
    await started.promise;
    assert.equal(manager.workspace(endpoint, 200, {connection: "live"}), null);
    const snapshot = {state};
    assert.equal(manager.workspace(endpoint, 409, snapshot).connection, "connecting");
    if (issue === "scope_changed") pending.resolve({scope: "different", password: "stale"});
    else if (issue === null) pending.resolve(null);
    else pending.reject(Object.assign(new Error("sensitive detail"), {reason: issue}));
    await restoring;
    assert.equal(manager.workspace(endpoint, 409, snapshot), null);
    const {result} = await manager.status(endpoint);
    assert.deepEqual(result, {state, remember_available: true,
      ...(issue ? {remember_issue: issue === "unknown" ? "unavailable" : issue} : {})});
    assert.equal(reads, 1);
    if (issue) {
      manager.workspace(endpoint, 200, {connection: "connecting", reauthenticate: true});
      state = "unavailable";
      await manager.restore(endpoint);
      state = "sign_in_required";
      assert.deepEqual((await manager.status(endpoint)).result, result);
      assert.equal(reads, 1);
      manager.workspace(endpoint, 409, {state, reason: "session_revoked"});
      await manager.restore({...endpoint});
      assert.equal(reads, 1);
    }
  }
});

test("a failed sign-in passes on only a fixed failure class and the saved sign-in still retries", async (t) => {
  const {createDesktopLogin} = require("../../../../client/macos/desktop/console-login.cjs");
  const profile = "/private/test/https.json";
  const scope = "d".repeat(64);
  const credentials = {username: "alice", password: "desktop test password"};
  let answer;
  const posts = [];
  const directory = await mkdtemp("/tmp/teamup-failure-");
  const loginSocket = join(directory, "login.sock");
  const login = http.createServer(async (request, response) => {
    response.setHeader("Content-Type", "application/json");
    if (request.method === "GET") {
      response.end(JSON.stringify({state: "sign_in_required", remember_scope: scope}));
      return;
    }
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    posts.push(JSON.parse(Buffer.concat(chunks)));
    const [status, body] = Array.isArray(answer) ? answer : answer();
    response.writeHead(status);
    response.end(JSON.stringify(body));
  });
  login.listen(loginSocket);
  await once(login, "listening");
  t.after(async () => {
    login.closeAllConnections();
    login.close();
    await rm(directory, {recursive: true});
  });
  const endpoint = {port: 1234, token, loginSocket};
  let saved = null;
  const manager = createDesktopLogin({
    get: async () => saved, put: async (_path, value) => { saved = value; }, forget: async () => { saved = null; },
  }, profile);
  const handle = createConsoleHandler(assets, () => endpoint, undefined, manager);
  const submit = async () => {
    const response = await handle(consoleRequest("/api/login", {
      method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(credentials),
    }));
    return [response.status, await response.json()];
  };

  for (const failure of ["connection_failed", "certificate_untrusted", "server_unavailable"]) {
    answer = [503, {state: "unavailable", failure, detail: "[SSL] raw text", remember_scope: scope}];
    assert.deepEqual(await submit(), [503, {state: "unavailable", failure}]);
  }
  // An older Client, an unknown class, raw text and a class on another state are not passed on.
  for (const [sent, expected] of [
    [[503, {state: "unavailable"}], [503, {state: "unavailable"}]],
    [[503, {state: "unavailable", failure: "CERTIFICATE_VERIFY_FAILED"}], [503, {state: "unavailable"}]],
    [[503, {state: "unavailable", failure: null}], [503, {state: "unavailable"}]],
    [[401, {state: "wrong_credentials", failure: "connection_failed"}], [401, {state: "wrong_credentials"}]],
    [[429, {state: "rate_limited", failure: "connection_failed"}], [429, {state: "rate_limited"}]],
  ]) {
    answer = sent;
    assert.deepEqual(await submit(), expected);
  }

  // The remembered sign-in keeps retrying HTTP 503 `unavailable`, with or without a class.
  saved = {...credentials, scope};
  posts.length = 0;
  const replies = [
    [503, {state: "unavailable", failure: "certificate_untrusted"}],
    [200, {state: "ready", authenticated_scope: scope}],
  ];
  answer = () => replies.shift();
  await manager.restore(endpoint);
  assert.deepEqual(posts, [{...credentials, remember_scope: scope}, {...credentials, remember_scope: scope}]);
  assert.deepEqual(replies, []);
});
