// Run `node --test` on every test file at or below the given paths, without a shell.
//
//     node scripts/ci/node_tests.mjs --test [--node-option=value ...] <directory or file> ...
//
// `3 · Windows JavaScript` uses it from PowerShell: Git Bash sometimes dies there with exit
// code 0x80000004 while one of its children exits (#794, git-for-windows/git#6595).
// A path that is missing, cannot be read, holds no test file or names a file that is none
// stops the run before any test starts, so the set cannot shrink silently (#797). Options
// are passed to node as they are and need the `--name=value` form; `--test` stays in the
// command because scripts/ci/unrun_tests.py reads the paths of a `node ... --test` command.

import { spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";

const TEST_FILE = /\.test\.(?:cjs|mjs|js)$/;

function testFiles(directory) {
  return fs.readdirSync(directory, { withFileTypes: true }).flatMap((entry) => {
    const below = path.posix.join(directory, entry.name);
    if (entry.isDirectory()) return testFiles(below);
    return entry.isFile() && TEST_FILE.test(entry.name) ? [below] : [];
  });
}

function collect(paths) {
  if (!paths.length) throw new Error("no test path given");
  return paths.flatMap((item) => {
    const stat = fs.statSync(item, { throwIfNoEntry: false });
    if (!stat) throw new Error(`missing test path: ${item}`);
    if (!stat.isDirectory() && !TEST_FILE.test(item)) throw new Error(`not a test file: ${item}`);
    const files = stat.isDirectory() ? testFiles(item) : [item];
    if (!files.length) throw new Error(`no JavaScript tests found in ${item}`);
    return files.sort();
  });
}

function main(words) {
  const options = words.filter((word) => word.startsWith("-"));
  const files = collect(words.filter((word) => !word.startsWith("-")));
  if (!options.includes("--test")) throw new Error("--test is required");
  for (const option of options) {
    const [name] = option.split("=", 1);
    if (name !== "--test-reporter-destination") continue;
    const value = option.slice(name.length + 1);
    if (!value) throw new Error(`${name} needs a value: ${name}=<file, stdout or stderr>`);
    if (!["stdout", "stderr"].includes(value)) {
      fs.mkdirSync(path.dirname(value), { recursive: true });
    }
  }
  console.log(`Running ${files.length} JavaScript test files`);
  const { error, status, signal } = spawnSync(process.execPath, [...options, ...files], {
    stdio: "inherit",
  });
  if (error) throw error;
  if (status !== 0) {
    const code = signal ?? `${status} (0x${(status >>> 0).toString(16)})`;
    console.error(`node --test ended with ${code}`);
  }
  return status ?? 1;
}

try {
  process.exitCode = main(process.argv.slice(2));
} catch (error) {
  console.error(`node_tests: ${error.message}`);
  process.exitCode = 1;
}
