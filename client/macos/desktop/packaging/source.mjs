import { execFile } from "node:child_process";
import { lstat, mkdir, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { promisify } from "node:util";

const exec = promisify(execFile);

async function hasCheckout(root) {
  try {
    await lstat(join(root, ".git"));
    return true;
  } catch (error) {
    if (error.code === "ENOENT") return false;
    throw error;
  }
}

export async function sourceCommit(root, exportCommit = process.env.GITHUB_SHA) {
  if (!await hasCheckout(root)) {
    return typeof exportCommit === "string" && /^[a-f0-9]{40}$/.test(exportCommit)
      ? exportCommit : undefined;
  }
  const { stdout: status } = await exec("git", [
    "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignore-submodules=none",
  ], { cwd: root });
  if (status) throw new Error("Build the package from a clean Git checkout or a stamped source export.");
  const { stdout } = await exec("git", ["rev-parse", "--verify", "HEAD"], { cwd: root });
  return stdout.trim();
}

export async function snapshotSource(root, staging, { commit, version }) {
  if (!await hasCheckout(root)) return root;
  const source = join(staging, "source");
  const archive = join(staging, "source.tar");
  await mkdir(source);
  // Only committed inputs belong in an artifact attributed to a Git revision.
  await exec("git", ["archive", "--format=tar", `--output=${archive}`, commit], { cwd: root });
  await exec("tar", ["-xf", archive, "-C", source]);
  await writeFile(join(source, "TEAMUP-VERSION"), `${version}\n`);
  return source;
}
