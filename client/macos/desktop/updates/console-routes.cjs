const {readJson} = require("./read-json.cjs");

const routes = new Map([
  ["GET /api/desktop-updates", "check"],
  ["POST /api/desktop-updates/channel", "channel"],
  ["POST /api/desktop-updates/download", "download"],
  ["POST /api/desktop-updates/notes", "notes"],
]);

function updateOperation(method, path) {
  return routes.get(method + " " + path);
}

async function updateResponse(updates, operation, request, headers) {
  const reply = (status, result) => Response.json(result, {status, headers});
  const invalid = () => reply(400, {state: "invalid_request"});
  try {
    if (operation === "check") return reply(200, await updates.check());

    if (request.headers.get("Content-Type") !== "application/json" || !request.body) return invalid();
    let body;
    try {
      body = await readJson(request.body, 1024);
    } catch {
      return invalid();
    }
    const key = operation === "channel" ? "channel" : "version";
    if (!body || Object.keys(body).length !== 1 || typeof body[key] !== "string") return invalid();
    if (operation === "channel") {
      if (body.channel !== "stable" && body.channel !== "preview") return invalid();
      return reply(200, await updates.setChannel(body.channel));
    }
    return await updates.open(operation, body.version)
      ? reply(200, {state: "opened"})
      : reply(409, {state: "stale_update"});
  } catch {
    return reply(503, {state: "unavailable"});
  }
}

module.exports = {updateOperation, updateResponse};
