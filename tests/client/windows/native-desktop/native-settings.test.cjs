const assert = require("node:assert/strict");
const { mkdir, writeFile, mkdtemp, readFile, rm } = require("node:fs/promises");
const { tmpdir } = require("node:os");
const { dirname, join } = require("node:path");
const test = require("node:test");
const { createHash } = require("node:crypto");
const manager = require("../../../../client/shared/desktop/settings.cjs");
const { helperEnvironment, helperCommand, nativeSettings, connectionHandler } =
  require("../../../../client/windows/native-desktop/native-settings.cjs");

const origin = "teamup://console";
function request(input, source = origin, path = "/api/settings") {
  return Object.assign(new Request(origin + path, input && {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(input),
  }), { initiatorOrigin: source });
}
const fields = { credential: "synthetic-only", room: "fixture" };

test("helper is pinned to the chosen runtime even with another Python on PATH", () => {
  const client = join(tmpdir(), "selected", "teamup-client.exe");
  assert.equal(helperCommand(undefined, client)[0], join(dirname(client), "python.exe"));
  assert.equal(helperCommand(process.execPath, client)[0], process.execPath);
  assert.throws(() => helperCommand(undefined, "teamup-client.exe"));
  assert.throws(() => helperCommand("python.exe", client));
});

test("helper receives credential only on stdin", async () => {
  const script = `
    let raw = "";
    function check() {
      const {values, op} = JSON.parse(raw);
      if (!values.credential || JSON.stringify([process.argv, process.execArgv, process.env])
          .includes(values.credential)) process.exit(2);
      console.log(JSON.stringify({state:"ready"}));
    }
    process.stdin.on("data", chunk => { raw += chunk; if (raw.endsWith("\\n")) check(); });
    process.stdin.on("end", () => { if (!raw.endsWith("\\n")) check(); });
  `;
  for (const op of ["test", "create"]) {
    const result = await manager.runHelper([process.execPath, "-e", script], {op, values: fields});
    assert.equal(result.state, "ready");
  }
});

// A saved chat connection from an older build: it must not stop the app, it is
// listed as unsupported, only removal acts on it, and the unified Workspace
// keeps serving the Console. No connection types are offered on native Windows.
test("a saved chat record is unsupported and removable with no connection types offered", async t => {
  const directory = await mkdtemp(join(tmpdir(), "native-"));
  t.after(() => rm(directory, {recursive:true, force:true}));
  const storage = {
    isEncryptionAvailable: () => true,
    encryptString: value => Buffer.from(value),
    decryptString: value => value.toString(),
  };
  const secret = storage.encryptString(JSON.stringify(
    {id: "legacy", provider: "slack", credential: "legacy-secret"})).toString("base64");
  const key = createHash("sha256").update(JSON.stringify(["unified", "windows-native-v1"]))
    .digest("hex").slice(0, 16);
  const catalogFile = join(directory, "connections-" + key + ".json");
  const seed = async active => writeFile(catalogFile, JSON.stringify(
    {profiles: [{id: "legacy", name: "Legacy chat", provider: "slack", mode: "chat",
      fields: {room: "C1"}, secret}], active}));
  let restarts = 0;
  const helperCalls = [];
  const options = {
    directory, storage, python: process.execPath, restart: () => restarts++,
    manager: {...manager, runHelper: async (command, input) => {
      helperCalls.push(input.op);
      assert.equal(command[0], process.execPath);
      if (input.op === "describe") return {providers: [
        {id: "server", mode: "native"},
        {id: "slack", mode: "chat", fields:[{id:"room"},{id:"credential",type:"password"}]},
      ]};
      assert.deepEqual(input.values, fields);
      return {state: "ready"};
    }},
  };
  const workspaces = {handle: async () => Response.json({member: "bound"})};
  async function open(active) {
    await seed(active);
    const settings = await nativeSettings(options);
    assert.equal(settings.current.id, "default");
    const handle = connectionHandler("", settings, workspaces);
    const send = async input => (await handle(request(input))).json();
    return {handle, send, list: await send({op:"list"})};
  }

  // The selected chat record opens the original profile, not a helper serve.
  const selected = await open("legacy");
  assert.deepEqual(selected.list.providers, []);
  assert.equal(selected.list.noConnectionTypes, true);
  // No connection types are offered, so listing never starts the helper.
  assert.deepEqual(helperCalls, []);
  assert.equal(selected.list.active, "default");
  const record = selected.list.profiles.find(p => p.id === "legacy");
  assert.equal(record.mode, "chat");
  assert.equal(record.remembered, true);
  assert.ok(!JSON.stringify(selected.list).includes("legacy-secret"));
  assert.equal((await selected.handle(request({op:"list"}, "https://foreign"))).status, 403);
  assert.equal((await selected.handle(request({op:"list"}, origin, "/api/settings?extra"))).status, 403);
  const workspace = request(null, origin, "/api/workspace");
  assert.deepEqual(await (await selected.handle(workspace)).json(), {member: "bound"});
  assert.equal((await selected.send({op:"select", id:"legacy"})).error, "unsupported_connection");
  assert.equal((await selected.send({name:"Edit", op:"save", id:"legacy", provider:"slack",
    fields})).error, "unsupported_connection");
  assert.equal((await selected.send({op:"test", id:"legacy", provider:"slack", fields})).error,
    "unsupported_connection");
  assert.equal((await selected.send({name:"New", op:"save", provider:"slack", fields})).error,
    "invalid_request");
  assert.deepEqual(helperCalls, []);
  assert.equal(restarts, 0);

  // An unselected record behaves the same and only removal changes the catalog.
  const unselected = await open("default");
  assert.deepEqual(await (await unselected.handle(request(null, origin, "/api/workspace"))).json(),
    {member: "bound"});
  assert.equal((await unselected.send({op:"remove", id:"default"})).error, "invalid_request");
  assert.equal((await unselected.send({op:"remove", id:"legacy"})).state, "removed");
  assert.equal(restarts, 0);
  const stored = JSON.parse(await readFile(catalogFile, "utf8"));
  assert.deepEqual(stored, {profiles: [], active: "default"});
  assert.ok(!JSON.stringify(stored).includes("legacy-secret"));
  assert.equal((await unselected.send({op:"remove", id:"legacy"})).error, "invalid_request");

  // A missing helper still leaves the unified Workspace and the settings flows.
  options.python = join(directory, "missing.exe");
  options.manager = manager;
  const missing = await open("default");
  assert.deepEqual(missing.list.providers, []);
  assert.deepEqual(await (await missing.handle(request(null, origin, "/api/workspace"))).json(),
    {member: "bound"});
});

