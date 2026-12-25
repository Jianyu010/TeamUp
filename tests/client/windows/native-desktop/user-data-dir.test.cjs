const test = require('node:test');
const assert = require('node:assert/strict');
const { chmodSync, existsSync, mkdirSync, mkdtempSync, readdirSync, rmSync, writeFileSync } = require('node:fs');
const Module = require('node:module');
const { tmpdir } = require('node:os');
const { join } = require('node:path');

const MAIN = require.resolve('../../../../client/windows/native-desktop/main.cjs');

// Runs main.cjs against a stand-in Electron up to the single-instance lock and
// reports the user data directory in effect when the lock is taken. The command
// line stand-in follows what Electron 45.5.0 was measured to report: a switch is
// present in any form, only `--name=value` carries a value, and trailing (not
// leading) whitespace is removed from it. `raw` reports the value untouched, in
// case another platform does not trim. `fs` replaces node:fs for main.cjs
// and `setPath` replaces Electron's app.setPath. `exit` chooses whether app.exit returns
// or ends the run on the spot; the shell must be safe either way.
function launch(t, args, { raw = false, exit = 'returns', fs, setPath } = {}) {
  const home = mkdtempSync(join(tmpdir(), 'teamup-user-data-'));
  t.after(() => rmSync(home, { recursive: true, force: true }));
  const appData = join(home, 'AppData');
  const paths = { home, appData };
  const switches = new Map();
  for (const arg of args(home)) {
    if (!arg.startsWith('--')) continue;
    const at = arg.indexOf('=');
    const value = at < 0 ? '' : arg.slice(at + 1);
    switches.set(at < 0 ? arg.slice(2) : arg.slice(2, at), raw ? value : value.trimEnd());
  }
  const run = { home, standard: join(appData, 'TeamUpNativeDesktop'), errors: [], steps: [] };
  const ended = new Error('process ended inside app.exit');
  // Every start-up step is recorded: a refused launch must take none of them,
  // before or after the refusal.
  const step = (name, action = () => {}) => (...rest) => { run.steps.push(name); return action(...rest); };
  const app = {
    isPackaged: false,
    commandLine: { hasSwitch: name => switches.has(name), getSwitchValue: name => switches.get(name) || '' },
    getPath: name => paths[name],
    setPath: step('setPath', setPath || ((name, value) => { paths[name] = value; })),
    setName() {},
    // Electron keys the lock on userData, so the directory must be chosen first.
    requestSingleInstanceLock: step('requestSingleInstanceLock', () => { run.lockedOn = paths.userData; return false; }),
    on: step('on'),
    whenReady: step('whenReady', () => new Promise(() => {})),
    quit: step('quit'),
    exit(code) { run.exitCode = code; if (exit === 'ends') throw ended; },
  };
  const electron = {
    app, protocol: { registerSchemesAsPrivileged: step('registerSchemesAsPrivileged') },
    dialog: { showErrorBox: (title, content) => run.errors.push(content) },
  };
  const load = Module._load;
  Module._load = function (request, ...rest) {
    if (request === 'electron') return electron;
    const loaded = load.call(this, request, ...rest);
    return fs && request === 'node:fs' ? fs(loaded) : loaded;
  };
  try {
    delete require.cache[MAIN];
    require(MAIN);
  } catch (error) {
    // Only the stand-in's own end of process may stop main.cjs; anything else is
    // an uncaught exception in the shell.
    if (error !== ended) throw error;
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
  'no value': { args: () => ['--user-data-dir'] },
  'an empty = value': { args: () => ['--user-data-dir='] },
  'a blank = value': { args: () => ['--user-data-dir=  '] },
  'a blank = value reported untrimmed': { args: () => ['--user-data-dir=  '], raw: true },
  'a separate empty argument': { args: () => ['--user-data-dir', ''] },
  'a space-separated path': { args: home => ['--user-data-dir', join(home, 'isolated')] },
  'a leading space in the value': { args: home => [`--user-data-dir= ${join(home, 'isolated')}`] },
  'a trailing space reported untrimmed': { args: home => [`--user-data-dir=${join(home, 'isolated')} `], raw: true },
};
for (const [form, { args, raw }] of Object.entries(malformed)) {
  for (const exit of ['returns', 'ends']) {
    test(`--user-data-dir with ${form} is refused and never falls back to the real profile (app.exit ${exit})`, t => {
      const cwd = process.cwd();
      const directory = mkdtempSync(join(tmpdir(), 'teamup-user-data-cwd-'));
      t.after(() => { process.chdir(cwd); rmSync(directory, { recursive: true, force: true }); });
      process.chdir(directory);
      const run = launch(t, args, { raw, exit });
      assert.equal(run.exitCode, 2);
      assert.equal(run.errors.length, 1);
      assert.match(run.errors[0], /--user-data-dir=PATH/);
      assert.deepEqual(run.steps, []);
      assert.equal(run.userData, undefined);
      assert.equal(run.lockedOn, undefined);
      assert.equal(existsSync(run.standard), false);
      assert.deepEqual(readdirSync(run.home), []);
      assert.deepEqual(readdirSync(directory), []);
    });
  }
}

test('a trailing space that Electron removes leaves a valid --user-data-dir', t => {
  const run = launch(t, home => [`--user-data-dir=${join(home, 'isolated')} `]);
  assert.equal(run.lockedOn, join(run.home, 'isolated'));
  assert.equal(run.exitCode, undefined);
});

test('a --user-data-dir path with spaces inside it is used as given', t => {
  const run = launch(t, home => [`--user-data-dir=${join(home, 'a b', 'c')}`]);
  assert.equal(run.lockedOn, join(run.home, 'a b', 'c'));
  assert.equal(existsSync(run.lockedOn), true);
  assert.equal(run.exitCode, undefined);
  assert.deepEqual(run.errors, []);
});

function refusedPath(run, path, reason, steps = []) {
  assert.equal(run.exitCode, 2);
  assert.equal(run.errors.length, 1);
  assert.match(run.errors[0], /--user-data-dir=PATH/);
  assert.ok(run.errors[0].includes(`(${reason})`), run.errors[0]);
  assert.ok(run.errors[0].includes(path), run.errors[0]);
  assert.doesNotMatch(run.errors[0], /\n|\bat /);
  assert.deepEqual(run.steps, steps);
  assert.equal(run.userData, undefined);
  assert.equal(run.lockedOn, undefined);
  assert.equal(existsSync(run.standard), false);
}

for (const exit of ['returns', 'ends']) {
  test(`--user-data-dir naming an existing file is refused (app.exit ${exit})`, t => {
    const run = launch(t, home => {
      writeFileSync(join(home, 'taken'), 'file');
      return [`--user-data-dir=${join(home, 'taken')}`];
    }, { exit });
    refusedPath(run, join(run.home, 'taken'), 'EEXIST');
    assert.deepEqual(readdirSync(run.home), ['taken']);
  });

  test(`--user-data-dir that the system denies is refused (app.exit ${exit})`, t => {
    const denied = Object.assign(new Error('EACCES: permission denied, mkdir'), { code: 'EACCES' });
    const run = launch(t, home => [`--user-data-dir=${join(home, 'locked', 'isolated')}`],
      { exit, fs: real => ({ ...real, mkdirSync() { throw denied; } }) });
    refusedPath(run, join(run.home, 'locked', 'isolated'), 'EACCES');
    assert.deepEqual(readdirSync(run.home), []);
  });

  // Electron's setPath errors carry no code, so the first line of the message is shown.
  test(`--user-data-dir that Electron cannot select is refused (app.exit ${exit})`, t => {
    const run = launch(t, home => [`--user-data-dir=${join(home, 'isolated')}`],
      { exit, setPath() { throw new Error('Failed to set path\n    at more detail'); } });
    refusedPath(run, join(run.home, 'isolated'), 'Failed to set path', ['setPath']);
    // The directory was created before Electron refused it; the shell leaves it, empty.
    assert.deepEqual(readdirSync(run.home), ['isolated']);
    assert.deepEqual(readdirSync(join(run.home, 'isolated')), []);
  });

  test(`a relative --user-data-dir with no readable working directory is refused (app.exit ${exit})`, t => {
    const cwd = process.cwd;
    const gone = Object.assign(new Error('ENOENT: no such file or directory, uv_cwd'), { code: 'ENOENT' });
    let run;
    try {
      run = launch(t, () => { process.cwd = () => { throw gone; }; return ['--user-data-dir=relative']; }, { exit });
    } finally {
      process.cwd = cwd;
    }
    refusedPath(run, 'relative', 'ENOENT');
    assert.deepEqual(readdirSync(run.home), []);
  });

  // Windows does not deny directory creation through chmod, and root ignores it.
  const noChmod = process.platform === 'win32' || process.getuid?.() === 0;
  test(`--user-data-dir under a parent that is not writable is refused (app.exit ${exit})`, { skip: noChmod }, t => {
    const run = launch(t, home => {
      mkdirSync(join(home, 'locked'));
      chmodSync(join(home, 'locked'), 0o500);
      return [`--user-data-dir=${join(home, 'locked', 'isolated')}`];
    }, { exit });
    chmodSync(join(run.home, 'locked'), 0o700);
    refusedPath(run, join(run.home, 'locked', 'isolated'), 'EACCES');
    assert.deepEqual(readdirSync(join(run.home, 'locked')), []);
  });
}

test('a default directory that cannot be created is not turned into a --user-data-dir refusal', t => {
  const denied = Object.assign(new Error('EACCES: permission denied, mkdir'), { code: 'EACCES' });
  assert.throws(() => launch(t, () => [], { fs: real => ({ ...real, mkdirSync() { throw denied; } }) }), denied);
});
