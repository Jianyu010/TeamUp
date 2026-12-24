const test = require('node:test');
const assert = require('node:assert/strict');
const { existsSync, mkdtempSync, rmSync } = require('node:fs');
const Module = require('node:module');
const { tmpdir } = require('node:os');
const { join } = require('node:path');

const MAIN = require.resolve('../../../../client/windows/native-desktop/main.cjs');

// Runs main.cjs against a stand-in Electron up to the single-instance lock and
// reports the user data directory in effect when the lock is taken.
function launch(t, switchValue) {
  const home = mkdtempSync(join(tmpdir(), 'teamup-user-data-'));
  t.after(() => rmSync(home, { recursive: true, force: true }));
  const appData = join(home, 'AppData');
  const paths = { home, appData };
  let lockedOn;
  const app = {
    isPackaged: false,
    commandLine: { getSwitchValue: name => (name === 'user-data-dir' ? switchValue(home) : '') },
    getPath: name => paths[name],
    setPath: (name, value) => { paths[name] = value; },
    setName() {},
    // Electron keys the lock on userData, so the directory must be chosen first.
    requestSingleInstanceLock() { lockedOn = paths.userData; return false; },
    quit() {},
  };
  const electron = { app, protocol: { registerSchemesAsPrivileged() {} } };
  const load = Module._load;
  Module._load = function (request, ...rest) {
    return request === 'electron' ? electron : load.call(this, request, ...rest);
  };
  try {
    delete require.cache[MAIN];
    require(MAIN);
  } finally {
    Module._load = load;
    delete require.cache[MAIN];
  }
  return { home, lockedOn, standard: join(appData, 'TeamUpNativeDesktop') };
}

test('--user-data-dir moves the user data directory away from the real profile', t => {
  const run = launch(t, home => join(home, 'isolated'));
  assert.equal(run.lockedOn, join(run.home, 'isolated'));
  assert.equal(existsSync(run.lockedOn), true);
  assert.equal(existsSync(run.standard), false);
});

test('a relative --user-data-dir is resolved against the working directory', t => {
  const cwd = process.cwd();
  const directory = mkdtempSync(join(tmpdir(), 'teamup-user-data-cwd-'));
  t.after(() => { process.chdir(cwd); rmSync(directory, { recursive: true, force: true }); });
  process.chdir(directory);
  const run = launch(t, () => 'relative');
  assert.equal(run.lockedOn, join(process.cwd(), 'relative'));
  assert.equal(existsSync(run.standard), false);
});

test('without --user-data-dir the native desktop keeps its own directory under appData', t => {
  const run = launch(t, () => '');
  assert.equal(run.lockedOn, run.standard);
  assert.equal(existsSync(run.standard), true);
});
