import assert from 'node:assert/strict';
import { execSync } from 'node:child_process';
import { existsSync, mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { Server } from 'node:http';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test, { after } from 'node:test';
import { setTimeout as delay } from 'node:timers/promises';
import { fileURLToPath } from 'node:url';

import { apply, inject, startWakeBridge } from '../../../../../client/shared/harnesses/dsh-wake-plugin/index.js';

// The plugin looks for its connection file there, and must never find one of this computer.
const HOME = mkdtempSync(join(tmpdir(), 'dsh-wake-home-'));
process.env.DSH_HOME = HOME;
after(() => rmSync(HOME, { recursive: true, force: true }));

const bundleDirectory = new URL('../../../../../client/shared/harnesses/dsh-wake-plugin/', import.meta.url);

test('npm packs the DSH bundle mount and its plugin entry point', () => {
  const manifest = JSON.parse(readFileSync(new URL('package.json', bundleDirectory), 'utf8'));
  assert.equal(manifest.name, 'teamup-dsh-wake');
  assert.equal(manifest.dsh?.bundle?.patch, './cordis.patch.yml');
  assert.equal(manifest.exports['.'], './index.js');
  const patch = readFileSync(new URL(manifest.dsh.bundle.patch, bundleDirectory), 'utf8');
  assert.match(patch, /^- insert:\r?\n    - id: teamup-dsh-wake\r?\n      name: teamup-dsh-wake\r?\n$/);

  const report = JSON.parse(execSync('npm pack --dry-run --json', {
    cwd: fileURLToPath(bundleDirectory),
    encoding: 'utf8',
  }));
  const { files } = Array.isArray(report) ? report[0] : report[manifest.name];
  assert.deepEqual(files.map(({ path }) => path).sort(), ['cordis.patch.yml', 'index.js', 'package.json', 'queue.js']);
});

test('the Cordis apply hook publishes state and disposes its listener', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'dsh-wake-apply-'));
  const statePath = join(dir, 'teamup-wake.state.json');
  let setup;
  let dispose;
  const context = {
    sessionController: { async prompt() {} },
    effect(install) { setup = install(); },
  };

  try {
    const waits = Array.isArray(inject) ? inject.includes('sessionController') : inject?.sessionController && inject.sessionController.required !== false;
    assert.ok(!waits, 'the plugin, and with it the guard, must not wait for sessionController (#957)');
    apply(context, { statePath });
    dispose = await setup;
    const deadline = Date.now() + 3000;
    while (!existsSync(statePath) && Date.now() < deadline) {
      await delay(10);
    }
    const state = JSON.parse(readFileSync(statePath, 'utf8'));
    const response = await fetch(new URL('/health', state.url), {
      headers: { authorization: `Bearer ${state.token}` },
    });
    assert.deepEqual(await response.json(), { ok: true });

    const stopped = dispose();
    try {
      assert.equal(existsSync(statePath), false);
    } finally {
      await stopped;
    }
    await assert.rejects(fetch(new URL('/health', state.url)));
  } finally {
    await dispose?.();
    rmSync(dir, { recursive: true, force: true });
  }
});

test('the Cordis apply hook logs a refused wake through ctx.logger', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'dsh-wake-apply-log-'));
  const statePath = join(dir, 'teamup-wake.state.json');
  const warnings = [];
  let setup;
  let dispose;
  const context = {
    sessionController: {
      async prompt() {
        throw new Error('session "other-session" does not exist');
      },
    },
    logger: { warn: (...args) => warnings.push(args.join(' ')) },
    effect(install) { setup = install(); },
  };

  try {
    apply(context, { statePath });
    dispose = await setup;
    const deadline = Date.now() + 3000;
    while (!existsSync(statePath) && Date.now() < deadline) {
      await delay(10);
    }
    const state = JSON.parse(readFileSync(statePath, 'utf8'));
    const response = await fetch(state.url, {
      method: 'POST',
      headers: {
        'content-type': 'application/json',
        authorization: `Bearer ${state.token}`,
      },
      body: JSON.stringify({ sessionId: 'other-session', text: 'secret mention text' }),
    });
    assert.equal(response.status, 404);
    // The row has no connection, which the plugin says once. Nothing else may be in the log.
    const missing = warnings.filter((line) => /connection|TEAMUP_PROFILE/i.test(line));
    assert.equal(missing.length, 1, warnings.join('\n'));
    assert.deepEqual(
      warnings.filter((line) => !missing.includes(line)), ['[teamup-dsh-wake] refused a wake for a session it is not serving'],
    );
  } finally {
    await dispose?.();
    rmSync(dir, { recursive: true, force: true });
  }
});

