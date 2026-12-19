const assert = require("node:assert/strict");
const { once } = require("node:events");
const { mkdir, writeFile, mkdtemp, readdir, readFile, rm } = require("node:fs/promises");
const { createServer } = require("node:http");
const { tmpdir } = require("node:os");
const { dirname, join } = require("node:path");
const { setImmediate: tick } = require("node:timers/promises");
const test = require("node:test");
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

test("helper receives credential only on stdin, including persistent serve", async () => {
  const script = `
    let raw = "";
    function check() {
      const {values, op} = JSON.parse(raw);
      if (!values.credential || JSON.stringify([process.argv, process.execArgv, process.env])
          .includes(values.credential)) process.exit(2);
      console.log(JSON.stringify(op === "serve"
        ? {endpoint:"fake",profile:"fake"} : {state:"ready"}));
    }
    process.stdin.on("data", chunk => { raw += chunk; if (raw.endsWith("\\n")) check(); });
    process.stdin.on("end", () => { if (!raw.endsWith("\\n")) check(); });
  `;
  for (const op of ["test", "create", "serve"]) {
    const result = await manager.runHelper([process.execPath, "-e", script], {op, values: fields});
    if (op === "serve") {
      const closed = once(result.child, "close");
      result.child.stdin.end();
      assert.equal((await closed)[0], 0);
    } else assert.equal(result.state, "ready");
  }
});

for (const provider of ["slack", "feishu"]) {
  test(provider + " preserves the unified binding across switching and failed launch", async t => {
    const directory = await mkdtemp(join(tmpdir(), "native-"));
    t.after(() => rm(directory, {recursive:true, force:true}));
    const storage = {
      isEncryptionAvailable: () => false,
      encryptString: value => Buffer.from(value),
      decryptString: value => value.toString(),
    };
    let chatRequests = 0;
    const server = createServer((req, res) => {
      chatRequests++;
      res.writeHead(200, {"content-type":"application/json"});
      res.end(JSON.stringify({ chat: req.headers.authorization === "Bearer " + "a".repeat(43) }));
    });
    server.listen(0, "127.0.0.1");
    await once(server, "listening");
    t.after(() => server.close());
    let restarts = 0, stops = 0, failed = true, attached = 0;
    const {NativeClients} = require("../../../../client/windows/native-desktop/native-client.cjs");
    const daemon = createServer((req, res) => {
      res.writeHead(200, {"content-type":"application/json"});
      res.end(JSON.stringify({member:req.headers.authorization === "Bearer " + "b".repeat(43) ? "bound" : null}));
    });
    daemon.listen(0, "127.0.0.1");
    await once(daemon, "listening");
    t.after(() => daemon.close());
    function attach() {
      const clients = new NativeClients("fixture", async () => {
        attached++;
        return {stdout:"http://127.0.0.1:" + daemon.address().port + "/#" + "b".repeat(43)};
      });
      return {handle: (req, url) => clients.call({key:"bound",config:"fixture.json"}, req, url)};
    }
    let delayed;
    const options = {
      directory, storage, python: process.execPath, restart: () => restarts++,
      manager: {...manager, runHelper: async (command, input) => {
        assert.equal(command[0], process.execPath);
        if (input.op === "describe") return {providers:[
          {id:"server",mode:"native"},
          {id:provider,mode:"chat",fields:[{id:"room"},{id:"credential",type:"password"}]},
        ]};
        assert.deepEqual(input.values, fields);
        if (input.op === "serve") {
          if (delayed) await delayed;
          if (failed) throw new Error("synthetic failure");
          return {endpoint:"http://127.0.0.1:" + server.address().port + "/#" + "a".repeat(43),
            profile:"fixture", child:{once(){}, stdin:{end(){ stops++; }}}};
        }
        return {state:"ready"};
      }},
    };
    async function open() {
      const settings = await nativeSettings(options);
      const handle = connectionHandler("", settings, attach());
      const send = async input => (await handle(request(input))).json();
      const view = () => handle(request(null, origin, "/api/workspace"));
      return {handle, send, view, list:await send({op:"list"})};
    }
    const wsl = await manager.createSettings({
      directory, base:"unified", namespace:"default", storage, actions:{},
      invoke: async () => ({providers:[{id:"wsl",mode:"chat",fields:[]}],state:"ready"}),
      restart: () => {},
    });
    await wsl.handle(request({op:"list"}));
    await wsl.handle(request({op:"save",name:"wsl",provider:"wsl",fields:{}}));
    const [file] = await readdir(directory);
    const before = await readFile(join(directory, file));
    const original = await open();
    assert.equal(original.list.profiles.length, 1);
    assert.deepEqual(original.list.providers.map(p => p.id), [provider]);
    assert.equal((await original.handle(request({op:"list"}, "https://foreign"))).status, 403);
    assert.equal((await original.handle(request({op:"list"}, origin, "/api/settings?extra"))).status, 403);
    assert.equal(attached, 0);
    assert.deepEqual(await (await original.view()).json(), {member:"bound"});
    const form = {provider, fields, name:"test"};
    assert.equal((await original.send({...form, op:"test"})).state, "ready");
    assert.equal((await original.send({...form, op:"save"})).error, "secure_storage_unavailable");
    assert.deepEqual(await readdir(directory), [file]);
    storage.isEncryptionAvailable = () => true;
    assert.equal((await original.send({...form, op:"save"})).state, "switching");
    await tick();
    assert.equal(restarts, 1);
    const chat = await open();
    assert.equal(JSON.stringify(chat.list).includes(fields.credential), false);
    assert.equal((await chat.view()).status, 503);
    assert.equal(attached, 1);
    failed = false;
    assert.deepEqual(await (await chat.view()).json(), {chat:true});
    assert.equal((await chat.send({op:"select",id:"default"})).state, "switching");
    await tick();
    assert.equal(stops, 1);
    assert.equal(restarts, 2);
    const restored = await open();
    assert.deepEqual(await (await restored.view()).json(), {member:"bound"});
    assert.equal(attached, 2);
    assert.equal((await readdir(directory)).length, 2);
    const saved = restored.list.profiles[1].id;
    await restored.send({op:"select",id:saved});
    const pending = await open();
    let resolve;
    delayed = new Promise(done => { resolve = done; });
    const readers = [pending.view(), pending.view()];
    await tick();
    await pending.send({op:"select",id:"default"});
    resolve();
    assert.deepEqual((await Promise.all(readers)).map(r => r.status), [503, 503]);
    assert.equal(chatRequests, 1);
    assert.equal(stops, 2);
    const back = await open();
    await back.send({op:"select",id:saved});
    options.manager = manager;
    options.python = join(directory, "missing.exe");
    const missing = await open();
    assert.deepEqual(missing.list.providers, []);
    assert.equal((await missing.view()).status, 503);
    assert.equal((await missing.send({op:"select",id:"default"})).state, "switching");
    assert.deepEqual(await (await (await open()).view()).json(), {member:"bound"});
    assert.deepEqual(await readFile(join(directory, file)), before);
  });
}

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
