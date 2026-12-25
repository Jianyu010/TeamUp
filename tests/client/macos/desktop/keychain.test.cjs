const assert = require("node:assert/strict");
const { createHash, randomBytes } = require("node:crypto");
const { mkdtemp, readFile, readdir, rm, writeFile } = require("node:fs/promises");
const { tmpdir } = require("node:os");
const { join } = require("node:path");
const test = require("node:test");
const { createKeychain } = require("../../../../client/macos/desktop/keychain.cjs");

function fakeStorage() {
  const encrypted = new Map();
  return {
    isAsyncEncryptionAvailable: async () => true,
    async encryptStringAsync(plaintext) {
      const token = randomBytes(32);
      encrypted.set(token.toString("hex"), plaintext);
      return token;
    },
    async decryptStringAsync(token) {
      const plaintext = encrypted.get(token.toString("hex"));
      if (plaintext === undefined) throw new Error("Test codec could not decrypt the record");
      return { result: plaintext, shouldReEncrypt: false };
    },
  };
}

async function fakeKeychain(t, safeStorage = fakeStorage()) {
  const directory = await mkdtemp(join(tmpdir(), "teamup-test-keychain-"));
  t.after(() => rm(directory, { recursive: true, force: true }));
  const helper = join(directory, "helper");
  await writeFile(helper, `#!/usr/bin/env node
const { readFileSync, writeFileSync, rmSync } = require("node:fs");
const { join } = require("node:path");
const [operation, account, ...extra] = process.argv.slice(2);
if (!/^[0-9a-f]{64}$/.test(account) || extra.length) process.exit(1);
const item = join(__dirname, account);
try {
  if (operation === "get") process.stdout.write(readFileSync(item));
  else if (operation === "put") writeFileSync(item, readFileSync(0));
  else if (operation === "forget") rmSync(item, { force: true });
  else process.exit(1);
} catch (error) {
  process.exit(error.code === "ENOENT" ? 2 : 1);
}
`, { mode: 0o700 });
  return { directory, helper, keychain: createKeychain(helper, safeStorage) };
}

test("Keychain helper gets only ciphertext scoped to the profile", async (t) => {
  const { directory, keychain } = await fakeKeychain(t);
  const profile = join(directory, "profile with spaces.json");
  const other = join(directory, "another.json");
  const credentials = {
    username: "TeamUp test",
    password: "synthetic\n'🔑'\tpayload",
    scope: "synthetic-server-scope",
  };

  assert.equal(await keychain.get(profile), null);
  await keychain.put(profile, credentials);
  const account = createHash("sha256").update(profile).digest("hex");
  const helperRecord = await readFile(join(directory, account));
  for (const field of Object.values(credentials)) {
    assert.equal(helperRecord.includes(field), false);
  }
  assert.deepEqual(await keychain.get(profile), credentials);
  assert.equal(await keychain.get(other), null);
  const otherAccount = createHash("sha256").update(other).digest("hex");
  await writeFile(join(directory, otherAccount), helperRecord);
  await assert.rejects(keychain.get(other), {message: "Could not access the macOS Keychain."});

  const updated = { ...credentials, password: "new synthetic value" };
  await keychain.put(profile, updated);
  assert.deepEqual(await keychain.get(profile), updated);

  await keychain.forget(profile);
  await keychain.forget(profile);
  assert.equal(await keychain.get(profile), null);
});

test("Keychain errors hide helper output and reject invalid or oversized records", async (t) => {
  const { directory, helper, keychain } = await fakeKeychain(t);
  const profile = join(directory, "profile.json");
  const genericError = { message: "Could not access the macOS Keychain." };
  for (const program of [
    'process.stderr.write("synthetic secret"); process.exitCode = 1;',
    'process.stdout.write("invalid synthetic record");',
    'process.stdout.write(JSON.stringify({username: "sample", password: null}));',
    'process.stdout.write("x".repeat(1024 * 16));',
  ]) {
    await writeFile(helper, `#!/usr/bin/env node\n${program}\n`);
    await assert.rejects(keychain.get(profile), genericError);
  }
});

test("Keychain refuses to store credentials when encryption is unavailable", async (t) => {
  const storage = fakeStorage();
  storage.isAsyncEncryptionAvailable = async () => false;
  const { directory, keychain } = await fakeKeychain(t, storage);
  await assert.rejects(
    keychain.put(join(directory, "profile.json"), {
      username: "test account",
      password: "synthetic test password",
      scope: "synthetic-server-scope",
    }),
    { message: "Could not access the macOS Keychain." },
  );
  assert.deepEqual(await readdir(directory), ["helper"]);
});

