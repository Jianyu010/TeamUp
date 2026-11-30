const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = path.join(__dirname, "../../../../../server/src/teamup_server/console/server-updates.js");
const base = "/v1/console/server-updates";
const jobId = "fb0b5b3f-650e-4a2d-a8cc-4d4abd987839";
const final = {version: "0.3.2", channel: "final", release_id: "a".repeat(64)};
const dev = {version: "0.3.3.dev2", channel: "development", release_id: "b".repeat(64)};
const job = {
  job_id: jobId, version: final.version, previous_version: "0.3.2.dev2",
  observed_version: null, state: "queued", failure: null,
};
const overview = (attributes = {}) => ({
  status: 200, payload: {
    running_version: job.previous_version, availability: "available",
    can_deploy: true, releases: [final, dev], job: null, ...attributes,
  },
});

function harness(responses) {
  class Element {
    constructor() { this.children = []; this.listeners = {}; this.value = ""; }
    addEventListener(type, listener) { this.listeners[type] = listener; }
    replaceChildren(...children) { this.children = children; this.value = children[0]?.value ?? ""; }
    focus() { this.focused = true; }
  }
  const calls = [];
  const timers = new Map();
  const elements = new Map();
  let nextTimer = 0;
  let createdJobId = false;
  const get = (id) => {
    if (!elements.has(id)) elements.set(id, new Element());
    return elements.get(id);
  };
  const context = vm.createContext({
    AbortController,
    setTimeout: (callback, delay) => {
      timers.set(++nextTimer, {callback, delay});
      return nextTimer;
    },
    clearTimeout: (id) => timers.delete(id),
    crypto: {randomUUID: () => {
      assert.equal(createdJobId, false, "the same attempt must never create a second UUID");
      createdJobId = true;
      return jobId;
    }},
    document: {getElementById: get},
  });
  vm.runInContext(readFileSync(source, "utf8"), context);
  const view = context.createServerUpdatesView({
    basePath: "/v1/console",
    async api(url, options) {
      const body = options.body && {...options.body};
      calls.push({url, method: options.method || "GET", body});
      assert.ok(responses.length, "unexpected API request");
      const result = responses.shift();
      if (result instanceof Error) throw result;
      return result;
    },
    element(_tag, _className, text) { return {textContent: text}; },
    sessionExpired() { assert.fail("unexpected session expiry"); },
  });
  return {
    calls, timers, view, get,
    click: (id) => get(id).listeners.click(),
    async poll() {
      const [[id, {callback}]] = timers;
      timers.delete(id);
      callback();
      await new Promise(setImmediate);
    },
  };
}

test("dashboard shows versions to read-only operators without deploy actions", async () => {
  const {get, view, calls} = harness([overview({can_deploy: false})]);
  await view.open();
  assert.equal(get("serverUpdateVersion").textContent, job.previous_version);
  assert.equal(get("serverUpdateNew").hidden, false);
  assert.equal(get("serverUpdateActions").hidden, true);
  assert.deepEqual(Array.from(get("serverUpdateReleases").children, (node) => node.textContent), [
    "0.3.2 (final)", "0.3.3.dev2 (development)",
  ]);
  assert.equal(calls.length, 1);
});

test("confirmation submits the chosen artifact once and polls through a restart", async () => {
  const {calls, get, click, poll, view} = harness([
    overview(),
    {status: 202, payload: {job}},
    {status: 502, payload: null},
    overview({running_version: final.version, job: {...job, state: "completed", observed_version: final.version}}),
  ]);
  await view.open();
  get("serverUpdateTarget").value = final.release_id;
  await click("serverUpdateReview");
  assert.match(get("serverUpdateImpact").textContent, /snapshot.*notice.*restart.*disconnect.*rollback/i);
  assert.equal(calls.length, 1);
  await click("serverUpdateCancel");
  assert.equal(calls.length, 1);
  await click("serverUpdateReview");
  await click("serverUpdateConfirm");
  assert.equal(get("serverUpdateConfirm").disabled, true);
  assert.deepEqual(calls[1], {
    url: base, method: "POST",
    body: {version: final.version, release_id: final.release_id, expected_version: job.previous_version, job_id: jobId},
  });
  await poll();
  assert.match(get("serverUpdateStatus").textContent, /reconnect/i);
  await poll();
  assert.match(get("serverUpdateStatus").textContent, /Server updated to 0.3.2/);
  assert.equal(calls[3].url, base + "?job_id=" + jobId);
  assert.equal(calls.filter(({method}) => method === "POST").length, 1);
});

