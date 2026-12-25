// First run (#571): each desktop host's own main module, loaded against a
// stand-in Electron, must read the launcher's setup answer and ask the launcher
// again in place once the bridge has published the profile. The bridge and the
// protocol handler are the real ones; only Electron, the launcher process and
// the settings helper process are replaced.
const assert = require("node:assert/strict");
const {EventEmitter} = require("node:events");
const {mkdtemp, readFile, readdir, rm} = require("node:fs/promises");
const {createRequire} = require("node:module");
const {tmpdir} = require("node:os");
const {dirname, join, resolve} = require("node:path");
const test = require("node:test");
const {promisify} = require("node:util");
const {runInNewContext} = require("node:vm");

const origin = "teamup://console";
const token = "z".repeat(43);
const setupAnswer = JSON.stringify({state: "setup_required", intent: "disconnected"}) + "\n";
const address = "http://127.0.0.1:9/#" + token + "\n";
const providers = [{id: "http", mode: "native", fields: [{id: "url"}]}];
const draft = {op: "save", id: "default", provider: "http", fields: {url: "http://127.0.0.1:8765"}};

// Node gives execFile a util.promisify form that resolves {stdout, stderr}; its
// plain callback receives (error, stdout, stderr) as separate arguments.
function execFileStub(run) {
  const execFile = (_command, _args, _options, done) => {
    const {stdout, stderr = ""} = run();
    done(null, stdout, stderr);
  };
  execFile[promisify.custom] = async () => ({stderr: "", ...await run()});
  return execFile;
}

async function start(t, name, platform, replacements, hold = null, earlier = undefined) {
  const main = resolve(__dirname, "../../../../client", name, "desktop/main.cjs");
  const directory = earlier ?? await mkdtemp(join(tmpdir(), "teamup-first-run-host-"));
  t.after(() => rm(directory, {recursive: true, force: true}));
  const run = {directory, hold, launches: 0, published: false, now: 1_000_000, helper: [], restarts: 0, errors: [], notices: [], pageEvents: {}};
  const launch = () => { run.launches++; if (run.fails) throw run.fails === true ? new Error("the launcher failed") : run.fails; if (run.hold) return new Promise(done => run.hold.push(done)); return {stdout: run.published ? address : setupAnswer}; };
  const helper = async input => {
    run.helper.push(input.op);
    if (input.op === "describe") return {providers};
    if (input.op === "missing") {
      run.asked = input;
      return {state: "undecided"};
    }
    if (input.op === "setup") {
      if (run.published) return {error: "profile_exists"};
      run.published = true;
    }
    return {state: "ready"};
  };
  const app = Object.assign(new EventEmitter(), {
    isPackaged: false,
    getPath: () => directory,
    quit: () => { run.restarts++; },
    relaunch: () => { run.restarts++; },
    requestSingleInstanceLock: () => true,
    setAboutPanelOptions() {},
    setAppUserModelId() {},
    whenReady: async () => {},
  });
  const browserSession = {
    protocol: {handle(_scheme, handler) { run.handle = handler; }},
    on() {},
    setPermissionCheckHandler() {},
    setPermissionRequestHandler() {},
  };
  const electron = {
    app,
    BrowserWindow: class extends EventEmitter {
      webContents = {
        on(event, listener) { run.pageEvents[event] = listener; },
        setWindowOpenHandler() {},
        async executeJavaScriptInIsolatedWorld(_world, [{code}]) { run.notices.push(code); },
      };
      show() {}
      isDestroyed() { return false; }
      async loadURL() { run.loaded = true; this.emit("ready-to-show"); }
    },
    Menu: {buildFromTemplate() {}, setApplicationMenu() {}, getApplicationMenu: () => null},
    dialog: {showErrorBox(_title, detail) { run.errors.push(detail); }},
    ipcMain: {handle() {}},
    protocol: {registerSchemesAsPrivileged() {}},
    safeStorage: {},
    session: {fromPartition: () => browserSession},
    shell: {},
  };
  const load = createRequire(main);
  const fakes = {electron, "node:perf_hooks": {performance: {now: () => run.now}}, ...replacements({load, launch, helper, directory})};
  runInNewContext(await readFile(main, "utf8"), {
    __dirname: dirname(main), require: id => fakes[id] ?? load(id), setImmediate, Promise,
    process: {platform, arch: platform === "darwin" ? "arm64" : "x64", resourcesPath: directory, env: {
      TEAMUP_DESKTOP_CONFIG: join(directory, "client.json"),
      TEAMUP_DESKTOP_STATE_DIR: directory,
      TEAMUP_DESKTOP_RUNTIME: join(directory, "runtime"),
    }},
  }, {filename: main});
  for (let i = 0; i < 200 && !run.loaded; i++) await new Promise(done => setTimeout(done, 5));
  assert.equal(run.loaded, true);
  assert.deepEqual(run.errors, []);
  run.send = (path, body) => run.handle(Object.assign(new Request(origin + path, body && {
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body),
  }), {initiatorOrigin: origin}));
  return run;
}