test("Keychain re-encrypts a credential after the OS rotates its key", async (t) => {
  const storage = fakeStorage();
  const unwrap = storage.decryptStringAsync;
  storage.decryptStringAsync = async (encrypted) => ({
    ...await unwrap(encrypted),
    shouldReEncrypt: true,
  });
  const { directory, keychain } = await fakeKeychain(t, storage);
  const profile = join(directory, "profile.json");
  const item = join(directory, createHash("sha256").update(profile).digest("hex"));
  const credentials = {
    username: "test account",
    password: "synthetic test password",
    scope: "synthetic-server-scope",
  };
  await keychain.put(profile, credentials);
  const previous = await readFile(item);
  assert.deepEqual(await keychain.get(profile), credentials);
  assert.notDeepEqual(await readFile(item), previous);
});


test("Keychain stores an offline grant without keeping a rejected password", async (t) => {
  const {directory, keychain} = await fakeKeychain(t);
  const profile = join(directory, "profile.json");
  const record = {scope: "synthetic-server-scope", offlineGrant: "a".repeat(43)};
  await keychain.put(profile, record);
  assert.deepEqual(await keychain.get(profile), record);
  await assert.rejects(keychain.put(profile, {...record, username: "partial"}));
});

test("a delayed approval cannot rotate or replace a saved item after timeout", async (t) => {
  const storage = fakeStorage();
  const {directory, helper, keychain} = await fakeKeychain(t, storage);
  const profile = join(directory, "profile.json");
  const record = {scope: "pilot", username: "alice", password: "fixture"};
  await keychain.put(profile, record);
  const original = storage.decryptStringAsync;
  const approval = Promise.withResolvers();
  storage.decryptStringAsync = async token => {
    await approval.promise;
    return {...await original(token), shouldReEncrypt: true};
  };
  const upgrade = createKeychain(helper, storage, 30);
  await assert.rejects(upgrade.get(profile), {reason: "timeout"});
  await keychain.forget(profile);
  approval.resolve();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(await upgrade.get(profile), null);
});

test("a blocked encryption backend cannot delay sign-in forever or perform a late write", async (t) => {
  const storage = fakeStorage();
  const {directory, helper, keychain} = await fakeKeychain(t, storage);
  const profile = join(directory, "profile.json");
  const record = {scope: "pilot", username: "alice", password: "fixture"};
  await keychain.put(profile, record);
  const approval = Promise.withResolvers();
  storage.isAsyncEncryptionAvailable = () => approval.promise;
  const upgrade = createKeychain(helper, storage, 30);
  await assert.rejects(upgrade.put(profile, {...record, password: "other"}), {reason: "timeout"});
  approval.resolve(true);
  assert.deepEqual(await upgrade.get(profile), record);
});

test("an upgrade keeps a scoped record and distinguishes helper refusal from absence", async (t) => {
  const storage = fakeStorage();
  const {directory, helper, keychain} = await fakeKeychain(t, storage);
  const profile = join(directory, "profile.json");
  const record = {scope: "pilot", username: "alice", password: "fixture"};
  await keychain.put(profile, record);
  const source = await readFile(helper, "utf8");
  const upgrade = createKeychain(helper, storage);
  for (const [code, reason] of [[3, "locked"], [4, "denied"], [1, "unavailable"]]) {
    await writeFile(helper, "#!/usr/bin/env node\nprocess.exit(" + code + ");\n");
    await assert.rejects(upgrade.get(profile), {reason});
  }
  await writeFile(helper, source + "\n// second build\n");
  assert.deepEqual(await upgrade.get(profile), record);
});

