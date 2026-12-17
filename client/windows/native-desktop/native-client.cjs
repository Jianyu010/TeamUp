const { execFile } = require("node:child_process");
const { promisify } = require("node:util");
const { forward, parseConsoleEndpoint } = require("./console-protocol.cjs");

const inventoryAttachment = Symbol("inventoryAttachment");
const attachmentCurrent = Symbol("attachmentCurrent");

function attachmentKey(profile) { return profile.revision ? JSON.stringify([profile.key, profile.revision]) : profile.key; }

class ClientTransportError extends Error {
  constructor() { super("Client transport closed"); this.code = "CLIENT_TRANSPORT_CLOSED"; }
}

// Each caller can stop waiting without canceling discovery shared with other callers.
function waitForEndpoint(pending, signal) {
  return new Promise((resolve, reject) => {
    let settled = false;
    const finish = (complete, value) => {
      if (settled) return;
      settled = true;
      signal.removeEventListener("abort", abort);
      complete(value);
    };
    const abort = () => finish(reject, signal.reason);
    signal.addEventListener("abort", abort, {once:true});
    pending.then(value => finish(resolve, value), error => finish(reject, error));
    if (signal.aborted) abort();
  });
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
    const active = new Set(profiles.map(attachmentKey));
    for (const key of this.endpoints.keys()) if (!active.has(key)) this.endpoints.delete(key);
    for (const key of this.inventoriedEndpoints.keys()) if (!active.has(key)) this.inventoriedEndpoints.delete(key);
  }

  endpoint(profile) {
    const key = attachmentKey(profile);
    if (!this.endpoints.has(key)) {
      const pending = this.run(this.executable, ["console-endpoint", "--config", profile.config], {
        windowsHide: true, timeout: 12000, maxBuffer: 65536,
      }).then(({ stdout }) => parseConsoleEndpoint(stdout)).catch(() => {
        if (this.endpoints.get(key) === pending) this.endpoints.delete(key);
        throw new Error("Client unavailable");
      });
      this.endpoints.set(key, pending);
    }
    return this.endpoints.get(key);
  }

  async call(profile, request, target, expectedMember = null, expectedAttachment) {
    if (request.signal.aborted) throw request.signal.reason;
    const key = attachmentKey(profile);
    const scoped = expectedMember !== null;
    const pending = scoped ? this.endpoints.get(key) : this.endpoint(profile);
    if (scoped && (!pending || this.inventoriedEndpoints.get(key) !== pending ||
                   (expectedAttachment !== undefined && pending !== expectedAttachment))) throw new Error("Client changed");
    let endpoint;
    try { endpoint = await waitForEndpoint(pending, request.signal); }
    catch (error) { if (request.signal.aborted) throw request.signal.reason; throw new Error("Client unavailable"); }
    if (request.signal.aborted) throw request.signal.reason;
    if (this.endpoints.get(key) !== pending) throw new Error("Client changed");
    let response;
    try {
      response = await forward(request, target, endpoint, expectedMember);
    } catch (error) {
      if (request.signal.aborted || error.name === "TimeoutError" || error.name === "AbortError") throw error;
      if (!["ECONNRESET", "ECONNREFUSED", "EPIPE", "ECONNABORTED"].includes(error.code)) throw error;
      if (this.endpoints.get(key) === pending) {
        this.endpoints.delete(key);
        this.inventoriedEndpoints.delete(key);
      }
      throw new ClientTransportError();
    }
    if (this.endpoints.get(key) !== pending) {
      await response.body?.cancel();
      throw new Error("Client changed");
    }
    if (target.pathname === "/api/workspace" && [401, 502].includes(response.status)) {
      if (this.endpoints.get(key) === pending) {
        this.endpoints.delete(key);
        this.inventoriedEndpoints.delete(key);
      }
      return response;
    }
    if (target.pathname === "/api/workspace" && response.status === 200) {
      const inventory = await response.clone().json().catch(() => null);
      if (request.signal.aborted) { void response.body?.cancel().catch(() => {}); throw request.signal.reason; }
      if (this.endpoints.get(key) !== pending) { await response.body?.cancel(); throw new Error("Client changed"); }
      Object.defineProperty(response, inventoryAttachment, {value:pending});
      if (inventory?.expected_actor_supported === true) this.inventoriedEndpoints.set(key, pending);
      else this.inventoriedEndpoints.delete(key);
    }
    Object.defineProperty(response, attachmentCurrent, {
      value: () => this.endpoints.get(key) === pending && (!scoped || this.inventoriedEndpoints.get(key) === pending),
    });
    return response;
  }

}

module.exports = { NativeClients, ClientTransportError, attachmentKey, inventoryAttachment, attachmentCurrent };