test("a non-default native selection still fails fast", async t => {
  const directory = await mkdtemp(join(tmpdir(), "native-"));
  t.after(() => rm(directory, {recursive:true, force:true}));
  const storage = {isEncryptionAvailable: () => true,
    encryptString: value => Buffer.from(value), decryptString: value => value.toString()};
  const key = createHash("sha256").update(JSON.stringify(["unified", "windows-native-v1"]))
    .digest("hex").slice(0, 16);
  await writeFile(join(directory, "connections-" + key + ".json"), JSON.stringify(
    {profiles: [{id: "native-record", name: "Native", provider: "server", mode: "native",
      fields: {}, config: "/fixture/client.json"}], active: "native-record"}));
  await assert.rejects(() => nativeSettings({directory, storage, python: process.execPath,
    manager, restart: () => {}}), /Unsupported native selection/);
});

test("isolated installed helper wins over a stale PATH and PYTHONPATH", async t => {
  const {execFileSync} = require("node:child_process");
  const directory = await mkdtemp(join(tmpdir(), "pinned-"));
  t.after(() => rm(directory, {recursive:true, force:true}));
  const env = helperEnvironment(process.env);
  const windows = process.platform === "win32";
  const root = join(directory, "selected");
  execFileSync(windows ? "python.exe" : "python3", ["-IB", "-m", "venv", "--without-pip", root],
    {env, windowsHide:true});
  const python = join(root, windows ? "Scripts/python.exe" : "bin/python");
  const site = execFileSync(python, ["-IB", "-c", "import sysconfig;print(sysconfig.get_path('purelib'))"],
    {env,windowsHide:true,encoding:"utf8"}).trim();
  const shadow = join(directory, "old");
  for (const [base, version] of [[site,"selected"],[shadow,"stale"]]) {
    const pkg = join(base, "teamup_client");
    await mkdir(pkg, {recursive:true});
    await writeFile(join(pkg, "__init__.py"), "");
    await writeFile(join(pkg, "settings.py"),
      "import json,sys;json.load(sys.stdin);print(json.dumps(dict(version='" + version + "',path=__file__)))");
  }
  const decoy = join(shadow, windows ? "python.exe" : "python");
  await writeFile(decoy, "must never run");
  const runtime = helperEnvironment({...env, PATH:shadow, PYTHONPATH:shadow, PYTHONHOME:shadow});
  assert.equal(runtime.PYTHONPATH, undefined);
  assert.equal(runtime.PYTHONHOME, undefined);
  const command = helperCommand(python, decoy);
  for (const environment of [runtime, {...runtime, PYTHONPATH:shadow}]) {
    const result = await manager.runHelper(command, {op:"describe"}, environment);
    assert.equal(result.version, "selected");
    assert.equal(result.path, join(site, "teamup_client", "settings.py"));
  }
});
