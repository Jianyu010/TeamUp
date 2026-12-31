// What the plugin does while DSH is still starting (#1051), as docs/modules/mcp-client-v1.md
// ("DSH startup replies") and docs/modules/dsh-chat-identity.md promise it.
//
// The plugin mounts through its public `apply`, in a DSH whose services arrive when a test says so.
// chat-process.test.mjs runs the same plugin in a real DSH host.

import assert from 'node:assert/strict';
import { existsSync, mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { setImmediate as turn, setTimeout as delay } from 'node:timers/promises';

import { apply } from '../../../../../client/shared/harnesses/dsh-wake-plugin/index.js';

const CHAT = 'session-aaaaaaaa-0000-4000-8000-00000000000a';
const CLOSED = 'session-bbbbbbbb-0000-4000-8000-00000000000b';
const KEY = 'binding-key-that-nobody-may-print';
const SOCKET = '/nobody/may/print/this.sock';
const MARK = 'teamup-dsh-startup';
const STARTING = { ok: false, error: 'dsh_starting' };
const CONNECTED = { TEAMUP_SOCKET: SOCKET, TEAMUP_BINDING_KEY: KEY };

/** A DSH whose registry of live agents and whose session controller can come late. */
function dsh(t, { config = CONNECTED, controller, tracked = false } = {}) {
  const directory = mkdtempSync(join(tmpdir(), 'dsh-startup-'));
  const statePath = join(directory, 'teamup-wake.state.json');
  const prompts = [];
  const logs = [];
  const disposers = [];
  const waiting = [];
  const services = {};
  const host = { prompts, logs, statePath, guards: 0 };
  const log = (...args) => logs.push(args.map((part) => part?.message ?? String(part)).join(' '));

  const sessionController = {
    async prompt({ sessionId, content }) {
      prompts.push({ sessionId, text: content[0].text });
      await controller?.();
      return { accepted: true };
    },
    ...(tracked && {
      async state() { return { cursor: -1, active: false, running: false, queue: [], pendingInput: [] }; },
      async events() { return { cursor: -1, records: [], hasMore: false }; },
      async updateQueue() {},
    }),
  };
  const context = {
    logger: { warn: log, error: log, info: log, debug: log },
    get: (name) => services[name],
    get sessionController() { return services.sessionController; },
    get agents() { return services.agents; },
    tools: { guard() { host.guards += 1; return () => {}; }, register: () => () => {}, getAll: () => [] },
    on: (event, listener) => {
      if (event === 'dispose') disposers.push(listener);
      return () => {};
    },
    effect(install) {
      const dispose = install();
      disposers.push(async () => (await dispose)?.());
      return dispose;
    },
    inject(names, mount) {
      if (names.every((name) => name === 'tools' || services[name])) mount(context);
      else waiting.push({ names, mount });
    },
  };
  host.provide = (name, value) => {
    services[name] = value;
    for (const item of waiting.splice(0)) context.inject(item.names, item.mount);
  };
  host.provideController = () => host.provide('sessionController', sessionController);
  /** The registry of live agents arrives, with these chats open. */
  host.provideAgents = (...chats) => {
    const open = new Map(chats.map((id) => [id, { id }]));
    host.provide('agents', { get: (id) => open.get(id), list: () => [...open.values()] });
  };
  let disposed;
  host.dispose = () => (disposed ??= Promise.all(disposers.splice(0).map((dispose) => dispose())));
  t.after(async () => {
    await host.dispose();
    rmSync(directory, { recursive: true, force: true });
  });
  host.mount = () => apply(context, { statePath, ...config });
  host.waiting = () => logs.filter((line) => /sessionController/i.test(line));
  return host;
}

async function post(host, body, { path = '/wake', headers = { [MARK]: '1' }, method = 'POST', token } = {}) {
  for (let tries = 0; !existsSync(host.statePath); tries += 1) {
    assert.ok(tries < 500, 'the wake bridge did not start');
    await delay(10);
  }
  const state = JSON.parse(readFileSync(host.statePath, 'utf8'));
  const response = await fetch(new URL(path, state.url), {
    method,
    headers: { authorization: `Bearer ${token ?? state.token}`, 'content-type': 'application/json', ...headers },
    ...(method === 'POST' && { body: JSON.stringify(body) }),
  });
  return { status: response.status, mark: response.headers.get(MARK), body: await response.json() };
}

// Both rows ask for a live agent: the complete one, and the one that lacks half of its connection.
for (const [name, config] of [['complete', CONNECTED], ['half', { TEAMUP_SOCKET: SOCKET }]]) {
  test(`${name} connection: a wake before the agents service gets the startup reply, and only the open chat a prompt later`, async (t) => {
    const host = dsh(t, { config });
    host.provideController();
    host.mount();
    for (let times = 0; times < 2; times += 1) {
      assert.deepEqual(await post(host, { sessionId: CHAT, text: 'wait' }), { status: 503, mark: '1', body: STARTING });
    }
    assert.deepEqual(host.prompts, [], 'the reply says that nothing was delivered');

    host.provideAgents(CHAT);
    const closed = await post(host, { sessionId: CLOSED, text: 'for nobody' });
    assert.deepEqual(closed, { status: 404, mark: null, body: { ok: false, error: 'not_found' } });
    assert.deepEqual(await post(host, { sessionId: CHAT, text: 'now' }), {
      status: 200, mark: null, body: { ok: true, sessionId: CHAT },
    });
    assert.deepEqual(host.prompts, [{ sessionId: CHAT, text: 'now' }]);
  });
}

test('an older Client, which sends no startup header, keeps the old refusal', async (t) => {
  const host = dsh(t);
  host.provideController();
  host.mount();
  assert.deepEqual(await post(host, { sessionId: CHAT, text: 'wait' }, { headers: {} }), {
    status: 404, mark: null, body: { ok: false, error: 'not_found' },
  });
  assert.deepEqual(host.prompts, []);
});

for (const [what, status, body, options] of [
  ['a wrong token', 401, { sessionId: CHAT, text: 'wait' }, { token: 'x'.repeat(43) }],
  ['another method', 405, undefined, { method: 'GET' }],
  ['an invalid chat ID', 400, { sessionId: '../etc', text: 'wait' }],
  ['no chat ID', 400, { text: 'wait' }],
  ['a blank text', 400, { sessionId: CHAT, text: ' \n' }],
  ['no text', 400, { sessionId: CHAT }],
  ['too long a text', 400, { sessionId: CHAT, text: 'x'.repeat(128 * 1024 + 1) }],
]) {
  test(`before the agents service, ${what} is refused as ever and is no startup reply`, async (t) => {
    const host = dsh(t);
    host.provideController();
    host.mount();
    const reply = await post(host, body, options);
    assert.equal(reply.status, status);
    assert.equal(reply.mark, null);
    assert.notEqual(reply.body.error, STARTING.error);
  });
}

for (const [what, error] of [
  ['with the same words', Object.assign(new Error('dsh_starting'), { status: 503 })],
  ['about a missing service', new Error('service "agents" is not available yet')],
]) {
  test(`a controller error ${what} never becomes a startup reply`, async (t) => {
    const host = dsh(t, { controller: () => { throw error; } });
    host.provideController();
    host.provideAgents(CHAT);
    host.mount();
    const reply = await post(host, { sessionId: CHAT, text: 'may have arrived' });
    assert.notEqual(reply.status, 200);
    assert.equal(reply.mark, null, 'the prompt may have been delivered, so nothing may allow a retry');
    assert.equal(host.prompts.length, 1);
  });
}

test('the tracked queue has no startup reply, also for a request with the header', async (t) => {
  const host = dsh(t, { tracked: true });
  host.provideController();
  host.mount();
  const request = { sessionId: CHAT, requestId: `teamup-wake-${'a'.repeat(64)}`, text: 'wait' };
  for (const action of ['submit', 'observe']) {
    for (const headers of [{}, { [MARK]: '1' }]) {
      assert.deepEqual(await post(host, { action, ...request }, { path: '/wake/queue', headers }), {
        status: 404, mark: null, body: { ok: false, error: 'not_found' },
      });
    }
  }
  assert.deepEqual(host.prompts, []);
});

test('a row only for wakes needs no agents service', async (t) => {
  const host = dsh(t, { config: {} });
  host.provideController();
  host.mount();
  assert.equal((await post(host, { sessionId: CHAT, text: 'now' })).status, 200);
  assert.deepEqual(host.prompts, [{ sessionId: CHAT, text: 'now' }]);
});

/** Let `ms` pass on the clock that a test holds still, and let what is due run. */
async function pass(t, ms) {
  t.mock.timers.tick(ms);
  await turn();
}

for (const [name, config] of [['complete', CONNECTED], ['no', {}]]) {
  test(`${name} connection: a session controller that stays away is named once, after ten seconds`, async (t) => {
    t.mock.timers.enable({ apis: ['setTimeout', 'setInterval'] });
    const host = dsh(t, { config });
    host.mount();
    assert.equal(host.guards, name === 'complete' ? 1 : 0, 'the guard does not wait');
    await pass(t, 9_900);
    assert.deepEqual(host.waiting(), [], 'a normal start says nothing');
    await pass(t, 200);
    assert.equal(host.waiting().length, 1, host.logs.join('\n'));
    for (const secret of [KEY, SOCKET, host.statePath]) assert.ok(!host.waiting()[0].includes(secret));
    for (let minute = 0; minute < 6; minute += 1) await pass(t, 10_000);
    assert.equal(host.waiting().length, 1, 'once for each activation');

    t.mock.timers.reset();
    host.provideController();
    host.provideAgents(CHAT);
    assert.equal((await post(host, { sessionId: CHAT, text: 'late' })).status, 200, 'the bridge still mounts');
    assert.equal(host.waiting().length, 1);
  });
}

for (const [what, arrive] of [
  ['before the plugin', 0],
  ['during startup', 5_000],
  ['just in time', 9_900],
]) {
  test(`a session controller that is there ${what} is never reported as missing`, async (t) => {
    t.mock.timers.enable({ apis: ['setTimeout', 'setInterval'] });
    const host = dsh(t);
    if (!arrive) host.provideController();
    host.mount();
    if (arrive) {
      await pass(t, arrive);
      host.provideController();
    }
    for (let times = 0; times < 6; times += 1) await pass(t, 10_000);
    assert.deepEqual(host.waiting(), []);
  });
}

test('a plugin that is unloaded during startup reports no missing session controller', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout', 'setInterval'] });
  const host = dsh(t);
  host.mount();
  await pass(t, 5_000);
  await host.dispose();
  for (let times = 0; times < 6; times += 1) await pass(t, 10_000);
  assert.deepEqual(host.waiting(), []);
});