test('Cordis disposal during startup closes the wake listener and removes its state', async (t) => {
  const dir = mkdtempSync(join(tmpdir(), 'dsh-wake-dispose-'));
  const statePath = join(dir, 'teamup-wake.state.json');
  let disposer;
  let listener;
  const listen = Server.prototype.listen;
  t.mock.method(Server.prototype, 'listen', function (...args) {
    listener = this;
    return listen.apply(this, args);
  });
  const context = {
    sessionController: { async prompt() {} },
    effect(install) { disposer = install(); },
  };

  try {
    apply(context, { statePath });
    assert.equal(existsSync(statePath), false);
    assert.equal(typeof disposer, 'function');
    await disposer();

    assert.equal(existsSync(statePath), false);
    assert.equal(listener.listening, false);
  } finally {
    const cleanup = await disposer;
    await cleanup?.();
    rmSync(dir, { recursive: true, force: true });
  }
});

test('startWakeBridge authenticates, queues prompts into sessionController, and cleans up state', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'dsh-wake-test-'));
  const statePath = join(dir, 'teamup-wake.state.json');
  const received = [];
  const sessionController = {
    async prompt(req) {
      if (req.sessionId === 'missing-session') {
        throw new Error('session "missing-session" does not exist');
      }
      received.push(req);
    },
  };

  const warnings = [];
  const bridge = await startWakeBridge(sessionController, {
    statePath,
    logger: { warn: (line) => warnings.push(line) },
  });
  try {
    assert.equal(existsSync(statePath), true);
    const state = JSON.parse(readFileSync(statePath, 'utf8'));
    assert.equal(state.version, 1);
    assert.equal(state.lifecycleStatus, 'running');
    assert.equal(state.url, bridge.url);
    assert.equal(state.token, bridge.token);

    // 1. Missing / wrong auth -> 401
    const unauth = await fetch(bridge.url, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ sessionId: 'session-1', text: 'hi' }),
    });
    assert.equal(unauth.status, 401);

    // 2. Invalid session ID -> 400
    const badId = await fetch(bridge.url, {
      method: 'POST',
      headers: {
        'content-type': 'application/json',
        authorization: `Bearer ${bridge.token}`,
      },
      body: JSON.stringify({ sessionId: '--bad', text: 'hi' }),
    });
    assert.equal(badId.status, 400);

    // 3. Unknown session -> 404
    const missing = await fetch(bridge.url, {
      method: 'POST',
      headers: {
        'content-type': 'application/json',
        authorization: `Bearer ${bridge.token}`,
      },
      body: JSON.stringify({ sessionId: 'missing-session', text: 'hi' }),
    });
    assert.equal(missing.status, 404);
    assert.deepEqual(await missing.json(), { ok: false, error: 'not_found' });
    assert.equal(received.length, 0, 'an unserved session is never substituted');

    // 4. Valid wake request -> 200 and queued in sessionController
    const ok = await fetch(bridge.url, {
      method: 'POST',
      headers: {
        'content-type': 'application/json',
        authorization: `Bearer ${bridge.token}`,
      },
      body: JSON.stringify({
        sessionId: '152ad3a8-7be4-4330-9753-8a969e72d752',
        text: 'TeamUp mention payload',
      }),
    });
    assert.equal(ok.status, 200);
    const body = await ok.json();
    assert.deepEqual(body, { ok: true, sessionId: '152ad3a8-7be4-4330-9753-8a969e72d752' });
    assert.equal(received.length, 1);
    assert.equal(received[0].sessionId, '152ad3a8-7be4-4330-9753-8a969e72d752');
    assert.equal(received[0].mode, 'queue');
    assert.deepEqual(received[0].content, [{ type: 'text', text: 'TeamUp mention payload' }]);
    assert.equal(typeof received[0].requestId, 'string');
    assert.deepEqual(warnings, ['[teamup-dsh-wake] refused a wake for a session it is not serving']);
  } finally {
    await bridge.close();
    assert.equal(existsSync(statePath), false);
    rmSync(dir, { recursive: true, force: true });
  }
});

test('an unrecognized controller error keeps the existing mapping and never returns 404', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'dsh-wake-unknown-error-'));
  const statePath = join(dir, 'teamup-wake.state.json');
  const sessionController = {
    async prompt() {
      throw new Error('controller exploded');
    },
  };

  const bridge = await startWakeBridge(sessionController, { statePath });
  try {
    const response = await fetch(bridge.url, {
      method: 'POST',
      headers: {
        'content-type': 'application/json',
        authorization: `Bearer ${bridge.token}`,
      },
      body: JSON.stringify({ sessionId: 'session-1', text: 'hi' }),
    });
    assert.equal(response.status, 500);
    assert.deepEqual(await response.json(), { ok: false, error: 'controller exploded' });
  } finally {
    await bridge.close();
    rmSync(dir, { recursive: true, force: true });
  }
});
