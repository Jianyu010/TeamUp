"use strict";

const {spawn} = require("node:child_process");
const {randomUUID, createHash} = require("node:crypto");
const {mkdir, readFile, rename, rm, writeFile} = require("node:fs/promises");
const {homedir} = require("node:os");
const {delimiter, join, posix} = require("node:path");
const {isDeepStrictEqual} = require("node:util");

const origin = "teamup://console";
const limit = 65536;

const destinationReasons = new Set(["setup_required", "client_unavailable", "unauthorized", "unsupported", "invalid"]);
// The Client's own grammar for an SSH host or alias once the user is removed
// (teamup_client._connection.SSH_HOST), and for an origin it reports.
const sshHost = /^[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,254}$/;
const originShape = /^(https?):\/\/(\[[0-9a-fA-F:.]+\]|[^\s/?#\\@:[\]]+)(?::([1-9][0-9]{0,4}))?$/;
const loopbackHost = /^(localhost|127(?:\.(?:25[0-5]|2[0-4][0-9]|1?[0-9]?[0-9])){3}|\[::1\])$/;
// Why a direct HTTPS or loopback HTTP origin could not be used (#572).
const directFailures = new Set(["connection_failed", "certificate_untrusted", "server_unavailable"]);

function displayText(value) {
  return typeof value === "string" && value.length > 0 && value.length <= 300 &&
    !/[\p{Cc}\p{Cf}]/u.test(value);
}

// Shape check for the destination a Client reports (#573). It copies the
// documented fields one by one and rejects anything else; it never repairs a
// value and never reads a profile, so the Client stays the only place that
// decides what a destination says.
function destinationView(document) {
  if (!document || typeof document !== "object" || Array.isArray(document)) return null;
  const {transport, origin, host, port} = document;
  if (transport === "ssh") {
    return displayText(host) && sshHost.test(host) && Number.isInteger(port) && port >= 1 && port <= 65535
      ? {transport, host, port} : null;
  }
  if (transport !== "https" && transport !== "http") return null;
  if (!displayText(origin)) return null;
  const shape = originShape.exec(origin);
  if (!shape || shape[1] !== transport || Number(shape[3] ?? 1) > 65535) return null;
  let parsed;
  try { parsed = new URL(origin); } catch { return null; }
  if (parsed.protocol !== transport + ":" || parsed.username || parsed.password ||
      parsed.pathname !== "/" || parsed.search || parsed.hash) return null;
  // An ASCII origin must already be in the form the Client writes. A host with
  // other letters is shown as the Client wrote it.
  if (/^[\x21-\x7e]+$/.test(origin) && parsed.origin !== origin) return null;
  // The Client reports plain HTTP only for this computer.
  if (transport === "http" && !loopbackHost.test(parsed.hostname)) return null;
  return {transport, origin, ...(transport === "http" && document.private_socket === true ? {private_socket: true} : {})};
}

// The profile name as the Live panel may show it: the saved name without
// control and format characters (line breaks, bidirectional overrides,
// zero-width characters), or null when nothing showable is left.
function profileDisplayName(name) {
  if (typeof name !== "string") return null;
  const shown = name.replace(/[\p{Cc}\p{Cf}]/gu, "").trim();
  return displayText(shown) ? shown : null;
}

// Answer for the renderer's Live panel. `read` asks the Client attached to the
// selected profile and resolves that Client's relayed Response, or {reason}
// when there is no Client to ask. An older Client answers an unknown read
// with 404, 409 or a body without the key.
async function destinationAnswer(name, read) {
  const profileName = profileDisplayName(name);
  let reason = "client_unavailable";
  try {
    let answer = await read();
    if (answer instanceof Response) answer = await destinationBody(answer);
    if (destinationReasons.has(answer?.reason)) reason = answer.reason;
    else if ([200, 404, 409].includes(answer?.status)) {
      const body = answer.body;
      if (answer.status === 200 && answer.unreadable) reason = "invalid";
      else if (answer.status === 200 && body && typeof body === "object" && Object.hasOwn(body, "destination")) {
        const destination = destinationView(body.destination);
        if (destination) {
          const direct = destination.transport !== "ssh" && !destination.private_socket;
          return {profile_name: profileName, destination,
            ...(direct && directFailures.has(body.failure) ? {failure: body.failure} : {})};
        }
        reason = "invalid";
      } else reason = "unsupported";
    } else if ([401, 403].includes(answer?.status)) reason = "unauthorized";
    else if (Number.isInteger(answer?.status)) reason = "invalid";
  } catch { /* The local Client could not be started or reached. */ }
  return {profile_name: profileName, destination: null, reason};
}

// Read one small JSON answer from a relayed Client response.
async function destinationBody(response) {
  try {
    const text = await response.text();
    if (text.length <= 4096) return {status: response.status, body: JSON.parse(text)};
  } catch { /* Fall through: an oversized or undecodable answer is not shown. */ }
  return {status: response.status, unreadable: true};
}

// Operations share one queue, so a read that the page repeats on its own must
// not hold up what a person clicks for as long as a connection test may take.
const helperTimeouts = {summary: 10000, missing: 10000, other: 115000};

function runHelper(command, request, environment, timeouts = helperTimeouts) {
  return new Promise((resolve, reject) => {
    const child = spawn(command[0], command.slice(1), {
      windowsHide: true, stdio: ["pipe", "pipe", "ignore"],
      timeout: timeouts[request.op] ?? timeouts.other,
      env: environment ?? {...process.env, PATH: [join(homedir(), ".local/bin"), process.env.PATH].join(delimiter)},
    });
    let result = "";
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

async function createSettings({base, directory, namespace = "", storage, invoke, actions, restart,
    reopen, noConnectionTypes = false}) {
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
  if (current.mode !== "native") {
    // A saved chat connection no longer opens. Fall back to the original
    // profile without decrypting the stored credential. The record stays in
    // the catalog until the owner removes it.
    current = original;
  }
  let switching = false;
  let providers;
  let pending = Promise.resolve();

  // Only native connections are supported. A saved record in any other mode,
  // such as a retired chat connection from an earlier build, is
  // listed as unsupported and can only be removed.
  const unsupported = profile => profile.mode !== "native";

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

  // Whether the profile file of a named connection is gone (#763). The Client's
  // own helper decides. Returns "gone" or the code that refuses a removal, and
  // "failed" when there is no answer. An answer this bridge does not know is
  // no proof of anything.
  async function presence(profile) {
    let result;
    try { result = await invoke({op: "missing", config: profile.config}); }
    catch { return "failed"; }
    if (result?.error !== undefined) {
      switch (result.error) {
        // The helper ran into a failure of its own.
        case "unavailable": return "failed";
        // A helper that predates the question: it misses the provider in it.
        case "invalid_configuration": return "update_required";
        default: return "profile_unconfirmed";
      }
    }
    if (result?.state === "missing") {
      switch (result.client) {
        case "none": return "gone";
        case "running": return "profile_in_use";
        case "not_private": return "profile_not_private";
        default: return "profile_unconfirmed";
      }
    }
    switch (result?.state) {
      case "present": return "profile_present";
      case "blocked": return "profile_blocked";
      case "undecided": return "profile_undecided";
      default: return "profile_unconfirmed";
    }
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
      // Only offer connection types this build supports; an older helper that
      // still lists chat providers must not bring them back.
      const supported = (providers ?? []).filter(p => p.mode === "native");
      return {providers: supported, profiles: [original, ...catalog.profiles].map(publicProfile),
        active: current.id, actions: Object.keys(actions), noConnectionTypes};
    }
    if (op === "alternatives") {
      // Saved connections other than the running one, for the SSH offer
      // (#572). The Client's own summary says what each profile file is; the
      // answer carries a name and a transport, never fields or a path.
      // The helper reads at most 65536 bytes, so entries beyond that are not offered.
      let room = 60000;
      const others = noConnectionTypes ? [] :
        [original, ...catalog.profiles].filter(p => p !== current && !unsupported(p) && typeof p.config === "string" &&
          (room -= Buffer.byteLength(JSON.stringify(p.config)) + 1) >= 0);
      if (!others.length) return {alternatives: []};
      // A helper that cannot run rejects, which `handle` answers as an error.
      const result = await invoke({op: "summary", configs: others.map(p => p.config)});
      // How a helper that predates the operation refuses it.
      if (result?.error === "invalid_configuration") return {alternatives: []};
      const destinations = result?.destinations;
      if (!Array.isArray(destinations) || destinations.length !== others.length) return {error: "unavailable"};
      return {alternatives: others.flatMap(({id, name}, index) => {
        const transport = destinationView(destinations[index])?.transport;
        const shown = profileDisplayName(name);
        return transport && shown ? [{id, name: shown, transport}] : [];
      })};
    }
    if (Object.hasOwn(actions, op)) return (await actions[op]()) ?? {state: "done"};
    let selected = find(id);
    let profiles = catalog.profiles;
    if (op === "remove") {
      if (!selected || selected === original || (noConnectionTypes && !unsupported(selected))) return {error: "invalid_request"};
      if (!unsupported(selected)) {
        const found = await presence(selected);
        // The person may decide what the helper cannot, and nothing else.
        const decided = found === "profile_undecided" && input.confirm_undecided === true;
        if (found !== "gone" && !decided) return {error: found === "failed" ? "profile_unconfirmed" : found};
      }
      // Removing the selected record must not leave the catalog pointing at
      // it: the app already runs the original profile in its place. Removing
      // any other record leaves the running profile exactly as it is.
      const active = catalog.active === selected.id ? original.id : catalog.active;
      await persist({...catalog, profiles: profiles.filter(p => p.id !== selected.id), active});
      if (selected === current) {
        // The running profile is gone from the list: open the original one.
        switching = true;
        setImmediate(restart);
        return {state: "switching"};
      }
      return {state: "removed"};
    }
    if (op === "test" || op === "save") {
      // Editing or testing an unsupported record is refused, whatever
      // provider the request names.
      if (id && selected && unsupported(selected)) return {error: "unsupported_connection"};
      const form = providers?.find(x => x.id === input.provider);
      // First run (#571): a save addressed to the original entry publishes
      // the original profile, and a test addressed to it also reports what
      // that save would refuse. Both are accepted only while this process
      // runs that entry, and never on a host without connection types.
      const firstRun = selected === original && current === original && !noConnectionTypes;
      if (!form || form.mode !== "native" || !input.fields || typeof input.fields !== "object" || Array.isArray(input.fields)
          || (id && (!selected || (selected === original && !firstRun)))) return {error: "invalid_request"};
      const fields = {...input.fields};
      const credential = fields.credential || "";
      delete fields.credential;
      if (Object.keys(fields).some(k => !form.fields.some(f => f.id === k && f.type !== "password")) ||
          typeof credential !== "string") return {error: "invalid_request"};
      const same = selected?.provider === form.id && isDeepStrictEqual(selected.fields, fields);
      const secret = credential || (same ? unseal(selected) : "");
      const values = secret ? {...fields, credential: secret} : fields;
      if (firstRun && (credential || input.name !== undefined)) return {error: "invalid_request"};
      // The helper checks the base path of a test marked first_run; one that
      // predates the check ignores both keys and only probes.
      if (op === "test") {
        const result = await invoke({op, provider: form.id, values, ...(firstRun ? {config: base, first_run: true} : {})});
        if (firstRun && result.error === "profile_exists") await reopen?.();
        return result;
      }
      if (firstRun) {
        // The Client configuration owner probes the draft and then publishes
        // by exclusive creation, so it alone decides that nothing is
        // replaced. The catalog is not written: this entry already runs.
        const result = await invoke({op: "setup", provider: form.id, values: fields, config: base});
        // Only a helper that predates the operation rejects it this way.
        if (result.error === "invalid_request") return {error: "update_required"};
        // Created elsewhere meanwhile (#831): the host's setup answer is out of date.
        if (result.error === "profile_exists") await reopen?.();
        if (result.state !== "ready") return result;
        if (reopen) {
          await reopen();
          return {state: "ready"};
        }
        switching = true;
        setImmediate(restart);
        return {state: "switching"};
      }
      const name = typeof input.name === "string" && input.name.trim();
      if (!name || name.length > 64 || [original,...profiles].some(p => p.id !== id &&
          p.name.toLowerCase() === name.toLowerCase())) return {error: "invalid_name"};
      const entry = {id: randomUUID(), name, provider: form.id, mode: form.mode, fields};
      if (secret) {
        if (!storage.isEncryptionAvailable() || (process.platform === "linux" && storage.getSelectedStorageBackend?.() === "basic_text"))
          return {error: "secure_storage_unavailable"};
        entry.secret = storage.encryptString(JSON.stringify({
          id: entry.id, provider: form.id, credential: secret,
        })).toString("base64");
      }
      // A profile that is gone is created again in a folder of its own, like
      // that of a new connection, and leaves no "(previous)" record (#763).
      const found = selected ? await presence(selected) : undefined;
      if (same && ["profile_blocked", "profile_undecided", "profile_unconfirmed"].includes(found)) return {error: found};
      // Neither its Client nor its folder's permissions matter to the new one.
      const gone = ["gone", "profile_in_use", "profile_not_private"].includes(found);
      const keep = same && !gone;
      if (form.mode === "native") {
        entry.config = keep ? selected.config :
          posix.join(posix.dirname(base), "profiles", entry.id.replaceAll("-", "").slice(0, 16), "client.json");
      }
      // Unchanged fields keep the existing profile, so they are only probed (#814).
      const result = await invoke(keep ? {op: "test", provider: form.id, values}
        : {op: "create", provider: form.id, values, config: entry.config});
      if (result.state !== "ready") return result;
      // Preserve the old login, socket and bindings if an edit changes a native destination.
      if (selected?.mode === "native" && !same && !gone) {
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
    if (unsupported(selected)) return {error: "unsupported_connection"};
    await persist({profiles, active: selected.id});
    switching = true;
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
    catch { return respond({error:"unavailable"},503); }
  }

  return {
    get current() { return publicProfile(current); }, config: current.config, handle,
    destination: read => destinationAnswer(current.name, read),
  };
}

module.exports = {createSettings, runHelper, helperTimeouts, destinationView, destinationAnswer};
