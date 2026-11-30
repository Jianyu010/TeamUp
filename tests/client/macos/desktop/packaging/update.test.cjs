const assert = require("node:assert/strict");
const { once } = require("node:events");
const { access, mkdtemp, rm } = require("node:fs/promises");
const http = require("node:http");
const { join, resolve } = require("node:path");
const test = require("node:test");

const {
  createConsoleHandler, requestUpdateStop,
} = require("../../../../../client/macos/desktop/console-protocol.cjs");

const assets = resolve(__dirname, "../../../../../client/shared/src/teamup_client/console");
const path = "/api/connection/stop-for-update";
const token = "a".repeat(43);

async function ownerSocket(t, handler) {
  const directory = await mkdtemp("/tmp/teamup-console-");
  const loginSocket = join(directory, "login.sock");
  const server = http.createServer(handler);
  server.listen(loginSocket);
  await once(server, "listening");
  t.after(async () => {
    server.close();
    await rm(directory, { recursive: true, force: true });
  });
  return { server, endpoint: { port: 1234, token, loginSocket } };
}

test("Prepare for Update uses the authenticated owner socket and waits for Client shutdown", async (t) => {
  const { server, endpoint } = await ownerSocket(t, (request, response) => {
    assert.equal(request.url, path);
    assert.equal(request.method, "POST");
    assert.equal(request.headers.authorization, `Bearer ${token}`);
    assert.equal(request.headers.origin, "http://127.0.0.1:1234");
    response.setHeader("Content-Type", "application/json");
    response.end(JSON.stringify({ state: "stopping" }));
    setTimeout(() => server.close(), 30);
  });
  assert.equal(await requestUpdateStop(endpoint), true);
  await assert.rejects(access(endpoint.loginSocket), { code: "ENOENT" });
});

test("Prepare for Update leaves legacy and independently owned Clients running", async (t) => {
  const { endpoint } = await ownerSocket(t, (_request, response) => {
    response.writeHead(404, { "Content-Type": "application/json" });
    response.end(JSON.stringify({ state: "not_found" }));
  });
  assert.equal(await requestUpdateStop({ port: endpoint.port, token }), false);
  assert.equal(await requestUpdateStop(endpoint), false);
  await access(endpoint.loginSocket);
});

test("renderer requests cannot stop the Client for an update", async () => {
  const handler = createConsoleHandler(assets, () => {
    assert.fail("renderer shutdown should never reach the Client");
  });
  const request = Object.assign(new Request("teamup://console" + path, { method: "POST" }), {
    initiatorOrigin: "teamup://console",
  });
  assert.equal((await handler(request)).status, 404);
});

test("a lost update response can be confirmed from the original owner socket", async (t) => {
  let requests = 0;
  const { server, endpoint } = await ownerSocket(t, (request) => {
    requests += 1;
    request.socket.destroy();
    setTimeout(() => server.close(), 30);
  });
  assert.equal(await requestUpdateStop(endpoint), true);
  assert.equal(requests, 1);
});

test("retry checks the previous generation before asking any Client to stop", async (t) => {
  let requests = 0;
  const previous = await ownerSocket(t, (request) => {
    requests += 1;
    request.socket.destroy();
  });
  await assert.rejects(requestUpdateStop(previous.endpoint, { timeoutMs: 30 }), {
    name: "UpdateStopUnconfirmed",
  });
  await new Promise((resolve) => previous.server.close(resolve));

  const next = await ownerSocket(t, () => {
    assert.fail("A previous update attempt must not stop the next Client");
  });
  assert.equal(await requestUpdateStop(previous.endpoint, { retry: true }), true);
  assert.equal(requests, 1);
  assert.equal(await requestUpdateStop(previous.endpoint), false);
  await access(next.endpoint.loginSocket);
});
