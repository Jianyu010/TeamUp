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
      if (input.op === "missing") return {state:"present"};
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

test("a refusal for a path that is too long reaches the page whole and saves nothing", async t => {
  const refusal = {error: "profile_path_too_long", socket: "server", over: 14};
  const fx = await fixture(t);
  const invoke = fx.options.invoke;
  fx.options.invoke = async input => input.op === "create" ? refusal : invoke(input);
  const {send} = await fx.open();
  assert.deepEqual(await send({op: "save", name: "Test", provider: "native-test", fields: {url: "localhost"}}), refusal);
  assert.deepEqual(await readdir(fx.directory), []);
  assert.ok(!fx.calls.includes("restart"));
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

test("a save that changes no field only probes and names no profile path", async t => {
  const {open, send, calls} = await fixture(t);
  const draft = {op:"save", name:"Work", provider:"native-test", fields:{url:"localhost"}};
  assert.equal((await send(draft)).state,"switching");
  const {settings, send: rename, list} = await open();
  const saved = settings.config;
  assert.equal((await rename({...draft, id:list.active, name:"Office"})).state,"switching");
  // The real helper is exercised in tests/integration/test_settings_bridge.py.
  assert.deepEqual(calls.filter(call => call.values).at(-1),
    {op:"test", provider:"native-test", values:draft.fields});
  assert.equal((await open()).settings.config, saved);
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
  const raw = await readFile(catalogFile(directory), "utf8");
  assert.ok(!raw.includes("fixture-secret"));
  assert.equal((await next.send({op:"send",id:"default"})).error,"invalid_request");
  assert.equal((await next.send({op:"read",id:next.list.active,params:{}})).error,"invalid_request");
  assert.equal((await next.send({op:"send",id:next.list.active,params:{}})).error,"invalid_request");
  // The saved credential is reused only while the destination is unchanged.
  await next.send({...input, op:"test", id: next.list.active, fields:{url:"localhost"}});
  assert.equal(calls.at(-1).values.credential, "fixture-secret");
  await next.send({...input, op:"test", id: next.list.active, fields:{url:"elsewhere"}});
  assert.equal(calls.at(-1).values.credential, undefined);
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

// A named connection whose profile file is gone (#763). The real helper's
// answers are tested in test_settings.py and tests/integration/test_settings_bridge.py.
const refusals = [
  [{state:"present"}, "profile_present"], [{state:"blocked"}, "profile_blocked"],
  [{state:"undecided"}, "profile_undecided"],
  [{state:"missing", client:"running"}, "profile_in_use"],
  [{state:"missing", client:"not_private"}, "profile_not_private"],
  [{error:"profile_unconfirmed"}, "profile_unconfirmed"],
  // A helper that predates the operation.
  [{error:"invalid_configuration"}, "update_required"],
  // Nothing but the exact answer proves that the file is gone.
  [new Error("the helper ended at its time limit"), "profile_unconfirmed"],
  [{error:"unavailable"}, "profile_unconfirmed"], [{state:"missing"}, "profile_unconfirmed"],
  [{state:"ready"}, "profile_unconfirmed"], [null, "profile_unconfirmed"],
  [{state:"toString"}, "profile_unconfirmed"], [{state:"missing none"}, "profile_unconfirmed"],
  [{error:"undecided"}, "profile_unconfirmed"], [{state:"missing", client:"none", error:"other"}, "profile_unconfirmed"],
  [{state:"missing", client:["none"]}, "profile_unconfirmed"], [{state:"missing", client:"toString"}, "profile_unconfirmed"],
];

async function twoConnections(t, overrides) {
  const fx = await fixture(t, overrides);
  const draft = {op:"save", provider:"native-test"};
  await fx.send({...draft, name:"Work", fields:{url:"one"}});
  await (await fx.open()).send({...draft, name:"Lab", fields:{url:"two"}});
  const helper = fx.options.invoke;
  // The file of the connection the test chooses, with this answer.
  fx.answer = answer => {
    fx.options.invoke = async input => {
      if (input.op !== "missing") return helper(input);
      fx.calls.push(input);
      if (answer instanceof Error) throw answer;
      return answer;
    };
  };
  fx.stored = async () => JSON.parse(await readFile(catalogFile(fx.directory), "utf8"));
  return {...fx, draft};
}

test("a named connection is removed only when its profile is reported gone", async t => {
  const {open, calls, answer, stored} = await twoConnections(t);
  const before = await stored();
  const [work, lab] = before.profiles;
  for (const [result, error] of refusals) {
    answer(result);
    for (const id of [work.id, lab.id])
      assert.deepEqual(await (await open()).send({op:"remove", id}), {error}, JSON.stringify(result));
  }
  assert.deepEqual(await stored(), before);

  answer({state:"missing", client:"none"});
  calls.length = 0;
  const session = await open();
  assert.deepEqual(await session.send({op:"remove", id:"default"}), {error:"invalid_request"});
  assert.deepEqual(await session.send({op:"remove", id:work.id, config:"/other"}), {state:"removed"});
  // The paths are the bridge's own, and nothing else is asked of the helper.
  assert.deepEqual(calls.filter(call => call.op !== "describe"), [{op:"missing", config:work.config}]);
  assert.deepEqual(await stored(), {profiles:[lab], active:lab.id});
  assert.equal(session.settings.config, lab.config);
  // The name is free again.
  assert.equal((await session.send({op:"save", provider:"native-test", name:"work", fields:{url:"three"}})).state, "switching");
});

test("the person's yes counts only while the helper cannot decide", async t => {
  const {open, calls, answer, stored} = await twoConnections(t);
  const before = await stored();
  const [work, lab] = before.profiles;
  const remove = async confirm_undecided => (await open()).send({op:"remove", id:work.id, confirm_undecided});
  for (const [result, error] of refusals.filter(([, code]) => code !== "profile_undecided")) {
    answer(result);
    assert.deepEqual(await remove(true), {error});
  }
  answer({state:"undecided"});
  for (const value of [undefined, false, 1, "true", {}]) assert.deepEqual(await remove(value), {error:"profile_undecided"});
  assert.deepEqual(await stored(), before);
  calls.length = 0;
  assert.deepEqual(await remove(true), {state:"removed"});
  // The yes does not replace the look.
  assert.deepEqual(calls.filter(call => call.op !== "describe"), [{op:"missing", config:work.config}]);
  assert.deepEqual(await stored(), {profiles:[lab], active:lab.id});
  assert.deepEqual(await (await open()).send({op:"remove", id:"default", confirm_undecided:true}), {error:"invalid_request"});
});

test("removing the current connection opens the original profile", async t => {
  const {open, calls, answer, stored} = await twoConnections(t);
  const [work, lab] = (await stored()).profiles;
  answer({state:"missing", client:"none"});
  calls.length = 0;
  const session = await open();
  const results = await Promise.all([1, 2].map(() => session.send({op:"remove", id:lab.id})));
  assert.deepEqual(results, [{state:"switching"}, {error:"switching"}]);
  await new Promise(done => setImmediate(done));
  assert.equal(calls.filter(call => call === "restart").length, 1);
  assert.deepEqual(await stored(), {profiles:[work], active:"default"});
  assert.equal((await open()).settings.config, base);
});

test("a host without connection types never asks about a named connection", async t => {
  const {open, options, calls, stored} = await twoConnections(t);
  const before = await stored();
  options.noConnectionTypes = true;
  calls.length = 0;
  assert.deepEqual(await (await open()).send({op:"remove", id:before.profiles[0].id}), {error:"invalid_request"});
  assert.deepEqual(calls.filter(call => call.op !== "describe"), []);
  assert.deepEqual(await stored(), before);
});

test("saving a connection whose profile is gone creates it in a new folder", async t => {
  for (const client of ["none", "running", "not_private"]) for (const url of ["two", "moved"]) {
    const {open, calls, answer, stored, draft} = await twoConnections(t);
    const [work, lab] = (await stored()).profiles;
    answer({state:"missing", client});
    calls.length = 0;
    const session = await open();
    // A failed check keeps the record.
    assert.equal((await session.send({...draft, id:lab.id, name:"Lab", fields:{url:"offline"}})).error, "unavailable");
    assert.equal((await stored()).profiles.length, 2);
    assert.deepEqual(await session.send({...draft, id:lab.id, name:"Lab", fields:{url}}), {state:"switching"});
    const after = await stored();
    assert.deepEqual(after.profiles.map(p => p.name), ["Work", "Lab"]);
    assert.deepEqual(after.profiles[0], work);
    const saved = after.profiles[1];
    assert.equal(after.active, saved.id);
    assert.notEqual(saved.config, lab.config);
    assert.deepEqual(calls.filter(call => call.values).at(-1),
      {op:"create", provider:"native-test", values:{url}, config:saved.config});
  }
});

test("a save without a change never reports success for a profile that is not there", async t => {
  const {open, calls, answer, stored, draft} = await twoConnections(t);
  const before = await stored();
  const lab = before.profiles[1];
  const same = {...draft, id:lab.id, name:"Office", fields:{url:"two"}};
  calls.length = 0;
  for (const [result, error] of [[{state:"blocked"}, "profile_blocked"], [{state:"undecided"}, "profile_undecided"],
    [{error:"profile_unconfirmed"}, "profile_unconfirmed"],
    // Answers this bridge does not know, for example from a newer helper.
    ...[{state:"missing"}, {state:"missing", client:"asleep"}, {state:"ready"}, {state:"toString"}, {error:"new_reason"}, {error:"present"}, {state:"unavailable"}, {}, null]
      .map(result => [result, "profile_unconfirmed"])]) {
    answer(result);
    assert.deepEqual(await (await open()).send(same), {error}, JSON.stringify(result));
  }
  assert.deepEqual(calls.filter(call => call.values), []);
  assert.deepEqual(await stored(), before);
  // A changed destination has a new profile in any case and keeps the earlier record.
  answer({state:"undecided"});
  assert.deepEqual(await (await open()).send({...same, fields:{url:"moved"}}), {state:"switching"});
  assert.deepEqual((await stored()).profiles.map(p => p.name), ["Work", "Lab (previous)", "Office"]);
});

test("a look that fails or takes too long does not stop the save of a working connection", async t => {
  for (const result of [new Error("the helper ended at its time limit"), {error:"unavailable"}, {error:"invalid_configuration"}]) {
    const {open, calls, answer, stored, draft} = await twoConnections(t);
    const lab = (await stored()).profiles[1];
    answer(result);
    assert.deepEqual(await (await open()).send({...draft, id:lab.id, name:"Office", fields:{url:"two"}}), {state:"switching"});
    const saved = (await stored()).profiles[1];
    assert.deepEqual([saved.name, saved.config], ["Office", lab.config]);
    assert.equal(calls.filter(call => call.values).at(-1).op, "test");
  }
});

const CHAT_RECORD = {id: "chat-record", name: "Old chat", provider: "chat-test", mode: "chat",
  fields: {room: "C1"}};

async function writeCatalog(directory, storage, {records = [CHAT_RECORD], active} = {}) {
  const profiles = records.map(({credential = "saved-secret", ...record}) => ({
    ...record,
    secret: storage.encryptString(JSON.stringify(
      {id: record.id, provider: record.provider, credential})).toString("base64"),
  }));
  const catalog = {profiles, active: active ?? profiles[0].id};
  await writeFile(catalogFile(directory), JSON.stringify(catalog));
  return catalog;
}

test("a selected chat record opens the original profile without decrypting the credential", async t => {
  const {directory, open, options, calls} = await fixture(t);
  await writeCatalog(directory, options.storage);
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
  const before = await readFile(catalogFile(directory), "utf8");
  const restored = await open();
  const id = "chat-record";
  assert.equal((await restored.send({op:"select", id})).error, "unsupported_connection");
  assert.equal((await restored.send({op:"select", id})).state, undefined);
  assert.equal((await restored.send({name:"Edited", op:"save", id, provider:"chat-test",
    fields:{room:"C2", credential:""}})).error, "unsupported_connection");
  assert.equal((await restored.send({op:"test", id, provider:"chat-test", fields:{room:"C2"}}))
    .error, "unsupported_connection");
  // A native provider must not reach the record either.
  assert.equal((await restored.send({name:"Replaced", op:"save", id, provider:"native-test",
    fields:{url:"localhost"}})).error, "unsupported_connection");
  assert.equal((await restored.send({op:"test", id, provider:"native-test", fields:{url:"localhost"}}))
    .error, "unsupported_connection");
  assert.equal(await readFile(catalogFile(directory), "utf8"), before);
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

test("removing one of two chat records keeps the running profile", async t => {
  const {directory, open, options} = await fixture(t);
  await writeCatalog(directory, options.storage, {active: "a", records: [
    {id: "a", name: "Chat A", provider: "chat-test", mode: "chat", fields: {room: "C1"}},
    {id: "b", name: "Chat B", provider: "chat-test", mode: "chat", fields: {room: "C2"}},
  ]});
  const session = await open();
  assert.equal(session.list.active, "default");
  assert.equal((await session.send({op:"remove", id:"b"})).state, "removed");
  // The catalog still selects A, but the app runs the original profile in
  // its place: the same session must not present A as the current connection.
  const relisted = await session.send({op:"list"});
  assert.equal(relisted.active, "default");
  assert.equal(session.settings.current.id, "default");
  assert.equal(session.settings.config, "/home/test/client.json");
  assert.equal(relisted.profiles.some(p => p.id === "b"), false);
  assert.equal(relisted.profiles.some(p => p.id === "a"), true);
  const stored = JSON.parse(await readFile(catalogFile(directory), "utf8"));
  assert.equal(stored.active, "a");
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
  assert.equal((await session.send({op:"remove", id: native.id})).error, "profile_present");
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
  await writeCatalog(directory, options.storage, {active: "default",
    records: [{...CHAT_RECORD, provider: "slack"}]});
  const session = await open();
  assert.deepEqual(session.list.providers.map(p => p.id), ["native-test"]);
  assert.equal((await send({...{name:"S", provider:"slack", op:"test"}, fields:{room:"C1", credential:"x"}}))
    .error, "invalid_request");
  assert.equal((await session.send({name:"S", provider:"slack", op:"save", fields:{room:"C1", credential:"x"}}))
    .error, "invalid_request");
  const stored = JSON.parse(await readFile(catalogFile(directory), "utf8"));
  assert.equal(stored.profiles.length, 1);
});

// --- Active destination on the Live status (#573) ---

const http = require("node:http");
const {once} = require("node:events");
const {destinationView, destinationAnswer} = require("../../../../client/shared/desktop/settings.cjs");
const launchToken = "a".repeat(43);

function destinationRequest(source = origin, suffix = "") {
  return Object.assign(new Request(origin + "/api/destination" + suffix), {initiatorOrigin: source});
}

// A local Client stand-in on loopback TCP; `answer` decides each response.
async function clientListener(t, answer) {
  const seen = [];
  const server = http.createServer((request, response) => {
    seen.push({url: request.url, method: request.method, authorization: request.headers.authorization});
    const [status, body] = answer();
    response.writeHead(status, {"Content-Type": "application/json"});
    response.end(typeof body === "string" ? body : JSON.stringify(body));
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(() => server.close());
  return {endpoint: {port: server.address().port, token: launchToken}, seen};
}

function bridges(settings, getEndpoint) {
  return {
    mac: mac.createConsoleHandler(assets, getEndpoint, undefined, undefined, undefined, undefined, undefined, settings),
    wsl: win.createConsoleHandler(assets, getEndpoint, undefined, settings),
  };
}

test("the allowlist copies only documented destination fields", () => {
  assert.deepEqual(destinationView({transport: "https", origin: "https://team.example.com:8765",
    ca_file: "/Users/me/ca.pem", private_socket: true, error: "later"}),
  {transport: "https", origin: "https://team.example.com:8765"});
  assert.deepEqual(destinationView({transport: "http", origin: "http://127.0.0.1:8765", private_socket: true,
    server_socket: "/tmp/private.sock"}),
  {transport: "http", origin: "http://127.0.0.1:8765", private_socket: true});
  assert.deepEqual(destinationView({transport: "http", origin: "http://[::1]:8765", private_socket: "yes"}),
    {transport: "http", origin: "http://[::1]:8765"});
  assert.deepEqual(destinationView({transport: "ssh", host: "team-server", port: 8765,
    identity_file: "/Users/me/.ssh/id_ed25519", ssh_port: 2222, user: "deploy"}),
  {transport: "ssh", host: "team-server", port: 8765});
});

test("the allowlist rejects anything that is not a bare destination", () => {
  for (const document of [
    null, undefined, "https://team.example.com", [], {},
    {transport: "slack", origin: "https://team.example.com"},
    {transport: "https", origin: "https://alice:hunter2@team.example.com"},
    {transport: "https", origin: "https://alice@team.example.com"},
    {transport: "https", origin: "https://team.example.com/private/path"},
    {transport: "https", origin: "https://team.example.com/"},
    {transport: "https", origin: "https://team.example.com?token=hunter2"},
    {transport: "https", origin: "https://team.example.com#hunter2"},
    {transport: "https", origin: "http://127.0.0.1:8765"},
    {transport: "http", origin: "https://team.example.com"},
    {transport: "https", origin: "/Users/me/ca.pem"},
    {transport: "https", origin: "https://team.example.com\u202e"},
    {transport: "https", origin: "https://team.example.com\n"},
    {transport: "https", origin: "https://" + "a".repeat(300)},
    {transport: "https", origin: 7},
    {transport: "https"},
    {transport: "ssh", host: "deploy@team-server", port: 8765},
    {transport: "ssh", host: "team-server", port: "8765"},
    {transport: "ssh", host: "team-server", port: 0},
    {transport: "ssh", host: "team-server", port: 65536},
    {transport: "ssh", host: "team-server", port: 8765.5},
    {transport: "ssh", host: "", port: 8765},
    {transport: "ssh", host: "team\u0000server", port: 8765},
    {transport: "ssh", origin: "https://team.example.com"},
  ]) assert.equal(destinationView(document), null, JSON.stringify(document));
});

test("the allowlist enforces the Client's own grammar and fails closed", () => {
  for (const document of [
    // Not an SSH host or alias: a path, an option, spaces, a leading dash, too long.
    {transport: "ssh", host: "/Users/me/.ssh/config", port: 1},
    {transport: "ssh", host: "box -i /Users/x/.ssh/id", port: 1},
    {transport: "ssh", host: "-oProxyCommand=x", port: 8765},
    {transport: "ssh", host: "team server", port: 8765},
    {transport: "ssh", host: "team:server", port: 8765},
    {transport: "ssh", host: "a".repeat(256), port: 8765},
    // Not a well-formed origin.
    {transport: "https", origin: "https:host.example"},
    {transport: "https", origin: "https:///host.example"},
    {transport: "https", origin: "https:/host.example"},
    {transport: "https", origin: "https://"},
    {transport: "https", origin: "https://team.example.com:"},
    {transport: "https", origin: "https://team.example.com:0"},
    {transport: "https", origin: "https://team.example.com:65536"},
    {transport: "https", origin: "https://team.example.com\\x"},
    {transport: "https", origin: "https://team example.com"},
    // Not the form the Client writes: a default port, capitals, another spelling of an address.
    {transport: "https", origin: "https://team.example.com:443"},
    {transport: "https", origin: "HTTPS://team.example.com"},
    {transport: "https", origin: "https://Team.example.com"},
    {transport: "http", origin: "http://127.0.0.1:80"},
    {transport: "http", origin: "http://0x7f.0.0.1:8765"},
    {transport: "http", origin: "http://127.1"},
    {transport: "http", origin: "http://localhost:80"},
    {transport: "http", origin: "http://[::ffff:127.0.0.1]:8765"},
    {transport: "http", origin: "http://[0:0:0:0:0:0:0:1]:8765"},
    {transport: "https", origin: "https://[0:0:0:0:0:0:0:1]"},
    {transport: "https", origin: "https://[2001:DB8::1]"},
    {transport: "https", origin: "https://a%40b"},
    // Plain HTTP is only ever this computer, so nothing else is shown as Local.
    {transport: "http", origin: "http://evil.example"},
    {transport: "http", origin: "http://evil.example:8765", private_socket: true},
    {transport: "http", origin: "http://192.168.1.10:8765"},
    {transport: "http", origin: "http://127.0.0.1.evil.example"},
    {transport: "http", origin: "http://localhost.evil.example"},
    {transport: "http", origin: "http://[::2]:8765"},
  ]) assert.equal(destinationView(document), null, JSON.stringify(document));
  for (const document of [
    {transport: "ssh", host: "team-server", port: 8765},
    {transport: "ssh", host: "_gw.team.example.com", port: 1},
    {transport: "https", origin: "https://team.example.com"},
    {transport: "https", origin: "https://team.example.com:8765"},
    {transport: "https", origin: "https://[2001:db8::1]:8765"},
    {transport: "https", origin: "https://b\u00fccher.example"},
    {transport: "http", origin: "http://localhost"},
    {transport: "http", origin: "http://127.0.0.1:8765"},
    {transport: "http", origin: "http://127.8.9.10:8765"},
    {transport: "http", origin: "http://[::1]:8765"},
  ]) assert.deepEqual(destinationView(document), document, JSON.stringify(document));
});

test("the profile name is shown without control or format characters", async () => {
  const good = async () => ({status: 200, body: {destination: {transport: "https", origin: "https://team.example.com"}}});
  for (const [saved, shown] of [
    ["A\u202Egnp.exe\nServer: https://evil.example", "Agnp.exeServer: https://evil.example"],
    ["Wo\u200Brk\u0000\t", "Work"],
    ["\u2066Work\u2069", "Work"],
    ["  Work  ", "Work"],
    ["Team \u00e9quipe \u5de5\u4f5c", "Team \u00e9quipe \u5de5\u4f5c"],
    ["\u200B\u202E\n", null],
    ["", null],
    ["x".repeat(301), null],
    [7, null],
  ]) {
    assert.deepEqual(await destinationAnswer(saved, good),
      {profile_name: shown, destination: {transport: "https", origin: "https://team.example.com"}}, JSON.stringify(saved));
    assert.equal((await destinationAnswer(saved, async () => ({reason: "setup_required"}))).profile_name, shown);
  }
});

test("both desktop bridges answer the destination with the selected profile name", async t => {
  const {settings} = await fixture(t);
  let answer = () => [200, {destination: {transport: "https", origin: "https://team.example.com",
    ca_file: "/Users/me/ca.pem"}, config: "/Users/me/.config/teamup/client.json"}];
  const {endpoint, seen} = await clientListener(t, () => answer());
  for (const [name, handle] of Object.entries(bridges(settings, () => endpoint))) {
    seen.length = 0;
    const response = await handle(destinationRequest());
    assert.equal(response.status, 200, name);
    assert.equal(response.headers.get("Cache-Control"), "no-store", name);
    assert.deepEqual(await response.json(), {
      profile_name: "Original TeamUp profile",
      destination: {transport: "https", origin: "https://team.example.com"},
    }, name);
    assert.deepEqual(seen, [{url: "/api/destination", method: "GET", authorization: "Bearer " + launchToken}], name);
  }
  answer = () => [200, {destination: {transport: "ssh", host: "team-server", port: 8765}}];
  for (const handle of Object.values(bridges(settings, () => endpoint))) {
    assert.deepEqual((await (await handle(destinationRequest())).json()).destination,
      {transport: "ssh", host: "team-server", port: 8765});
  }
});

test("an older Client is reported as unsupported whatever it answers to the unknown read", async t => {
  const {settings} = await fixture(t);
  let answer;
  const {endpoint} = await clientListener(t, () => answer);
  for (const [name, handle] of Object.entries(bridges(settings, () => endpoint))) {
    for (const old of [
      [404, {state: "not_found"}],
      [409, {state: "sign_in_required"}],
      [200, {state: "not_found"}],
      [200, {state: "unavailable"}],
    ]) {
      answer = old;
      assert.deepEqual(await (await handle(destinationRequest())).json(),
        {profile_name: "Original TeamUp profile", destination: null, reason: "unsupported"},
        name + " " + JSON.stringify(old));
    }
  }
});

test("a destination the Client withholds or malforms is never shown", async t => {
  const {settings} = await fixture(t);
  let answer;
  const {endpoint} = await clientListener(t, () => answer);
  for (const handle of Object.values(bridges(settings, () => endpoint))) {
    for (const body of [
      {destination: null},
      {destination: {transport: "https", origin: "https://alice:hunter2@team.example.com"}},
      {destination: {transport: "ssh", host: "deploy@team-server", port: 8765}},
      {destination: "https://team.example.com"},
      "not json",
      {destination: {transport: "https", origin: "https://team.example.com", padding: "x".repeat(5000)}},
    ]) {
      answer = [200, body];
      const result = await (await handle(destinationRequest())).json();
      assert.deepEqual(result, {profile_name: "Original TeamUp profile", destination: null, reason: "invalid"});
      assert.doesNotMatch(JSON.stringify(result), /hunter2|deploy/);
    }
  }
});

test("without a reachable Client the bridge still names the profile and says why", async t => {
  const {settings} = await fixture(t);
  const closed = await clientListener(t, () => [200, {}]);
  const failed = () => Promise.reject(new Error("launch failed"));
  for (const [getEndpoint, reason] of [
    [failed, "client_unavailable"],
    [() => null, "client_unavailable"],
    [() => ({port: 1, token: launchToken}), "client_unavailable"],
    [() => closed.endpoint, "unsupported"],
  ]) {
    for (const handle of Object.values(bridges(settings, getEndpoint))) {
      assert.deepEqual(await (await handle(destinationRequest())).json(),
        {profile_name: "Original TeamUp profile", destination: null, reason});
    }
  }
  // A Client that refuses this window's launch credential is running: it is
  // neither "not running" nor too old. Any other failure status is unreadable.
  let status = 401;
  const refused = await clientListener(t, () => [status, {state: "unauthorized"}]);
  for (const [code, reason] of [[401, "unauthorized"], [403, "unauthorized"], [500, "invalid"], [503, "invalid"]]) {
    status = code;
    for (const handle of Object.values(bridges(settings, () => refused.endpoint))) {
      assert.deepEqual(await (await handle(destinationRequest())).json(),
        {profile_name: "Original TeamUp profile", destination: null, reason}, String(code));
    }
  }
  // macOS first run: the profile does not exist yet.
  const setup = bridges(settings, () => ({setupStatus: {state: "setup_required", intent: "disconnected"}})).mac;
  assert.deepEqual(await (await setup(destinationRequest())).json(),
    {profile_name: "Original TeamUp profile", destination: null, reason: "setup_required"});
});

test("the destination route accepts only an exact GET from the Console origin", async t => {
  const {settings} = await fixture(t);
  const {endpoint, seen} = await clientListener(t, () => [200, {destination: null}]);
  for (const handle of Object.values(bridges(settings, () => endpoint))) {
    assert.equal((await handle(destinationRequest("https://attacker.example"))).status, 403);
    assert.equal((await handle(destinationRequest(null))).status, 403);
    assert.equal((await handle(destinationRequest(origin, "?profile=other"))).status, 400);
    assert.equal((await handle(destinationRequest(origin, "?"))).status, 400, "an empty query is still a query");
    assert.equal((await handle(Object.assign(new Request(origin + "/api/destination", {
      method: "POST", headers: {"Content-Type": "application/json"}, body: "{}",
    }), {initiatorOrigin: origin}))).status, 404);
    assert.equal((await handle(destinationRequest(origin, "/extra"))).status, 404);
  }
  assert.deepEqual(seen, []);
  // A host without the settings catalog has no profile name to give and keeps the route closed.
  assert.equal((await mac.createConsoleHandler(assets, () => endpoint)(destinationRequest())).status, 404);
  assert.equal((await win.createConsoleHandler(assets, () => endpoint)(destinationRequest())).status, 404);
});

test("after a profile switch the relaunched app names the selected profile and asks only its Client", async t => {
  const {send, open} = await fixture(t);
  assert.equal((await send({op: "save", name: "Work HTTPS", provider: "native-test",
    fields: {url: "https://work.example"}})).state, "switching");
  // The catalog now selects the new profile; a relaunch builds a fresh settings host.
  const relaunched = await open();
  assert.equal(relaunched.settings.current.name, "Work HTTPS");
  const previous = await clientListener(t, () => [200, {destination: {transport: "http", origin: "http://127.0.0.1:8765"}}]);
  const selected = await clientListener(t, () => [200, {destination: {transport: "https", origin: "https://work.example"}}]);
  for (const handle of Object.values(bridges(relaunched.settings, () => selected.endpoint))) {
    assert.deepEqual(await (await handle(destinationRequest())).json(),
      {profile_name: "Work HTTPS", destination: {transport: "https", origin: "https://work.example"}});
  }
  assert.deepEqual(previous.seen, []);
  // While the selected profile's Client is down, the previous destination is not shown in its place.
  for (const handle of Object.values(bridges(relaunched.settings, () => null))) {
    assert.deepEqual(await (await handle(destinationRequest())).json(),
      {profile_name: "Work HTTPS", destination: null, reason: "client_unavailable"});
  }
});

test("the native Windows shell publishes no destination route", async () => {
  const native = require("../../../../client/windows/native-desktop/console-protocol.cjs");
  const handle = native.createConsoleHandler(assets, () => assert.fail("no endpoint"), undefined,
    () => assert.fail("not routed to the Workspace"), null);
  assert.equal((await handle(destinationRequest())).status, 404);
});

// First run (#571): a save addressed to the original entry publishes the
// original profile through the helper's `setup` operation.
function firstRun(t, overrides = {}) {
  const state = {published: false, reopened: 0, setups: [], tests: []};
  const providers = [{id: "https", mode: "native", fields: [{id: "url"}, {id: "ca_file", type: "file", optional: true}]}];
  return fixture(t, {
    invoke: async input => {
      if (input.op === "describe") return {providers};
      if (input.op !== "setup") {
        state.tests.push(input);
        return input.values.url === "offline" ? {error: "server_unavailable"}
          : input.first_run && state.refusal ? {error: state.refusal} : {state: "ready"};
      }
      state.setups.push(input);
      if (state.published) return {error: "profile_exists"};
      if (input.values.url === "offline") return {error: "server_unavailable"};
      await new Promise(resolve => setImmediate(resolve));
      state.published = true;
      return {state: "ready"};
    },
    reopen: () => { state.reopened++; },
    ...overrides,
  }).then(fx => ({...fx, state}));
}
const draft = {op: "save", id: "default", provider: "https", fields: {url: "https://team.example", ca_file: ""}};

test("a first-run save checks the draft, publishes the original profile and reopens in place", async t => {
  const {send, state, calls, directory, open} = await firstRun(t);
  assert.deepEqual(await send({...draft, config: "/untrusted/client.json"}), {state: "ready"});
  // The helper is handed the bridge's own base path and no credential.
  assert.deepEqual(state.setups, [{op: "setup", provider: "https", values: draft.fields, config: base}]);
  assert.equal(state.reopened, 1);
  assert.ok(!calls.includes("restart"));
  // The catalog is not written: the original entry already runs.
  assert.deepEqual(await readdir(directory), []);
  // After a restart the desktop still runs the original entry.
  const next = await open();
  assert.equal(next.settings.config, base);
  assert.equal(next.list.active, "default");
  assert.deepEqual(next.list.profiles.map(p => p.id), ["default"]);
});

test("a failed first-run check changes nothing and can be retried", async t => {
  const {state, calls, directory, options, open} = await firstRun(t);
  // An earlier build left a catalog whose selected record is unsupported.
  await writeCatalog(directory, options.storage);
  const {send, list} = await open();
  assert.equal(list.active, "default");
  const before = await readFile(catalogFile(directory));
  const unchanged = async () => {
    assert.ok(before.equals(await readFile(catalogFile(directory))));
    assert.equal((await readdir(directory)).length, 1);
  };
  assert.deepEqual(await send({...draft, fields: {url: "offline"}}), {error: "server_unavailable"});
  assert.deepEqual(await send({op: "test", provider: "https", fields: {url: "offline"}}), {error: "server_unavailable"});
  await unchanged();
  assert.equal(state.reopened, 0);
  assert.ok(!calls.includes("restart"));
  // The retry with a reachable destination succeeds, still without a catalog write.
  assert.deepEqual(await send(draft), {state: "ready"});
  assert.equal(state.reopened, 1);
  await unchanged();
});

test("two first-run saves at once publish one profile", async t => {
  const {send, state, directory} = await firstRun(t);
  const results = await Promise.all([send(draft), send({...draft, fields: {url: "https://other.example", ca_file: ""}})]);
  assert.deepEqual(results, [{state: "ready"}, {error: "profile_exists"}]);
  // Once for the save, once because the profile was found there (#831).
  assert.equal(state.reopened, 2);
  assert.deepEqual(await readdir(directory), []);
});

test("a first-run test that finds a profile lets the host look again (#831)", async t => {
  const {send, state} = await firstRun(t);
  for (const [refusal, reopened] of [["client_running", 0], ["profile_exists", 1]]) {
    state.refusal = refusal;
    assert.deepEqual(await send({...draft, op: "test"}), {error: refusal});
    assert.equal(state.reopened, reopened);
  }
  // A host without the hook still reports it.
  const other = await firstRun(t, {reopen: undefined});
  other.state.refusal = "profile_exists";
  assert.deepEqual(await other.send({...draft, op: "test"}), {error: "profile_exists"});
});

test("a host that cannot reopen in place relaunches once after a first-run save", async t => {
  const {send, calls} = await firstRun(t, {reopen: undefined});
  const results = await Promise.all([send(draft), send(draft)]);
  assert.deepEqual(results, [{state: "switching"}, {error: "switching"}]);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(calls.filter(call => call === "restart").length, 1);
});

test("a first-run save is refused from elsewhere, with extra input, and outside first run", async t => {
  const {settings, send, state, directory} = await firstRun(t);
  assert.equal((await settings.handle(request(draft, "https://outside.invalid"))).status, 403);
  assert.equal((await settings.handle(request(draft, origin, "?id=default"))).status, 403);
  for (const extra of [
    {fields: {...draft.fields, socket_path: "/tmp/x"}},
    {fields: {...draft.fields, credential: "secret"}},
    {name: "Mine"},
    {provider: "chat-test"},
    {op: "test", name: "Mine"},
    {op: "test", fields: {...draft.fields, credential: "secret"}},
  ]) assert.deepEqual(await send({...draft, ...extra}), {error: "invalid_request"}, JSON.stringify(extra));
  assert.deepEqual(state.setups, []);
  assert.deepEqual(state.tests, []);

  // A named entry is running: the original profile is not published behind it.
  assert.equal((await send({op: "save", name: "Work", provider: "https", fields: draft.fields})).state, "switching");
  const named = await (await firstRun(t, {directory})).open();
  assert.notEqual(named.list.active, "default");
  const before = await readFile(catalogFile(directory));
  assert.deepEqual(await named.send(draft), {error: "invalid_request"});
  assert.ok(before.equals(await readFile(catalogFile(directory))));

  // A host that offers no connection types never publishes a profile.
  const native = await firstRun(t, {noConnectionTypes: true});
  assert.deepEqual(await native.send(draft), {error: "invalid_request"});
  assert.deepEqual(await native.send({...draft, op: "test"}), {error: "invalid_request"});
  assert.deepEqual(native.state.setups, []);
  assert.deepEqual(native.state.tests, []);
});

test("a first-run test names the base path so the helper reports what Connect would refuse", async t => {
  const {send, state, directory} = await firstRun(t);
  // The renderer's path is ignored: the helper is handed the bridge's own.
  assert.deepEqual(await send({...draft, op: "test", config: "/untrusted/client.json"}), {state: "ready"});
  assert.deepEqual(state.tests, [{op: "test", provider: "https", values: draft.fields, config: base, first_run: true}]);
  state.refusal = "client_running";
  assert.deepEqual(await send({...draft, op: "test"}), {error: "client_running"});
  // A test from Settings names no entry, so the helper only probes.
  state.tests.length = 0;
  assert.deepEqual(await send({op: "test", provider: "https", fields: draft.fields}), {state: "ready"});
  assert.deepEqual(state.tests, [{op: "test", provider: "https", values: draft.fields}]);
  // Nothing was published, reopened or written.
  assert.deepEqual(state.setups, []);
  assert.equal(state.reopened, 0);
  assert.deepEqual(await readdir(directory), []);
});

test("a Client runtime without the setup operation asks for an update and publishes nothing", async t => {
  const providers = [{id: "https", mode: "native", fields: [{id: "url"}, {id: "ca_file", optional: true}]}];
  let reopened = 0;
  const {send, directory} = await fixture(t, {
    // An older helper validates the draft and then rejects the unknown operation.
    invoke: async input => input.op === "describe" ? {providers} : {error: "invalid_request"},
    reopen: () => { reopened++; },
  });
  assert.deepEqual(await send(draft), {error: "update_required"});
  assert.equal(reopened, 0);
  assert.deepEqual(await readdir(directory), []);
});

// The saved SSH connection offer (#572).
const sshOriginal = {transport: "ssh", host: "team-server", port: 8765};

// A desktop whose original profile is an SSH connection and which runs a
// named HTTPS connection saved later. `summaries` maps a profile path to what
// the Client's `summary` operation reports for it.
async function offerFixture(t, overrides = {}) {
  const summaries = new Map([[overrides.base ?? base, sshOriginal]]);
  const asked = [];
  const providers = [{id: "https", mode: "native", fields: [{id: "url"}, {id: "ca_file", optional: true}]},
    {id: "ssh", mode: "native", fields: [{id: "host"}, {id: "identity_file", optional: true}]}];
  const first = await fixture(t, {
    invoke: async input => {
      asked.push(input);
      if (input.op === "describe") return {providers};
      if (input.op === "summary") return {destinations: input.configs.map(path => summaries.get(path) ?? null)};
      return {state: "ready"};
    },
    ...overrides,
  });
  assert.equal((await first.send({op: "save", name: "Work HTTPS", provider: "https",
    fields: {url: "https://team.example.com", ca_file: "/Users/me/private-ca.pem"}})).state, "switching");
  const https = asked.find(input => input.op === "create").config;
  summaries.set(https, {transport: "https", origin: "https://team.example.com"});
  const running = await first.open();
  first.calls.length = asked.length = 0;
  return {...first, ...running, summaries, asked, https};
}

async function onlyCatalog(directory) {
  const [name, ...others] = (await readdir(directory)).filter(entry => entry.startsWith("connections-"));
  assert.deepEqual(others, []);
  return join(directory, name);
}

test("alternatives names the other saved connections with the transport the Client reports", async t => {
  const {send, open, asked, list, summaries, directory, settings} = await offerFixture(t);
  assert.equal(settings.current.name, "Work HTTPS");
  // The original profile has no provider in the catalog: only the Client knows it is SSH.
  assert.equal(list.profiles[0].provider, undefined);
  assert.deepEqual(await send({op: "alternatives", configs: ["/etc/passwd"], id: "default", fields: {}}),
    {alternatives: [{id: "default", name: "Original TeamUp profile", transport: "ssh"}]});
  // The bridge asks about its own paths only, and never about the running profile.
  assert.deepEqual(asked, [{op: "summary", configs: [base]}]);

  // A profile whose file is gone, one the Client describes wrongly, and a
  // retired chat record are left out; only id, name and transport are returned.
  const file = await onlyCatalog(directory);
  const catalog = JSON.parse(await readFile(file, "utf8"));
  const entry = (id, name) => ({id, name, provider: "ssh", mode: "native",
    fields: {host: "deploy@office", identity_file: "/Users/me/.ssh/id_office"},
    config: "/home/test/profiles/" + id + "/client.json"});
  catalog.profiles.push(entry("office", "Office SSH"), entry("gone", "Deleted"), entry("odd", "Malformed"),
    {id: "chat", name: "Old chat", provider: "chat-test", mode: "chat", fields: {room: "r"}, secret: "c2VjcmV0"});
  await writeFile(file, JSON.stringify(catalog));
  summaries.set("/home/test/profiles/office/client.json", {transport: "ssh", host: "office", port: 8765,
    identity_file: "/Users/me/.ssh/id_office", user: "deploy"});
  summaries.set("/home/test/profiles/odd/client.json", {transport: "ssh", host: "deploy@office", port: 8765});
  const reopened = await open();
  asked.length = 0;
  const answer = await reopened.send({op: "alternatives"});
  assert.deepEqual(answer, {alternatives: [
    {id: "default", name: "Original TeamUp profile", transport: "ssh"},
    {id: "office", name: "Office SSH", transport: "ssh"},
  ]});
  assert.deepEqual(asked.at(-1).configs, [base, "/home/test/profiles/office/client.json",
    "/home/test/profiles/gone/client.json", "/home/test/profiles/odd/client.json"]);
  for (const hidden of ["deploy", "id_office", "/home/test", "/Users/me", "team-server", "8765", "c2VjcmV0"]) {
    assert.ok(!JSON.stringify(answer).includes(hidden), hidden);
  }
});

test("alternatives tells a helper that failed from one that offers nothing", async t => {
  const providers = [{id: "https", mode: "native", fields: [{id: "url"}]}];
  const failed = {error: "unavailable"};
  for (const [summary, expected] of [
    [() => ({error: "invalid_configuration"}), {alternatives: []}],  // it predates the operation
    [() => ({error: "unavailable"}), failed],
    [() => ({error: "invalid_request"}), failed],
    [() => { throw new Error("the helper could not be run"); }, failed],
    [() => ({destinations: []}), failed],                            // not one answer per path
    [() => ({destinations: "ssh"}), failed],
    [() => null, failed],
  ]) {
    const {send, open} = await fixture(t, {
      invoke: async input => input.op === "describe" ? {providers}
        : input.op === "summary" ? summary() : {state: "ready"},
    });
    assert.equal((await send({op: "save", name: "Work", provider: "https", fields: {url: "https://x.example"}})).state,
      "switching");
    assert.deepEqual(await (await open()).send({op: "alternatives"}), expected);
  }
  // With nothing else saved, and on a host without connection types, the helper is not run.
  for (const overrides of [{}, {noConnectionTypes: true}]) {
    const {send, calls} = await fixture(t, overrides);
    calls.length = 0;
    assert.deepEqual(await send({op: "alternatives"}), {alternatives: []});
    assert.deepEqual(calls, []);
  }
});

test("a helper that fails once keeps the offer on the page, which asks again 30 seconds later", async t => {
  // The page's own modules against this bridge; only the helper process is replaced.
  const modules = "../../../../client/shared/src/teamup_client/console/";
  const {destinationPanel} = await import(modules + "console-destination.mjs");
  const {connectionAlternatives} = await import(modules + "console-settings.mjs");
  let summary = "works", asked = 0;
  const {send, open} = await fixture(t, {invoke: async input => {
    if (input.op === "describe") return {providers: [{id: "https", mode: "native", fields: [{id: "url"}]}]};
    if (input.op !== "summary") return {state: "ready"};
    asked++;
    if (summary === "cannot run") throw new Error("spawn failed");
    if (summary === "fails") return {error: "unavailable"};
    return {destinations: input.configs.map(() => sshOriginal)};
  }});
  await send({op: "save", name: "Work", provider: "https", fields: {url: "https://team.example.com"}});
  const {settings} = await open();
  t.mock.method(globalThis, "fetch", (url, options) => settings.handle(Object.assign(
    new Request("teamup://console" + url, options), {initiatorOrigin: "teamup://console"})));
  const element = () => ({textContent: "", children: [], setAttribute() {}, removeAttribute() {}, addEventListener() {},
    append() {}, replaceChildren(...nodes) { this.children = nodes; }});
  const actions = element();
  let now = 0;
  const failed = {destination: {transport: "https", origin: "https://team.example.com"}, failure: "connection_failed"};
  const view = destinationPanel({
    read: async () => failed, create: element, observe() {}, root: element(), group: element(), button: element(),
    panel: element(), status: element(),
    problem: {notice: element(), message: element(), actions, note: element(), result: element(), now: () => now,
      alternatives: connectionAlternatives, select: async () => {}},
  });
  const settle = () => new Promise(resolve => setTimeout(resolve, 5));
  const offered = () => actions.children.map(child => child.textContent);
  const poll = async at => { now = at; await view.refresh(); await settle(); return asked; };
  const offer = ["Switch this window to \u201cOriginal TeamUp profile\u201d (SSH)"];
  await settle();
  assert.deepEqual(offered(), offer);
  for (const failure of ["cannot run", "fails"]) {
    summary = failure;
    const before = asked, start = now;
    view.refreshOffers();
    await settle();
    assert.equal(asked, before + 1);
    assert.deepEqual(offered(), offer, "one failure does not remove the offer");
    assert.equal(await poll(start + 29_999), before + 1);
    summary = "works";
    assert.equal(await poll(start + 30_000), before + 2);
    assert.deepEqual(offered(), offer);
    assert.equal(await poll(start + 90_000), before + 2);
  }
});

test("a summary helper that hangs is ended soon and holds up a select no longer", async t => {
  const {runHelper, helperTimeouts} = require("../../../../client/shared/desktop/settings.cjs");
  assert.deepEqual(helperTimeouts, {summary: 10000, missing: 10000, other: 115000});
  const hang = [process.execPath, "-e", "process.stdin.resume(); setInterval(() => {}, 1000)"];
  const {send, open, calls} = await fixture(t, {
    invoke: input => input.op === "summary" ? runHelper(hang, input, process.env, {summary: 100, other: 60000})
      : Promise.resolve(input.op === "describe" ? {providers: [{id: "https", mode: "native", fields: [{id: "url"}]}]}
        : {state: "ready"}),
  });
  await send({op: "save", name: "Work", provider: "https", fields: {url: "https://team.example.com"}});
  const running = await open();
  calls.length = 0;
  const started = performance.now();
  const answers = await Promise.all([running.send({op: "alternatives"}), running.send({op: "select", id: "default"})]);
  assert.deepEqual(answers, [{error: "unavailable"}, {state: "switching"}]);
  assert.ok(performance.now() - started < 30000);
});

test("a catalog too large for one helper request still offers the connections that fit", async t => {
  const {open, asked, summaries, directory} = await offerFixture(t);
  const file = await onlyCatalog(directory);
  const catalog = JSON.parse(await readFile(file, "utf8"));
  for (let i = 0; i < 1500; i++) {
    // The helper's limit counts bytes: each of these characters is three.
    const config = "/home/test/" + "\u56e2\u961f".repeat(30) + "/" + String(i).padStart(16, "0") + "/client.json";
    catalog.profiles.push({id: "id" + i, name: "SSH " + i, provider: "ssh", mode: "native", fields: {host: "office"}, config});
    summaries.set(config, sshOriginal);
  }
  await writeFile(file, JSON.stringify(catalog));
  const running = await open();
  asked.length = 0;
  const {alternatives} = await running.send({op: "alternatives"});
  assert.ok(alternatives.length > 200 && alternatives.length < 1500);
  assert.equal(alternatives[0].id, "default");
  assert.ok(Buffer.byteLength(JSON.stringify(asked.at(-1))) < 65536);
});

test("the offer's select sends no credential, runs no helper and leaves the HTTPS profile as it was", async t => {
  // Real profile files, so that "unchanged" is about bytes on disk.
  const home = await mkdtemp(join(tmpdir(), "teamup-offer-"));
  t.after(() => rm(home, {recursive: true, force: true}));
  const sshFile = join(home, "client.json");
  const {send, open, asked, calls, directory, https, settings} = await offerFixture(t, {base: sshFile});
  const {mkdir, stat} = require("node:fs/promises");
  const {dirname} = require("node:path");
  await mkdir(dirname(https), {recursive: true});
  const httpsBytes = JSON.stringify({server_url: "https://team.example.com", account_token: "https-account-token",
    socket_path: join(dirname(https), "client.sock"), bindings: [{session: "agent-on-https"}]});
  await writeFile(https, httpsBytes);
  await writeFile(join(dirname(https), "client.sock.cache"), "offline cache of the HTTPS profile");
  await writeFile(sshFile, JSON.stringify({server_url: "http://127.0.0.1:8765", managed_ssh: {host: "team-server"}}));
  const snapshot = async () => Promise.all([https, join(dirname(https), "client.sock.cache"), sshFile]
    .map(async path => [path, (await readFile(path)).toString("hex"), (await stat(path)).mtimeMs]));
  const filesBefore = await snapshot();
  const catalogBefore = JSON.parse(await readFile(await onlyCatalog(directory), "utf8"));
  assert.equal(settings.config, https);

  const {alternatives} = await send({op: "alternatives"});
  assert.deepEqual(alternatives.map(entry => entry.transport), ["ssh"]);
  asked.length = calls.length = 0;
  // Exactly what the renderer's button sends.
  assert.deepEqual(await send({op: "select", id: alternatives[0].id}), {state: "switching"});
  await new Promise(resolve => setImmediate(resolve));
  // No helper call, so no probe and no network; one relaunch.
  assert.deepEqual(asked, []);
  assert.deepEqual(calls, ["restart"]);

  // Only the selection changed in the catalog; the HTTPS entry is identical.
  const catalogAfter = JSON.parse(await readFile(await onlyCatalog(directory), "utf8"));
  assert.deepEqual(catalogAfter, {...catalogBefore, active: "default"});
  assert.deepEqual(await snapshot(), filesBefore);

  // Once committed, nothing else is accepted until the relaunch.
  assert.deepEqual(await send({op: "select", id: catalogBefore.active}), {error: "switching"});
  assert.deepEqual(await send({op: "alternatives"}), {error: "switching"});

  // After the relaunch, and after any later restart, the window runs the SSH
  // profile and the HTTPS connection is still saved for the way back.
  for (let restart = 0; restart < 2; restart++) {
    const next = await open();
    assert.equal(next.settings.config, sshFile);
    assert.equal(next.list.active, "default");
    assert.deepEqual(next.list.profiles.map(profile => profile.name), ["Original TeamUp profile", "Work HTTPS"]);
    assert.deepEqual(await next.send({op: "alternatives"}),
      {alternatives: [{id: catalogBefore.active, name: "Work HTTPS", transport: "https"}]});
  }
  assert.deepEqual(await snapshot(), filesBefore);
});

test("two windows that both choose the saved SSH connection cause one switch", async t => {
  const {send, calls, directory} = await offerFixture(t);
  // Both windows have the offer on screen; neither knows about the other.
  const offers = await Promise.all([send({op: "alternatives"}), send({op: "alternatives"})]);
  const answers = await Promise.all(offers.map(({alternatives}) => send({op: "select", id: alternatives[0].id})));
  assert.deepEqual(answers, [{state: "switching"}, {error: "switching"}]);
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(calls.filter(call => call === "restart"), ["restart"]);
  assert.equal(JSON.parse(await readFile(await onlyCatalog(directory), "utf8")).active, "default");
});

test("a saved name is made safe to show in the offer and one with nothing to show is left out", async t => {
  const {open, summaries, directory} = await offerFixture(t);
  const file = await onlyCatalog(directory);
  const catalog = JSON.parse(await readFile(file, "utf8"));
  for (const [id, name] of [["a", "Office\u202e\n SSH"], ["b", "\u200b"]]) {
    const config = "/home/test/profiles/" + id + "/client.json";
    catalog.profiles.push({id, name, provider: "ssh", mode: "native", fields: {host: "office"}, config});
    summaries.set(config, sshOriginal);
  }
  await writeFile(file, JSON.stringify(catalog));
  const {alternatives} = await (await open()).send({op: "alternatives"});
  assert.deepEqual(alternatives.map(({id, name}) => [id, name]),
    [["default", "Original TeamUp profile"], ["a", "Office SSH"]]);
});

test("a select from another origin or for an unknown connection changes nothing", async t => {
  const {settings, send, calls, directory} = await offerFixture(t);
  const before = await readFile(await onlyCatalog(directory));
  for (const handle of Object.values(bridges(settings, () => assert.fail("no Client is needed")))) {
    for (const body of [{op: "select", id: "default"}, {op: "alternatives"}]) {
      const refused = await handle(request(body, "https://outside.invalid"));
      assert.equal(refused.status, 403);
      assert.deepEqual(await refused.json(), {error: "forbidden"});
    }
  }
  assert.deepEqual(await send({op: "select", id: "not-a-saved-connection"}), {error: "invalid_request"});
  assert.deepEqual(await send({op: "select"}), {error: "invalid_request"});
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(calls, []);
  assert.ok(before.equals(await readFile(await onlyCatalog(directory))));
});

test("both bridges pass on a failure class only for a direct destination", async t => {
  const {settings} = await fixture(t);
  const https = {transport: "https", origin: "https://team.example.com"};
  const local = {transport: "http", origin: "http://127.0.0.1:8765"};
  let body;
  const {endpoint} = await clientListener(t, () => [200, body]);
  for (const [sent, expected] of [
    [{destination: https, failure: "connection_failed"}, {destination: https, failure: "connection_failed"}],
    [{destination: https, failure: "certificate_untrusted"}, {destination: https, failure: "certificate_untrusted"}],
    [{destination: local, failure: "server_unavailable"}, {destination: local, failure: "server_unavailable"}],
    // An older Client, an unknown class and raw error text are not passed on.
    [{destination: https}, {destination: https}],
    [{destination: https, failure: null}, {destination: https}],
    [{destination: https, failure: "unavailable"}, {destination: https}],
    [{destination: https, failure: "[SSL: CERTIFICATE_VERIFY_FAILED] unable to get local issuer"}, {destination: https}],
    [{destination: https, failure: ["connection_failed"]}, {destination: https}],
    // SSH and private-socket profiles never carry one.
    [{destination: sshOriginal, failure: "connection_failed"}, {destination: sshOriginal}],
    [{destination: {...local, private_socket: true}, failure: "connection_failed"},
      {destination: {...local, private_socket: true}}],
  ]) {
    body = sent;
    for (const [name, handle] of Object.entries(bridges(settings, () => endpoint))) {
      assert.deepEqual(await (await handle(destinationRequest())).json(),
        {profile_name: "Original TeamUp profile", ...expected}, name + " " + JSON.stringify(sent));
    }
  }
  body = {destination: null, failure: "connection_failed"};
  for (const handle of Object.values(bridges(settings, () => endpoint))) {
    assert.deepEqual(await (await handle(destinationRequest())).json(),
      {profile_name: "Original TeamUp profile", destination: null, reason: "invalid"});
  }
});
