const assert = require("node:assert/strict");
const {mkdtemp, readFile, readdir, rm, writeFile} = require("node:fs/promises");
const {createHash} = require("node:crypto");
const {join, resolve} = require("node:path");
const {tmpdir} = require("node:os");
const test = require("node:test");
const {createSettings} = require("../../../../client/shared/desktop/settings.cjs");
const mac = require("../../../../client/macos/desktop/console-protocol.cjs");
const win = require("../../../../client/windows-wsl/desktop/console-protocol.cjs");
const origin = "teamup://console";
const assets = resolve(__dirname, "../../../../client/shared/src/teamup_client/console");
const base = "/home/test/client.json";
const catalogFile = directory => join(directory,
  "connections-" + createHash("sha256").update(JSON.stringify([base, ""])).digest("hex").slice(0, 16) + ".json");

function request(body, source = origin, suffix = "") {
  return Object.assign(new Request(origin + "/api/settings" + suffix, {
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body),
  }), {initiatorOrigin: source});
}

async function fixture(t, overrides = {}) {
  const directory = await mkdtemp(join(tmpdir(), "teamup-settings-"));
  t.after(() => rm(directory, {recursive:true, force:true}));
  const calls = [];
  const providers = [
    {id: "native-test", mode: "native", fields:[{id:"url"},{id:"credential",type:"password"}]},
    {id: "chat-test", mode: "chat", fields:[{id:"room"}, {id:"credential", type: "password"}]},
  ];
  const storage = {isEncryptionAvailable: () => true,
    encryptString: value => Buffer.from(value), decryptString: bytes => bytes.toString()};
  const options = {
    base, directory, storage,
    actions: {password: () => calls.push("password"), forget: () => calls.push("forget")},
    invoke: async input => {
      calls.push(input);
      if (input.op === "describe") return {providers};
      if (input.values.url === "offline") return {error:"unavailable"};
      return {state:"ready"};
    },
    restart: () => calls.push("restart"),
    ...overrides,
  };
  const open = async () => {
    const settings = await createSettings(options);
    const send = async body => (await settings.handle(request(body))).json();
    const list = await send({op:"list"});
    return {settings, send, list};
  };
  return {directory, calls, options, open, ...await open()};
}

test("both desktop protocols expose settings without needing a connected Client", async t => {
  const {settings, calls} = await fixture(t);
  const fail = () => assert.fail("no upstream access");
  for (const handle of [
    mac.createConsoleHandler(assets, fail, undefined, undefined, undefined, undefined, undefined, settings),
    win.createConsoleHandler(assets, fail, undefined, settings),
  ]) {
    assert.equal((await handle(new Request(origin+"/console-settings.mjs"))).status,200);
    assert.equal((await handle(request({op:"password"}, "https://outside.invalid"))).status,403);
    assert.equal((await handle(request({op:"password"}, origin,"?x"))).status,403);
    assert.equal((await handle(request({op:"password"}))).status,200);
    assert.equal((await handle(request({op:"unknown"}))).status,200);
  }
  assert.equal(calls.filter(x => x === "password").length,2);
});

test("only one concurrent activation commits and it cannot replace the original profile", async t => {
  const {open, send, calls, directory} = await fixture(t);
  const base = {name:"Test",provider:"native-test", fields:{url:"localhost"}};
  assert.equal((await send({...base, op:"test"})).state,"ready");
  assert.equal((await send({...base, op:"save", fields:{url:"offline"}})).error,"unavailable");
  assert.deepEqual(await readdir(directory),[]);
  const results = await Promise.all([1,2].map(()=>send({...base,op:"save", config:"/untrusted"})));
  assert.deepEqual(results,[{state:"switching"},{error:"switching"}]);
  const next = await open();
  assert.match(next.settings.config,/^\/home\/test\/profiles\/[a-f0-9]{16}\/client.json$/);
  assert.equal(next.settings.config,calls.filter(x=>x.op==="create").at(-1).config);
  assert.equal((await next.send({...base,op:"save",id:"stale"})).error,"invalid_request");
  assert.equal((await next.send({op:"select",id:"default"})).state,"switching");
  assert.equal((await open()).settings.config,"/home/test/client.json");
});

