// A scripted `taskkill.exe`, for the tests of how the plugin ends a chat's process on Windows.
//
// It is Node.js under that name, with this file preloaded through NODE_OPTIONS, because Windows
// starts no script by the name of a program. In any other Node.js process it does nothing.
//
// $TEAMUP_TEST_TASKKILL/taskkill.json says how it behaves:
//   delayMs   take this long                    exit   stop nothing and end with this code
// What it does is appended to events.jsonl there, beside what stand_in_mcp.mjs records.

const { appendFileSync, existsSync, readFileSync } = require('node:fs');
const { basename, join } = require('node:path');

if ([process.argv0, process.execPath].some((name) => /^taskkill(\.exe)?$/i.test(basename(name)))) {
  const directory = process.env.TEAMUP_TEST_TASKKILL;
  const { delayMs = 0, exit } = JSON.parse(readFileSync(join(directory, 'taskkill.json'), 'utf8'));
  const file = join(directory, 'events.jsonl');
  // Node.js may resolve its first argument, here /PID, as the path of a script.
  const [, first, pid, ...options] = process.argv;
  const target = Number(pid);
  const alive = () => {
    try {
      process.kill(target, 0);
      return true;
    } catch (error) {
      return error.code === 'EPERM';
    }
  };
  const record = (event, extra) => appendFileSync(file, `${JSON.stringify({
    event, pid: target, own: process.pid, at: Date.now(), alive: alive(), ...extra,
  })}\n`);
  record('taskkill', { options: [basename(first), ...options].map((option) => option.replace('/', '').toUpperCase()) });
  // Nothing else may run here: the arguments name no script.
  Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, delayMs);
  if (exit !== undefined) process.exit(exit);
  record('taskkilled');
  const started = existsSync(file) ? readFileSync(file, 'utf8').split('\n').slice(0, -1).map((line) => JSON.parse(line)) : [];
  for (const victim of [...started.filter((row) => row.event === 'child' && row.pid === target).map((row) => row.child), target]) {
    try {
      process.kill(victim, 'SIGKILL');
    } catch {
      // It has ended already.
    }
  }
  process.exit(0);
}
