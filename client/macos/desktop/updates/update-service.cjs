const {randomUUID} = require("node:crypto");
const {mkdir, readFile, rename, rm, writeFile} = require("node:fs/promises");
const {dirname} = require("node:path");
const {readJson} = require("./read-json.cjs");

const feedUrl = "https://jianyu010.github.io/TeamUp/releases/v1.json";
const releases = "https://github.com/Jianyu010/TeamUp/releases";
const maxFeedBytes = 1024 * 1024;
const releaseVersion = /^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:\.dev(0|[1-9][0-9]*))?$/;
const channels = new Set(["stable", "preview"]);

function versionParts(version) {
  const match = typeof version === "string" && releaseVersion.exec(version);
  if (!match || match[0] !== version) return null;
  const parts = match.slice(1).map((part) => part === undefined ? Infinity : Number(part));
  return parts.slice(0, match[4] === undefined ? 3 : 4).every(Number.isSafeInteger) ? parts : null;
}

function compareVersions(first, second) {
  for (let index = 0; index < first.length; index++) {
    if (first[index] < second[index]) return -1;
    if (first[index] > second[index]) return 1;
  }
  return 0;
}

function clientRelease(feed, channel, architecture, fileArchitecture) {
  const entries = feed.channels?.[channel]?.client;
  if (!Array.isArray(entries)) throw new Error("Missing Client release list");
  let selected;
  for (const entry of entries) {
    if (typeof entry?.platform !== "string" || typeof entry?.architecture !== "string") {
      throw new Error("Invalid Client release target");
    }
    if (entry.platform !== "macos" || entry.architecture !== architecture) continue;

    const {version, commit, sha256, size_bytes, url, release_notes_url} = entry;
    const parts = versionParts(version);
    const isDevelopment = parts && parts[3] !== Infinity;
    const tag = "v" + version;
    const archive = "TeamUp-" + version + "-macos-" + fileArchitecture + ".zip";
    if (selected || !parts || isDevelopment !== (channel === "development") ||
        typeof commit !== "string" || commit.length !== 40 || !/^[a-f0-9]+$/.test(commit) ||
        typeof sha256 !== "string" || sha256.length !== 64 || !/^[a-f0-9]+$/.test(sha256) ||
        !Number.isSafeInteger(size_bytes) || size_bytes < 1 ||
        url !== releases + "/download/" + tag + "/" + archive ||
        release_notes_url !== releases + "/tag/" + tag) {
      throw new Error("Invalid Client release identity");
    }
    selected = {parts, version, download: url, notes: release_notes_url};
  }
  return selected;
}

function selectUpdate(feed, channel, installed, architecture, fileArchitecture) {
  if (feed?.schema_version !== 1) throw new Error("Unsupported release feed");
  let chosen = clientRelease(feed, "stable", architecture, fileArchitecture);
  if (channel === "preview") {
    const development = clientRelease(feed, "development", architecture, fileArchitecture);
    if (development && (!chosen || compareVersions(development.parts, chosen.parts) > 0)) {
      chosen = development;
    }
  }
  return chosen && compareVersions(chosen.parts, installed) > 0 ? chosen : null;
}

async function readChannel(path) {
  try {
    const {channel} = JSON.parse(await readFile(path, "utf8"));
    if (channels.has(channel)) return channel;
  } catch {}
  return "stable";
}

async function writeChannel(path, channel) {
  await mkdir(dirname(path), {recursive: true, mode: 0o700});
  const temporary = path + "." + randomUUID() + ".tmp";
  try {
    await writeFile(temporary, JSON.stringify({channel}) + "\n", {flag: "wx", mode: 0o600});
    await rename(temporary, path);
  } finally {
    await rm(temporary, {force: true});
  }
}

function createUpdateService({installedVersion, architecture, preferencePath, fetchFeed, openExternal}) {
  const installed = versionParts(installedVersion);
  const feedArchitecture = architecture === "x64" ? "x86_64" : architecture;
  const supportedArchitecture = architecture === "arm64" || architecture === "x64";
  let channel;
  let active = null;
  let reading;
  let saving = Promise.resolve();
  const preference = readChannel(preferencePath).then((saved) => { channel = saved; });

  function snapshot(state) {
    return {
      state,
      channel,
      installed_version: installed ? installedVersion : null,
      update: active ? {version: active.version} : null,
    };
  }

  async function fetchUpdate() {
    await preference;
    if (!installed || !supportedArchitecture) return snapshot("unavailable");
    try {
      const response = await fetchFeed(feedUrl, {
        credentials: "omit",
        redirect: "error",
        cache: "no-store",
        headers: {Accept: "application/json"},
        signal: AbortSignal.timeout(5000),
      });
      if (!response.ok || response.redirected || (response.url && response.url !== feedUrl) ||
          response.headers.get("Content-Type")?.split(";", 1)[0] !== "application/json") {
        void response.body?.cancel().catch(() => {});
        throw new Error("Release feed unavailable");
      }

      const feed = await readJson(response.body, maxFeedBytes);
      active = selectUpdate(feed, channel, installed, feedArchitecture, architecture);
      return snapshot("ready");
    } catch {
      active = null;
      return snapshot("unavailable");
    }
  }

  function check() {
    reading ??= fetchUpdate().finally(() => { reading = null; });
    return reading;
  }

  function setChannel(next) {
    const changed = saving.then(async () => {
      await preference;
      if (!channels.has(next)) throw new Error("Invalid release channel");
      if (next !== channel) {
        await writeChannel(preferencePath, next);
        channel = next;
        active = null;
      }
      return check();
    });
    saving = changed.catch(() => {});
    return changed;
  }

  async function open(kind, version) {
    if (!active || active.version !== version) return false;
    if (kind !== "download" && kind !== "notes") return false;
    await openExternal(active[kind]);
    return true;
  }

  return {check, setChannel, open};
}

module.exports = {createUpdateService};