test("lost acceptance reconnects by UUID and rollback outcomes remain distinct", async () => {
  const {calls, get, view, click, poll} = harness([
    overview(),
    {status: 0, payload: null},
    overview({job: {...job, state: "rolled_back", observed_version: job.previous_version}}),
    overview({job: {...job, state: "rollback_failed"}}),
  ]);
  await view.open();
  get("serverUpdateTarget").value = final.release_id;
  await click("serverUpdateReview");
  await click("serverUpdateConfirm");
  await poll();
  assert.equal(calls[2].url, base + "?job_id=" + jobId);
  assert.match(get("serverUpdateStatus").textContent, /Server restored to 0.3.2.dev2/);
  view.close();
  assert.equal(get("serverUpdateStatus").textContent, "");
  await view.open();
  assert.match(get("serverUpdateStatus").textContent, /Rollback failed/);
});

test("an empty receipt keeps polling the original UUID until acceptance", async () => {
  const {calls, get, click, poll, view} = harness([
    overview(),
    {status: 0, payload: null},
    overview(),
    overview({job}),
  ]);
  await view.open();
  get("serverUpdateTarget").value = final.release_id;
  await click("serverUpdateReview");
  await click("serverUpdateConfirm");
  await poll();
  assert.equal(get("serverUpdateTarget").disabled, true);
  assert.equal(get("serverUpdateRetry").hidden, false);
  assert.match(get("serverUpdateStatus").textContent, /waiting/i);
  await poll();
  assert.equal(get("serverUpdateRetry").hidden, true);
  assert.match(get("serverUpdateStatus").textContent, /queued/i);
  assert.deepEqual(calls.slice(2).map(({url}) => url), [
    base + "?job_id=" + jobId, base + "?job_id=" + jobId,
  ]);
  assert.equal(calls.filter(({method}) => method === "POST").length, 1);
});

test("a manual retry reuses the exact confirmed release and UUID", async () => {
  const {calls, get, click, poll, view} = harness([
    overview(),
    {status: 0, payload: null},
    overview({releases: [dev]}),
    {status: 202, payload: {job}},
  ]);
  await view.open();
  get("serverUpdateTarget").value = final.release_id;
  await click("serverUpdateReview");
  await click("serverUpdateConfirm");
  await poll();
  assert.equal(get("serverUpdateRetry").hidden, false);
  assert.equal(calls.filter(({method}) => method === "POST").length, 1);
  await click("serverUpdateRetry");
  assert.deepEqual(calls[3], calls[1]);
  assert.equal(get("serverUpdateRetry").hidden, true);
});

