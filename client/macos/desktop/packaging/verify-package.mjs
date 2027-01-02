import { extractFile, listPackage } from "@electron/asar";
import { execFile } from "node:child_process";
import { createHash } from "node:crypto";
import { createReadStream } from "node:fs";
import { mkdtemp, readFile, readdir, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { basename, join, resolve } from "node:path";
import { pathToFileURL } from "node:url";
import { promisify } from "node:util";

import { artifactName, verifyRuntime } from "./runtime.mjs";

const exec = promisify(execFile);

export function validatePayload(resources, app) {
  const requiredResources = [
    "app.asar", "launch.py", "ssh.py", "teamup-keychain", "runtime/build.json",
    "runtime/bin/python", "runtime/bin/teamup-client", "runtime/bin/teamup-mcp",
    "runtime/bin/teamup-server",
    "runtime/skills/teamup-collaboration/SKILL.md",
    "runtime/lib/python3.12/site-packages/teamup_harnesses/dsh-wake-plugin/teamup-dsh-wake.tgz",
  ];
  const requiredApp = ["/main.cjs", "/settings.cjs", "/startup.cjs", "/views.cjs", "/console/console-settings.mjs", "/package.json", "/console/index.html", "/password.html", "/password-preload.cjs"];
  const missing = requiredResources.find((file) => !resources.includes(file)) ??
    requiredApp.find((file) => !app.includes(file));
  if (missing) throw new Error(`The macOS archive is missing ${missing}.`);
  if ([...resources, ...app].some((name) =>
    /(?:^|\/)(?:teamup-pilot|deploy|Caddyfile)(?:\/|$)/.test(name)
  )) {
    throw new Error("The macOS archive contains Server provisioning files.");
  }
  // The personal Server (#574) belongs in the runtime and nowhere else.
  const stray = [...resources, ...app].find((name) =>
    /(?:^|\/)teamup[-_]server(?:\/|$)/.test(name) &&
    !/^runtime\/(?:bin\/teamup-server$|lib\/python3\.\d+\/site-packages\/teamup_server(?:\/|$))/.test(name));
  if (stray) throw new Error(`The macOS archive contains a second Server at ${stray}.`);
}

export async function verifyApp(app) {
  await exec("/usr/bin/codesign", ["--verify", "--deep", "--strict", app]);
  const resources = join(app, "Contents", "Resources");
  const asar = join(resources, "app.asar");
  const manifest = JSON.parse(extractFile(asar, "package.json").toString());
  const { stdout } = await exec("/usr/bin/lipo", ["-archs", join(app, "Contents", "MacOS", "TeamUp")]);
  const architecture = { arm64: "arm64", x86_64: "x64" }[stdout.trim()];
  const runtime = join(resources, "runtime");
  const build = await verifyRuntime(runtime, { version: manifest.teamupVersion, architecture });

  validatePayload(await readdir(resources, { recursive: true }), listPackage(asar));
  return build;
}

export async function verifyChecksum(zip) {
  const record = await readFile(`${zip}.sha256`, "utf8");
  const match = /^([a-f0-9]{64})  ([^\r\n]+)\n?$/.exec(record);
  if (!match || match[2] !== basename(zip)) {
    throw new Error("The checksum file must name the selected ZIP filename.");
  }
  const hash = createHash("sha256");
  for await (const chunk of createReadStream(zip)) hash.update(chunk);
  if (hash.digest("hex") !== match[1]) {
    throw new Error("The checksum does not match the selected ZIP.");
  }
}

export async function verifyArchive(zip) {
  const temporary = await mkdtemp(join(tmpdir(), "TeamUp package check "));
  try {
    await exec("/usr/bin/ditto", ["-x", "-k", zip, temporary]);
    const contents = await readdir(temporary);
    if (contents.length !== 1 || contents[0] !== "TeamUp.app") {
      throw new Error("The macOS archive must have only TeamUp.app at its root.");
    }
    const build = await verifyApp(join(temporary, "TeamUp.app"));
    if (basename(zip) !== artifactName(build)) {
      throw new Error("The archive filename differs from the Client package build.");
    }
    return build;
  } finally {
    await rm(temporary, { recursive: true, force: true });
  }
}

if (process.argv[1] && pathToFileURL(resolve(process.argv[1])).href === import.meta.url) {
  if (process.argv.length !== 3) {
    throw new Error("Usage: node verify-package.mjs /path/to/TeamUp-<version>-macos-<arch>.zip");
  }
  const zip = resolve(process.argv[2]);
  await verifyChecksum(zip);
  console.log(JSON.stringify(await verifyArchive(zip)));
}
