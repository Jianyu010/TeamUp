import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";

import { validatePayload, verifyChecksum } from "../../../../../client/macos/desktop/packaging/verify-package.mjs";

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
const app = ["/main.cjs", "/settings.cjs", "/startup.cjs", "/console/console-settings.mjs", "/package.json", "/console/index.html", "/password.html", "/password-preload.cjs"];

test("archives contain the app, launcher, local Client, MCP and collaboration skill", () => {
  assert.doesNotThrow(() => validatePayload(resources, app));
  for (const missing of resources) {
    assert.throws(() => validatePayload(resources.filter((name) => name !== missing), app), /missing/);
  }
  for (const missing of app) {
    assert.throws(() => validatePayload(resources, app.filter((name) => name !== missing)), /missing/);
  }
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

test("the checksum must authenticate the ZIP passed to the verifier", async (t) => {
  const directory = await mkdtemp(join(tmpdir(), "teamup-package-check-"));
  t.after(() => rm(directory, { recursive: true, force: true }));
  const selected = join(directory, "TeamUp-selected.zip");
  const sibling = join(directory, "TeamUp-sibling.zip");
  const contents = Buffer.from("approved bytes");
  const digest = createHash("sha256").update(contents).digest("hex");
  await writeFile(selected, "different bytes");
  await writeFile(sibling, contents);
  await writeFile(`${selected}.sha256`, `${digest}  TeamUp-sibling.zip\n`);
  await assert.rejects(verifyChecksum(selected), /ZIP filename/);

  await writeFile(`${selected}.sha256`, `${digest}  TeamUp-selected.zip\n`);
  await assert.rejects(verifyChecksum(selected), /checksum does not match/);
  await writeFile(selected, contents);
  await verifyChecksum(selected);
});
