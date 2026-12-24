const test = require('node:test');
const assert = require('node:assert/strict');
const { existsSync, mkdtempSync, readdirSync, rmSync } = require('node:fs');
const Module = require('node:module');
const { tmpdir } = require('node:os');
const { join } = require('node:path');

const MAIN = require.resolve('../../../../client/windows/native-desktop/main.cjs');

// Runs main.cjs against a stand-in Electron up to the single-instance lock and
// reports the user data directory in effect when the lock is taken. The command
// line stand-in follows what Electron 45.5.0 reports: a switch is present in any
// form, but only `--name=value` carries a value, and a blank value reads empty.
function launch(t, args) {
  const home = mkdtempSync(join(tmpdir(), 'teamup-user-data-'));
  t.after(() => rmSync(home, { recursive: true, force: true }));
  const appData = join(home, 'AppData');
  const paths = { home, appData };
  const switches = new Map();
  for (const arg of args(home)) {
    if (!arg.startsWith('--')) continue;
    const at = arg.indexOf('=');
    switches.set(at < 0 ? arg.slice(2) : arg.slice(2, at), at < 0 ? '' : arg.slice(at + 1).trim());
  }
  const run = { home, standard: join(appData, 'TeamUpNativeDesktop'), errors: [] };
  const app = {
    isPackaged: false,
    commandLine: { hasSwitch: name => switches.has(name), getSwitchValue: name => switches.get(name) || '' },
    getPath: name => paths[name],
    setPath: (name, value) => { paths[name] = value; },
    setName() {},
    // Electron keys the lock on userData, so the directory must be chosen first.
    requestSingleInstanceLock() { run.lockedOn = paths.userData; return false; },
    quit() {},
    // Electron's app.exit ends the process; returning here proves that nothing
    // after the refusal runs even if it did not.
    exit(code) { run.exitCode = code; },
  };
  const electron = {
    app, protocol: { registerSchemesAsPrivileged() {} },
    dialog: { showErrorBox: (title, content) => run.errors.push(content) },
  };
  const load = Module._load;
  Module._load = function (request, ...rest) {
    return request === 'electron' ? electron : load.call(this, request, ...rest);
  };
  try {
    delete require.cache[MAIN];
    require(MAIN);
  } catch (error) {
    if (run.exitCode === undefined) throw error;
  } finally {
    Module._load = load;
    delete require.cache[MAIN];
  }
  run.userData = paths.userData;
  return run;
}

test('--user-data-dir moves the user data directory away from the real profile', t => {
  const run = launch(t, home => [`--user-data-dir=${join(home, 'isolated')}`]);
  assert.equal(run.lockedOn, join(run.home, 'isolated'));
  assert.equal(existsSync(run.lockedOn), true);
  assert.equal(existsSync(run.standard), false);
});

test('a relative --user-data-dir is resolved against the working directory', t => {
  const cwd = process.cwd();
  const directory = mkdtempSync(join(tmpdir(), 'teamup-user-data-cwd-'));
  t.after(() => { process.chdir(cwd); rmSync(directory, { recursive: true, force: true }); });
  process.chdir(directory);
  const run = launch(t, () => ['--user-data-dir=relative']);
  assert.equal(run.lockedOn, join(process.cwd(), 'relative'));
  assert.equal(existsSync(run.standard), false);
});

test('without --user-data-dir the native desktop keeps its own directory under appData', t => {
  const run = launch(t, () => []);
  assert.equal(run.lockedOn, run.standard);
  assert.equal(existsSync(run.standard), true);
  assert.equal(run.exitCode, undefined);
  assert.deepEqual(run.errors, []);
});

const malformed = {
  'no value': () => ['--user-data-dir'],
  'an empty = value': () => ['--user-data-dir='],
  'a blank = value': () => ['--user-data-dir=  '],
  'a separate empty argument': () => ['--user-data-dir', ''],
  'a space-separated path': home => ['--user-data-dir', join(home, 'isolated')],
};
for (const [form, args] of Object.entries(malformed)) {
  test(`--user-data-dir with ${form} is refused and never falls back to the real profile`, t => {
    const run = launch(t, args);
    assert.equal(run.exitCode, 2);
    assert.equal(run.errors.length, 1);
    assert.match(run.errors[0], /--user-data-dir=PATH/);
    assert.equal(run.userData, undefined);
    assert.equal(run.lockedOn, undefined);
    assert.equal(existsSync(run.standard), false);
    assert.deepEqual(readdirSync(run.home), []);
  });
}
