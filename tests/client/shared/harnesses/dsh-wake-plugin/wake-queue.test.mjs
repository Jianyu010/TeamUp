import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';

import { startWakeBridge } from '../../../../../client/shared/harnesses/dsh-wake-plugin/index.js';

const sessionId = 'test-session';
const requestId = `teamup-wake-${'1'.repeat(64)}`;
const otherRequestId = `teamup-wake-${'2'.repeat(64)}`;
const itemId = 'teamup-item';
const text = 'A TeamUp mention\n';

const blocks = (value = text) => [{ type: 'text', text: value }];
const digest = (value = text) => createHash('sha256').update(value, 'utf8').digest('hex');
const result = (status, extra) => ({ status, sessionId, requestId, ...extra });
const evidence = (status, value = text) => result(status, { itemId, digest: digest(value) });
const queued = (extra) => ({ id: itemId, placement: 'queued', rpcId: requestId, content: blocks(), ...extra });
const journal = (...events) => events.map(([type, data], seq) => ({
  type: 'event',
  event: { type, seq, data, ...(type === 'user/message' && { surfaceOp: 'append' }) },
}));
const start = (turn) => ['turn/start', { turn }];
const end = (turn, kind) => ['turn/end', { turn, reason: { kind } }];
const input = (id = itemId, rpcId = requestId) => [
  'user/message', { id, role: 'user', source: { kind: 'user', rpcId }, content: blocks() },
];

async function fixture(t, controller) {
  const dir = mkdtempSync(join(tmpdir(), 'dsh-wake-queue-'));
  const statePath = join(dir, 'teamup-wake.state.json');
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const bridge = await startWakeBridge(controller, { statePath });
  t.after(() => bridge.close());
  const state = JSON.parse(readFileSync(statePath, 'utf8'));
  const url = new URL('/wake/queue', bridge.url);
  async function send(action, fields, { authorized = true } = {}) {
    return fetch(url, {
      method: 'POST',
      headers: authorized ? { authorization: `Bearer ${bridge.token}` } : {},
      body: JSON.stringify({ action, sessionId, requestId, ...fields }),
    });
  }
  async function queue(action, fields) {
    const response = await send(action, fields);
    assert.equal(response.status, 200);
    return response.json();
  }
  return { queue, send, state };
}

test('legacy DSH hosts do not advertise or accept tracked queue operations', async (t) => {
  const { send, state } = await fixture(t, { async prompt() { assert.fail('unexpected prompt'); } });
  assert.equal(state.capabilities, undefined);
  assert.equal((await send('submit', { text })).status, 404);
});

test('tracked submit forwards only a validated request with its stable identity', async (t) => {
  const calls = [];
  let outcome = { accepted: true };
  const { queue, send, state } = await fixture(t, {
    async prompt(request, signal) {
      assert.equal(signal.aborted, false);
      calls.push(request);
      if (outcome instanceof Error) throw outcome;
      return outcome;
    },
    async state() { assert.fail('unexpected state read'); },
    async events() { assert.fail('unexpected history read'); },
    async updateQueue() { assert.fail('unexpected mutation'); },
  });
  assert.deepEqual(state.capabilities, ['tracked-queue-v1']);
  assert.equal((await send('submit', { text }, { authorized: false })).status, 401);
  for (const [action, fields] of [
    ['submit', { requestId: `teamup-wake-${'A'.repeat(64)}`, text }],
    ['submit', { sessionId: '../session', text }],
    ['submit', { text: ' ' }],
    ['submit', { text: 'x'.repeat(128 * 1024 + 1) }],
    ['submit', { itemId, text }],
    ['edit', { text }],
    ['retract', { itemId: {} }],
    ['unknown', {}],
  ]) {
    assert.equal((await send(action, fields)).status, 400);
  }
  assert.deepEqual(calls, []);
  assert.deepEqual(await queue('submit', { text }), result('accepted'));
  assert.deepEqual(await queue('submit', { text }), result('accepted'));
  assert.deepEqual(calls, Array(2).fill({ requestId, sessionId, mode: 'queue', content: blocks() }));

  for (const code of ['session/not-found', 'gateway/bad-request', 'session/writer-held']) {
    outcome = Object.assign(new Error('private native error'), { code });
    assert.deepEqual(await queue('submit', { text }), result('failed'), code);
  }
  outcome = new Error('transport lost after native call');
  assert.deepEqual(await queue('submit', { text }), result('unknown'));
  outcome = {};
  assert.deepEqual(await queue('submit', { text }), result('unknown'));
});

