import { FuseV1Options, FuseVersion, flipFuses } from "@electron/fuses";
import { packager } from "@electron/packager";
import { execFile } from "node:child_process";
import { copyFile, cp, mkdir, mkdtemp, readFile, rename, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { basename, join, sep } from "node:path";
import { promisify } from "node:util";
import checksums from "electron/checksums.json" with { type: "json" };

import { sourceCommit, snapshotSource } from "./source.mjs";
import { artifactName, stageRuntime } from "./runtime.mjs";
import { checkSigning } from "./signing.mjs";
import { verifyArchive } from "./verify-package.mjs";

if (process.platform !== "darwin") {
  throw new Error("Build the macOS TeamUp app on a Mac.");
}

const identity = process.env.TEAMUP_MACOS_SIGN_IDENTITY?.trim() || "-";
const previous = process.env.TEAMUP_MACOS_PREVIOUS_APP?.trim();
if (previous && identity === "-") {
  throw new Error("Checking update continuity requires TEAMUP_MACOS_SIGN_IDENTITY.");
}

const workspace = join(import.meta.dirname, "..");
const root = join(workspace, "../../..");
const out = join(workspace, "dist");
const exec = promisify(execFile);
const commit = await sourceCommit(root);
const { stdout } = await exec("python3", [
  "-c", "from scripts.package_version import __version__; print(__version__)",
], { cwd: root });
if (await sourceCommit(root) !== commit) {
  throw new Error("The source commit changed while reading the TeamUp build version.");
}
const teamupVersion = stdout.trim();
const build = { version: teamupVersion, architecture: process.arch };
if (commit) build.commit = commit;
const zipName = artifactName(build);
// macOS bundle metadata requires a numeric version. The About panel uses the full build string.
const appVersion = teamupVersion.replace(/(?:\.dev[0-9]+|\+unknown)$/, "");

const staging = await mkdtemp(join(tmpdir(), "teamup-desktop-"));
try {
  const source = join(staging, "app");
  const buildRoot = await snapshotSource(root, staging, build);
  const desktop = join(buildRoot, "client", "macos", "desktop");
  const manifest = JSON.parse(await readFile(join(desktop, "package.json"), "utf8"));
  const runtime = await stageRuntime(buildRoot, staging, build);
  const keychain = join(staging, "teamup-keychain");
  await mkdir(source);
  await Promise.all([
    ...["main.cjs", "admin-window.cjs", "admin-preload.cjs", "password.html", "password-preload.cjs", "console-protocol.cjs", "console-login.cjs", "keychain.cjs"].map((name) =>
      copyFile(join(desktop, name), join(source, name))),
    cp(join(desktop, "updates"), join(source, "updates"), {recursive: true}),
    writeFile(join(source, "package.json"), JSON.stringify({...manifest, teamupVersion})),
    ...["settings.cjs", "startup.cjs"].map((name) =>
      copyFile(join(desktop, "../../shared/desktop", name), join(source, name))),
    cp(join(desktop, "../../shared/src/teamup_client/console"), join(source, "console"), {
      recursive: true,
    }),
    copyFile(join(desktop, "../../../LICENSE"), join(source, "LICENSE")),
    exec(process.execPath, [join(desktop, "build-keychain.mjs"), keychain]),
  ]);

  const icon = join(staging, "TeamUp.icns");
  await exec("/usr/bin/sips", [
    "-s", "format", "icns", join(desktop, "../../../docs/assets/teamup-jet-pair.png"),
    "--out", icon,
  ]);
  const bundles = await packager({
    dir: source,
    out: join(staging, "candidate"),
    name: "TeamUp",
    platform: "darwin",
    arch: process.arch,
    electronVersion: manifest.devDependencies.electron,
    download: { checksums },
    appVersion,
    appBundleId: "org.teamup.desktop",
    asar: true,
    // Only the signed app's packaged code can use its Keychain identity.
    afterExtract: [({ buildPath }) => flipFuses(join(buildPath, "Electron.app"), {
      version: FuseVersion.V1,
      [FuseV1Options.RunAsNode]: false,
      [FuseV1Options.EnableNodeOptionsEnvironmentVariable]: false,
      [FuseV1Options.EnableNodeCliInspectArguments]: false,
      [FuseV1Options.EnableEmbeddedAsarIntegrityValidation]: true,
      [FuseV1Options.OnlyLoadAppFromAsar]: true,
    })],
    extraResource: [join(desktop, "launch.py"), join(desktop, "../../shared/desktop", "ssh.py"), keychain, runtime],
    icon,
    osxSign: {
      identity,
      identityValidation: false,
      continueOnError: false,
      preAutoEntitlements: false,
      // Local signatures have no Team ID for Electron's bundled frameworks.
      optionsForFile: (path) => {
        if (basename(path) === "teamup-keychain" ||
            path.includes(`${sep}Resources${sep}runtime${sep}`)) {
          return { entitlements: [], hardenedRuntime: false };
        }
        return { entitlements: join(desktop, "entitlements.mac.plist") };
      },
    },
    overwrite: true,
    prune: false,
  });
  await mkdir(out, { recursive: true });
  const archiveStaging = await mkdtemp(join(out, ".package-"));
  try {
    const app = join(bundles[0], "TeamUp.app");
    if (identity !== "-") await checkSigning(app, previous);
    const zip = join(archiveStaging, zipName);
    await exec("/usr/bin/ditto", ["-c", "-k", "--sequesterRsrc", "--keepParent", app, zip]);
    const verified = await verifyArchive(zip);
    if (verified.version !== build.version || verified.architecture !== build.architecture ||
        verified.commit !== build.commit) {
      throw new Error("The finished Client archive differs from the requested build.");
    }
    const { stdout: checksum } = await exec("/usr/bin/shasum", ["-a", "256", zipName], {
      cwd: archiveStaging,
    });
    await writeFile(`${zip}.sha256`, checksum);
    await rename(zip, join(out, zipName));
    await rename(`${zip}.sha256`, join(out, `${zipName}.sha256`));
    console.log(join(out, zipName));
    console.log(join(out, `${zipName}.sha256`));
  } finally {
    await rm(archiveStaging, { recursive: true, force: true });
  }
} finally {
  await rm(staging, { recursive: true, force: true });
}
