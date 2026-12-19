import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { mkdir, mkdtemp, readFile, rename, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { promisify } from "node:util";

import {
  artifactName,
  validateRuntimeReport,
  writeRuntimeEntrypoints,
} from "../../../../../client/macos/desktop/packaging/runtime.mjs";

const exec = promisify(execFile);
const build = { version: "0.3.2.dev43", architecture: "arm64" };
const clientRuntime = {
  version: "0.3.2.dev43",
  architecture: "arm64",
  coreVersion: build.version,
  imports: { teamup_core: true, teamup_client: true, teamup_mcp: true, teamup_server: false },
  ownCommands: ["teamup-client", "teamup-mcp"],
  distributionNames: ["teamup-client", "teamup-mcp"],
};

test("artifact names carry the full version and target architecture", () => {
  assert.equal(artifactName(build), "TeamUp-0.3.2.dev43-macos-arm64.zip");
  assert.equal(
    artifactName({ version: "1.0.0", architecture: "x64" }),
    "TeamUp-1.0.0-macos-x64.zip",
  );
  assert.throws(() => artifactName({ ...build, version: "0.0.0+unknown" }), /version/);
  assert.throws(() => artifactName({ ...build, architecture: "universal" }), /architecture/);
});

test("the packaged Client agrees with the desktop and includes the MCP command", () => {
  assert.doesNotThrow(() => validateRuntimeReport(build, clientRuntime));
  assert.throws(() => validateRuntimeReport(build, { ...clientRuntime, coreVersion: "0.1.0" }), /core/);
  assert.throws(
    () => validateRuntimeReport(build, { ...clientRuntime, version: "0.3.1" }),
    /version/,
  );
  assert.throws(
    () => validateRuntimeReport(build, { ...clientRuntime, architecture: "x64" }),
    /architecture/,
  );
  assert.throws(
    () => validateRuntimeReport(build, { ...clientRuntime, ownCommands: ["teamup-client"] }),
    /MCP/,
  );
});

test("the packaged runtime rejects Server modules, commands and distribution metadata", () => {
  for (const contaminated of [
    { imports: { ...clientRuntime.imports, teamup_server: true } },
    { ownCommands: [...clientRuntime.ownCommands, "teamup-server"] },
    { distributionNames: [...clientRuntime.distributionNames, "teamup-server"] },
  ]) {
    assert.throws(
      () => validateRuntimeReport(build, { ...clientRuntime, ...contaminated }),
      /Server/,
    );
  }
});

test("packaged commands invoke the neighboring interpreter after relocation", async (t) => {
  const dir = await mkdtemp(join(tmpdir(), "teamup-runtime-test-"));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const original = join(dir, "staging", "runtime");
  const relocated = join(dir, "Installed Runtime");
  await mkdir(join(original, "bin"), { recursive: true });
  await writeFile(join(original, "bin", "python"), '#!/bin/sh\nprintf "%s\\n" "$@"\n', { mode: 0o755 });
  await writeRuntimeEntrypoints(original, build);
  await rename(original, relocated);

  assert.deepEqual(JSON.parse(await readFile(join(relocated, "build.json"), "utf8")), build);
  for (const [command, module] of [
    ["teamup-client", "teamup_client.main"],
    ["teamup-mcp", "teamup_mcp.main"],
  ]) {
    const { stdout } = await exec(join(relocated, "bin", command), ["one argument", "two"], {
      cwd: dir,
      env: { PATH: "/usr/bin:/bin" },
    });
    assert.deepEqual(stdout.trimEnd().split("\n"), ["-IB", "-m", module, "one argument", "two"]);
  }
});
