import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { promisify } from "node:util";

import { snapshotSource, sourceCommit } from "../../../../../client/macos/desktop/packaging/source.mjs";

const exec = promisify(execFile);

test("a package only attributes a Git build to a clean checkout", async (t) => {
  const root = await mkdtemp(join(tmpdir(), "teamup-source-test-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const git = (...args) => exec("git", args, { cwd: root });
  await git("init", "-q");
  const relative = "client/shared/src/teamup_client/console";
  const console = join(root, relative);
  await mkdir(console, { recursive: true });
  await writeFile(join(console, "index.html"), "tracked");
  await writeFile(join(root, ".gitignore"), "dist/\n*.cache\n");
  await git("add", ".");
  await git("-c", "user.name=TeamUp Tests", "-c", "user.email=tests@example.invalid",
    "-c", "commit.gpgsign=false", "commit", "-qm", "Fixture");
  const { stdout } = await git("rev-parse", "HEAD");
  await mkdir(join(root, "dist"));
  await writeFile(join(root, "dist", "previous-release.zip"), "ignored output");
  const commit = await sourceCommit(root, "a".repeat(40));
  assert.equal(commit, stdout.trim());
  await writeFile(join(console, "local.cache"), "ignored file in the packaged console");
  const staging = await mkdtemp(join(tmpdir(), "teamup-source-staging-"));
  t.after(() => rm(staging, { recursive: true, force: true }));
  const source = await snapshotSource(root, staging, { commit, version: "0.4.1" });
  assert.equal(await readFile(join(source, "TEAMUP-VERSION"), "utf8"), "0.4.1\n");
  assert.equal(await readFile(join(source, relative, "index.html"), "utf8"), "tracked");
  await assert.rejects(readFile(join(source, relative, "local.cache")), { code: "ENOENT" });

  await writeFile(join(console, "preview.js"), "untracked");
  await assert.rejects(sourceCommit(root), /clean Git checkout/);
  await rm(join(console, "preview.js"));
  await writeFile(join(console, "index.html"), "modified");
  await assert.rejects(sourceCommit(root), /clean Git checkout/);
  await git("add", relative);
  await assert.rejects(sourceCommit(root), /clean Git checkout/);
});

test("an exported source tree may carry the caller's release commit", async (t) => {
  const root = await mkdtemp(join(tmpdir(), "teamup-export-test-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  await writeFile(join(root, "TEAMUP-VERSION"), "0.4.1\n");
  assert.equal(await sourceCommit(root, "a".repeat(40)), "a".repeat(40));
  assert.equal(await sourceCommit(root, "unknown"), undefined);
});
