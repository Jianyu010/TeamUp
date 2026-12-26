const assert = require("node:assert/strict");
const {EventEmitter, once} = require("node:events");
const {mkdtemp, readFile, rm} = require("node:fs/promises");
const http = require("node:http");
const {createRequire} = require("node:module");
const {tmpdir} = require("node:os");
const {dirname, resolve} = require("node:path");
const test = require("node:test");
const {runInNewContext} = require("node:vm");

const main = resolve(__dirname, "../../../../client/macos/desktop/main.cjs");
const origin = "teamup://console";
const token = "z".repeat(43);

test("packaged Console opens with a failed launcher and can retry without losing release updates", async (t) => {
  const directory = await mkdtemp(resolve(tmpdir(), "teamup-startup-test-"));
  t.after(() => rm(directory, {recursive: true, force: true}));
  const client = http.createServer((request, response) => {
    assert.equal(request.headers.authorization, "Bearer " + token);
    response.writeHead(200, {"Content-Type": "application/json"});
    response.end(JSON.stringify({sessions: [], rooms: []}));
  });
  client.listen(0, "127.0.0.1");
  await once(client, "listening");
  t.after(() => new Promise((done) => client.close(done)));

  const version = "0.4.0";
  const release = "https://github.com/Jianyu010/TeamUp/releases";
  const download = release + "/download/v" + version + "/TeamUp-" + version + "-macos-arm64.zip";
  const opened = [];
  const launchFailure = new Error("fixture launcher could not start");
  launchFailure.code = 1;
  launchFailure.stderr = "Local log path: /private/profile/client.log";
  let launchFails = true, launches = 0, now = 0;
  let handle;
  let shown = false;
  let liveWindow;
  let quit = false;
  let errorBox;
  let message;
  let loaded;
  const app = Object.assign(new EventEmitter(), {
    isPackaged: true,
    getPath: () => directory,
    quit: () => { quit = true; },
    requestSingleInstanceLock: () => true,
    setAboutPanelOptions() {},
    whenReady: async () => {},
  });
  const browserSession = {
    protocol: {handle(_scheme, handler) { handle = handler; }},
    on() {},
    setPermissionCheckHandler() {},
    setPermissionRequestHandler() {},
  };
  const electron = {
    app,
    BrowserWindow: class extends EventEmitter {
      webContents = {on() {}, setWindowOpenHandler() {}};
      show() { shown = true; liveWindow = this; }
      isDestroyed() { return false; }
      async loadURL(url) {
        loaded = url;
        this.emit("ready-to-show");
      }
    },
    Menu: {buildFromTemplate() {}, setApplicationMenu() {}, getApplicationMenu: () => null},
    dialog: {async showOpenDialog(parent) { assert.equal(parent, liveWindow); return {filePaths:["/fixture/key"]}; }, showErrorBox(_title, detail) { errorBox = detail; }, async showMessageBox(options) { message = options.message; }},
    ipcMain: {handle() {}},
    protocol: {registerSchemesAsPrivileged() {}},
    safeStorage: {},
    session: {fromPartition: (partition) => partition !== "teamup-release-feed" ? browserSession : {
      fetch: async () => Response.json({
        schema_version: 1,
        channels: {stable: {client: [{
          version, platform: "macos", architecture: "arm64",
          commit: "a".repeat(40), sha256: "b".repeat(64), size_bytes: 1000,
          url: download, release_notes_url: release + "/tag/v" + version,
        }]}},
      }),
    }},
    shell: {async openExternal(url) { opened.push(url); }},
  };
  const localRequire = createRequire(main);
  const fakeRequire = (id) => ({
    electron,
    "./settings.cjs": localRequire("../../shared/desktop/settings.cjs"),
    "./startup.cjs": localRequire("../../shared/desktop/startup.cjs"),
    "./package.json": {teamupVersion: "0.3.0"},
    "node:perf_hooks": {performance: {now: () => now}},
    "node:child_process": {
      execFile(_command, _args, _options, callback) {
        launches++;
        if (launchFails) callback(launchFailure);
        else callback(null, {stdout: "http://127.0.0.1:" + client.address().port + "/#" + token});
      },
    },
  }[id] ?? localRequire(id));
  runInNewContext(await readFile(main, "utf8"), {
    __dirname: dirname(main), require: fakeRequire,
    process: {platform: "darwin", arch: "arm64", resourcesPath: directory},
  }, {filename: main});
  for (let i = 0; i < 100 && !loaded; i++) await new Promise(resolve => setTimeout(resolve, 5));

  assert.equal(loaded, origin + "/");
  assert.equal(shown, true);
  assert.equal(quit, false);
  assert.equal(errorBox, undefined);
  const send = (path, init) => handle(Object.assign(new Request(origin + path, init), {initiatorOrigin: origin}));
  const browse = await send("/api/settings", {
    method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify({op:"browse"}),
  });
  assert.deepEqual(await browse.json(), {path:"/fixture/key"});
  const connection = await send("/api/connection");
  assert.equal(connection.status, 503);
  assert.deepEqual(await connection.json(), {state: "unavailable"});
  const workspace = await send("/api/workspace");
  assert.equal(workspace.status, 503);
  assert.deepEqual(await workspace.json(), {state: "client_startup_failed"});
  assert.equal((await (await send("/api/desktop-updates")).json()).update.version, version);
  assert.deepEqual(await (await send("/api/desktop-updates/download", {
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({version}),
  })).json(), {state: "opened"});
  assert.deepEqual(opened, [download]);

  assert.equal(launches, 1);  // One attempt, however many requests asked.

  // A failed launch leaves no Client this window could stop for an update.
  await send("/api/settings", {
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({op: "update"}),
  });
  assert.match(message, /cannot stop this Client/);
  assert.equal(quit, false);

  launchFails = false;
  now += 1000;
  const reconnected = await send("/api/connection");
  assert.deepEqual(await reconnected.json(), {state: "unmanaged"});
  const recovered = await send("/api/workspace");
  assert.equal(recovered.status, 200);
  assert.deepEqual(await recovered.json(), {sessions: [], rooms: []});
  assert.equal(quit, false);
});

