import { execFile } from "node:child_process";
import { copyFile, cp, mkdir, readFile, readdir, realpath, rm, writeFile } from "node:fs/promises";
import { basename, dirname, join } from "node:path";
import { promisify } from "node:util";

const exec = promisify(execFile);
const PYTHON = "3.12.13";
const ENTRYPOINTS = {
  "teamup-client": "teamup_client.main",
  "teamup-mcp": "teamup_mcp.main",
};

export function artifactName({ version, architecture }) {
  if (!/^(0|[1-9]\d*)(\.(0|[1-9]\d*)){2}(\.dev[1-9]\d*)?$/.test(version)) {
    throw new Error("A TeamUp build version is required. Use tagged Git history or a stamped source export.");
  }
  if (!["arm64", "x64"].includes(architecture)) {
    throw new Error(`Unsupported macOS architecture: ${architecture}`);
  }
  return `TeamUp-${version}-macos-${architecture}.zip`;
}

export async function writeRuntimeEntrypoints(runtime, build) {
  await Promise.all([
    writeFile(join(runtime, "build.json"), `${JSON.stringify(build, null, 2)}\n`),
    ...Object.entries(ENTRYPOINTS).map(([command, module]) =>
      writeFile(join(runtime, "bin", command),
        '#!/bin/sh\nexec "${0%/*}/python" -IB -m ' + module + ' "$@"\n',
        { mode: 0o755 })),
  ]);
}

export function validateRuntimeReport(build, report) {
  if (report.version !== build.version) {
    throw new Error(`Client version ${report.version} differs from app version ${build.version}.`);
  }
  if (report.architecture !== build.architecture) {
    throw new Error(`Client architecture ${report.architecture} differs from app architecture ${build.architecture}.`);
  }
  if (report.imports.teamup_server ||
      report.ownCommands.includes("teamup-server") ||
      report.distributionNames.includes("teamup-server")) {
    throw new Error("The macOS Client package must exclude the TeamUp Server.");
  }
  if (!report.imports.teamup_core || report.coreVersion !== build.version) {
    throw new Error("The shared collaboration core must match the Client version.");
  }
  if (!report.imports.teamup_client || !report.imports.teamup_mcp ||
      !Object.keys(ENTRYPOINTS).every((command) => report.ownCommands.includes(command))) {
    throw new Error("The macOS package must include both the Client and local MCP entry points.");
  }
}

export async function verifyRuntime(runtime, expectedBuild) {
  const build = JSON.parse(await readFile(join(runtime, "build.json"), "utf8"));
  artifactName(build);
  if (expectedBuild &&
      (build.version !== expectedBuild.version || build.architecture !== expectedBuild.architecture)) {
    throw new Error("The packaged runtime manifest differs from the desktop version or architecture.");
  }
  const { stdout } = await exec(join(runtime, "bin", "python"), ["-IB", "-c", `
import importlib.metadata as metadata
import importlib.util
import json
import platform
import ssl
import sqlite3
import sys
from pathlib import Path

if Path(sys.prefix).resolve() != Path(sys.argv[1]).resolve():
    raise SystemExit("Python did not load its bundled runtime")

print(json.dumps({
    "version": metadata.version("teamup-client"),
    "coreVersion": metadata.version("teamup-core"),
    "architecture": {"x86_64": "x64"}.get(platform.machine(), platform.machine()),
    "imports": {name: importlib.util.find_spec(name) is not None
                for name in ("teamup_core", "teamup_client", "teamup_mcp", "teamup_server")},
    "ownCommands": [ep.name for ep in metadata.entry_points(group="console_scripts")],
    "distributionNames": [dist.metadata["Name"].lower().replace("_", "-")
                          for dist in metadata.distributions()],
}))
`, runtime], { cwd: runtime });
  validateRuntimeReport(build, JSON.parse(stdout));
  const bin = join(runtime, "bin");
  if ((await readdir(bin)).sort().join() !== "python,teamup-client,teamup-mcp") {
    throw new Error("The macOS runtime contains unexpected executable files.");
  }
  await exec(join(bin, "teamup-client"), ["--help"], { cwd: runtime });
  return build;
}

export async function stageRuntime(root, staging, build) {
  const uv = (args) => exec("uv", args, { cwd: root, maxBuffer: 4 * 1024 * 1024 });
  const pythonInstall = join(staging, "python");
  await uv(["python", "install", "--no-bin", "--no-registry", "--install-dir", pythonInstall, PYTHON]);
  const { stdout } = await exec("uv", ["python", "find", "--system", "--managed-python", PYTHON], {
    cwd: root, env: { ...process.env, UV_PYTHON_INSTALL_DIR: pythonInstall },
  });
  const interpreter = await realpath(stdout.trim());
  const pythonHome = dirname(dirname(interpreter));
  const runtime = join(staging, "runtime");
  const python = join(runtime, "bin", "python");
  const library = join(runtime, "lib");
  const site = join(library, "python3.12", "site-packages");
  const wheels = join(staging, "wheels");
  const requirements = join(staging, "requirements.txt");

  await mkdir(dirname(python), { recursive: true });
  await Promise.all([
    copyFile(interpreter, python),
    cp(join(pythonHome, "lib"), library, {
      recursive: true,
      dereference: true,
      filter: (path) => !["__pycache__", "site-packages", "ensurepip"].includes(basename(path)),
    }),
    cp(join(root, "plugin", "skills", "teamup-collaboration"), join(runtime, "skills", "teamup-collaboration"),
      { recursive: true }),
    uv(["export", "--locked", "--no-dev", "--package", "teamup-mcp", "--no-emit-workspace",
      "--no-header", "--output-file", requirements]),
    uv(["build", "--wheel", "--out-dir", wheels, "--package", "teamup-core"]),
    uv(["build", "--wheel", "--out-dir", wheels, "--package", "teamup-client"]),
    uv(["build", "--wheel", "--out-dir", wheels, "--package", "teamup-mcp"]),
  ]);
  const install = ["--python", python, "--target", site, "--link-mode", "copy"];
  await uv(["pip", "sync", "--require-hashes", "--only-binary", ":all:", ...install, requirements]);
  const firstPartyWheels = (await readdir(wheels))
    .filter((name) => name.endsWith(".whl"))
    .map((name) => join(wheels, name));
  await uv(["pip", "install", "--no-deps", ...install, ...firstPartyWheels]);

  // uv's generated scripts refer to the staging interpreter. The public
  // entry points use the neighboring Python and survive moving the app.
  await rm(join(site, "bin"), { recursive: true, force: true });
  await writeRuntimeEntrypoints(runtime, build);
  await verifyRuntime(runtime, build);
  return runtime;
}
