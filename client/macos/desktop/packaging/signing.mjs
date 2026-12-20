import { execFile } from "node:child_process";
import { join } from "node:path";
import { promisify } from "node:util";

const exec = promisify(execFile);

async function signingInfo(file) {
  await exec("/usr/bin/codesign", ["--verify", "--strict", "--deep", file]);
  const { stdout, stderr } = await exec("/usr/bin/codesign", ["-d", "-r-", "--verbose=4", file]);
  return stdout + "\n" + stderr;
}

function parse(info) {
  const team = /^TeamIdentifier=([A-Z0-9]{10})$/m.exec(info)?.[1];
  const requirement = /^designated => (.+)$/m.exec(info)?.[1];
  if (!team || !requirement || !/^Authority=Developer ID Application: /m.test(info)) {
    throw new Error("The app and helper require Developer ID Application signatures.");
  }
  return {team, requirement};
}

export async function checkSigning(app, previous, inspect = signingInfo) {
  async function read(bundle) {
    const main = parse(await inspect(bundle));
    const helper = parse(await inspect(join(bundle, "Contents", "Resources", "teamup-keychain")));
    if (main.team !== helper.team) throw new Error("The app and Keychain helper have different signing teams.");
    return [main, helper];
  }
  const current = await read(app);
  if (previous) {
    const prior = await read(previous);
    if (prior.some((item, i) =>
      item.team !== current[i].team || item.requirement !== current[i].requirement)) {
      throw new Error("The app or Keychain helper signing identity changed since the previous build.");
    }
  }
}