async function firstRunReopensInPlace(t, name, platform, replacements) {
  const run = await start(t, name, platform, replacements);
  // The launcher's setup answer reaches the renderer as the setup state.
  const before = await run.send("/api/connection");
  assert.equal(before.status, 200);
  assert.deepEqual(await before.json(), {state: "setup_required", intent: "disconnected"});
  assert.equal(run.launches, 1);
  // The cached setup answer is reused until the profile is published.
  assert.deepEqual(await (await run.send("/api/connection")).json(), {state: "setup_required", intent: "disconnected"});
  assert.equal(run.launches, 1);

  // The renderer lists the connection types before it offers the form.
  assert.deepEqual((await (await run.send("/api/settings", {op: "list"})).json()).providers, providers);
  const saved = await run.send("/api/settings", draft);
  assert.deepEqual(await saved.json(), {state: "ready"});
  assert.deepEqual(run.helper.filter(op => op !== "describe"), ["setup"]);
  // The host neither restarts nor writes a connection catalog.
  assert.equal(run.restarts, 0);
  assert.deepEqual((await readdir(run.directory)).filter(file => file.startsWith("connections-")), []);

  // The next request asks the launcher again in place of the cached answer.
  const after = await run.send("/api/connection");
  assert.equal(run.launches, 2);
  const body = await after.json();
  assert.notEqual(body.state, "setup_required");
  return {run, after, body};
}

// A profile created outside the window, for example from a terminal (#831).
async function findsAProfileCreatedElsewhere(t, name, platform, replacements) {
  const run = await start(t, name, platform, replacements);
  const setup = async () => (await (await run.send("/api/connection")).json()).state === "setup_required";
  assert.equal(await setup(), true);
  assert.equal(run.launches, 1);
  // Quick focus events share a launch: at most one a second.
  run.now += 1000;
  for (let event = 0; event < 5; event++) {
    assert.equal(await setup(), true);
    run.now += 199;
  }
  assert.equal(run.launches, 2);
  // So do reads that arrive together.
  run.now += 1000;
  assert.deepEqual(await Promise.all([setup(), setup(), setup()]), [true, true, true]);
  assert.equal(run.launches, 3);

  // The next read finds a profile created 2 seconds after an ordinary answer.
  run.published = true;
  run.now += 2000;
  assert.equal(await setup(), false);
  assert.equal(run.launches, 4);
  // The endpoint that was found is kept.
  run.now += 60000;
  assert.equal(await setup(), false);
  assert.equal(run.launches, 4);
  assert.equal(run.restarts, 0);
}

// The renderer gives a read up after 6.5 seconds and asks again 5 seconds later:
// where every launch takes 8 seconds, the first answer must still be there. An
// answer the read may just have missed is kept too, one it surely got is not.
async function slowAnswerServesTheNextPoll(t, took, kept, name, platform, replacements) {
  const held = [];
  const run = await start(t, name, platform, replacements, held);
  while (!held.length) await new Promise(done => setImmediate(done));
  run.now += took;
  held[0]({stdout: setupAnswer});
  run.hold = null;
  await new Promise(done => setImmediate(done));
  run.now += kept - 1;
  assert.equal((await (await run.send("/api/connection")).json()).state, "setup_required");
  assert.equal(run.launches, 1);
  // It is not kept for good.
  run.published = true;
  run.now += 1;
  assert.notEqual((await (await run.send("/api/connection")).json()).state, "setup_required");
  assert.equal(run.launches, 2);
}

// A setup answer or a failure from a launch that has been replaced must not
// limit the endpoint that came after it.
async function lateAnswerIsIgnored(t, fails, name, platform, replacements) {
  const run = await start(t, name, platform, replacements);
  await run.send("/api/connection");
  await run.send("/api/settings", {op: "list"});
  run.now += 10000;
  run.hold = [];
  const replaced = run.send("/api/connection");
  run.published = true;
  assert.deepEqual(await (await run.send("/api/settings", draft)).json(), {error: "profile_exists"});
  const current = run.send("/api/connection");
  while (run.hold.length < 2) await new Promise(done => setImmediate(done));
  assert.equal(run.launches, 3);
  run.hold[0](fails ? Promise.reject(Object.assign(new Error("the launcher failed"), {code: 82})) : {stdout: setupAnswer});
  assert.equal((await (await replaced).json()).state, fails ? "unavailable" : "setup_required");
  assert.deepEqual(run.notices, []);
  run.hold[1]({stdout: address});
  assert.notEqual((await (await current).json()).state, "setup_required");
  run.now += 60000;
  run.hold = null;
  assert.notEqual((await (await run.send("/api/connection")).json()).state, "setup_required");
  assert.equal(run.launches, 3);
}

