const assert = require("node:assert/strict");
const {once} = require("node:events");
const http = require("node:http");
const {mkdtemp, readFile, rm, writeFile} = require("node:fs/promises");
const {tmpdir} = require("node:os");
const {join, resolve} = require("node:path");
const test = require("node:test");
const {createConsoleHandler} = require("../../../../../client/macos/desktop/console-protocol.cjs");
const servicePath = "../../../../../client/macos/desktop/updates/update-service.cjs";
const assets = resolve(__dirname, "../../../../../client/shared/src/teamup_client/console");
const feedUrl = "https://jianyu010.github.io/TeamUp/releases/v1.json";
const releases = "https://github.com/Jianyu010/TeamUp/releases";
const consoleUrl = "teamup://console";
const fallback = "0.3.0";

function asset(version, architecture = "arm64") {
  const filenameArch = architecture === "x86_64" ? "x64" : architecture;
  return {
    version,
    platform: "macos",
    architecture,
    commit: "a".repeat(40),
    sha256: "b".repeat(64),
    size_bytes: 1000,
    url: releases + "/download/v" + version + "/TeamUp-" + version + "-macos-" + filenameArch + ".zip",
    release_notes_url: releases + "/tag/v" + version,
  };
}

function catalog(stable = [], development = []) {
  return {schema_version: 1, channels: {
    stable: {client: stable, server: []},
    development: {client: development, server: []},
  }};
}

async function fixture(t, options = {}) {
  const {createUpdateService} = require(servicePath);
  const directory = await mkdtemp(join(tmpdir(), "teamup-update-test-"));
  t.after(() => rm(directory, {recursive: true, force: true}));
  const preferencePath = join(directory, "preferences", "channel.json");
  const opened = [];
  const requests = [];
  let nextResponse;
  const changeFeed = (feed) => {
    nextResponse = feed instanceof Error ? Promise.resolve(feed) : feed.arrayBuffer().then((body) => ({
      body,
      headers: feed.headers,
      status: feed.status,
    }));
  };
  changeFeed(Response.json(catalog([asset("0.4.0")], [asset("0.5.0.dev12")])));
  let endpointReads = 0;
  const setup = {
    installedVersion: fallback,
    architecture: "arm64",
    preferencePath,
    fetchFeed: async (url, init) => {
      requests.push({url, init});
      const receipt = await nextResponse;
      if (receipt instanceof Error) throw receipt;
      return new Response(receipt.body, {headers: receipt.headers, status: receipt.status});
    },
    openExternal: async (url) => { opened.push(url); },
    ...options,
  };
  const service = createUpdateService(setup);
  const handle = createConsoleHandler(assets, () => { endpointReads++; }, undefined, undefined, undefined, undefined, service);
  return {
    service,
    handle,
    preferencePath,
    requests,
    opened,
    changeFeed,
    restart: () => createUpdateService(setup),
    endpointReads: () => endpointReads,
  };
}

function request(handle, path, data, initiatorOrigin = consoleUrl) {
  return handle(Object.assign(new Request(consoleUrl + "/api/desktop-updates" + path, {
    ...(data === undefined ? {} : {method: "POST", body: JSON.stringify(data)}),
    headers: {
      ...(data === undefined ? {} : {"Content-Type": "application/json"}),
      Authorization: "Bearer teamup-secret",
      Cookie: "session=stored",
    },
  }), {initiatorOrigin}));
}

test("selects numerically newer matching platform archives for the saved channel", async (t) => {
  const {service, changeFeed} = await fixture(t, {architecture: "x64", installedVersion: "0.3.0.dev9"});
  changeFeed(Response.json(catalog(
    [asset("0.3.0", "x86_64"), asset("90.0.0")],
    [asset("0.3.0.dev12", "x86_64"), asset("100.0.0.dev1")],
  )));
  assert.deepEqual(await service.check(), {
    state: "ready", channel: "stable", installed_version: "0.3.0.dev9", update: {version: "0.3.0"},
  });
  assert.equal((await service.setChannel("preview")).update.version, "0.3.0");
  changeFeed(Response.json(catalog([], [asset("0.3.0.dev12", "x86_64")])));
  assert.equal((await service.check()).update.version, "0.3.0.dev12");
  changeFeed(Response.json(catalog([], [asset("0.3.0.dev8", "x86_64")])));
  assert.equal((await service.check()).update, null);
});

