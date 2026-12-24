const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = path.join(__dirname, "../../../../dashboards/site/assets/app.js");
const sandbox = {
  document: {addEventListener() {}, getElementById: () => null},
  window: {},
  console,
};
vm.createContext(sandbox);
vm.runInContext(readFileSync(source, "utf8"), sandbox);

test("a missing platform means Linux and keeps the old series key", () => {
  assert.equal(sandbox.scenarioKey({id: "NS-01"}), "linux:NS-01");
  assert.equal(sandbox.scenarioName({id: "NS-01"}), "NS-01");
  assert.equal(sandbox.seriesKey({labels: {agents: 2}}), "agents=2");
});

test("Windows rows get their own key, name and series", () => {
  const win = {id: "NS-01", platform: "windows"};
  assert.notEqual(sandbox.scenarioKey(win), sandbox.scenarioKey({id: "NS-01"}));
  assert.equal(sandbox.scenarioName(win), "NS-01 (Windows)");
  assert.equal(sandbox.seriesKey({labels: {agents: 2}, platform: "windows"}), "agents=2 · windows");
  assert.notEqual(
    sandbox.seriesKey({labels: {}, platform: "windows"}),
    sandbox.seriesKey({labels: {}}),
  );
});

test("only a slow Windows benchmark leaves a run green", () => {
  const run = (row) => sandbox.suiteStatus({
    scenarios: [{id: "NS-01", status: "pass"}, {id: "NP-01", status: "fail", ...row}],
  });
  assert.equal(run({platform: "windows", failure: "too_slow"}), "pass");
  assert.equal(run({platform: "windows"}), "fail");
  assert.equal(run({failure: "too_slow"}), "fail");
  assert.equal(run({id: "NS-02", platform: "windows", failure: "too_slow"}), "fail");
  const slow = {id: "NP-01", platform: "windows", status: "fail", failure: "too_slow"};
  assert.equal(sandbox.suiteStatus({scenarios: [slow]}), "pass");
  assert.equal(sandbox.suiteStatus({scenarios: []}), "skip");
});