for (const next of ["forget", "save"]) {
  test(`a dispatched rotation finishes before explicit ${next}`, {timeout: 3000}, async () => {
    const {runInNewContext} = require("node:vm");
    const {resolve} = require("node:path");
    const source = await readFile(resolve(__dirname, "../../../../client/macos/desktop/keychain.cjs"), "utf8");
    const storage = fakeStorage();
    const decrypt = storage.decryptStringAsync;
    storage.decryptStringAsync = async data => ({...await decrypt(data), shouldReEncrypt: true});
    const started = Promise.withResolvers();
    const events = [];
    let item, finish;
    const execFile = (_, [op], options, done) => ({stdin: {on() {}, end(input) {
      events.push(op);
      if (op === "get") return done(null, item);
      if (op === "put" && events.length === 3) {
        finish = () => { item = input; events.push("rotated"); done(null); };
        started.resolve();
        return;
      }
      item = input;
      done(null);
    }}});
    const fixture = {exports: {}};
    runInNewContext(source, {
      module: fixture, Buffer, setTimeout, clearTimeout,
      require: id => id === "node:child_process" ? {execFile} : require(id),
    });
    const store = fixture.exports.createKeychain("synthetic", storage);
    const profile = "/fixture";
    const old = {scope: "test", username: "alice", password: "old"};
    await store.put(profile, old);
    const reading = store.get(profile);
    await started.promise;
    const controller = new AbortController();
    const pending = store.get(profile, controller.signal);
    controller.abort();
    const cancelled = assert.rejects(pending, {name: "AbortError"});
    const writing = next === "forget" ? store.forget(profile) : store.put(profile, {...old, password: "new"});
    await new Promise(resolve => setImmediate(resolve));
    finish();
    await Promise.all([reading, cancelled, writing]);
    assert.deepEqual(events, ["put", "get", "put", "rotated", next === "forget" ? "forget" : "put"]);
    if (next === "forget") assert.equal(item, undefined);
    else assert.equal(JSON.parse((await decrypt(item)).result).password, "new");
  });
}

test("a sign-in remembered for the HTTPS profile is never submitted on the SSH profile (#572)", async (t) => {
  const http = require("node:http");
  const { once } = require("node:events");
  const { copyFile } = require("node:fs/promises");
  const { createDesktopLogin } = require("../../../../client/macos/desktop/console-login.cjs");
  const { directory, keychain } = await fakeKeychain(t);
  const httpsProfile = join(directory, "profiles", "https", "client.json");
  const sshProfile = join(directory, "client.json");
  const account = path => createHash("sha256").update(path).digest("hex");
  const httpsScope = "a".repeat(64);
  const sshScope = "b".repeat(64);
  const remembered = { username: "alice", password: "the HTTPS profile's password", scope: httpsScope };
  await keychain.put(httpsProfile, remembered);
  const httpsItem = await readFile(join(directory, account(httpsProfile)));

  // The private login socket of the SSH profile's Client, after the window switched to it.
  const sockets = await mkdtemp("/tmp/teamup-offer-");
  t.after(() => rm(sockets, { recursive: true, force: true }));
  const requests = [];
  const client = http.createServer(async (request, response) => {
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    requests.push({ method: request.method, body: Buffer.concat(chunks).toString() });
    response.setHeader("Content-Type", "application/json");
    response.end(JSON.stringify({ state: "sign_in_required", remember_scope: sshScope }));
  });
  client.listen(join(sockets, "login.sock"));
  await once(client, "listening");
  t.after(() => { client.closeAllConnections(); client.close(); });
  const endpoint = { port: 1234, token: "a".repeat(43), loginSocket: join(sockets, "login.sock") };
  const submitted = () => requests.filter(request => request.method !== "GET");
  const switched = async () => {
    const login = createDesktopLogin(keychain, sshProfile);
    await login.restore(endpoint);
    return (await login.status(endpoint)).result;
  };

  // 1. Nothing is saved for the SSH profile: the HTTPS item is not looked at.
  assert.deepEqual(await switched(), { state: "sign_in_required", remember_available: true });
  // 2. The HTTPS item copied under the SSH profile's account is refused, not submitted.
  await copyFile(join(directory, account(httpsProfile)), join(directory, account(sshProfile)));
  assert.deepEqual(await switched(),
    { state: "sign_in_required", remember_available: true, remember_issue: "unavailable" });
  // 3. A record of the SSH profile that names the HTTPS transport is refused too.
  await keychain.put(sshProfile, remembered);
  assert.deepEqual(await switched(),
    { state: "sign_in_required", remember_available: true, remember_issue: "scope_changed" });
  assert.deepEqual(submitted(), []);
  assert.ok(!JSON.stringify(requests).includes(remembered.password));

  // 4. Only the SSH profile's own record, for its own transport, is submitted.
  const own = { username: "alice", password: "the SSH profile's password", scope: sshScope };
  await keychain.put(sshProfile, own);
  await createDesktopLogin(keychain, sshProfile).restore(endpoint);
  assert.deepEqual(submitted().map(request => JSON.parse(request.body)),
    [{ username: own.username, password: own.password, remember_scope: sshScope }]);
  // The HTTPS profile's item is byte-for-byte what it was.
  assert.ok(httpsItem.equals(await readFile(join(directory, account(httpsProfile)))));
  assert.deepEqual(await keychain.get(httpsProfile), remembered);
});
