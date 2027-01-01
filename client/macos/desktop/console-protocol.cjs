const { lstat, readFile } = require("node:fs/promises");
const http = require("node:http");
const { join } = require("node:path");
const { Readable } = require("node:stream");
const { setTimeout: wait } = require("node:timers/promises");
const { updateOperation, updateResponse } = require("./updates/console-routes.cjs");

const CONSOLE_ORIGIN = "teamup://console";
const CONSOLE_URL = CONSOLE_ORIGIN + "/";
const assets = new Map([
  ["/", ["index.html", "text/html; charset=utf-8"]],
  ["/console.css", ["console.css", "text/css; charset=utf-8"]],
  ["/console-settings.mjs", ["console-settings.mjs", "text/javascript; charset=utf-8"]],
  ["/console.js", ["console.js", "text/javascript; charset=utf-8"]],
  ["/console-maintenance-notice.mjs", ["console-maintenance-notice.mjs", "text/javascript; charset=utf-8"]],
  ["/console-destination.mjs", ["console-destination.mjs", "text/javascript; charset=utf-8"]],
  ["/console-updates.mjs", ["console-updates.mjs", "text/javascript; charset=utf-8"]],
  ["/console-history.mjs", ["console-history.mjs", "text/javascript; charset=utf-8"]],
  ["/console-sessions.mjs", ["console-sessions.mjs", "text/javascript; charset=utf-8"]],
  ["/console-hidden-rooms.mjs", ["console-hidden-rooms.mjs", "text/javascript; charset=utf-8"]],
  ["/console-room-share.mjs", ["console-room-share.mjs", "text/javascript; charset=utf-8"]],
  ["/console-dms.mjs", ["console-dms.mjs", "text/javascript; charset=utf-8"]],
  ["/console-members.js", ["console-members.js", "text/javascript; charset=utf-8"]],
  ["/console-board.js", ["console-board.js", "text/javascript; charset=utf-8"]],
  ["/console-tasks.js", ["console-tasks.js", "text/javascript; charset=utf-8"]],
  ["/console-sessions.js", ["console-sessions.js", "text/javascript; charset=utf-8"]],
  ["/console-focused-rooms.mjs", ["console-focused-rooms.mjs", "text/javascript; charset=utf-8"]],
  ["/jet-pair.png", ["jet-pair.png", "image/png"]],
]);
const reads = new Set([
  "/api/codex-owner-release",
  "/api/room-share-tokens",
  "/api/workspace", "/api/maintenance-notice", "/api/access", "/api/login", "/api/wake-settings", "/api/versions", "/api/retired", "/api/team", "/api/room", "/api/room-members",
  "/api/room-board", "/api/room-archive", "/api/tasks", "/api/task-events", "/api/task-count",
  "/api/room-leadership", "/api/child-rooms", "/api/room-previews", "/api/room-trusted-pool", "/api/room-visible-to",
  "/api/room-invitations", "/api/my-invitations", "/api/private-retention-policy",
  "/api/dms", "/api/dm-messages",
]);
const taskAction = /^\/api\/tasks\/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\/(?:join|progress|finish)$/i;
const actions = new Set([
  "/api/codex-owner-release", "/api/sessions/release-review", "/api/sessions/release-chat",
  "/api/room-share-tokens", "/api/room-share-tokens/revoke", "/api/room-share-tokens/redeem",
  "/api/login", "/api/wake-settings", "/api/sessions/leave", "/api/sessions/retire", "/api/sessions/remove", "/api/sessions/seen", "/api/room-board", "/api/room-archive", "/api/room-members/remove",
  "/api/room-leadership", "/api/room-invitations", "/api/room-invitations/revoke", "/api/room-invitations/accept", "/api/room-lease", "/api/child-rooms", "/api/room-deputy",
  "/api/room-trusted-pool/proposals", "/api/room-trusted-pool/confirm",
  "/api/room-trusted-pool/reject", "/api/room-trusted-pool/update", "/api/room-visibility", "/api/room-recover-leadership",
  "/api/room-revive", "/api/private-retention-approvals",
  "/api/hidden-rooms", "/api/room-visible-to/grant", "/api/room-visible-to/revoke", "/api/room-visible-to/enable",
  "/api/room-visible-to/disable",
]);
const requestLimit = 128 * 1024;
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
  const [url, loginSocket, ...extra] = value.trim().split("\n");
  const match = /^http:\/\/127\.0\.0\.1:([0-9]{1,5})\/#([A-Za-z0-9_-]{43})$/.exec(url);
  const port = Number(match?.[1]);
  if (!match || port < 1 || port > 65535 || extra.length ||
      (loginSocket !== undefined && !/^\/tmp\/teamup-console-[a-z0-9_]+\/login\.sock$/.test(loginSocket))) {
    throw new Error("TeamUp did not receive a valid Client console address.");
  }
  return { port, token: match[2], ...(loginSocket ? { loginSocket } : {}) };
}