// The requests of one attempt share a failed launch; the next attempt does not.
async function failedLaunchIsShared(t, name, platform, replacements) {
  const run = await start(t, name, platform, replacements);
  await run.send("/api/connection");
  run.now += 10000;
  run.fails = run.published = true;
  for (const attempt of [2, 3]) {
    assert.equal((await run.send("/api/connection")).status, 503);
    assert.deepEqual(await (await run.send("/api/workspace")).json(), {state: "client_startup_failed"});
    assert.equal((await (await run.send("/api/destination")).json()).reason, "client_unavailable");
    assert.equal(run.launches, attempt);
    run.now += 1000;
  }
  run.fails = false;
  assert.notEqual((await run.send("/api/connection")).status, 503);
  assert.equal(run.launches, 4);
}

// Connect learned that the profile exists: the next read does not wait.
async function profileExistsAsksAgain(t, name, platform, replacements) {
  const run = await start(t, name, platform, replacements);
  assert.equal((await (await run.send("/api/connection")).json()).state, "setup_required");
  await run.send("/api/settings", {op: "list"});
  run.published = true;
  assert.deepEqual(await (await run.send("/api/settings", draft)).json(), {error: "profile_exists"});
  assert.equal(run.launches, 1);
  assert.notEqual((await (await run.send("/api/connection")).json()).state, "setup_required");
  assert.equal(run.launches, 2);
  assert.equal(run.restarts, 0);
}

// Why the Client could not start (#858): the window shows the host's own text
// for a reason the launcher reports, and nothing of what the launcher printed.
async function failedLaunchNamesTheReason(t, name, platform, replacements) {
  const run = await start(t, name, platform, replacements);
  await run.send("/api/connection");
  const printed = "/Users/alice/private <img src=x onerror=alert(1)>";
  const attempt = async failure => {
    run.now += 10000;
    run.fails = failure && Object.assign(new Error(printed), {stdout: printed, stderr: printed, ...failure});
    run.published = true;
    const answer = await run.send("/api/workspace");
    if (failure) assert.deepEqual(await answer.json(), {state: "client_startup_failed"});
    await new Promise(done => setImmediate(done));
    return run.notices.splice(0);
  };
  const expected = {81: /socket is too long/, 82: /home directory/, 83: /runtime is missing/};
  for (const [code, text] of Object.entries(expected)) {
    const notices = await attempt({code: Number(code)});
    assert.equal(notices.length, 1);
    assert.match(notices[0], text);
    assert.ok(!notices[0].includes("alice") && !notices[0].includes("<img"));
    // The repeats of the page do not write the same text again.
    assert.deepEqual(await attempt({code: Number(code)}), []);
  }
  // A page that is loaded again gets the text again.
  run.pageEvents["did-finish-load"]();
  await new Promise(done => setImmediate(done));
  assert.match(run.notices.splice(0).join(), expected[83]);

  // Every other failure brings the general message back, once.
  const others = [{code: 1}, {code: 2}, {code: "81"}, {code: 4294967295}, {code: null, killed: true, signal: "SIGTERM"},
    {code: "ERR_CHILD_PROCESS_STDIO_MAXBUFFER"}, {}];
  if (platform === "win32") others.push({code: "ENOENT"});  // wsl.exe itself is missing.
  for (const failure of others) {
    assert.equal((await attempt({code: 81})).length, 1);
    const notices = await attempt(failure);
    assert.equal(notices.length, 1, JSON.stringify(failure));
    assert.match(notices[0], /\(null\)$/);
  }
  assert.deepEqual(await attempt({code: 1}), []);
  run.pageEvents["did-finish-load"]();
  await new Promise(done => setImmediate(done));
  assert.deepEqual(run.notices, []);

  if (platform === "darwin") assert.match((await attempt({code: "ENOENT"})).join(), expected[83]);
  // So does a launch that succeeds.
  await attempt({code: 81});
  assert.match((await attempt(null)).join(), /\(null\)$/);
}