test("credentials never appear in summaries or plaintext and cannot cross destinations", async t => {
  const {open, send, calls, directory, options} = await fixture(t);
  const input = {name:"Pilot", provider:"native-test",fields:{url:"localhost",credential:"fixture-secret"}};
  options.storage.isEncryptionAvailable = () => false;
  assert.equal((await send({...input,op:"save"})).error,"secure_storage_unavailable");
  options.storage.isEncryptionAvailable = () => true;
  assert.equal((await send({...input,op:"save"})).state,"switching");
  const next = await open();
  assert.ok(!JSON.stringify(next.list).includes("fixture-secret"));
  assert.equal((await next.send({op:"send",id:"default"})).error,"invalid_request");
  assert.equal((await next.send({op:"read",id:next.list.active,params:{}})).error,"invalid_request");
  assert.equal((await next.send({op:"send",id:next.list.active,params:{}})).error,"invalid_request");
  assert.equal((await next.send({op:"select",id:next.list.active})).state,"current");
  assert.equal((await open()).list.profiles[1].remembered,true);
});

test("generated backup names fit and avoid case-insensitive collisions", async t => {
  const {open, send} = await fixture(t);
  const save = (name, url, id) => ({op:"save", provider:"native-test", name, fields:{url}, id});
  const name = "A".repeat(64);
  await send(save("a".repeat(53) + " (previous)", "one"));
  await (await open()).send(save(name, "two"));
  const edit = await open();
  assert.equal((await edit.send(save(name,"three",edit.list.active))).state, "switching");
  const names = (await open()).list.profiles.map(p => p.name.toLowerCase());
  assert.equal(names.length, 4);
  assert.ok(names.every(value => value.length <= 64));
  assert.equal(new Set(names).size, names.length);
});

async function writeCatalog(directory, storage, {provider = "chat-test", mode = "chat",
    fields = {room:"C1"}, credential = "saved-secret", active}) {
  const secret = JSON.stringify({id: "chat-record", provider, credential});
  const catalog = {profiles: [{id:"chat-record", name:"Old chat", provider, mode, fields,
    secret: storage.encryptString(secret).toString("base64")}], active: active ?? "chat-record"};
  await writeFile(catalogFile(directory), JSON.stringify(catalog));
  return catalog;
}

test("a selected chat record opens the original profile without decrypting the credential", async t => {
  const {directory, open, options, calls} = await fixture(t);
  await writeCatalog(directory, options.storage, {});
  let decrypted = 0;
  const storage = options.storage;
  storage.decryptString = bytes => { decrypted++; return bytes.toString(); };
  const restored = await open();
  assert.equal(restored.settings.config, "/home/test/client.json");
  assert.equal(decrypted, 0);
  assert.equal(restored.list.active, "default");
  const record = restored.list.profiles.find(p => p.id === "chat-record");
  assert.equal(record.mode, "chat");
  assert.equal(record.remembered, true);
  assert.deepEqual(restored.list.providers.map(p => p.id), ["native-test"]);
  assert.ok(!JSON.stringify(restored.list).includes("saved-secret"));
  assert.equal(calls.filter(x => x.op === "serve").length, 0);
  assert.deepEqual(restored.list.actions, ["password", "forget"]);
});

test("select, edit and test on a chat record are refused, and a later save preserves it", async t => {
  const {directory, open, options, calls} = await fixture(t);
  const catalog = await writeCatalog(directory, options.storage, {active: "default"});
  const restored = await open();
  const id = "chat-record";
  assert.equal((await restored.send({op:"select", id})).error, "unsupported_connection");
  assert.equal((await restored.send({op:"select", id})).state, undefined);
  assert.equal((await restored.send({name:"Edited", op:"save", id, provider:"chat-test",
    fields:{room:"C2", credential:""}})).error, "invalid_request");
  assert.equal((await restored.send({op:"test", id, provider:"chat-test", fields:{room:"C2"}}))
    .error, "invalid_request");
  assert.equal(calls.filter(x => x.op === "serve").length, 0);
  await restored.send({op:"save", name:"Native", provider:"native-test", fields:{url:"localhost"}});
  const after = await open();
  const record = after.list.profiles.find(p => p.id === id);
  assert.equal(record.name, "Old chat");
  assert.deepEqual(record.fields, {room:"C1"});
  assert.equal(record.remembered, true);
  assert.equal(after.list.active, after.list.profiles.find(p => p.name === "Native").id);
  const stored = JSON.parse(await readFile(catalogFile(directory), "utf8"));
  const saved = stored.profiles.find(p => p.id === id);
  assert.equal(saved.secret, catalog.profiles[0].secret);
});