test("defaults to Stable and saves Preview outside the Client profile across restarts", async (t) => {
  const {service, preferencePath, restart} = await fixture(t);
  assert.equal((await service.check()).channel, "stable");
  assert.equal((await service.setChannel("preview")).update.version, "0.5.0.dev12");
  assert.deepEqual(JSON.parse(await readFile(preferencePath, "utf8")), {channel: "preview"});
  assert.equal((await restart().check()).channel, "preview");
  await writeFile(preferencePath, "invalid JSON");
  assert.equal((await restart().check()).channel, "stable");
});

test("fails closed on malformed, redirected, or unreachable feeds and recovers", async (t) => {
  const {handle, changeFeed, opened} = await fixture(t);
  for (const invalid of [
    Response.json({schema_version: 2}),
    Response.json(catalog([{}])),
    new Response('{"schema_version":'),
    new Response("a".repeat(1024 * 1024 + 1), {headers: {"Content-Type": "application/json"}}),
    Response.redirect("https://somewhere.example/releases/v1.json"),
    new Response("Unavailable", {status: 500}),
    new Error("could not connect"),
  ]) {
    changeFeed(Response.json(catalog([asset("0.4.0")])));
    assert.equal((await (await request(handle, "")).json()).update.version, "0.4.0");
    changeFeed(invalid);
    assert.deepEqual(await (await request(handle, "")).json(), {
      state: "unavailable", installed_version: fallback, channel: "stable", update: null,
    });
    assert.equal((await request(handle, "/download", {version: "0.4.0"})).status, 409);
  }
  assert.deepEqual(opened, []);
});

test("refuses archives with unsafe origins, paths, artifact identities or notes", async (t) => {
  const {service, changeFeed} = await fixture(t);
  const legit = asset("0.4.0");
  for (const invalid of [
    {url: legit.url.replace("https:", "http:")},
    {url: legit.url.replace("github.com", "github.com.example")},
    {url: legit.url.replace("github.com", "user:pass@github.com")},
    {url: legit.url.replace("github.com", "github.com:8443")},
    {url: legit.url.replace("/Jianyu010/TeamUp/", "/SomeoneElse/TeamUp/")},
    {url: legit.url.replace("/v0.4.0/", "/v0.3.0/")},
    {url: legit.url.replace("TeamUp-", "TeamUp-Server-")},
    {url: legit.url.replace("arm64.zip", "x64.zip")},
    {url: legit.url + "?redirect=1"},
    {url: legit.url + "#fragment"},
    {url: legit.url.replace("/download/", "/download/%2e/")},
    {release_notes_url: "file:///Applications/TeamUp.app"},
    {sha256: "mistyped"},
    {commit: "unstamped"},
    {size_bytes: 0},
  ]) {
    changeFeed(Response.json(catalog([{...legit, ...invalid}])));
    assert.equal((await service.check()).update, null, JSON.stringify(invalid));
  }
});