const wsl = ({load, launch, helper}) => ({
  "./launcher-command.cjs": {
    launchConsole: async ({settingsCommand}) => settingsCommand ? ["settings-helper"] : launch(),
    runtimePath: async file => file,
  },
  "../../shared/desktop/settings.cjs": {
    ...load("../../shared/desktop/settings.cjs"),
    runHelper: (_command, input) => helper(input),
  },
});
const macos = ({load, launch, helper, directory}) => ({
  "node:os": {...require("node:os"), userInfo: () => ({homedir: directory})},
  "node:child_process": {execFile: execFileStub(launch)},
  "../../shared/desktop/settings.cjs": {
    ...load("../../shared/desktop/settings.cjs"),
    runHelper: (_command, input) => helper(input),
  },
  "./console-login.cjs": {createDesktopLogin: () => ({restore: async () => {}, setPaused() {}})},
  "./keychain.cjs": {createKeychain: () => ({})},
  "./admin-window.cjs": {createAdminWindow: () => ({})},
  "./updates/update-service.cjs": {createUpdateService: () => ({})},
});

for (const [label, ...host] of [["WSL", "windows-wsl", "win32", wsl], ["macOS", "macos", "darwin", macos]]) {
  test(`the ${label} host finds a profile created elsewhere without a launch for every read`,
    t => findsAProfileCreatedElsewhere(t, ...host));
  for (const [took, kept] of [[5900, 1000], [6500, 10000], [8000, 10000]]) {
    test(`the ${label} host keeps the setup answer of a launch of ${took} ms for ${kept} ms`,
      t => slowAnswerServesTheNextPoll(t, took, kept, ...host));
  }
  test(`the ${label} host asks the launcher at once after profile_exists`,
    t => profileExistsAsksAgain(t, ...host));
  test(`the ${label} host starts the launcher once for the requests of a failed attempt`,
    t => failedLaunchIsShared(t, ...host));
  test(`the ${label} host shows its own text for the reason the launcher reports`,
    t => failedLaunchNamesTheReason(t, ...host));
  test(`the ${label} host ignores a late setup answer from a launch it replaced`,
    t => lateAnswerIsIgnored(t, false, ...host));
  test(`the ${label} host ignores a late failure of a launch it replaced`,
    t => lateAnswerIsIgnored(t, true, ...host));
}

// A named connection is selected and its profile file is gone (#763).
async function removesAMissingConnection(t, name, platform, replacements) {
  const first = await start(t, name, platform, replacements);
  const named = {op: "save", name: "Work", provider: "http", fields: draft.fields};
  await first.send("/api/settings", {op: "list"});
  assert.deepEqual(await (await first.send("/api/settings", named)).json(), {state: "switching"});
  const reopen = async () => {
    const run = await start(t, name, platform, replacements, null, first.directory);
    run.list = await (await run.send("/api/settings", {op: "list"})).json();
    return run;
  };
  const run = await reopen();
  const id = run.list.active;
  assert.deepEqual(run.list.profiles.map(row => row.name), ["Original TeamUp profile", "Work"]);
  assert.equal((await (await run.send("/api/connection")).json()).state, "setup_required");
  assert.deepEqual(await (await run.send("/api/settings", {op: "remove", id})).json(), {error: "profile_undecided"});
  assert.equal(run.restarts, 0);
  const yes = {op: "remove", id, confirm_undecided: true};
  assert.deepEqual(await (await run.send("/api/settings", yes)).json(), {state: "switching"});
  assert.deepEqual(Object.keys(run.asked), ["op", "config"]);
  assert.match(run.asked.config, /profiles.[0-9a-f]{16}.client\.json$/);
  await new Promise(done => setImmediate(done));
  // relaunch and quit.
  assert.equal(run.restarts, 2);
  const after = await reopen();
  assert.equal(after.list.active, "default");
  assert.deepEqual(after.list.profiles.map(row => row.name), ["Original TeamUp profile"]);
}

for (const [label, ...host] of [["WSL", "windows-wsl", "win32", wsl], ["macOS", "macos", "darwin", macos]]) {
  test(`the ${label} host removes the selected connection whose profile is gone and relaunches`,
    t => removesAMissingConnection(t, ...host));
}

test("the WSL host reads the launcher's setup answer and asks the launcher again after the first-run save", async t => {
  const {after, body} = await firstRunReopensInPlace(t, "windows-wsl", "win32", wsl);
  // With a Client endpoint the WSL host does not publish this route.
  assert.equal(after.status, 404);
  assert.deepEqual(body, {state: "not_found"});
});

test("the macOS host asks the launcher again after the first-run save", async t => {
  await firstRunReopensInPlace(t, "macos", "darwin", macos);
});
