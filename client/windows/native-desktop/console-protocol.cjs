const { readFile } = require("node:fs/promises");
const http = require("node:http");
const { join } = require("node:path");
const { Readable } = require("node:stream");

const CONSOLE_ORIGIN = "teamup://console";
const CONSOLE_URL = CONSOLE_ORIGIN + "/";
const assets = new Map([
  ["/", ["index.html", "text/html; charset=utf-8"]],
  ["/console.css", ["console.css", "text/css; charset=utf-8"]],
  ["/console.js", ["console.js", "text/javascript; charset=utf-8"]],
  ["/console-settings.mjs", ["console-settings.mjs", "text/javascript; charset=utf-8"]],
  ["/console-maintenance-notice.mjs", ["console-maintenance-notice.mjs", "text/javascript; charset=utf-8"]],
  ["/console-destination.mjs", ["console-destination.mjs", "text/javascript; charset=utf-8"]],
  ["/console-updates.mjs", ["console-updates.mjs", "text/javascript; charset=utf-8"]],
  ["/console-history.mjs", ["console-history.mjs", "text/javascript; charset=utf-8"]],
  ["/console-sessions.mjs", ["console-sessions.mjs", "text/javascript; charset=utf-8"]],
  ["/console-hidden-rooms.mjs", ["console-hidden-rooms.mjs", "text/javascript; charset=utf-8"]],
  ["/console-room-share.mjs", ["console-room-share.mjs", "text/javascript; charset=utf-8"]],
  ["/console-dms.mjs", ["console-dms.mjs", "text/javascript; charset=utf-8"]],
  ["/console-focused-rooms.mjs", ["console-focused-rooms.mjs", "text/javascript; charset=utf-8"]],
  ["/console-members.js", ["console-members.js", "text/javascript; charset=utf-8"]],
  ["/console-board.js", ["console-board.js", "text/javascript; charset=utf-8"]],
  ["/console-tasks.js", ["console-tasks.js", "text/javascript; charset=utf-8"]],
  ["/console-sessions.js", ["console-sessions.js", "text/javascript; charset=utf-8"]],
  ["/jet-pair.png", ["jet-pair.png", "image/png"]],
]);
// /api/room is the GET-only transcript route. Chat sends use the MCP tool;
// only the separately named, authorized Console mutations belong in actions.
// /api/dms and /api/dm-messages are the read-only DM index and transcript
// reads (client-console.md#direct-messages-read-only). Their full query,
// including the required expected_member, travels unchanged to the selected
// source Client.
// Member-scoped invitation, trusted-pool and private-retention routes mirror
// the macOS bridge. For invitation accept and revoke, the native router checks
// expected_member and strips it before forwarding to the source Client.
const reads = new Set([
  "/api/room-share-tokens",
  "/api/workspace", "/api/maintenance-notice", "/api/login", "/api/wake-settings", "/api/versions", "/api/retired", "/api/team", "/api/room", "/api/room-members",
  "/api/room-board", "/api/room-archive", "/api/tasks", "/api/task-count", "/api/task-events",
  "/api/child-rooms", "/api/room-leadership",
  "/api/my-invitations", "/api/room-invitations", "/api/room-trusted-pool", "/api/room-visible-to", "/api/private-retention-policy",
  "/api/dms", "/api/dm-messages",
]);
const taskAction = /^\/api\/tasks\/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\/(?:join|progress|finish)$/i;
const actions = new Set([
  "/api/room-share-tokens", "/api/room-share-tokens/revoke", "/api/room-share-tokens/redeem",
  "/api/login", "/api/wake-settings", "/api/sessions/leave", "/api/sessions/retire", "/api/sessions/remove", "/api/sessions/seen", "/api/room-board", "/api/room-archive", "/api/room-members/remove",
  "/api/child-rooms", "/api/room-leadership", "/api/room-invitations", "/api/room-invitations/accept", "/api/room-invitations/revoke",
  "/api/room-trusted-pool/proposals", "/api/room-lease", "/api/room-deputy", "/api/hidden-rooms",
]);
const requestLimit = 128 * 1024;
const slowReads = new Set([
  "/api/room", "/api/room-members", "/api/room-board", "/api/tasks",
  "/api/task-events", "/api/room-archive", "/api/retired",
]);
const headers = {
  "Cache-Control": "no-store",
  "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
  "Cross-Origin-Resource-Policy": "same-origin",
  "Referrer-Policy": "no-referrer",
  "X-Content-Type-Options": "nosniff",
};

function failure(status, state) {
  return Response.json({ state }, { status, headers });
}

function parseConsoleEndpoint(value) {
  const match = /^http:\/\/127\.0\.0\.1:([0-9]{1,5})\/#([A-Za-z0-9_-]{43})$/.exec(value.trim());
  const port = Number(match?.[1]);
  if (!match || port < 1 || port > 65535) {
    throw new Error("TeamUp did not receive a valid Client console address.");
  }
  return { port, token: match[2] };
}