test("the Console bridge works before Client startup without forwarding request credentials", async (t) => {
  const {handle, changeFeed, endpointReads, requests, opened} = await fixture(t);
  assert.equal((await handle(new Request(consoleUrl + "/"))).status, 200);
  assert.equal((await handle(new Request(consoleUrl + "/console-updates.mjs"))).status, 200);
  assert.equal((await request(handle, "", undefined, "https://elsewhere.example")).status, 403);
  assert.equal((await request(handle, "?channel=preview")).status, 400);
  assert.equal((await request(handle, "/download", {version: "0.4.0"})).status, 409);
  assert.equal((await (await request(handle, "")).json()).update.version, "0.4.0");
  assert.equal(requests.length, 1);
  const [{url, init}] = requests;
  assert.equal(url, feedUrl);
  assert.equal(init.credentials, "omit");
  assert.equal(init.redirect, "error");
  assert.deepEqual([...new Headers(init.headers)], [["accept", "application/json"]]);
  assert.equal((await request(handle, "/channel", {channel: "development"})).status, 400);
  assert.equal((await request(handle, "/channel", {channel: "preview"}, "https://elsewhere.example")).status, 403);
  assert.equal((await request(handle, "/download", {version: "0.4.0", url: asset("0.4.0").url})).status, 400);
  assert.equal((await request(handle, "/download", {version: "0.5.0.dev12"})).status, 409);
  assert.equal((await request(handle, "/download", {version: "0.4.0"})).status, 200);
  assert.equal((await (await request(handle, "/channel", {channel: "preview"})).json()).update.version, "0.5.0.dev12");
  assert.equal((await request(handle, "/download", {version: "0.4.0"})).status, 409);
  assert.equal((await request(handle, "/download", {version: "0.5.0.dev12"})).status, 200);
  assert.equal((await request(handle, "/notes", {version: "0.5.0.dev12"})).status, 200);
  assert.deepEqual(opened, [asset("0.4.0").url, asset("0.5.0.dev12").url, asset("0.5.0.dev12").release_notes_url]);
  changeFeed(new Error("Internet unavailable"));
  assert.equal((await (await request(handle, "/channel", {channel: "stable"})).json()).channel, "stable");
  assert.equal(endpointReads(), 0);
});

test("a signed-in Console can check and download while its Server is unavailable", async (t) => {
  const {service, opened} = await fixture(t);
  const token = "z".repeat(43);
  const client = http.createServer((req, res) => {
    assert.equal(req.headers.authorization, "Bearer " + token);
    const login = req.url === "/api/login";
    res.writeHead(login ? 200 : 503, {"Content-Type": "application/json"});
    res.end(JSON.stringify({state: login ? "ready" : "unavailable"}));
  });
  client.listen(0, "127.0.0.1");
  await once(client, "listening");
  t.after(() => new Promise((done) => client.close(done)));
  const handle = createConsoleHandler(
    assets, () => ({port: client.address().port, token}), undefined, undefined, undefined, undefined, service,
  );
  const localRead = (path) => handle(Object.assign(new Request(consoleUrl + path), {initiatorOrigin: consoleUrl}));
  assert.deepEqual(await (await localRead("/api/login")).json(), {state: "ready"});
  assert.equal((await localRead("/api/workspace")).status, 503);
  assert.equal((await (await request(handle, "")).json()).update.version, "0.4.0");
  assert.equal((await request(handle, "/download", {version: "0.4.0"})).status, 200);
  assert.deepEqual(opened, [asset("0.4.0").url]);
});

test("first-launch SSH setup and update discovery use their own Console routes", async (t) => {
  const {service} = await fixture(t);
  let endpointReads = 0;
  const setupStatus = {state: "setup_required"};
  const handle = createConsoleHandler(
    assets,
    () => {
      endpointReads++;
      return {setupStatus};
    },
    undefined, undefined, undefined,
    {status: async (endpoint) => endpoint.setupStatus},
    service,
  );
  const get = (path) => handle(Object.assign(new Request(consoleUrl + path), {initiatorOrigin: consoleUrl}));
  assert.equal((await (await get("/api/desktop-updates")).json()).update.version, "0.4.0");
  assert.equal(endpointReads, 0);
  assert.deepEqual(await (await get("/api/connection")).json(), setupStatus);
  const workspace = await get("/api/workspace");
  assert.equal(workspace.status, 503);
  assert.deepEqual(await workspace.json(), {state: "unavailable"});
});
