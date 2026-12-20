"use strict";

const {spawn} = require("node:child_process");
const {randomUUID, createHash} = require("node:crypto");
const {mkdir, readFile, rename, rm, writeFile} = require("node:fs/promises");
const {homedir} = require("node:os");
const {delimiter, join, posix} = require("node:path");
const {isDeepStrictEqual} = require("node:util");

const origin = "teamup://console";
const limit = 65536;

function runHelper(command, request, environment) {
  return new Promise((resolve, reject) => {
    const persistent = request.op === "serve";
    const child = spawn(command[0], command.slice(1), {
      windowsHide: true, stdio: ["pipe", "pipe", "ignore"], timeout: persistent ? 0 : 115000,
      env: environment ?? {...process.env, PATH: [join(homedir(), ".local/bin"), process.env.PATH].join(delimiter)},
    });
    let result = "";
    if (persistent) {
      const timer = setTimeout(() => child.kill(), 30000);
      child.once("close", () => clearTimeout(timer));
      child.stdout.setEncoding("utf8").on("data", function handshake(chunk) {
        const end = chunk.indexOf("\n");
        result += end < 0 ? chunk : chunk.slice(0, end);
        if (result.length > 8192) return child.kill();
        if (end < 0) return;
        child.stdout.off("data", handshake);
        child.stdout.resume();
        clearTimeout(timer);
        try {
          const {endpoint, profile} = JSON.parse(result);
          if (!endpoint || !profile) throw new Error();
          resolve({endpoint, profile, child});
        } catch {
          child.stdin.end();
          reject(new Error("The Client could not open this connection."));
        }
      });
      child.on("error", reject);
      child.stdin.on("error", reject);
      child.on("close", () => reject(new Error("Client stopped.")));
      child.stdin.write(JSON.stringify(request) + "\n");
      return;
    }
    child.on("error", reject);
    child.stdin.on("error", reject);
    child.stdout.setEncoding("utf8").on("data", chunk => {
      result += chunk;
      if (result.length > 4000000) child.kill();
    });
    child.on("close", code => {
      try {
        if (code !== 0) throw new Error("Settings helper unavailable");
        resolve(JSON.parse(result));
      } catch (error) { reject(error); }
    });
    child.stdin.end(JSON.stringify(request));
  });
}