test("a retry conflict keeps the original receipt pending until the worker accepts it", async () => {
  const {calls, get, click, poll, view} = harness([
    overview(),
    {status: 0, payload: null},
    overview({releases: [dev]}),
    {status: 409, payload: {error: {code: "conflict"}}},
    overview({releases: [dev]}),
    overview({releases: [dev], job}),
  ]);
  await view.open();
  get("serverUpdateTarget").value = final.release_id;
  await click("serverUpdateReview");
  await click("serverUpdateConfirm");
  await poll();
  await click("serverUpdateRetry");
  assert.deepEqual(calls[3], calls[1]);
  assert.equal(calls.length, 4, "a retry conflict must keep polling the original job");
  assert.equal(get("serverUpdateTarget").disabled, true);
  assert.equal(get("serverUpdateRetry").hidden, true);
  await poll();
  assert.equal(get("serverUpdateRetry").hidden, false);
  await poll();
  assert.match(get("serverUpdateStatus").textContent, /queued/i);
  assert.equal(get("serverUpdateRetry").hidden, true);
  assert.deepEqual(calls.slice(4).map(({url, method}) => ({url, method})), [
    {url: base + "?job_id=" + jobId, method: "GET"},
    {url: base + "?job_id=" + jobId, method: "GET"},
  ]);
});

test("a rejected submission releases its controls and resumes polling the original receipt", async () => {
  const {calls, get, click, poll, view} = harness([
    overview(),
    new Error("request aborted"),
    overview(),
    overview({job}),
  ]);
  await view.open();
  get("serverUpdateTarget").value = final.release_id;
  await click("serverUpdateReview");
  await click("serverUpdateConfirm");
  assert.match(get("serverUpdateStatus").textContent, /waiting/i);
  await poll();
  assert.equal(get("serverUpdateRetry").disabled, false);
  await poll();
  assert.match(get("serverUpdateStatus").textContent, /queued/i);
  assert.deepEqual(calls.slice(2).map(({url}) => url), [
    base + "?job_id=" + jobId, base + "?job_id=" + jobId,
  ]);
});

test("a failed render shows a connection problem and resumes pending status polling", async () => {
  const {calls, get, click, poll, view} = harness([
    overview(),
    {status: 202, payload: {job}},
    overview({job, releases: {invalid: true}}),
    overview({job}),
  ]);
  await view.open();
  get("serverUpdateTarget").value = final.release_id;
  await click("serverUpdateReview");
  await click("serverUpdateConfirm");
  await poll();
  assert.match(get("serverUpdateStatus").textContent, /waiting/i);
  assert.equal(get("serverUpdateTarget").disabled, true);
  await poll();
  assert.match(get("serverUpdateStatus").textContent, /queued/i);
  assert.deepEqual(calls.slice(2).map(({url}) => url), [
    base + "?job_id=" + jobId, base + "?job_id=" + jobId,
  ]);
});

test("refresh keeps the selected release and review while their exact inputs are available", async () => {
  const {get, click, view} = harness([
    overview(),
    overview({releases: [dev, final]}),
    overview({releases: [{...final}, {...dev}]}),
  ]);
  await view.open();
  get("serverUpdateTarget").value = dev.release_id;
  await view.refresh();
  assert.equal(get("serverUpdateTarget").value, dev.release_id);
  await click("serverUpdateReview");
  const impact = get("serverUpdateImpact").textContent;
  await view.refresh();
  assert.equal(get("serverUpdateTarget").value, dev.release_id);
  assert.equal(get("serverUpdateConfirmation").hidden, false);
  assert.equal(get("serverUpdateConfirm").disabled, false);
  assert.equal(get("serverUpdateImpact").textContent, impact);
});

for (const [input, changed] of [
  ["running version", {running_version: "0.3.2.dev3"}],
  ["artifact identity", {releases: [{...final, release_id: "c".repeat(64)}, dev]}],
]) {
  test(`refresh clears a review when its ${input} changes`, async () => {
    const {get, click, view, calls} = harness([overview(), overview(changed)]);
    await view.open();
    get("serverUpdateTarget").value = final.release_id;
    await click("serverUpdateReview");
    await view.refresh();
    assert.equal(get("serverUpdateTarget").value, "");
    assert.equal(get("serverUpdateConfirmation").hidden, true);
    assert.match(get("serverUpdateStatus").textContent, /reviewed update is no longer available/i);
    await click("serverUpdateConfirm");
    assert.ok(calls.every(({method}) => method === "GET"));
  });
}
