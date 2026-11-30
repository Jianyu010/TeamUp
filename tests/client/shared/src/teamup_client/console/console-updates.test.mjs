import assert from "node:assert/strict";
import test from "node:test";

test("dismissing release details leaves the NEW badge and opens no browser destination", async () => {
  const {desktopUpdateControls} = await import("../../../../../../client/shared/src/teamup_client/console/console-updates.mjs");
  const elements = new Map();
  const get = (id) => {
    if (!elements.has(id)) elements.set(id, {
      listeners: new Map(),
      dataset: {},
      addEventListener(name, listener) { this.listeners.set(name, listener); },
      setAttribute() {},
      showModal() { this.open = true; },
      close() { this.open = false; this.listeners.get("close")?.(); },
    });
    return elements.get(id);
  };
  const requests = [];
  const send = async (path, options) => {
    requests.push({path, options});
    return Response.json(options?.method === "POST" ? {state: "opened"} : {
      state: "ready", channel: "stable", installed_version: "0.3.0", update: {version: "0.4.0"},
    });
  };

  const refresh = desktopUpdateControls(get, send);
  await refresh();
  assert.equal(get("desktop-updates").textContent, "NEW");
  get("desktop-updates").listeners.get("click")();
  assert.equal(get("update-dialog").open, true);
  const escape = Object.assign(new Event("keydown", {bubbles: true, cancelable: true}), {key: "Escape"});
  get("update-dialog").listeners.get("keydown")(escape);
  assert.equal(escape.cancelBubble, true);
  assert.equal(escape.defaultPrevented, false);
  get("update-dialog").close();
  assert.equal(get("desktop-updates").textContent, "NEW");
  assert.equal(requests.length, 1);
  get("desktop-updates").listeners.get("click")();
  await get("update-download").listeners.get("click")();
  assert.deepEqual(JSON.parse(requests[1].options.body), {version: "0.4.0"});
  assert.equal(requests[1].path, "/api/desktop-updates/download");
});
