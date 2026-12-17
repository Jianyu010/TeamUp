const { createHash } = require("node:crypto");
const { lstat, readFile, readdir, realpath } = require("node:fs/promises");
const { basename, dirname, join, resolve } = require("node:path");

async function transport(config, profilePath) {
  const url = new URL(config.server_url);
  if (!["http:", "https:"].includes(url.protocol) || url.username || url.password) throw new Error("Invalid Server");
  let caFile = null;
  // Client _config.py checks "ca_file" in data: a present value must be a
  // nonempty string; null must not fall back to the default trust store.
  // Match Client is_string's Python str.strip whitespace and UTF-8 validation.
  const blank = /^[\u0009-\u000d\u001c-\u0020\u0085\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]*$/u;
  if (config.ca_file !== undefined) {
    if (typeof config.ca_file !== "string" || blank.test(config.ca_file) ||
        config.ca_file.includes("\0") || !config.ca_file.isWellFormed()) throw new Error("Invalid CA path");
    caFile = await realpath(resolve(dirname(profilePath), config.ca_file));
  }
  return JSON.stringify([
    url.href, config.server_socket ?? null, caFile,
    config.managed_ssh ? [config.managed_ssh.host, config.managed_ssh.remote_port] : null,
  ]);
}

class ProfileCatalog {
  constructor(root) {
    this.root = resolve(root);
    this.transport = null;
  }

  async discover() {
    let children;
    try { children = await readdir(this.root, { withFileTypes: true }); }
    catch (error) { if (error.code === "ENOENT") return []; throw error; }
    const candidates = [join(this.root, "client.json"), ...children
      .filter(entry => entry.isDirectory() && !entry.isSymbolicLink())
      .map(entry => join(this.root, entry.name, "client.json")).sort()];
    const profiles = [];
    for (const candidate of candidates) {
      try {
        const stat = await lstat(candidate);
        if (!stat.isFile() || stat.isSymbolicLink() || stat.size > 1024 * 1024) continue;
        const contents = await readFile(candidate, "utf8");
        const config = JSON.parse(contents);
        const path = await realpath(candidate);
        const server = await transport(config, path);
        profiles.push({ key: path, revision: createHash("sha256").update(contents).digest("hex"), config: path, transport: server,
          name: dirname(candidate) === this.root ? "Windows Client" : basename(dirname(candidate)) });
      } catch { /* An incomplete config publication must not hide healthy Clients. */ }
    }
    if (this.transport === null && profiles.length) this.transport = profiles[0].transport;
    return profiles.filter(profile => profile.transport === this.transport);
  }
}

module.exports = { ProfileCatalog, transport };
