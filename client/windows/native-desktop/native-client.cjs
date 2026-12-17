const { execFile } = require("node:child_process");
const { promisify } = require("node:util");
const { forward, parseConsoleEndpoint } = require("./console-protocol.cjs");

// All credentials travel over the owner command's private pipe, never a log file.
class NativeClients {
  constructor(executable, run = promisify(execFile)) {
    this.executable = executable;
    this.run = run;
    this.endpoints = new Map();
    this.inventoriedEndpoints = new Map();
  }

  retain(profiles) {
    const active = new Set(profiles.map(profile => profile.key));
    for (const key of this.endpoints.keys()) if (!active.has(key)) this.endpoints.delete(key);
    for (const key of this.inventoriedEndpoints.keys()) if (!active.has(key)) this.inventoriedEndpoints.delete(key);
  }

  endpoint(profile) {
    if (!this.endpoints.has(profile.key)) {
      const pending = this.run(this.executable, ["console-endpoint", "--config", profile.config], {
        windowsHide: true, timeout: 12000, maxBuffer: 65536,
      }).then(({ stdout }) => parseConsoleEndpoint(stdout)).catch(() => {
        if (this.endpoints.get(profile.key) === pending) this.endpoints.delete(profile.key);
        throw new Error("Client unavailable");
      });
      this.endpoints.set(profile.key, pending);
    }
    return this.endpoints.get(profile.key);
  }

  async call(profile, request, target, expectedMember = null) {
    for (let attempt = 0; attempt < 2; attempt++) {
      try {
        const pending = expectedMember === null ? this.endpoint(profile) : this.endpoints.get(profile.key);
        if (expectedMember !== null && (!pending || this.inventoriedEndpoints.get(profile.key) !== pending)) throw new Error("Client changed");
        const endpoint = await pending;
        if (expectedMember !== null && this.endpoints.get(profile.key) !== pending) throw new Error("Client changed");
        const response = await forward(request, target, endpoint, expectedMember);
        if (target.pathname === "/api/workspace" && response.status === 200) {
          const inventory = await response.clone().json().catch(() => null);
          if (this.endpoints.get(profile.key) === pending) {
            if (inventory?.expected_actor_supported === true) this.inventoriedEndpoints.set(profile.key, pending);
            else this.inventoriedEndpoints.delete(profile.key);
          }
        }
        if (expectedMember === null && request.method === "GET" && !attempt && [401, 502].includes(response.status)) {
          this.endpoints.delete(profile.key);
          await response.body?.cancel();
          continue;
        }
        return response;
      } catch {
        this.endpoints.delete(profile.key);
        if (expectedMember !== null || attempt || request.method !== "GET" || request.signal.aborted) throw new Error("Client unavailable");
      }
    }
    throw new Error("Client unavailable");
  }
}

module.exports = { NativeClients };