test("only closing and reopening the window retries a blocked Keychain lookup", async () => {
  const load = createRequire(main);
  const app = Object.assign(new EventEmitter(), {
    isPackaged: true, requestSingleInstanceLock: () => true, whenReady: async () => {},
    getPath: () => "/fixture", setAboutPanelOptions() {}, quit() { assert.fail("quit"); },
  });
  let current, launches = 0, reads = 0;
  class Window extends EventEmitter {
    constructor() { super(); current = this; }
    webContents = {on() {}, setWindowOpenHandler() {}};
    isMinimized() { return false; }
    show() {}
    focus() {}
    async loadURL() { this.emit("ready-to-show"); }
  }
  const protocol = {
    ...load("./console-protocol.cjs"),
    parseConsoleEndpoint: () => ({loginSocket: "fixture"}),
    requestPrivateConnection: async () => null,
    requestPrivateLogin: async () => ({result: {state: "sign_in_required", remember_scope: "demo"}}),
  };
  const login = {exports: {}};
  runInNewContext(await readFile(resolve(dirname(main), "console-login.cjs"), "utf8"), {
    module: login, require: id => id === "./console-protocol.cjs" ? protocol : load(id), AbortController,
  });
  const fake = {
    electron: {
      app, BrowserWindow: Window, protocol: {registerSchemesAsPrivileged() {}},
      session: {fromPartition: () => ({
        protocol: {handle() {}}, setPermissionCheckHandler() {}, setPermissionRequestHandler() {},
      })},
      Menu: {buildFromTemplate() {}, setApplicationMenu() {}, getApplicationMenu() { return null; }},
      ipcMain: {handle() {}}, dialog: {showErrorBox() { assert.fail("dialog"); }},
    },
    "node:os": {userInfo: () => ({homedir: "/fixture"})},
    "node:child_process": {execFile(_cmd, _args, _options, done) {
      launches++; done(null, {stdout: "synthetic"});
    }},
    "./settings.cjs": {createSettings: async () => ({config: "/fixture/profile"})},
    "./startup.cjs": load("../../shared/desktop/startup.cjs"),
    "./console-protocol.cjs": protocol,
    "./console-login.cjs": login.exports,
    "./keychain.cjs": {createKeychain: () => ({get: async () => {
      reads++;
      throw Object.assign(new Error("fixture"), {reason: "locked"});
    }})},
    "./admin-window.cjs": {createAdminWindow: () => ({})},
    "./package.json": {teamupVersion: "0.3.0"},
    "./updates/update-service.cjs": {createUpdateService: () => ({})},
  };
  runInNewContext(await readFile(main, "utf8"), {
    require: id => fake[id] ?? load(id), __dirname: dirname(main),
    process: {platform: "darwin", arch: "arm64", resourcesPath: "/fixture"},
  });
  for (const action of ["initial", "show", "reopen"]) {
    if (action === "reopen") current.emit("closed");
    if (action !== "initial") app.emit("activate");
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(launches, action === "reopen" ? 2 : 1);
    assert.equal(reads, launches);
  }
});
