import assert from 'node:assert/strict';
import { existsSync, mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';

import { startWakeBridge } from '../../../../client/windows/dsh-wake-plugin/index.js';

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

  const bridge = await startWakeBridge(sessionController, { statePath });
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
  } finally {
    await bridge.close();
    assert.equal(existsSync(statePath), false);
    rmSync(dir, { recursive: true, force: true });
  }
});
