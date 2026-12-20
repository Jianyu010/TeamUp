const { execFile } = require("node:child_process");
const { createHash } = require("node:crypto");
const { resolve } = require("node:path");

const recordLimit = 8192;
const unavailable = (reason = "unavailable") =>
  Object.assign(new Error("Could not access the macOS Keychain."), {reason});

function credentialRecord(value) {
  if (!value || typeof value.scope !== "string" || !value.scope) throw unavailable();
  const { username, password, scope, offlineGrant } = value;
  const hasPassword = typeof username === "string" && username && typeof password === "string" && password;
  if (!hasPassword && (username !== undefined || password !== undefined || offlineGrant === undefined)) {
    throw unavailable();
  }
  if (offlineGrant !== undefined &&
      (typeof offlineGrant !== "string" || !/^[A-Za-z0-9_-]{43}$/.test(offlineGrant))) throw unavailable();
  return { scope, ...(hasPassword ? {username, password} : {}), ...(offlineGrant === undefined ? {} : {offlineGrant}) };
}

function accountFor(profilePath) {
  return createHash("sha256").update(resolve(profilePath)).digest("hex");
}

function createKeychain(executable, safeStorage, encryptionTimeout = 5000) {
  function run(operation, account, input) {
    return new Promise((resolveResult, reject) => {
      const child = execFile(executable, [operation, account], {
        encoding: "buffer",
        maxBuffer: recordLimit,
        timeout: 5000,
        killSignal: "SIGKILL",
      }, (error, stdout) => {
        if (operation === "get" && error?.code === 2) resolveResult(null);
        else if (error?.killed) reject(unavailable("timeout"));
        else if (error?.code === 3) reject(unavailable("locked"));
        else if (error?.code === 4) reject(unavailable("denied"));
        else if (error) reject(unavailable());
        else resolveResult(stdout);
      });
      // A locked Keychain can cause the helper to exit before reading stdin.
      child.stdin.on("error", () => {});
      child.stdin.end(input);
    });
  }

  // Keep all Keychain mutations outside the race. A late callback cannot save
  // a cancelled sign-in or overwrite credentials after an explicit forget.
  async function withEncryption(operation) {
    let timer;
    let active = true;
    const deadline = new Promise((_, reject) => {
      timer = setTimeout(() => reject(unavailable("timeout")), encryptionTimeout);
    });
    try {
      return await Promise.race([deadline, encryptor(() => {
        if (!active) throw unavailable();
        return operation();
      })]);
    } finally {
      active = false;
      clearTimeout(timer);
    }
  }

  async function encryptor(operation) {
    try {
      if (await safeStorage.isAsyncEncryptionAvailable()) return await operation();
    } catch {
      // Neither the renderer nor logs receive errors from the encryption backend.
    }
    throw unavailable();
  }

  async function put(profilePath, credentials, signal) {
    const account = accountFor(profilePath);
    const encrypted = await withEncryption(() => safeStorage.encryptStringAsync(
      JSON.stringify({ account, ...credentialRecord(credentials) })
    ));
    if (!Buffer.isBuffer(encrypted) || !encrypted.length || encrypted.length > recordLimit) {
      throw unavailable();
    }
    signal?.throwIfAborted();
    await run("put", account, encrypted);
  }

  async function get(profilePath, signal) {
    signal?.throwIfAborted();
    const account = accountFor(profilePath);
    const encrypted = await run("get", account);
    signal?.throwIfAborted();
    if (encrypted === null) return null;
    const { credentials, shouldReEncrypt } = await withEncryption(async () => {
      const { result, shouldReEncrypt } = await safeStorage.decryptStringAsync(encrypted);
      const record = JSON.parse(result);
      if (record?.account !== account) throw unavailable();
      return { credentials: credentialRecord(record), shouldReEncrypt };
    });
    signal?.throwIfAborted();
    if (shouldReEncrypt) await put(profilePath, credentials, signal);
    return credentials;
  }

  // A rotation belongs to the read that requested it. Use the internal put
  // directly above, so it never queues behind its own unfinished read.
  let tail = Promise.resolve();
  function enqueue(operation) {
    const task = tail.then(operation);
    tail = task.then(() => {}, () => {});
    return task;
  }
  return {
    get: (profile, signal) => enqueue(() => get(profile, signal)),
    put: (profile, credentials) => enqueue(() => put(profile, credentials)),
    forget: profile => enqueue(() => run("forget", accountFor(profile))),
  };
}

module.exports = { createKeychain };
