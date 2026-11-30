import { extractFile, listPackage } from "@electron/asar";
import { execFile } from "node:child_process";
import { access, mkdtemp, readdir, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { basename, dirname, join, resolve } from "node:path";
import { pathToFileURL } from "node:url";
import { promisify } from "node:util";

import { artifactName, verifyRuntime } from "./runtime.mjs";

const exec = promisify(execFile);

export async function verifyApp(app) {
  await exec("/usr/bin/codesign", ["--verify", "--deep", "--strict", app]);
  const resources = join(app, "Contents", "Resources");
  const asar = join(resources, "app.asar");
  const manifest = JSON.parse(extractFile(asar, "package.json").toString());
  const { stdout } = await exec("/usr/bin/lipo", ["-archs", join(app, "Contents", "MacOS", "TeamUp")]);
  const architecture = { arm64: "arm64", x86_64: "x64" }[stdout.trim()];
  const runtime = join(resources, "runtime");
  const build = await verifyRuntime(runtime, { version: manifest.teamupVersion, architecture });

  const names = [...await readdir(resources, { recursive: true }), ...listPackage(asar)];
  if (names.some((name) => /^(teamup-server|teamup_server|teamup-pilot|Caddyfile)$/.test(basename(name)))) {
    throw new Error("The macOS archive contains TeamUp Server or provisioning files.");
  }
  await Promise.all([
    access(join(resources, "launch.py")),
    access(join(resources, "teamup-keychain")),
    access(join(runtime, "skills", "teamup-collaboration", "SKILL.md")),
  ]);
  return build;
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
  await exec("/usr/bin/shasum", ["-a", "256", "-c", `${zip}.sha256`], { cwd: dirname(zip) });
  console.log(JSON.stringify(await verifyArchive(zip)));
}
