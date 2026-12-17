const { execFile } = require("node:child_process");
const { promisify } = require("node:util");
const { forward, parseConsoleEndpoint } = require("./console-protocol.cjs");

class ClientTransportError extends Error {
  constructor() { super("Client transport closed"); this.code = "CLIENT_TRANSPORT_CLOSED"; }
}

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
    const scoped = expectedMember !== null;
    const pending = scoped ? this.endpoints.get(profile.key) : this.endpoint(profile);
    if (scoped && (!pending || this.inventoriedEndpoints.get(profile.key) !== pending)) throw new Error("Client changed");
    let endpoint;
    try { endpoint = await pending; } catch { throw new Error("Client unavailable"); }
    if (this.endpoints.get(profile.key) !== pending) throw new Error("Client changed");
    let response;
    try {
      response = await forward(request, target, endpoint, expectedMember);
    } catch (error) {
      if (request.signal.aborted || error.name === "TimeoutError" || error.name === "AbortError") throw error;
      if (!["ECONNRESET", "ECONNREFUSED", "EPIPE", "ECONNABORTED"].includes(error.code)) throw error;
      if (this.endpoints.get(profile.key) === pending) {
        this.endpoints.delete(profile.key);
        this.inventoriedEndpoints.delete(profile.key);
      }
      throw new ClientTransportError();
    }
    if (this.endpoints.get(profile.key) !== pending) {
      await response.body?.cancel();
      throw new Error("Client changed");
    }
    if (target.pathname === "/api/workspace" && [401, 502].includes(response.status)) {
      if (this.endpoints.get(profile.key) === pending) {
        this.endpoints.delete(profile.key);
        this.inventoriedEndpoints.delete(profile.key);
      }
      return response;
    }
    if (target.pathname === "/api/workspace" && response.status === 200) {
      const inventory = await response.clone().json().catch(() => null);
      if (this.endpoints.get(profile.key) !== pending) { await response.body?.cancel(); throw new Error("Client changed"); }
      if (inventory?.expected_actor_supported === true) this.inventoriedEndpoints.set(profile.key, pending);
      else this.inventoriedEndpoints.delete(profile.key);
    }
    return response;
  }

}

module.exports = { NativeClients, ClientTransportError };
