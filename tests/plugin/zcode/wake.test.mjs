import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { startWakeBridge } from '../../../plugin/zcode/wake-bridge.js';

test('authorized wake, native target, exact retries, durable receipts and uncertain outcomes', async () => {
  const dir = await mkdtemp(join(tmpdir(), 'teamup-zcode-'));
  const options = { statePath: join(dir, 'state.json'), ledgerPath: join(dir, 'receipts.json') };
  const calls = [];
  const sessions = { async sendToSession(input) {
    calls.push(input);
    return { session: { sessionId: input.sessionId }, admission: 'accepted', delivery: 'queued' };
  }};
  let bridge = await startWakeBridge(sessions, options);
  const body = { sessionId: 'sess_native', text: 'TeamUp event 42', requestId: 'a'.repeat(64) };
  const post = (payload = body, token = bridge.token) => fetch(bridge.url, {
    method: 'POST', headers: { Authorization: `Bearer ${token}` }, body: JSON.stringify(payload),
  });
  try {
    assert.equal((await post(body, 'wrong')).status, 401);
    assert.equal((await post({ ...body, sessionId: '../wrong' })).status, 400);
    assert.equal((await post({ ...body, extra: true })).status, 400);
    const results = await Promise.all([post(), post()]);
    for (const response of results) assert.equal((await response.json()).delivery, 'queued');
    assert.deepEqual(calls, [{ sessionId: body.sessionId, prompt: body.text, requestId: body.requestId }]);
    assert.equal((await post({ ...body, text: 'changed' })).status, 409);
    assert.ok(!(await readFile(options.ledgerPath, 'utf8')).includes(body.text));
    await bridge.close();
    bridge = await startWakeBridge(sessions, options);
    assert.equal((await (await post()).json()).admission, 'accepted');
    assert.equal(calls.length, 1);
    await bridge.close();
    bridge = await startWakeBridge({ async sendToSession() { throw new Error('lost reply'); } }, options);
    const unknown = { ...body, requestId: 'b'.repeat(64), text: 'event 43' };
    assert.equal((await (await post(unknown)).json()).admission, 'unknown');
    await bridge.close();
    bridge = await startWakeBridge(sessions, options);
    assert.equal((await (await post(unknown)).json()).admission, 'unknown');
    assert.equal(calls.length, 1);
  } finally {
    await bridge.close();
    await rm(dir, { recursive: true, force: true });
  }
});

async function fixture(t, sessions, overrides = {}) {
  const dir = await mkdtemp(join(tmpdir(), 'teamup-zcode-'));
  const options = { statePath: join(dir, 'state.json'), ledgerPath: join(dir, 'receipts.json'), ...overrides };
  t.after(() => rm(dir, { recursive: true, force: true }));
  const bridge = await startWakeBridge(sessions, options);
  t.after(() => bridge.close());
  const post = (body) => fetch(bridge.url, {
    method: 'POST', headers: { Authorization: `Bearer ${bridge.token}` }, body: JSON.stringify(body),
  });
  return { bridge, post, options };
}

test('pending receipt persisted before a crash never replays an input after restart', async t => {
  const dir = await mkdtemp(join(tmpdir(), 'teamup-zcode-pending-'));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const body = { sessionId: 'sess_pending', text: 'pending event', requestId: 'c'.repeat(64) };
  const digest = createHash('sha256').update(`${body.sessionId}\0${body.text}`).digest('hex');
  const receipt = { sessionId: body.sessionId, requestId: body.requestId, admission: 'unknown', delivery: 'unknown' };
  const ledgerPath = join(dir, 'receipts.json');
  await writeFile(ledgerPath, JSON.stringify({ [body.requestId]: { digest, receipt } }));
  let calls = 0;
  const bridge = await startWakeBridge({ sendToSession() { calls++; } }, {
    statePath: join(dir, 'state.json'), ledgerPath,
  });
  t.after(() => bridge.close());
  const response = await fetch(bridge.url, {
    method: 'POST', headers: { Authorization: `Bearer ${bridge.token}` }, body: JSON.stringify(body),
  });
  assert.deepEqual(await response.json(), receipt);
  assert.equal(calls, 0);
});

test('corrupt receipts fail closed before the bridge publishes an endpoint', async t => {
  const dir = await mkdtemp(join(tmpdir(), 'teamup-zcode-corrupt-'));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const options = { statePath: join(dir, 'state.json'), ledgerPath: join(dir, 'receipts.json') };
  for (const value of ['{', '[]', JSON.stringify({ ['d'.repeat(64)]: null }),
    JSON.stringify({ ['d'.repeat(64)]: { digest: 'e'.repeat(64), receipt: {} } })]) {
    await writeFile(options.ledgerPath, value);
    await assert.rejects(startWakeBridge({ sendToSession() { assert.fail('must not dispatch'); } }, options));
    await assert.rejects(readFile(options.statePath), { code: 'ENOENT' });
  }
});

test('SDK guards, wrong targets and uncertain admissions keep their distinct outcomes', async t => {
  let outcome;
  const { post } = await fixture(t, { async sendToSession(input) {
    if (outcome instanceof Error) throw outcome;
    return { session: { sessionId: input.sessionId }, ...outcome };
  }});
  const cases = [
    [{ admission: 'accepted', delivery: 'start_now' }, 'accepted', 'start_now'],
    [{ admission: 'rejected', delivery: 'none' }, 'rejected', 'none'],
    [{ admission: 'accepted', delivery: 'unknown' }, 'unknown', 'unknown'],
    [{ session: { sessionId: 'sess_other' }, admission: 'accepted', delivery: 'queued' }, 'unknown', 'unknown'],
    [Object.assign(new Error('permission withheld'), { code: 'not-granted' }), 'rejected', 'none'],
    [new Error('lost acknowledgement'), 'unknown', 'unknown'],
  ];
  for (let n = 0; n < cases.length; n++) {
    outcome = cases[n][0];
    const body = { sessionId: 'sess_native', text: `event ${n}`, requestId: n.toString(16).padStart(64, '0') };
    const result = await (await post(body)).json();
    assert.equal(result.admission, cases[n][1]);
    assert.equal(result.delivery, cases[n][2]);
  }
});

test('a timed-out SDK call stays uncertain without blocking later requests or replaying', async t => {
  let calls = 0;
  const { post } = await fixture(t, { sendToSession(input) {
    calls++;
    if (input.sessionId === 'sess_slow') return new Promise(() => {});
    return Promise.resolve({ session: { sessionId: input.sessionId }, admission: 'accepted', delivery: 'queued' });
  }}, { submitTimeoutMs: 30 });
  const slow = { sessionId: 'sess_slow', text: 'slow event', requestId: '1'.repeat(64) };
  assert.equal((await (await post(slow)).json()).admission, 'unknown');
  assert.equal((await (await post({ sessionId: 'sess_fast', text: 'next event', requestId: '2'.repeat(64) })).json()).delivery, 'queued');
  assert.equal((await (await post(slow)).json()).admission, 'unknown');
  assert.equal(calls, 2);
});

test('malformed JSON and unsupported routes do not call the host', async t => {
  const { bridge } = await fixture(t, { sendToSession() { assert.fail('invalid request reached host'); } });
  const headers = { Authorization: `Bearer ${bridge.token}` };
  assert.equal((await fetch(bridge.url, { method: 'POST', headers, body: '{' })).status, 400);
  assert.equal((await fetch(bridge.url, { method: 'GET', headers })).status, 405);
  assert.equal((await fetch(bridge.url + '?extra=1', { method: 'POST', headers, body: '{}' })).status, 404);
});