async function forward(request, target, { port, token, loginSocket }, privateSocket = false, grant) {
  const usesLoginSocket = privateSocket || (request.method === "POST" && target.pathname === "/api/login");
  if (usesLoginSocket && !loginSocket) return failure(503, "unavailable");
  const clientHeaders = {
    Host: `127.0.0.1:${port}`,
    Authorization: `Bearer ${token}`,
    Origin: `http://127.0.0.1:${port}`,
  };
  if (usesLoginSocket && grant) clientHeaders["X-TeamUp-Offline-Grant"] = grant;
  let body;
  if (request.method === "POST") {
    body = Buffer.from(await request.arrayBuffer());
    if (body.length > requestLimit) return failure(413, "invalid_request");
    if (body.length) {
      if (request.headers.get("Content-Type") !== "application/json") {
        return failure(400, "invalid_request");
      }
      clientHeaders["Content-Type"] = "application/json";
    }
    clientHeaders["Content-Length"] = body.length;
  }
  const response = await new Promise((resolve, reject) => {
    const upstream = http.request({
      ...(usesLoginSocket ? { socketPath: loginSocket } : { hostname: "127.0.0.1", port }),
      path: target.pathname + target.search,
      method: request.method,
      headers: clientHeaders,
      agent: false,
      signal: AbortSignal.any([request.signal, AbortSignal.timeout(20000)]),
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

const connectionErrors = new Set([
  "host_verification_failed", "authentication_failed", "ssh_unavailable",
  "server_unavailable", "socket_conflict", "transport_unavailable",
]);

function connectionView(document) {
  const {state, intent, error} = document ?? {};
  if ((intent === "connected" && ["ready", "connecting"].includes(state)) ||
      (intent === "disconnected" && ["disconnected", "setup_required"].includes(state))) {
    return {state, intent, ...(connectionErrors.has(error) ? {error} : {})};
  }
  throw new Error("TeamUp did not receive valid connection status.");
}

async function requestPrivateConnection(endpoint, intent) {
  if (!endpoint.loginSocket) return {state: "unmanaged"};
  const target = new URL("/api/connection", CONSOLE_URL);
  const request = new Request(target, intent === undefined ? undefined : {
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({intent}),
  });
  const response = await forward(request, target, endpoint, true);
  if ([404, 409].includes(response.status) && intent === undefined) {
    await response.body?.cancel();
    return {state: "unmanaged"};
  }
  if (!response.ok) {
    await response.body?.cancel();
    throw new Error("TeamUp could not update or read the connection.");
  }
  const result = await response.json();
  if (intent === undefined && result.state === "not_found") return {state: "unmanaged"};
  return connectionView(result);
}

async function connectionRequest(request, target, getEndpoint, connection) {
  if (request.method === "GET") {
    return Response.json(await connection.status(await getEndpoint()), {headers});
  }
  if (request.headers.get("Content-Type") !== "application/json") {
    return failure(400, "invalid_request");
  }
  const bytes = await request.arrayBuffer();
  if (bytes.byteLength > 1024) return failure(413, "invalid_request");
  let body;
  try {
    body = JSON.parse(Buffer.from(bytes));
  } catch {
    return failure(400, "invalid_request");
  }
  const keys = Object.keys(body ?? {});
  if (target.pathname === "/api/connection/setup") {
    const {host, remote_port} = body ?? {};
    if (keys.length !== 2 || typeof host !== "string" || host.length > 255 ||
        !/^(?:[a-zA-Z0-9_][a-zA-Z0-9_.-]*@)?[a-zA-Z0-9_][a-zA-Z0-9_.-]*$/.test(host) ||
        !Number.isInteger(remote_port) || remote_port < 1 || remote_port > 65535) {
      return failure(400, "invalid_request");
    }
    return Response.json(await connection.setup({host, remote_port}), {headers});
  }
  if (keys.length !== 1 || !["connected", "disconnected"].includes(body?.intent)) {
    return failure(400, "invalid_request");
  }
  return Response.json(await connection.setIntent(body.intent), {headers});
}

class UpdateStopUnconfirmed extends Error {
  constructor(cause) {
    super("The Client did not stop before the update deadline.", {cause});
    this.name = "UpdateStopUnconfirmed";
  }
}

async function updateEndpointClosed(socketPath) {
  try {
    await lstat(socketPath);
    return false;
  } catch (error) {
    if (error.code === "ENOENT") return true;
    throw error;
  }
}

async function requestUpdateStop(endpoint, {retry = false, timeoutMs = 10000} = {}) {
  if (!endpoint?.loginSocket) return false;
  if (await updateEndpointClosed(endpoint.loginSocket)) return retry;

  const target = new URL("/api/connection/stop-for-update", CONSOLE_URL);
  let interruption;
  try {
    const response = await forward(new Request(target, {method: "POST"}), target, endpoint, true);
    if (response.status === 404) {
      await response.body?.cancel();
      return false;
    }
    const result = await response.json();
    if (!response.ok || result.state !== "stopping") {
      throw new Error("The Client could not prepare for the update.");
    }
  } catch (error) {
    interruption = error;
  }

  // Shutdown may have started even if the response was interrupted. Only the
  // original private generation can confirm completion.
  const deadline = performance.now() + timeoutMs;
  while (!await updateEndpointClosed(endpoint.loginSocket)) {
    const remaining = deadline - performance.now();
    if (remaining <= 0) throw new UpdateStopUnconfirmed(interruption);
    await wait(Math.min(100, remaining));
  }
  return true;
}

async function requestPrivateLogin(endpoint, credentials, signal, grant) {
  const target = new URL("/api/login", CONSOLE_URL);
  const request = new Request(target, {
    method: credentials === undefined ? "GET" : "POST",
    headers: credentials === undefined ? undefined : {"Content-Type": "application/json"},
    body: credentials === undefined ? undefined : JSON.stringify(credentials),
    signal,
  });
  const response = await forward(request, target, endpoint, true, grant);
  return {status: response.status, result: await response.json()};
}

async function requestPrivatePassword(endpoint, current_password, new_password) {
  const target = new URL("/api/password", CONSOLE_URL);
  const response = await forward(new Request(target, {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({current_password, new_password}),
  }), target, endpoint, true);
  if (response.status === 404) return "not_found";
  const {state} = await response.json();
  if (!response.ok && state === "ready") return "unavailable";
  return state;
}

async function requestPrivateForget(endpoint, grant) {
  const target = new URL("/api/offline-forget", CONSOLE_URL);
  const response = await forward(new Request(target, {method: "POST"}), target, endpoint, true, grant);
  await response.body?.cancel();
  if (!response.ok && response.status !== 404) throw new Error("Could not remove the Client's offline access.");
}

async function signIn(request, endpoint, desktopLogin) {
  if (request.headers.get("Content-Type") !== "application/json") {
    return failure(400, "invalid_request");
  }
  const bytes = await request.arrayBuffer();
  if (bytes.byteLength > requestLimit) return failure(413, "invalid_request");
  let credentials;
  try {
    credentials = JSON.parse(Buffer.from(bytes));
  } catch {
    return failure(400, "invalid_request");
  }
  if (!credentials || Object.keys(credentials).some(key => !["username", "password", "remember"].includes(key))
      || typeof credentials.username !== "string" || typeof credentials.password !== "string"
      || ("remember" in credentials && typeof credentials.remember !== "boolean")) {
    return failure(400, "invalid_request");
  }
  const {status, result} = await desktopLogin.signIn(endpoint, credentials, request.signal);
  return Response.json(result, {status, headers});
}

function adminUrl(value) {
  if (typeof value !== "string") return null;
  const url = URL.parse(value);
  if (!url || url.pathname !== "/console/" || url.username || url.password ||
      url.search || url.hash) return null;
  const loopback = ["localhost", "[::1]"].includes(url.hostname) ||
    /^127(?:\.\d{1,3}){3}$/.test(url.hostname);
  return url.protocol === "https:" || (url.protocol === "http:" && loopback) ? url.href : null;
}

async function readAdminAccess(endpoint, signal) {
  if (!endpoint) return null;
  const target = new URL("/api/access", CONSOLE_URL);
  const response = await forward(new Request(target, {signal}), target, endpoint, Boolean(endpoint.loginSocket));
  const data = await response.json();
  const url = response.ok && adminUrl(data.admin_url);
  if (!url) return null;
  const socket = data.server_socket;
  if (socket !== undefined && (typeof socket !== "string" || !socket.startsWith("/") ||
      socket.includes("\0") || !url.startsWith("http://"))) return null;
  return {url, serverSocket: socket};
}

async function requestAdminSession(endpoint, {url, serverSocket}) {
  if (!endpoint?.loginSocket) return {status: 503, payload: null};
  const target = new URL("/api/admin/session", CONSOLE_URL);
  try {
    const response = await forward(new Request(target, {method: "POST"}), target, endpoint, true);
    const data = await response.json();
    if (!response.ok) return {status: response.status, payload: null};
    if (adminUrl(data.admin_url) !== url || (data.server_socket ?? undefined) !== serverSocket) {
      return {status: 403, payload: null};
    }
    const {access_token, username, expires_at} = data.session;
    if (typeof access_token !== "string" || !/^[A-Za-z0-9_-]{43}$/.test(access_token) ||
        typeof username !== "string" || !/^[a-z][a-z0-9_-]{2,63}$/.test(username) ||
        !Number.isSafeInteger(expires_at)) return {status: 503, payload: null};
    return {status: 200, payload: {access_token, username, expires_at}};
  } catch {
    return {status: 503, payload: null};
  }
}

function createConsoleHandler(directory, getEndpoint, resetEndpoint = () => {}, desktopLogin, admin, connection, updates, settings, page = {origin: CONSOLE_ORIGIN, shown: () => true}) {
  return async (request) => {
    const target = new URL(request.url);
    if (!request.url.startsWith(page.origin + "/") || target.username || target.password) {
      return failure(404, "not_found");
    }
    if (settings && target.pathname === "/api/settings") return settings.handle(request, page);
    if (settings?.destination && request.method === "GET" && target.pathname === "/api/destination") {
      if (request.initiatorOrigin !== page.origin) return failure(403, "forbidden");
      if (request.url.includes("?")) return failure(400, "invalid_request");
      // Ask the Client attached to this profile each time: the endpoint can be
      // replaced while the app runs, so nothing is kept between requests.
      return Response.json(await settings.destination(async () => {
        const endpoint = await getEndpoint();
        if (endpoint?.setupStatus) return {reason: "setup_required"};
        if (!endpoint) return {reason: "client_unavailable"};
        return forward(
          new Request(target, {signal: request.signal}), target, endpoint, Boolean(endpoint.loginSocket),
        );
      }), {headers});
    }
    const asset = assets.get(target.pathname);
    if (request.method === "GET" && asset && !target.search) {
      const [filename, contentType] = asset;
      return new Response(await readFile(join(directory, filename)), {
        headers: { ...headers, "Content-Type": contentType },
      });
    }
    const managesConnection = connection && !target.search && (
      (["GET", "POST"].includes(request.method) && target.pathname === "/api/connection") ||
      (request.method === "POST" && target.pathname === "/api/connection/setup")
    );
    if (managesConnection) {
      if (request.initiatorOrigin !== page.origin) return failure(403, "forbidden");
      try {
        return await connectionRequest(request, target, getEndpoint, connection);
      } catch {
        return failure(503, "unavailable");
      }
    }
    const opensAdmin = admin && request.method === "POST" && target.pathname === "/api/open-admin" && !target.search;
    const isRead = request.method === "GET" && reads.has(target.pathname);
    const isAction = request.method === "POST" &&
      (actions.has(target.pathname) || taskAction.test(target.pathname));
    const update = updates && updateOperation(request.method, target.pathname);
    if (!isRead && !isAction && !opensAdmin && !update) return failure(404, "not_found");
    if (request.initiatorOrigin !== page.origin) return failure(403, "forbidden");

    if (update) {
      if (request.url !== page.origin + target.pathname) return failure(400, "invalid_request");
      return updateResponse(updates, update, request, headers);
    }

    const isWorkspace = target.pathname === "/api/workspace";
    const checksAdmin = admin && (target.pathname === "/api/access" || opensAdmin);
    const refreshesEndpoint = isWorkspace || target.pathname === "/api/versions";
    let pending;
    let endpoint;
    try {
      pending = getEndpoint();
      endpoint = await pending;
    } catch {
      if (checksAdmin) admin.show(false);
      if (refreshesEndpoint) resetEndpoint(pending);
      return failure(503, isWorkspace ? "client_startup_failed" : "unavailable");
    }

    try {
      if (!endpoint || endpoint.setupStatus) return failure(503, "unavailable");
      if (checksAdmin) {
        if (target.search || (opensAdmin && request.body)) return failure(400, "invalid_request");
        const access = await readAdminAccess(endpoint, request.signal);
        admin.show(Boolean(access));
        if (opensAdmin) {
          if (!access) return failure(403, "forbidden");
          try {
            await admin.open(access);
          } catch {
            return failure(503, "unavailable");
          }
          return Response.json({state: "opened"}, {headers});
        }
        return Response.json(access ? {admin_url: access.url} : {}, {headers});
      }
      if (desktopLogin && target.pathname === "/api/login" && !target.search) {
        if (isAction) return await signIn(request, endpoint, desktopLogin);
        if (endpoint.loginSocket) {
          const {status, result} = await desktopLogin.status(endpoint, request.signal);
          return Response.json(result, {status, headers});
        }
      }
      const privateRead = Boolean(desktopLogin && endpoint.loginSocket);
      if (target.pathname === "/api/room-previews" && !privateRead) return failure(404, "not_found");
      const response = await forward(request, target, endpoint, privateRead, desktopLogin?.grant(endpoint));
      if (privateRead && target.pathname === "/api/workspace" && [200, 409].includes(response.status)) {
        const snapshot = await response.json();
        const waiting = desktopLogin.workspace(endpoint, response.status, snapshot);
        return Response.json(waiting ?? snapshot, {status: waiting ? 200 : response.status, headers});
      }
      if (refreshesEndpoint && (response.status === 401 || response.status === 502)) {
        resetEndpoint(pending);
        await response.body?.cancel();
        return failure(503, "unavailable");
      }
      return response;
    } catch {
      if (checksAdmin) admin.show(false);
      if (refreshesEndpoint) resetEndpoint(pending);
      return failure(503, "unavailable");
    }
  };
}

module.exports = { CONSOLE_URL, createConsoleHandler, parseConsoleEndpoint, readAdminAccess, requestAdminSession, requestPrivateLogin, requestPrivatePassword, requestPrivateForget, requestPrivateConnection, connectionView, requestUpdateStop, UpdateStopUnconfirmed };