async function createSettings({base, directory, namespace = "", storage, invoke, actions, restart}) {
  const key = createHash("sha256").update(JSON.stringify([base, namespace])).digest("hex").slice(0, 16);
  const file = join(directory, "connections-" + key + ".json");
  const original = {id: "default", name: "Original TeamUp profile", mode: "native", config: base};
  let catalog;
  try {
    catalog = JSON.parse(await readFile(file, "utf8"));
    if (!Array.isArray(catalog.profiles)) throw new Error("Invalid connection catalog");
  } catch (error) {
    if (error.code !== "ENOENT") throw error;
    catalog = {profiles: [], active: original.id};
  }
  const find = id => id === original.id ? original : catalog.profiles.find(p => p.id === id);
  let current = find(catalog.active);
  if (!current) throw new Error("Missing selected profile");
  let switching = false;
  let providers;
  let pending = Promise.resolve();

  async function persist(next) {
    await mkdir(directory, {recursive: true, mode: 0o700});
    const temporary = file + "." + randomUUID();
    try {
      await writeFile(temporary, JSON.stringify(next), {flag: "wx", mode: 0o600});
      await rename(temporary, file);
      catalog = next;
    } finally {
      await rm(temporary, {force: true});
    }
  }

  function publicProfile({id, name, provider, mode, fields, secret}) {
    return {id, name, provider, mode, fields, remembered: Boolean(secret)};
  }

  function unseal(profile) {
    if (!profile.secret) return "";
    const record = JSON.parse(storage.decryptString(Buffer.from(profile.secret, "base64")));
    if (record.id !== profile.id || record.provider !== profile.provider) throw new Error("Wrong credential scope");
    return record.credential;
  }

  let runtime;
  let generation = 0;
  function stop() {
    generation++;
    runtime?.then(({child}) => child.stdin.end(), () => {});
    runtime = undefined;
  }
  async function launch() {
    if (current.mode !== "chat" || switching) throw new Error("Invalid connection");
    const epoch = generation;
    if (!runtime) {
      const pending = invoke({op:"serve", name:current.name, installation:current.installation ?? current.id,
        provider:current.provider, values:{...current.fields, credential:unseal(current)}});
      runtime = pending;
      try {
        const {child} = await pending;
        if (epoch !== generation) throw new Error("Connection closed");
        child.once("close", () => { if (runtime === pending) runtime = undefined; });
      } catch (error) {
        if (runtime === pending) runtime = undefined;
        throw error;
      }
    }
    // A second reader may already be awaiting this handshake when stop runs.
    const {endpoint} = await runtime;
    if (epoch !== generation) throw new Error("Connection closed");
    return endpoint;
  }

  async function apply(input) {
    if (switching) return {error: "switching"};
    const {op, id} = input;
    if (op === "list") {
      if (!providers) {
        try {
          const result = await invoke({op: "describe"});
          if (Array.isArray(result.providers)) providers = result.providers;
        } catch { /* Settings actions stay available during runtime failures. */ }
      }
      const available = Object.keys(actions).filter(op => current.mode !== "chat" ||
        (op !== "password" && op !== "forget"));
      if (current.mode === "chat" && current.secret) available.push("forget");
      return {providers: providers ?? [], profiles: [original, ...catalog.profiles].map(publicProfile),
        active: current.id, actions: available, mcpProfile: await runtime?.then(r => r.profile, () => null)};
    }
    if (op === "forget" && current.mode === "chat" && current.secret) {
      const profiles = catalog.profiles.map(p => p === current ? {...p, secret: undefined} : p);
      await persist({...catalog, profiles});
      current = find(catalog.active);
      stop();
      setImmediate(restart);
      return {state: "forgotten"};
    }
    if (current.mode === "chat" && (op === "password" || op === "forget")) return {error:"invalid_request"};
    if (Object.hasOwn(actions, op)) return (await actions[op]()) ?? {state: "done"};
    let selected = find(id);
    let profiles = catalog.profiles;
    if (op === "test" || op === "save") {
      const form = providers?.find(x => x.id === input.provider);
      if (!form || !input.fields || typeof input.fields !== "object" || Array.isArray(input.fields)
          || (id && (!selected || selected === original))) return {error: "invalid_request"};
      const fields = {...input.fields};
      const credential = fields.credential || "";
      delete fields.credential;
      if (Object.keys(fields).some(k => !form.fields.some(f => f.id === k && f.type !== "password")) ||
          typeof credential !== "string") return {error: "invalid_request"};
      if (form.id === "slack" && typeof fields.additional_channels === "string" &&
          !fields.additional_channels.trim()) delete fields.additional_channels;
      const same = selected?.provider === form.id && isDeepStrictEqual(selected.fields, fields);
      const secret = credential || (same ? unseal(selected) : "");
      const values = secret ? {...fields, credential: secret} : fields;
      if (op === "test") return invoke({op, provider: form.id, values});
      const name = typeof input.name === "string" && input.name.trim();
      if (!name || name.length > 64 || [original,...profiles].some(p => p.id !== id &&
          p.name.toLowerCase() === name.toLowerCase())) return {error: "invalid_name"};
      const entry = {id: randomUUID(), name, provider: form.id, mode: form.mode, fields};
      // Adding channels preserves the agent profile, never permission to reuse a secret.
      const baseFields = ({additional_channels, ...rest}) => rest;
      if (same || (form.id === "slack" && selected?.provider === form.id &&
          isDeepStrictEqual(baseFields(selected.fields), baseFields(fields)))) {
        entry.installation = selected.installation ?? selected.id;
      }
      if (secret) {
        if (!storage.isEncryptionAvailable() || (process.platform === "linux" && storage.getSelectedStorageBackend?.() === "basic_text"))
          return {error: "secure_storage_unavailable"};
        entry.secret = storage.encryptString(JSON.stringify({
          id: entry.id, provider: form.id, credential: secret,
        })).toString("base64");
      }
      if (form.mode === "native") {
        entry.config = same ? selected.config :
          posix.join(posix.dirname(base), "profiles", entry.id.replaceAll("-", "").slice(0, 16), "client.json");
      }
      const result = await invoke({op: same ? "test" : "create", provider: form.id, values, config: entry.config});
      if (result.state !== "ready") return result;
      // Preserve the old login, socket and bindings if an edit changes a native destination.
      if (selected?.mode === "native" && !same) {
        const taken = new Set([...profiles.map(p => p.name), name].map(value => value.toLowerCase()));
        const backup = {...selected};
        for (let i = 1; ; i++) {
          const suffix = i === 1 ? " (previous)" : " (previous " + i + ")";
          const prefix = selected.name.slice(0, 64 - suffix.length).replace(/[\uD800-\uDBFF]$/, "").trimEnd();
          backup.name = prefix + suffix;
          if (!taken.has(backup.name.toLowerCase())) break;
        }
        profiles = profiles.map(p => p === selected ? backup : p);
      } else profiles = profiles.filter(p => p.id !== id);
      profiles = [...profiles, entry];
      selected = entry;
    } else if (op !== "select" || !selected) return {error: "invalid_request"};
    if (selected === current) return {state: "current"};
    await persist({profiles, active: selected.id});
    switching = true;
    stop();
    setImmediate(restart);
    return {state: "switching"};
  }

  async function handle(request) {
    const respond = (body, status=200) => Response.json(body, {status, headers: {"Cache-Control":"no-store"}});
    if (request.url !== origin + "/api/settings" || request.initiatorOrigin !== origin)
      return respond({error:"forbidden"},403);
    if (request.method !== "POST" || request.headers.get("Content-Type") !== "application/json")
      return respond({error:"invalid_request"},400);
    let input;
    try {
      const bytes = await request.arrayBuffer();
      if (bytes.byteLength > limit) return respond({error:"invalid_request"},413);
      input = JSON.parse(Buffer.from(bytes));
      if (!input || typeof input.op !== "string") throw new Error();
    } catch { return respond({error:"invalid_request"},400); }
    const operation = pending.then(() => apply(input));
    pending = operation.catch(() => {});
    try { return respond(await operation); }
    catch { return respond({error:input.op === "send" ? "outcome_unknown" : "unavailable"},503); }
  }

  return {launch, stop, get current() { return publicProfile(current); }, config: current.config, handle};
}

module.exports = {createSettings, runHelper};