test("removing a chat record deletes it and its encrypted credential only", async t => {
  const {directory, open, options} = await fixture(t);
  await writeCatalog(directory, options.storage, {active: "default"});
  await open().then(s => s.send({op:"save", name:"Native", provider:"native-test",
    fields:{url:"localhost"}}));
  const before = JSON.parse(await readFile(catalogFile(directory), "utf8"));
  const session = await open();
  assert.equal((await session.send({op:"remove", id:"native-keep"})).error, "invalid_request");
  const native = session.list.profiles.find(p => p.name === "Native");
  assert.equal((await session.send({op:"remove", id: native.id})).error, "invalid_request");
  assert.equal((await session.send({op:"remove"})).error, "invalid_request");
  assert.equal((await session.send({op:"remove", id:"chat-record"})).state, "removed");
  assert.equal((await session.send({op:"remove", id:"chat-record"})).error, "invalid_request");
  const after = await open();
  assert.equal(after.list.profiles.some(p => p.id === "chat-record"), false);
  const stored = JSON.parse(await readFile(catalogFile(directory), "utf8"));
  assert.equal(stored.profiles.some(p => p.id === "chat-record"), false);
  assert.equal(stored.profiles.some(p => p.id === before.profiles.find(p => p.name === "Native").id), true);
  assert.ok(!JSON.stringify(after.list).includes("saved-secret"));
});

test("removing the selected chat record leaves the app on the original profile", async t => {
  const {directory, open, options, calls} = await fixture(t);
  await writeCatalog(directory, options.storage, {active: "chat-record"});
  const session = await open();
  assert.equal(session.list.active, "default");
  assert.equal((await session.send({op:"remove", id:"chat-record"})).state, "removed");
  assert.equal(calls.filter(x => x === "restart").length, 0);
  const stored = JSON.parse(await readFile(catalogFile(directory), "utf8"));
  assert.deepEqual(stored, {profiles: [], active: "default"});
  // A later start opens normally instead of failing on a missing selection.
  const reopened = await open();
  assert.equal(reopened.list.active, "default");
  assert.equal(reopened.settings.config, "/home/test/client.json");
  assert.equal(reopened.list.profiles.length, 1);
});

test("an older helper that still lists chat providers does not bring them back", async t => {
  const providers = [
    {id: "slack", mode: "chat", fields:[{id:"room"},{id:"additional_channels"},{id:"credential",type:"password"}]},
    {id: "feishu", mode: "chat", fields:[{id:"room"},{id:"credential",type:"password"}]},
    {id: "native-test", mode: "native", fields:[{id:"url"}]},
    {id: "other-mode", mode: "future", fields:[{id:"url"}]},
  ];
  const {open, send, directory, options} = await fixture(t, {
    invoke: async input => {
      if (input.op === "describe") return {providers};
      if (input.values.url === "offline") return {error:"unavailable"};
      return {state:"ready"};
    },
  });
  await writeCatalog(directory, options.storage, {active: "default", provider: "slack"});
  const session = await open();
  assert.deepEqual(session.list.providers.map(p => p.id), ["native-test"]);
  assert.equal((await send({...{name:"S", provider:"slack", op:"test"}, fields:{room:"C1", credential:"x"}}))
    .error, "invalid_request");
  assert.equal((await session.send({name:"S", provider:"slack", op:"save", fields:{room:"C1", credential:"x"}}))
    .error, "invalid_request");
  const stored = JSON.parse(await readFile(catalogFile(directory), "utf8"));
  assert.equal(stored.profiles.length, 1);
});