async function forward(request, target, { port, token }, expectedMember = null) {
  const clientHeaders = {
    Authorization: `Bearer ${token}`,
    Origin: `http://127.0.0.1:${port}`,
  };
  if (request.method === "GET" && target.pathname === "/api/workspace") clientHeaders["X-TeamUp-Native-Workspace"] = "1";
  if (expectedMember !== null) clientHeaders["X-TeamUp-Expected-Member"] = expectedMember;
  let body;
  if (request.method === "POST") {
    const declared = request.headers.get("Content-Length");
    if (declared && /^\d+$/.test(declared) && Number(declared) > requestLimit) return failure(413, "invalid_request");
    const reader = request.body?.getReader();
    const chunks = [];
    let size = 0;
    if (reader) {
      while (true) {
        const {done, value} = await reader.read();
        if (done) break;
        size += value.byteLength;
        if (size > requestLimit) {
          void reader.cancel().catch(() => {});
          return failure(413, "invalid_request");
        }
        chunks.push(Buffer.from(value));
      }
    }
    body = Buffer.concat(chunks, size);
    if (body.length) {
      if (request.headers.get("Content-Type") !== "application/json") {
        return failure(400, "invalid_request");
      }
      if (target.pathname === "/api/login") {
        let credentials;
        try {
          credentials = JSON.parse(body);
        } catch {
          return failure(400, "invalid_request");
        }
        if (!credentials || Object.keys(credentials).some(key => !["username", "password", "remember"].includes(key)) ||
            typeof credentials.username !== "string" || typeof credentials.password !== "string" ||
            ("remember" in credentials && typeof credentials.remember !== "boolean")) {
          return failure(400, "invalid_request");
        }
        // The shared desktop renderer sends a macOS-only Keychain preference.
        // Windows uses the existing browser sign-in contract without storing secrets.
        body = Buffer.from(JSON.stringify({ username: credentials.username, password: credentials.password }));
      }
      clientHeaders["Content-Type"] = "application/json";
    }
    clientHeaders["Content-Length"] = body.length;
  }
  const response = await new Promise((resolve, reject) => {
    const upstream = http.request({
      hostname: "127.0.0.1",
      port,
      path: target.pathname + target.search,
      method: request.method,
      headers: clientHeaders,
      agent: false,
      signal: AbortSignal.any([request.signal, AbortSignal.timeout(
        request.method === "GET" && slowReads.has(target.pathname) ? 65000 : 20000,
      )]),
    }, resolve);
    upstream.once("error", reject);
    upstream.end(body);
  });
  const { statusCode } = response;
  if ((statusCode !== 200 && statusCode < 400) ||
      response.headers["content-type"]?.split(";", 1)[0] !== "application/json") {
    response.destroy();
    return failure(502, "unavailable");
  }
  return new Response(Readable.toWeb(response), {
    status: statusCode,
    headers: { ...headers, "Content-Type": "application/json; charset=utf-8" },
  });
}

function createConsoleHandler(directory, getEndpoint, resetEndpoint = () => {}, handleRequest = null, settings = null) {
  return async (request) => {
    const target = new URL(request.url);
    if (settings && target.pathname === "/api/settings") return settings.handle(request);
    if (target.protocol !== "teamup:" || target.host !== "console" || target.username || target.password) {
      return failure(404, "not_found");
    }
    const asset = assets.get(target.pathname);
    if (request.method === "GET" && asset && !target.search) {
      const [filename, contentType] = asset;
      return new Response(await readFile(join(directory, filename)), {
        headers: { ...headers, "Content-Type": contentType },
      });
    }
    const isRead = request.method === "GET" && reads.has(target.pathname);
    const isAction = request.method === "POST" &&
      (actions.has(target.pathname) || taskAction.test(target.pathname));
    if (!isRead && !isAction) return failure(404, "not_found");
    if (request.initiatorOrigin !== CONSOLE_ORIGIN) return failure(403, "forbidden");

    if (handleRequest) {
      try { return await handleRequest(request, target); }
      catch { return failure(503, "unavailable"); }
    }
    const pending = getEndpoint();
    const refreshesEndpoint = target.pathname === "/api/workspace" || target.pathname === "/api/versions";
    try {
      const endpoint = await pending;
      if (!endpoint) return failure(503, "unavailable");
      const response = await forward(request, target, endpoint);
      if (refreshesEndpoint && (response.status === 401 || response.status === 502)) {
        resetEndpoint(pending);
        await response.body?.cancel();
        return failure(503, "unavailable");
      }
      return response;
    } catch {
      if (refreshesEndpoint) resetEndpoint(pending);
      return failure(503, "unavailable");
    }
  };
}

module.exports = { CONSOLE_URL, createConsoleHandler, parseConsoleEndpoint, forward, failure, headers };
