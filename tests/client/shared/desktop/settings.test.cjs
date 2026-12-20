const assert = require("node:assert/strict");
const {mkdtemp, readFile, readdir, rm} = require("node:fs/promises");
const {join, resolve} = require("node:path");
const {tmpdir} = require("node:os");
const test = require("node:test");
const {createSettings} = require("../../../../client/shared/desktop/settings.cjs");
const mac = require("../../../../client/macos/desktop/console-protocol.cjs");
const win = require("../../../../client/windows-wsl/desktop/console-protocol.cjs");
const origin = "teamup://console";
const assets = resolve(__dirname, "../../../../client/shared/src/teamup_client/console");

function request(body, source = origin, suffix = "") {
  return Object.assign(new Request(origin + "/api/settings" + suffix, {
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body),
  }), {initiatorOrigin: source});
}

async function fixture(t) {
  const directory = await mkdtemp(join(tmpdir(), "teamup-settings-"));
  t.after(() => rm(directory, {recursive:true, force:true}));
  const calls = [];
  const providers = [
    {id:"slack", mode:"chat", fields:[{id:"room"},{id:"additional_channels"},{id:"credential",type:"password"}]},
    {id: "native-test", mode: "native", fields:[{id:"url"}]},
    {id: "chat-test", mode: "chat", fields:[{id:"room"}, {id:"credential", type:"password"}]},
  ];
  const storage = {isEncryptionAvailable: () => true,
    encryptString: value => Buffer.from(value), decryptString: bytes => bytes.toString()};
  const options = {
    base:"/home/test/client.json", directory, storage,
    actions: {password: () => calls.push("password"), forget: () => calls.push("forget")},
    invoke: async input => {
      calls.push(input);
      if (input.op === "describe") return {providers};
      if (input.values.url === "offline") return {error:"unavailable"};
      return {state:"ready"};
    },
    restart: () => calls.push("restart"),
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
  const input = {name:"Pilot", provider:"chat-test",fields:{room:"one",credential:"fixture-secret"}};
  options.storage.isEncryptionAvailable = () => false;
  assert.equal((await send({...input,op:"save"})).error,"secure_storage_unavailable");
  options.storage.isEncryptionAvailable = () => true;
  assert.equal((await send({...input,op:"save"})).state,"switching");
  const next = await open();
  assert.ok(!JSON.stringify(next.list).includes("fixture-secret"));
  const raw = await readFile(join(directory,(await readdir(directory))[0]),"utf8");
  assert.ok(!raw.includes("fixture-secret"));
  assert.equal((await next.send({op:"send",id:"default"})).error,"invalid_request");
  assert.equal((await next.send({op:"read",id:next.list.active,params:{}})).error,"invalid_request");
  assert.equal((await next.send({op:"send",id:next.list.active,params:{}})).error,"invalid_request");
  await next.send({...input,op:"test",id:next.list.active,fields:{room:"one"}});
  assert.equal(calls.at(-1).values.credential,"fixture-secret");
  await next.send({...input,op:"test",id:next.list.active,fields:{room:"two"}});
  assert.equal(calls.at(-1).values.credential,undefined);
  assert.equal((await next.send({op:"forget"})).state,"forgotten");
  assert.equal(next.settings.current.remembered,false);
  assert.equal((await next.send({op:"select",id:next.list.active})).state,"current");
  assert.equal((await open()).list.profiles[1].remembered,false);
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

test("room connections launch a single scoped Client and never expose a manual send API", async t => {
  const {EventEmitter} = require("node:events");
  const {send, options, open} = await fixture(t);
  await send({op:"save", name:"Room", provider:"chat-test", fields:{room:"one",credential:"fixture-secret"}});
  const original = options.invoke;
  let launches = 0, stopped = 0;
  const child = new EventEmitter();
  child.stdin = {end: () => stopped++};
  options.invoke = async input => {
    if (input.op !== "serve") return original(input);
    assert.equal(input.values.credential, "fixture-secret");
    launches++;
    return {child, endpoint:"private-endpoint",profile:"/private/agent.json"};
  };
  const next = await open();
  assert.deepEqual(await Promise.all([next.settings.launch(),next.settings.launch()]),["private-endpoint","private-endpoint"]);
  const summary = await next.send({op:"list"});
  assert.equal(summary.mcpProfile,"/private/agent.json");
  assert.equal(launches,1);
  assert.doesNotMatch(JSON.stringify(summary),/private-endpoint|fixture-secret/);
  assert.equal((await next.send({op:"serve",id:summary.active})).error,"invalid_request");
  await next.send({op:"select",id:"default"});
  await new Promise(setImmediate);
  assert.equal(stopped,1);
});

test("a launched Client drains later output without treating it as another handshake", async () => {
  const {runHelper} = require("../../../../client/shared/desktop/settings.cjs");
  const source = `
    process.stdin.once("data", () => {
      process.stdout.write(JSON.stringify({endpoint:"fixture",profile:"agent.json"})+"\\n"+"x".repeat(10000));
    });
    process.stdin.resume();`;
  const {endpoint,child} = await runHelper([process.execPath,"-e",source],{op:"serve"});
  assert.equal(endpoint,"fixture");
  const closed = new Promise(resolve=>child.once("close",resolve));
  child.stdin.end();
  assert.equal(await closed,0);
});

test("Slack extras preserve installation independently of saved credential reuse", async t => {
  const {EventEmitter} = require("node:events");
  const {open, options, send, calls} = await fixture(t);
  const base = {op:"save", name:"Slack", provider:"slack"};
  const original = options.invoke;
  const launches = [];
  let stopped = 0;
  options.invoke = async input => {
    if (input.op === "serve") {
      launches.push(input);
      const child = new EventEmitter();
      child.stdin = {end: () => stopped++};
      return {child, endpoint:"online", profile:input.installation + "/agent.json"};
    }
    if (input.values?.additional_channels === "Cbad") {
      return {error:"unsupported_capability", channel:"Cbad"};
    }
    return original(input);
  };
  const fields = {room:"C1",credential:"fixture"};
  assert.equal((await send({...base,fields})).state, "switching");
  const first = await open();
  const id = first.list.active;
  assert.deepEqual(first.settings.current.fields, {room:"C1"});
  await first.settings.launch();
  assert.equal(launches[0].installation,id);
  await first.send({...base,id,op:"test",fields:{room:"C1",additional_channels:""}});
  assert.equal(calls.at(-1).values.credential,"fixture");
  await first.send({...base,id,op:"test",fields:{room:"C1",additional_channels:"C2"}});
  assert.equal(calls.at(-1).values.credential,undefined);
  assert.deepEqual(await first.send({...base,id,fields:{...fields,additional_channels:"Cbad"}}),
    {error:"unsupported_capability",channel:"Cbad"});
  assert.equal((await open()).list.active,id);
  assert.equal(await first.settings.launch(),"online");
  assert.equal(stopped,0);
  let current = first;
  for (const next of [
    {...fields,additional_channels:"C2"},
    {...fields,additional_channels:"C2",credential:"new-token"},
    {...fields,additional_channels:""},
    {...fields,room:"C3"}
  ]) {
    assert.equal((await current.send({...base,id:current.list.active,fields:next})).state,"switching");
    current = await open();
    await current.settings.launch();
    const expected = next.room === "C3" ? current.list.active : id;
    assert.equal(launches.at(-1).installation,expected);
    assert.equal((await current.send({op:"list"})).mcpProfile,expected + "/agent.json");
  }
});