test('exact pending ownership limits observations and mutations to a plain-text TeamUp item', async (t) => {
  const neighbor = queued({ id: 'human-item', rpcId: undefined, content: blocks('human') });
  const other = queued({ id: 'other-item', rpcId: otherRequestId });
  let items = [neighbor, queued(), other];
  const mutations = [];
  const { queue } = await fixture(t, {
    async prompt() { assert.fail('unexpected prompt'); },
    async state(request) {
      assert.deepEqual(request, { sessionId });
      return { cursor: -1, queue: items };
    },
    async events() { return { cursor: -1, records: [], hasMore: false }; },
    async updateQueue(request) {
      mutations.push(request);
      items = request.action.kind === 'remove'
        ? [neighbor, other]
        : [neighbor, queued({ content: request.action.content }), other];
      return { accepted: true };
    },
  });
  assert.deepEqual(await queue('observe'), evidence('queued'));
  assert.deepEqual(await queue('observe', { itemId: neighbor.id }), result('unknown'));
  assert.equal((await queue('edit', { itemId: neighbor.id, text })).status, 'unknown');
  assert.deepEqual(await queue('retract', { itemId: other.id }), result('unknown'));
  assert.deepEqual(mutations, []);

  items = [neighbor, queued({ content: [{ type: 'image', url: 'private' }] }), other];
  assert.deepEqual(await queue('observe'), result('unknown'));
  assert.deepEqual(await queue('retract'), result('unknown'));
  items = [neighbor, queued(), queued({ id: 'ambiguous' }), other];
  assert.deepEqual(await queue('observe', { itemId }), result('unknown'));
  assert.deepEqual(await queue('retract', { itemId }), result('unknown'));
  items = [neighbor, queued({ placement: 'steering' }), other];
  assert.deepEqual(await queue('observe', { itemId }), evidence('in_progress'));
  assert.deepEqual(await queue('edit', { itemId, text }), result('blocked'));
  assert.deepEqual(await queue('retract', { itemId }), evidence('in_progress'));
  assert.deepEqual(mutations, []);

  items = [neighbor, queued(), other];
  const edited = 'The extended TeamUp batch\n';
  assert.deepEqual(await queue('edit', { itemId, text: edited }), evidence('updated', edited));
  assert.deepEqual(await queue('observe', { itemId }), evidence('queued', edited));
  assert.deepEqual(await queue('retract'), evidence('retracted', edited));
  assert.deepEqual(await queue('observe', { itemId }), result('unknown'));
  assert.deepEqual(items, [neighbor, other]);
  assert.deepEqual(mutations, [
    { sessionId, itemId, action: { kind: 'edit', content: blocks(edited) } },
    { sessionId, itemId, action: { kind: 'remove' } },
  ]);
});

test('a native queue claim wins a concurrent edit or retraction without a replacement write', async (t) => {
  let pending = true;
  let terminal;
  let attempts = 0;
  const { queue } = await fixture(t, {
    async prompt() { assert.fail('unexpected prompt'); },
    async state() { return { cursor: -1, queue: pending ? [queued()] : [] }; },
    async events() {
      const records = journal(start(1), input(), ...(terminal ? [end(1, terminal)] : []));
      return { cursor: records.length - 1, records, hasMore: false };
    },
    async updateQueue() {
      attempts += 1;
      pending = false;
      throw Object.assign(new Error('native queue claim'), { code: 'session/queue-item-not-found' });
    },
  });
  assert.deepEqual(await queue('edit', { itemId, text: 'late extension' }), result('blocked'));
  assert.deepEqual(await queue('observe', { itemId }), evidence('in_progress'));
  terminal = 'completed';
  pending = true;
  assert.deepEqual(await queue('retract', { itemId }), evidence('completed'));
  assert.equal(attempts, 2);
});

test('a fixed history cut links the exact input to its turn and terminal reason', async (t) => {
  let records = journal(start(1), input(), end(1, 'error'), start(2), input('different', otherRequestId), end(2, 'completed'));
  const requests = [];
  const { queue } = await fixture(t, {
    async prompt() { assert.fail('unexpected prompt'); },
    async state() { return { cursor: records.length - 1, queue: null }; },
    async events(request, signal) {
      assert.equal(signal.aborted, false);
      requests.push(request);
      const cursor = request.throughSeq ?? records.length - 1;
      const last = request.beforeSeq ?? cursor + 1;
      const first = Math.max(0, last - 2);
      return { cursor, records: records.slice(first, last), hasMore: first > 0 };
    },
    async updateQueue() { assert.fail('unexpected mutation'); },
  });
  assert.deepEqual(await queue('observe', { itemId }), evidence('failed_turn'));
  assert.ok(requests.length >= 3);
  assert.ok(requests.slice(1).every(({ throughSeq }) => throughSeq === 5));
  assert.ok(requests.every(({ address }) => address.kind === 'session' && address.sessionId === sessionId));

  records = journal(start(1), input(), start(2), end(2, 'completed'));
  assert.deepEqual(await queue('observe', { itemId }), result('unknown'));
  for (const reason of ['aborted', 'blocked', 'max-tokens']) {
    records = journal(start(1), input(), end(1, reason));
    assert.deepEqual(await queue('observe', { itemId }), evidence('failed_turn'), reason);
  }
  for (const reason of ['interrupted', 'forked', 'unrecognized']) {
    records = journal(start(1), input(), end(1, reason));
    assert.deepEqual(await queue('observe', { itemId }), result('unknown'), reason);
  }
  records = journal(start(1), input(), end(1, 'completed'), ['session/end-seed', { inherited: true }]);
  assert.deepEqual(await queue('observe', { itemId }), result('unknown'));
  records = journal(start(1), input(), end(1, 'completed'));
  records[1].event.seq = 5;
  assert.deepEqual(await queue('observe', { itemId }), result('unknown'));
});
