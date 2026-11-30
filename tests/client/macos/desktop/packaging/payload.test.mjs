import assert from "node:assert/strict";
import test from "node:test";

import { validatePayload } from "../../../../../client/macos/desktop/packaging/verify-package.mjs";

const resources = [
  "app.asar",
  "launch.py",
  "ssh.py",
  "teamup-keychain",
  "runtime/build.json",
  "runtime/bin/python",
  "runtime/bin/teamup-client",
  "runtime/bin/teamup-mcp",
  "runtime/skills/teamup-collaboration/SKILL.md",
];
const app = ["/main.cjs", "/package.json", "/console/index.html"];

test("archives contain the app, launcher, local Client, MCP and collaboration skill", () => {
  assert.doesNotThrow(() => validatePayload(resources, app));
  for (const missing of resources) {
    assert.throws(() => validatePayload(resources.filter((name) => name !== missing), app), /missing/);
  }
  assert.throws(() => validatePayload(resources, ["/main.cjs", "/package.json"]), /missing/);
});

test("archives exclude Server provisioning even when nested inside resources or app code", () => {
  for (const extra of ["deploy/Caddyfile", "runtime/bin/teamup-server", "install/teamup-pilot"]) {
    assert.throws(() => validatePayload([...resources, extra], app), /Server or provisioning/);
  }
  assert.throws(
    () => validatePayload(resources, [...app, "/deploy/backup/teamup-backup.service"]),
    /Server or provisioning/,
  );
});
