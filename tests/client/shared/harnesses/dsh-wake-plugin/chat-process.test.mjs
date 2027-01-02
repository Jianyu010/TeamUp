// The process of each DSH chat, as docs/modules/dsh-chat-identity.md promises it.
//
// The plugin is installed from its packed tarball into a throwaway DSH profile and runs in a real
// DSH host (tests/fixtures/dsh_profile). Only `teamup-mcp` is scripted, so that it can be late, crash
// and stay silent on cue. tests/integration/test_dsh_chat_identity.py runs the same host with the
// real teamup-mcp, Client and Server.

import assert from 'node:assert/strict';

import { chmodSync, copyFileSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { delimiter, join } from 'node:path';
import test, { after, before } from 'node:test';
import { setTimeout as delay } from 'node:timers/promises';
import { fileURLToPath, pathToFileURL } from 'node:url';

import { installProfile } from '../../../../fixtures/dsh_profile/install.mjs';

const STAND_IN = fileURLToPath(new URL('../../../../fixtures/dsh_profile/stand_in_mcp.mjs', import.meta.url));
const TASKKILL = fileURLToPath(new URL('../../../../fixtures/dsh_profile/stand_in_taskkill.cjs', import.meta.url));
const KEY = 'binding-key-that-nobody-may-print';
const FILE_KEY = 'zq7-key-in-the-connection-file';
/** The last line of each answer, from the table "DSH" in docs/modules/joining.md. */
const OWN_TOOL = (tool) => `Next step: use the TeamUp tool ${tool} instead.`;
const WAIT = 'Next step: wait ten seconds, then call the same tool again.';
const NOT_STARTED = 'Tell the person: "TeamUp couldn\'t start for this chat. Please quit DeepSeek Harness completely and open it again. '
  + 'If that doesn\'t help, the reason is in its log."';
const CHILD = 'Next step: let the chat that started you make this TeamUp call.';
const NOT_CONNECTED = 'Tell the person: "DeepSeek Harness isn\'t connected to TeamUp yet. '
  + 'The DeepSeek Harness guide of your TeamUp version shows the one command that connects it."';
/** For a ready chat that calls a tool which it doesn't have itself. */
const OWN_TOOLS = (server = 'teamup') => `Next step: use your own TeamUp tools. Their names start with mcp__${server}__teamup_.`;
const UNKNOWN_RESULT = /unknown/i;
const NOT_SENT = /not sent/i;
const A = 'session-aaaaaaaa-0000-4000-8000-00000000000a';
const B = 'session-bbbbbbbb-0000-4000-8000-00000000000b';
const C = 'session-cccccccc-0000-4000-8000-00000000000c';
const PINNED = 'session-dddddddd-0000-4000-8000-00000000000d';
const LONG = { timeout: 120_000 };

let root;
let profile;
let openHost;
let sharedName;
let home;

before(async () => {
  root = mkdtempSync(join(tmpdir(), 'dsh-chat-process-'));
  // The plugin looks for its connection file there, and must never find one of this computer.
  home = process.env.DSH_HOME;
  process.env.DSH_HOME = join(root, 'dsh-home');
  mkdirSync(process.env.DSH_HOME);
  mkdirSync(join(root, 'profile'));
  profile = installProfile(join(root, 'profile'));
  ({ openHost, sharedName } = await import(pathToFileURL(profile.host)));
}, { timeout: 300_000 });

after(() => {
  if (home === undefined) delete process.env.DSH_HOME;
  else process.env.DSH_HOME = home;
  rmSync(root, { recursive: true, force: true, maxRetries: 10, retryDelay: 200 });
});

async function until(probe, what, limitMs = 20_000) {
  const deadline = Date.now() + limitMs;
  for (;;) {
    const value = await probe();
    if (value) return value;
    assert.ok(Date.now() < deadline, `waited ${limitMs} ms for ${what}`);
    await delay(20);
  }
}

function alive(pid) {
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    return error.code === 'EPERM';
  }
}

const gone = (pid, what) => until(() => !alive(pid), `${what} (${pid}) to end`);

/** One directory of scripted processes, and what happened in them. */
function scripted(name, plan = {}) {
  const directory = mkdtempSync(join(root, `${name}-`));
  writeFileSync(join(directory, 'plan.json'), JSON.stringify(plan));
  const events = (event, chat) => {
    const file = join(directory, 'events.jsonl');
    if (!existsSync(file)) return [];
    // A line that is still being written has no newline yet.
    return readFileSync(file, 'utf8').split('\n').slice(0, -1).map((line) => JSON.parse(line))
      .filter((row) => row.event === event && (chat === undefined || row.chat === chat));
  };
  return { directory, events };
}

/**
 * The plugin's row. The contract names what the row carries, and DSH's own rows carry a process
 * environment under `env`, so the connection is given in both places.
 */
function perChatRow({ directory }, settings = {}) {
  const connection = { TEAMUP_SOCKET: join(directory, 'client.sock'), TEAMUP_BINDING_KEY: KEY };
  return {
    command: process.execPath,
    args: [STAND_IN, directory, '--identity-source', 'dsh'],
    env: connection,
    ...connection,
    ...settings,
  };
}

/** The same row without its launch and its connection, as somebody has it who only uses wakes. */
function wakeOnly(row) {
  const { command: _command, args: _args, env: _env, TEAMUP_SOCKET: _socket, TEAMUP_BINDING_KEY: _key, ...rest } = row;
  return rest;
}

/** A shared MCP entry that pins one chat, as the tutorial used to describe it. */
const sharedEntry = ({ directory }, pin = PINNED) => ({
  command: process.execPath,
  args: [STAND_IN, directory],
  env: pin === null ? {} : { TEAMUP_DSH_SESSION: pin },
});

async function start(t, { plugin, shared, mount = true, sessions = mkdtempSync(join(root, 'sessions-')), ...rest }) {
  const statePath = join(mkdtempSync(join(root, 'state-')), 'teamup-wake.state.json');
  const host = await openHost({
    sessions, patch: profile.patch, shared, plugin: plugin === false ? false : { statePath, ...plugin }, ...rest,
  });
  host.statePath = statePath;
  let stopped;
  const stop = host.stop;
  host.stop = () => (stopped ??= stop());
  t.after(() => host.stop());
  if (mount) await host.mount();
  return host;
}

const value = ({ isError, text }) => {
  assert.equal(isError, false, text);
  return JSON.parse(text.split('\n')[0]);
};

/** A call that never left DSH, and the one line that its answer ends with. */
function refused(result, next) {
  assert.equal(result.isError, true, result.text);
  assert.match(result.text, /teamup/i);
  assert.doesNotMatch(result.text, /invalid_request|member_retired|unauthorized|session_pending/);
  for (const secret of [KEY, FILE_KEY, root]) assert.ok(!result.text.includes(secret), result.text);
  assert.ok(next, 'every answer has a last line');
  const lines = result.text.split('\n');
  assert.equal(lines.at(-1), next);
  assert.equal(result.text.match(/Next step:|Tell the person:/g).length, 1, result.text);
  // Nobody has to edit a file, and nothing is left for the reader to fill in.
  assert.doesNotMatch(result.text, /cordis\.patch|TEAMUP_DSH_SESSION|[{}<>]|\bforce\b|undefined|null/);
}

/** What the plugin itself wrote to DSH's log. */
const ownLines = (host) => host.logs.filter((line) => /teamup/i.test(line) && !/mcp-client/i.test(line));

const settledLog = async (host, pattern, what) => until(() => host.logs.find((line) => pattern.test(line)), `${what} in DSH's log`);

/** End the chat's process behind the plugin's back. */
async function crash(script, chat) {
  const { pid } = script.events('start', chat).at(-1);
  process.kill(pid, 'SIGKILL');
  await gone(pid, 'the crashed process');
  // The plugin learns of it from the closed connection, a moment later.
  await delay(200);
}

test('the installed bundle carries the official MCP client library as its own dependency', () => {
  const manifest = JSON.parse(readFileSync(join(root, 'profile/bundle/node_modules/teamup-dsh-wake/package.json'), 'utf8'));
  assert.ok(manifest.dependencies?.['@modelcontextprotocol/client'], 'package.json declares @modelcontextprotocol/client');
  assert.ok(existsSync(join(root, 'profile/bundle/node_modules/@modelcontextprotocol/client/package.json')));
});

test('every open chat has one process of its own that carries its own chat ID', LONG, async (t) => {
  const script = scripted('one-each');
  const host = await start(t, { plugin: perChatRow(script) });
  await Promise.all([host.chat(A), host.chat(B)]);
  await Promise.all([host.ready(A), host.ready(B)]);

  const [a, b] = await Promise.all([
    host.call(A, 'teamup_register', { tag: 'a' }), host.call(B, 'teamup_register', { tag: 'b' }),
  ]).then((results) => results.map(value));
  assert.deepEqual([a.chat, a.tag, b.chat, b.tag], [A, 'a', B, 'b']);
  assert.notEqual(a.pid, b.pid);

  const starts = script.events('start');
  assert.deepEqual(starts.map(({ chat }) => chat).sort(), [A, B]);
  for (const { chat, argv, environment } of starts) {
    assert.equal(argv[argv.indexOf('--identity-source') + 1], 'dsh', `launch arguments ${argv}`);
    assert.equal(environment.TEAMUP_DSH_SESSION, chat);
    assert.equal(environment.TEAMUP_BINDING_KEY, KEY);
  }
  assert.deepEqual(host.visible(), [], 'a scope without an agent has no TeamUp tools');
});

test('chat IDs that differ only in case are two chats', LONG, async (t) => {
  const script = scripted('case');
  const host = await start(t, { plugin: perChatRow(script) });
  const [lower, upper] = ['session-case-abc', 'session-case-ABC'];
  for (const chat of [lower, upper]) {
    await host.chat(chat);
    await host.ready(chat);
  }
  assert.equal(value(await host.call(lower, 'teamup_binding_status')).chat, lower);
  assert.equal(value(await host.call(upper, 'teamup_binding_status')).chat, upper);
  assert.equal(script.events('start').length, 2);
});

test('a chat that is already open when the plugin loads gets its process too', LONG, async (t) => {
  const script = scripted('already-open');
  const host = await start(t, { plugin: perChatRow(script), mount: false });
  await host.chat(A);
  await host.mount();
  await host.ready(A);
  assert.equal(value(await host.call(A, 'teamup_binding_status')).chat, A);
});

/** The row without these names of its connection. */
function without(row, ...names) {
  for (const at of [row, row.env]) for (const name of names) delete at[name];
  return row;
}

for (const old of [{}, { perChat: true }]) {
  test(`a row without a connection${old.perChat ? ', with an old perChat: true' : ''}: nothing starts, nothing is refused, and the log says what is missing`, LONG, async (t) => {
    const script = scripted('no-connection');
    const shared = scripted('no-connection-shared');
    const host = await start(t, {
      plugin: without(perChatRow(script, { childAgentTools: true, ...old }), 'TEAMUP_SOCKET', 'TEAMUP_BINDING_KEY'),
      shared: { teamup: sharedEntry(shared) },
    });
    await host.chat(A);
    await host.child(C, A);
    const name = sharedName('teamup_register');
    for (const chat of [A, C]) {
      assert.deepEqual(host.ownTools(chat), {});
      assert.equal(value(await host.callNamed(chat, name)).chat, PINNED);
    }
    assert.equal(value(await host.callNamed(null, name)).chat, PINNED);
    assert.deepEqual(script.events('start'), []);
    const said = ownLines(host).filter((line) => /connection|TEAMUP_PROFILE/i.test(line) && !line.includes('perChat'));
    assert.equal(said.length, 1, host.logs.join('\n'));
    assert.equal((await wake(host, '/wake', { sessionId: A, text: 'for A' })).status, 200);
    assert.deepEqual(host.prompts.map(({ sessionId }) => sessionId), [A]);
  });
}

for (const missing of ['TEAMUP_SOCKET', 'TEAMUP_BINDING_KEY']) {
  test(`a row whose connection lacks ${missing}: nothing starts, the shared entry is refused, and the log names the missing half`, LONG, async (t) => {
    const script = scripted('half');
    const shared = scripted('half-shared');
    const host = await start(t, { plugin: without(perChatRow(script), missing), shared: { teamup: sharedEntry(shared) } });
    await host.chat(A);
    await host.child(C, A);
    for (const chat of [A, C, null]) refused(await host.callNamed(chat, sharedName('teamup_register')), NOT_CONNECTED);
    await delay(500);
    for (const chat of [A, C]) assert.deepEqual(host.ownTools(chat), {});
    assert.deepEqual([...script.events('start'), ...shared.events('call')], []);
    assert.equal(ownLines(host).filter((line) => line.includes(missing)).length, 1, host.logs.join('\n'));
    assert.ok(!host.logs.join('\n').includes(KEY));
    assert.equal((await wake(host, '/wake', { sessionId: A, text: 'for A' })).status, 200);
    assert.deepEqual(host.prompts.map(({ sessionId }) => sessionId), [A]);
  });
}

/** Run with a PATH that has nothing but, if wanted, a `teamup-mcp`, never the one of this computer. */
async function withPath(present, run) {
  const directory = mkdtempSync(join(root, 'path-'));
  const windows = process.platform === 'win32';
  // The row's `args` name the script, so Node.js itself can stand in under this name.
  if (present) (windows ? copyFileSync : symlinkSync)(process.execPath, join(directory, windows ? 'teamup-mcp.exe' : 'teamup-mcp'));
  const before = process.env.PATH;
  process.env.PATH = directory;
  try {
    await run();
  } finally {
    process.env.PATH = before;
  }
}

for (const old of [{}, { perChat: true }]) {
  const title = `a row without a command${old.perChat ? ', with an old perChat: true' : ''}`;
  test(`${title}: every chat has its own \`teamup-mcp\``, LONG, (t) => withPath(true, async () => {
    const script = scripted('default-command');
    const shared = scripted('default-command-shared');
    const { command: _command, ...row } = perChatRow(script, old);
    const host = await start(t, { plugin: row, shared: { company_chat: sharedEntry(shared) } });
    for (const chat of [A, B]) {
      await host.chat(chat);
      await host.ready(chat);
      assert.equal(value(await host.call(chat, 'teamup_register')).chat, chat);
      refused(await host.callNamed(chat, sharedName('teamup_register', 'company_chat')), OWN_TOOL(host.ownTools(chat).teamup_register));
    }
    assert.deepEqual(script.events('start').map(({ chat }) => chat), [A, B]);
    assert.deepEqual(shared.events('call'), []);
  }));

  test(`${title} on a computer without \`teamup-mcp\`: no tools, the reason in the log, and the shared entry is refused`, LONG, (t) => withPath(false, async () => {
    const script = scripted('no-command');
    const shared = scripted('no-command-shared');
    const { command: _command, ...row } = perChatRow(script, old);
    const host = await start(t, { plugin: row, shared: { teamup: sharedEntry(shared) } });
    const logged = host.logs.length;
    await host.chat(A);
    // Which program did not start, and that it failed rather than took too long.
    const reason = () => ownLines({ logs: host.logs.slice(logged) }).filter((line) => /teamup-mcp/.test(line) && /fail/i.test(line));
    await until(() => reason().length > 0, 'the failed launch of teamup-mcp in the log');
    await delay(300);
    assert.equal(reason().length, 1, host.logs.join('\n'));
    assert.doesNotMatch(reason()[0], /time.?out|time limit|too long/i);
    assert.deepEqual(host.ownTools(A), {});
    for (const chat of [A, null]) refused(await host.callNamed(chat, sharedName('teamup_register')), NOT_STARTED);
    assert.deepEqual([...script.events('start'), ...shared.events('call')], []);
  }));
}

for (const perChat of [undefined, true, false]) {
  test(`${perChat === undefined ? 'no perChat' : `an old perChat: ${perChat}`} in the row: every chat has its own process and no call reaches the pinned chat`, LONG, async (t) => {
    const script = scripted('no-switch');
    const shared = scripted('no-switch-shared');
    const host = await start(t, {
      plugin: perChatRow(script, perChat === undefined ? {} : { perChat }),
      shared: { teamup: sharedEntry(shared), company_chat: sharedEntry(shared) },
    });
    await Promise.all([host.chat(A), host.chat(B)]);
    await Promise.all([host.ready(A), host.ready(B)]);
    const answers = (await Promise.all([A, B].map((chat) => host.call(chat, 'teamup_register')))).map(value);
    assert.deepEqual(answers.map(({ chat }) => chat), [A, B]);
    assert.notEqual(answers[0].pid, answers[1].pid);
    // In a chat, the name of the entry `teamup` belongs to the chat's own tool.
    for (const chat of [A, B]) {
      assert.equal(value(await host.callNamed(chat, sharedName('teamup_register'))).chat, chat);
      refused(await host.callNamed(chat, sharedName('teamup_register', 'company_chat')), OWN_TOOL(host.ownTools(chat).teamup_register));
    }
    refused(await host.callNamed(null, sharedName('teamup_register')), NOT_STARTED);
    assert.deepEqual(shared.events('call'), []);
    const named = ownLines(host).filter((line) => line.includes('perChat'));
    assert.equal(named.length, perChat === undefined ? 0 : 1, host.logs.join('\n'));
  });
}

test('the chat that a shared entry pins is refused there like every other chat, also while its process starts and after it failed', LONG, async (t) => {
  const script = scripted('pinned-chat', { [A]: [{ listAfterMs: 2500 }], [B]: [{ listAfterMs: 2500 }, {}], [C]: [{ exit: 23 }] });
  const shared = scripted('pinned-chat-shared');
  const host = await start(t, { plugin: perChatRow(script), shared: { company_chat: sharedEntry(shared, A) } });
  const name = sharedName('teamup_register', 'company_chat');
  const opening = Promise.all([host.chat(A), host.chat(B)]);
  await until(() => script.events('start').length === 2 && [A, B].every((chat) => host.ctx.agents.get(chat)), 'both processes to be starting');
  for (const chat of [A, B]) refused(await host.callNamed(chat, name), WAIT);
  assert.deepEqual(script.events('listed'), [], 'both were still starting');
  await opening;
  for (const chat of [A, B]) {
    await host.ready(chat);
    refused(await host.callNamed(chat, name), OWN_TOOL(host.ownTools(chat).teamup_register));
    assert.equal(value(await host.call(chat, 'teamup_register')).chat, chat);
  }

  const logged = host.logs.length;
  await host.chat(C);
  await until(() => host.logs.length > logged, 'the reason of the failed start');
  assert.deepEqual(host.ownTools(C), {});
  refused(await host.callNamed(C, name), NOT_STARTED);
  assert.deepEqual(shared.events('call'), []);
});

test('a start that misses the start limit gives the chat no tools and leaves nothing running', LONG, async (t) => {
  const script = scripted('late', { [A]: [{ listAfterMs: 4000, child: true }] });
  const shared = scripted('late-shared');
  const host = await start(t, {
    plugin: perChatRow(script, { startLimitMs: 1500, maxFailedStarts: 1 }), shared: { teamup: sharedEntry(shared) },
  });
  await host.chat(A);
  const { child } = await until(() => script.events('child', A)[0], 'the process to start');
  const { pid, at } = script.events('start', A)[0];
  await gone(pid, 'the late process');
  await gone(child, 'what the late process had started');

  // Wait past the moment at which the list would have come.
  await delay(Math.max(0, at + 5000 - Date.now()));
  assert.deepEqual(host.ownTools(A), {});
  assert.equal(script.events('start').length, 1);
  assert.ok(host.logs.length > 0, 'the plugin wrote the reason to its log');
  refused(await host.callNamed(A, sharedName('teamup_register')), NOT_STARTED);
  assert.deepEqual(shared.events('call'), []);
});

test('the default start limit is ten seconds', LONG, async (t) => {
  const script = scripted('default-limit', { [A]: [{ listAfterMs: 6000 }], [B]: [{ listAfterMs: 14_000 }] });
  const host = await start(t, { plugin: perChatRow(script, { maxFailedStarts: 1 }) });
  await Promise.all([host.chat(A), host.chat(B)]);
  await host.ready(A);
  const { pid, at } = await until(() => script.events('start', B)[0], 'the slow process to start');
  await gone(pid, 'the late process');
  assert.ok(Date.now() - at >= 9000, 'the late process was not stopped before the limit');
  assert.deepEqual(script.events('listed', B), []);
  assert.deepEqual(host.ownTools(B), {});
});

test('a process that cannot start leaves the chat without TeamUp tools and says why in the log', LONG, async (t) => {
  const script = scripted('broken', { '*': Array(9).fill({ exit: 23 }) });
  const host = await start(t, { plugin: perChatRow(script) });
  await host.chat(A);
  await until(() => script.events('start', A)[0], 'the start');
  await until(() => host.logs.length > 0, 'the reason in the log');
  assert.deepEqual(host.ownTools(A), {});
  assert.deepEqual(host.visible(A), []);
  assert.ok(script.events('start', A).length <= 3, 'no start loop');
  assert.equal(value({ isError: false, text: JSON.stringify(await host.callNamed(A, 'other_tool')) }).text, 'other tool answered');
  assert.ok(!host.logs.join('\n').includes(KEY));
});

test('after a crash the tools stay and the next call starts one new process for the same chat', LONG, async (t) => {
  const script = scripted('crash');
  const host = await start(t, { plugin: perChatRow(script) });
  await host.chat(A);
  const tools = await host.ready(A);
  const first = value(await host.call(A, 'teamup_binding_status'));
  await crash(script, A);
  assert.deepEqual(host.ownTools(A), tools);
  assert.equal(script.events('start').length, 1, 'the next call starts the process, not the crash');

  const second = value(await host.call(A, 'teamup_binding_status'));
  assert.equal(second.chat, A);
  assert.notEqual(second.pid, first.pid);
  assert.equal(script.events('start').length, 2);
});

test('a call that was running when the process ended has an unknown result and is never repeated', LONG, async (t) => {
  const script = scripted('mid-call');
  const host = await start(t, { plugin: perChatRow(script) });
  await host.chat(A);
  await host.ready(A);
  const cut = await host.call(A, 'teamup_register', { tag: 'cut', exit: true });
  assert.equal(cut.isError, true);
  assert.match(cut.text, UNKNOWN_RESULT);
  assert.match(cut.text, /check/i);
  assert.doesNotMatch(cut.text, NOT_SENT);

  assert.equal(value(await host.call(A, 'teamup_register', { tag: 'next' })).start, 1);
  assert.deepEqual(script.events('call').map(({ tag, start: process }) => [tag, process]), [['cut', 0], ['next', 1]]);
});

test('two calls at once after a crash share one new process', LONG, async (t) => {
  const script = scripted('two-calls', { [A]: [{}, { listAfterMs: 1000 }] });
  const host = await start(t, { plugin: perChatRow(script) });
  await host.chat(A);
  await host.ready(A);
  await crash(script, A);
  const answers = (await Promise.all([
    host.call(A, 'teamup_register', { tag: 'one' }), host.call(A, 'teamup_list_rooms', { tag: 'two' }),
  ])).map(value);
  assert.deepEqual(answers.map(({ tag, chat, start: process }) => [tag, chat, process]), [['one', A, 1], ['two', A, 1]]);
  assert.equal(script.events('start').length, 2);
});

test('two calls at once after a crash both say they were not sent when the new process fails', LONG, async (t) => {
  const script = scripted('two-failures', { [A]: [{}, { listAfterMs: 6000 }] });
  const host = await start(t, { plugin: perChatRow(script, { startLimitMs: 2000 }) });
  await host.chat(A);
  await host.ready(A);
  await crash(script, A);
  const failures = await Promise.all([
    host.call(A, 'teamup_register', { tag: 'one' }), host.call(A, 'teamup_list_rooms', { tag: 'two' }),
  ]);
  for (const { isError, text } of failures) {
    assert.equal(isError, true);
    assert.match(text, NOT_SENT);
    assert.doesNotMatch(text, UNKNOWN_RESULT);
  }
  assert.equal(script.events('start').length, 2, 'both calls waited for the same start');
  assert.deepEqual(script.events('call'), []);
});

test('after the allowed failed starts in a row the plugin stops until the chat is reopened', LONG, async (t) => {
  // The last failure is a late list, so a late list counts and is the reason to name.
  const script = scripted('give-up', { [A]: [{}, { exit: 23 }, { listAfterMs: 5000 }] });
  const host = await start(t, { plugin: perChatRow(script, { startLimitMs: 1500, maxFailedStarts: 2 }) });
  await host.chat(A);
  await host.ready(A);
  await crash(script, A);
  for (const starts of [2, 3]) {
    const failure = await host.call(A, 'teamup_register', { tag: 'try' });
    assert.equal(failure.isError, true);
    assert.match(failure.text, NOT_SENT);
    assert.equal(script.events('start').length, starts);
  }

  const stopped = await host.call(A, 'teamup_register', { tag: 'try' });
  assert.equal(stopped.isError, true);
  assert.match(stopped.text, /reopen|open(?:ed)? (?:it |the chat |this chat )?again/i);
  assert.match(stopped.text, /limit|late|in time|within|time[d ]?-?out|\b1500\b|\b1\.5\b/i, 'names the last reason');
  assert.equal(script.events('start').length, 3, 'no further start');

  await host.close(A);
  await host.reopen(A);
  await host.ready(A);
  assert.equal(value(await host.call(A, 'teamup_register', { tag: 'again' })).chat, A);
  assert.deepEqual(script.events('call').map(({ tag }) => tag), ['again']);
});

test('three failed starts in a row are the default', LONG, async (t) => {
  const script = scripted('default-failures', { [A]: [{}, ...Array(9).fill({ exit: 23 })] });
  const host = await start(t, { plugin: perChatRow(script) });
  await host.chat(A);
  await host.ready(A);
  await crash(script, A);
  for (let attempt = 0; attempt < 5; attempt += 1) {
    assert.equal((await host.call(A, 'teamup_register')).isError, true);
  }
  assert.equal(script.events('start').length, 1 + 3);
});

test('a successful start resets the count of failed starts', LONG, async (t) => {
  const script = scripted('reset', { [A]: [{}, { exit: 23 }, {}, { exit: 23 }, {}] });
  const host = await start(t, { plugin: perChatRow(script, { maxFailedStarts: 2 }) });
  await host.chat(A);
  await host.ready(A);
  for (const good of [2, 4]) {
    await crash(script, A);
    assert.match((await host.call(A, 'teamup_register')).text, NOT_SENT);
    assert.equal(value(await host.call(A, 'teamup_register')).start, good);
  }
});

test('a call without an answer is cut at the call limit and its late answer reaches nobody', LONG, async (t) => {
  const script = scripted('call-limit');
  const host = await start(t, { plugin: perChatRow(script, { callLimitMs: 3000 }) });
  await host.chat(A);
  await host.ready(A);
  const cut = await host.call(A, 'teamup_register', { tag: 'late', after: 4000 });
  assert.equal(cut.isError, true);
  assert.match(cut.text, UNKNOWN_RESULT);
  assert.match(cut.text, /check/i);
  // This call is still running when the late answer arrives.
  const next = value(await host.call(A, 'teamup_list_rooms', { tag: 'next', after: 2000 }));
  assert.equal(next.tag, 'next');
  assert.deepEqual(script.events('call').map(({ tag }) => tag), ['late', 'next'], 'the cut call was not repeated');
});

test('the time a call waits for a new process counts toward its call limit', LONG, async (t) => {
  const script = scripted('waiting', { [A]: [{}, { listAfterMs: 8000 }] });
  const host = await start(t, { plugin: perChatRow(script, { startLimitMs: 20_000, callLimitMs: 1500 }) });
  await host.chat(A);
  await host.ready(A);
  await crash(script, A);
  const waited = await host.call(A, 'teamup_register', { tag: 'waited' });
  assert.equal(waited.isError, true);
  assert.equal(script.events('listed').length, 1, 'the call ended before the new process was ready');
});

test('a cancelled call is cancelled in the process, which goes on serving the chat', LONG, async (t) => {
  const script = scripted('cancel');
  const host = await start(t, { plugin: perChatRow(script) });
  await host.chat(A);
  await host.ready(A);
  const abort = new AbortController();
  const pending = host.call(A, 'teamup_register', { tag: 'cancelled', never: true }, abort.signal);
  await until(() => script.events('call')[0], 'the call to arrive');
  abort.abort(new Error('the user pressed stop'));
  assert.equal((await pending).isError, true);
  const [{ tag }] = await until(() => script.events('cancelled').length && script.events('cancelled'), 'the cancellation');
  assert.equal(tag, 'cancelled');
  assert.equal(value(await host.call(A, 'teamup_register', { tag: 'next' })).start, 0);
});

test('closing a chat stops its process and everything it started, and no other chat', LONG, async (t) => {
  // This process ignores both a polite request to end and its closed connection.
  const script = scripted('close', { [A]: [{ child: true, stubborn: true }] });
  const host = await start(t, { plugin: perChatRow(script) });
  for (const chat of [A, B]) {
    await host.chat(chat);
    await host.ready(chat);
  }
  const [{ pid }] = script.events('start', A);
  const [{ child }] = script.events('child', A);
  const other = value(await host.call(B, 'teamup_binding_status')).pid;
  await host.close(A);
  await gone(pid, "the closed chat's process");
  await gone(child, 'what it had started');
  assert.equal(value(await host.call(B, 'teamup_binding_status')).pid, other);

  await host.reopen(A);
  await host.ready(A);
  const reopened = value(await host.call(A, 'teamup_binding_status'));
  assert.equal(reopened.chat, A);
  assert.notEqual(reopened.pid, pid, 'a reopened chat gets a process of its own');
});

test('closing a chat while its process is starting leaves nothing running', LONG, async (t) => {
  const script = scripted('close-early', { [A]: [{ listAfterMs: 3000, child: true }] });
  const host = await start(t, { plugin: perChatRow(script) });
  await host.chat(A);
  const { pid, child } = await until(() => script.events('child', A)[0], 'the process to start');
  await host.close(A);
  await gone(pid, 'the process');
  await gone(child, 'what it had started');
  assert.equal(script.events('start').length, 1);
});

test('when DSH ends, every process and everything it started ends', LONG, async (t) => {
  const script = scripted('dsh-ends', { '*': [{ child: true }] });
  const host = await start(t, { plugin: perChatRow(script) });
  for (const chat of [A, B]) {
    await host.chat(chat);
    await host.ready(chat);
  }
  await host.stop();
  const pids = [...script.events('start').map(({ pid }) => pid), ...script.events('child').map(({ child }) => child)];
  assert.equal(pids.length, 4);
  for (const pid of pids) await gone(pid, 'a process');
});

/**
 * Run with the plugin on Windows, as far as it can tell: on this platform's processes, with a
 * scripted `taskkill` that behaves as `plan` says and records what it did beside the chats' events.
 */
async function onWindows({ directory }, plan, run) {
  const bin = mkdtempSync(join(root, 'taskkill-'));
  (process.platform === 'win32' ? copyFileSync : symlinkSync)(process.execPath, join(bin, 'taskkill.exe'));
  writeFileSync(join(directory, 'taskkill.json'), JSON.stringify(plan));
  const { PATH, NODE_OPTIONS } = process.env;
  const platform = Object.getOwnPropertyDescriptor(process, 'platform');
  Object.assign(process.env, {
    PATH: `${bin}${delimiter}${PATH}`,
    NODE_OPTIONS: `--require "${TASKKILL.replaceAll('\\', '/')}"`,
    TEAMUP_TEST_TASKKILL: directory,
  });
  Object.defineProperty(process, 'platform', { ...platform, value: 'win32' });
  try {
    await run();
  } finally {
    Object.defineProperty(process, 'platform', platform);
    process.env.PATH = PATH;
    delete process.env.TEAMUP_TEST_TASKKILL;
    if (NODE_OPTIONS === undefined) delete process.env.NODE_OPTIONS;
    else process.env.NODE_OPTIONS = NODE_OPTIONS;
  }
}

/** The longest time that this process, which is DSH here, could do nothing else. */
function longestPause() {
  let last = performance.now();
  let longest = 0;
  const look = () => {
    longest = Math.max(longest, performance.now() - last);
    last = performance.now();
  };
  const timer = setInterval(look, 10);
  return () => {
    clearInterval(timer);
    look();
    return longest;
  };
}

/** Chats that are open with a process that has started another and that only a kill can end. */
async function stubborn(t, script, ...chats) {
  const host = await start(t, { plugin: perChatRow(script) });
  await Promise.all(chats.map((chat) => host.chat(chat)));
  await Promise.all(chats.map((chat) => host.ready(chat)));
  return host;
}

const STUBBORN = [{ child: true, stubborn: true }];
const startedIn = (script, chat) => [script.events('start', chat)[0].pid, script.events('child', chat)[0].child];

test('Windows: closing chats at once clean up at the same time, while another chat answers', LONG, async (t) => {
  const script = scripted('windows-close', { [A]: STUBBORN, [B]: STUBBORN });
  await onWindows(script, { delayMs: 1500 }, async () => {
    const host = await stubborn(t, script, A, B, C);
    const agent = host.ctx.agents.get(A);
    const { teamup_register: name } = host.ownTools(A);
    const paused = longestPause();
    const closing = Promise.all([host.close(A), host.close(B)]);
    await until(() => script.events('taskkill').length, 'the first cleanup');
    const late = host.ctx.tools.execute({
      calls: [{ type: 'tool-call', id: 'late', name, arguments: '{}' }], agent, signal: new AbortController().signal,
    });
    assert.equal(value(await host.call(C, 'teamup_register', { tag: 'meanwhile' })).chat, C);
    assert.equal((await late.catch(() => ({ results: [{ result: { isError: true } }] }))).results[0].result.isError, true);
    await closing;
    const pids = [A, B].flatMap((chat) => startedIn(script, chat));
    for (const pid of pids) await gone(pid, 'a process of a closed chat');
    const pause = paused();

    const [begun, ended] = [script.events('taskkill'), script.events('taskkilled')];
    const launchers = [A, B].map((chat) => startedIn(script, chat)[0]).sort();
    assert.deepEqual(begun.map(({ pid }) => pid).sort(), launchers, 'one taskkill for each launcher');
    assert.deepEqual(ended.map(({ pid }) => pid).sort(), launchers);
    for (const { options } of begun) assert.deepEqual(options, ['PID', 'T', 'F']);
    for (const row of [...begun, ...ended]) assert.ok(row.alive, 'taskkill finds the tree through a living launcher');
    const firstEnd = Math.min(...ended.map(({ at }) => at));
    assert.ok(Math.max(...begun.map(({ at }) => at)) < firstEnd, 'both cleanups run at the same time');
    assert.ok(script.events('answered', C)[0].at < firstEnd, 'the other chat did not wait for them');
    assert.ok(pause < 1000, `DSH could do nothing for ${Math.round(pause)} ms`);
    assert.deepEqual(script.events('call', A), [], 'a closed chat makes no more calls');
  });
});

for (const [what, plan, limitMs] of [
  ['does not end within two seconds', { delayMs: 60_000 }, 8_000],
  ['fails', { exit: 1 }, 8_000],
]) {
  test(`Windows: when taskkill ${what}, the plugin stops the launcher itself and says once that the cleanup failed`, LONG, async (t) => {
    const script = scripted('windows-failed', { [A]: STUBBORN });
    await onWindows(script, plan, async () => {
      const host = await stubborn(t, script, A);
      const [pid] = startedIn(script, A);
      const logged = host.logs.length;
      void host.close(A);
      const [{ own, at }] = await until(() => script.events('taskkill').length && script.events('taskkill'), 'taskkill');
      if (plan.delayMs) {
        await delay(Math.max(0, at + 1000 - Date.now()));
        assert.ok(alive(pid), 'the launcher stays until taskkill had its time');
      }
      await until(() => !alive(pid), 'the launcher to end', limitMs);
      await gone(own, 'taskkill');
      await delay(300);
      assert.equal(script.events('taskkill').length, 1);
      const said = ownLines({ logs: host.logs.slice(logged) });
      assert.equal(said.length, 1, host.logs.join('\n'));
      for (const secret of [KEY, script.directory, STAND_IN, 'taskkill.exe /PID', String(pid)]) {
        assert.ok(!said[0].includes(secret), said[0]);
      }
    });
  });
}

for (const [what, plan, begin] of [
  ['while its process starts', { [A]: [{ child: true, stubborn: true, listAfterMs: 4000 }] }, async (host, script) => {
    await host.chat(A);
    await until(() => script.events('child', A)[0], 'the process to start');
  }],
  ['right after its connection broke', { [A]: STUBBORN }, async (host, script) => {
    await host.chat(A);
    await host.ready(A);
    const broken = host.call(A, 'teamup_register', { hangup: true });
    await until(() => script.events('hangup')[0], 'the stand-in to break its connection');
    await until(() => script.events('taskkill')[0], 'the cleanup after the broken connection');
    assert.equal((await broken).isError, true);
  }],
]) {
  test(`Windows: a chat that closes ${what} is cleaned up once, and DSH waits for that when it ends`, LONG, async (t) => {
    const script = scripted('windows-once', plan);
    await onWindows(script, { delayMs: 1000 }, async () => {
      const host = await start(t, { plugin: perChatRow(script) });
      await begin(host, script);
      const pids = startedIn(script, A);
      void host.close(A);
      // From here on, nothing but its cleanup is left of the chat.
      await until(() => script.events('taskkill').length, 'the cleanup');
      await host.stop();
      assert.equal(script.events('taskkilled').length, 1, 'DSH ended before the cleanup');
      assert.equal(script.events('taskkill').length, 1);
      assert.equal(script.events('taskkill')[0].pid, pids[0]);
      for (const pid of pids) await gone(pid, 'a process of the closed chat');
    });
  });
}

test('Windows: when DSH ends, it waits for the cleanup of the open chats and of one already closing', LONG, async (t) => {
  const script = scripted('windows-ends', { '*': STUBBORN });
  await onWindows(script, { delayMs: 1500 }, async () => {
    const host = await stubborn(t, script, A, B, C);
    void host.close(A);
    await until(() => script.events('taskkill').length === 1, 'the cleanup of the closed chat');
    await host.stop();
    const [begun, ended] = [script.events('taskkill'), script.events('taskkilled')];
    assert.deepEqual([begun.length, ended.length], [3, 3], 'DSH ended before a cleanup');
    assert.ok(Math.max(...begun.map(({ at }) => at)) < Math.min(...ended.map(({ at }) => at)), 'all at the same time');
    for (const pid of [A, B, C].flatMap((chat) => startedIn(script, chat))) await gone(pid, 'a process');
  });
});

test('Windows: closing a chat whose launcher ended earlier runs no taskkill, because its number may belong to another process', LONG, async (t) => {
  const script = scripted('windows-exited');
  await onWindows(script, {}, async () => {
    const host = await start(t, { plugin: perChatRow(script) });
    await host.chat(A);
    await host.ready(A);
    await crash(script, A);
    // The end of its output can be seen before its exit, so the crash itself may have run one.
    await delay(500);
    const earlier = script.events('taskkill').length;
    assert.ok(earlier <= 1);
    await host.close(A);
    await host.stop();
    assert.equal(script.events('taskkill').length, earlier);
  });
});

test('with the route on, no call reaches a shared entry, whatever its name', LONG, async (t) => {
  const script = scripted('refuse', { [A]: [{ listAfterMs: 2500 }] });
  const pinned = scripted('refuse-pinned');
  const plain = scripted('refuse-plain');
  const host = await start(t, {
    plugin: perChatRow(script), shared: { teamup: sharedEntry(pinned), company_chat: sharedEntry(plain, null) },
  });
  // The chat has no teamup_send_message of its own, so nothing may send it to one.
  const calls = async (chat, next, other = next) => {
    refused(await host.callNamed(chat, sharedName('teamup_register', 'company_chat'), { tag: 'shared' }), next);
    refused(await host.callNamed(chat, sharedName('teamup_send_message', 'company_chat'), { tag: 'shared' }), other);
  };
  const opening = host.chat(A);
  await until(() => script.events('start', A)[0] && host.ctx.agents.get(A), 'the process to be starting');
  assert.deepEqual(script.events('listed', A), []);
  refused(await host.callNamed(A, sharedName('teamup_register'), { tag: 'shared' }), WAIT);
  await calls(A, WAIT);
  await opening;
  await host.ready(A);
  await calls(A, OWN_TOOL(host.ownTools(A).teamup_register), OWN_TOOLS());
  await calls(null, NOT_STARTED);
  refused(await host.callNamed(null, sharedName('teamup_register'), { tag: 'shared' }), NOT_STARTED);

  assert.equal(value(await host.call(A, 'teamup_register')).chat, A, "the chat's own entry still answers");
  assert.deepEqual(await host.callNamed(A, 'other_tool'), { isError: false, text: 'other tool answered' });
  assert.deepEqual([...pinned.events('call'), ...plain.events('call')], [], 'TeamUp received nothing');
});

/** The name of the tool that an answer sends the chat to. */
const sentTo = ({ text }) => /^Next step: use the TeamUp tool (\S+) instead\.$/.exec(text.split('\n').at(-1))?.[1];

for (const serverName of [undefined, 'my-teamup']) {
  test(`D4: a ready chat that calls a leftover entry hears the full name of its own tool${serverName ? ', also with a name of its own in the row' : ''}, which then works`, LONG, async (t) => {
    const script = scripted('answer-own');
    const shared = scripted('answer-own-shared');
    const host = await start(t, {
      plugin: perChatRow(script, serverName ? { serverName } : {}), shared: { company_chat: sharedEntry(shared) },
    });
    for (const chat of [A, B]) {
      await host.chat(chat);
      await host.ready(chat);
      for (const tool of ['teamup_register', 'teamup_list_rooms']) {
        const answer = await host.callNamed(chat, sharedName(tool, 'company_chat'));
        refused(answer, OWN_TOOL(sharedName(tool, serverName)));
        const own = value(await host.callNamed(chat, sentTo(answer)));
        assert.deepEqual([own.chat, own.tool], [chat, tool]);
      }
      refused(await host.callNamed(chat, sharedName('teamup_send_message', 'company_chat')), OWN_TOOLS(serverName));
      assert.ok(Object.values(host.ownTools(chat)).every((name) => name.startsWith(sharedName('teamup_', serverName))));
    }
    // After a crash the chat still has its tools, and the one it is sent to starts a new process.
    await crash(script, A);
    const answer = await host.callNamed(A, sharedName('teamup_register', 'company_chat'));
    refused(answer, OWN_TOOL(sharedName('teamup_register', serverName)));
    assert.equal(value(await host.callNamed(A, sentTo(answer))).chat, A);
    assert.deepEqual(shared.events('call'), []);
  });
}

for (const entry of ['teamup', 'company_chat']) {
  test(`D5: while its process is starting, a chat that calls the leftover entry ${entry} waits, and the repeat works`, LONG, async (t) => {
    const script = scripted('answer-wait', { [A]: [{ listAfterMs: 2500 }] });
    const shared = scripted('answer-wait-shared');
    const host = await start(t, { plugin: perChatRow(script), shared: { [entry]: sharedEntry(shared) } });
    const opening = host.chat(A);
    await until(() => script.events('start', A)[0] && host.ctx.agents.get(A), 'the process to be starting');
    const name = sharedName('teamup_register', entry);
    refused(await host.callNamed(A, name), WAIT);
    assert.deepEqual(script.events('listed'), [], 'it was still starting');
    await opening;
    await host.ready(A);
    let repeat = await host.callNamed(A, name);
    if (entry !== 'teamup') {
      // The same call can't reach the chat's own tool under this name, so it says which one does.
      refused(repeat, OWN_TOOL(sharedName('teamup_register')));
      repeat = await host.callNamed(A, sentTo(repeat));
    }
    assert.equal(value(repeat).chat, A);
    assert.deepEqual(shared.events('call'), []);
  });
}

test('a chat whose process failed to start hears that, and no longer once it is open again', LONG, async (t) => {
  const script = scripted('answer-failed', { [A]: [{ exit: 23 }, { listAfterMs: 2500 }] });
  const shared = scripted('answer-failed-shared');
  const host = await start(t, { plugin: perChatRow(script), shared: { company_chat: sharedEntry(shared) } });
  const name = sharedName('teamup_register', 'company_chat');
  for (const chat of [A, B]) await host.chat(chat);
  await host.ready(B);
  await settledLog(host, /chat tools unavailable|failed while/i, 'the reason of the failed start');
  refused(await host.callNamed(A, name), NOT_STARTED);
  refused(await host.callNamed(B, name), OWN_TOOL(sharedName('teamup_register')));

  await host.close(A);
  const opening = host.reopen(A);
  await until(() => script.events('start', A).length === 2 && host.ctx.agents.get(A), 'the second process to be starting');
  refused(await host.callNamed(A, name), WAIT);
  await opening;
  await host.ready(A);
  refused(await host.callNamed(A, name), OWN_TOOL(sharedName('teamup_register')));
  assert.deepEqual(shared.events('call'), []);
});

test('only a start that is under way tells a chat to wait', LONG, async (t) => {
  const script = scripted('answer-no-start', { [A]: [{ listAfterMs: 2500 }] });
  const shared = scripted('answer-no-start-shared');
  const host = await start(t, { plugin: perChatRow(script), shared: { company_chat: sharedEntry(shared) } });
  const name = sharedName('teamup_register', 'company_chat');
  // The plugin starts no process for a chat ID that TeamUp can't take.
  const odd = 'session with spaces';
  await host.chat(odd);
  const opening = host.chat(A);
  await until(() => script.events('start', A)[0] && host.ctx.agents.get(A), 'the process to be starting');
  refused(await host.callNamed(A, name), WAIT);
  for (const chat of [odd, null]) refused(await host.callNamed(chat, name), NOT_STARTED);
  await opening;
  await host.ready(A);
  for (const chat of [odd, null]) refused(await host.callNamed(chat, name), NOT_STARTED);
  assert.deepEqual(script.events('start').map(({ chat }) => chat), [A]);
  assert.deepEqual(shared.events('call'), []);
});

test('a child agent with tools of its own hears the same answers as a chat', LONG, async (t) => {
  const script = scripted('answer-child', { [C]: [{ listAfterMs: 2500 }], [B]: [{ exit: 23 }] });
  const shared = scripted('answer-child-shared');
  const host = await start(t, {
    plugin: perChatRow(script, { childAgentTools: true }), shared: { company_chat: sharedEntry(shared) },
  });
  const name = sharedName('teamup_register', 'company_chat');
  await host.chat(A);
  await host.ready(A);
  const opening = host.child(C, A);
  await until(() => script.events('start', C)[0] && host.ctx.agents.get(C), 'the process to be starting');
  refused(await host.callNamed(C, name), WAIT);
  await opening;
  await host.ready(C);
  refused(await host.callNamed(C, name), OWN_TOOL(sharedName('teamup_register')));
  const logged = host.logs.length;
  await host.child(B, A);
  await until(() => host.logs.length > logged, 'the reason of the failed start');
  refused(await host.callNamed(B, name), NOT_STARTED);
  assert.deepEqual(shared.events('call'), []);
});

/** Run with a DSH_HOME that has this connection file: its text, its data, or what makes it. */
async function withConnectionFile(content, run) {
  const directory = mkdtempSync(join(root, 'dsh-home-'));
  const file = join(directory, 'teamup-connection.json');
  const connection = { socket_path: join(directory, 'zq7.sock'), binding_key: FILE_KEY };
  const made = typeof content === 'function' ? content(connection, file) : content;
  if (made !== undefined) writeFileSync(file, typeof made === 'string' ? made : JSON.stringify(made), { mode: 0o600 });
  const before = process.env.DSH_HOME;
  process.env.DSH_HOME = directory;
  try {
    await run(connection, directory);
  } finally {
    process.env.DSH_HOME = before;
  }
}

/** Which Client the processes were told to reach, in whichever of its two forms. */
function reached(script) {
  return script.events('start').map(({ chat, environment }) => {
    const { TEAMUP_PROFILE: path } = environment;
    const profile = path && JSON.parse(readFileSync(path, 'utf8'));
    return [chat, environment.TEAMUP_SOCKET ?? profile?.socket_path, environment.TEAMUP_BINDING_KEY ?? profile?.binding_key];
  });
}

/** No part of a connection is in the log, not even the piece that a JSON error quotes. */
function silent(host, directory) {
  const log = host.logs.join('\n');
  for (const secret of ['zq7', KEY, directory]) assert.ok(!log.includes(secret), log);
}

test('a row that names no connection takes the one in teamup-connection.json', LONG, (t) => withConnectionFile((connection) => connection, async (connection, directory) => {
  const script = scripted('file');
  const shared = scripted('file-shared');
  const host = await start(t, { plugin: wakeRow(script), shared: { company_chat: sharedEntry(shared) } });
  for (const chat of [A, B]) {
    await host.chat(chat);
    await host.ready(chat);
    assert.equal(value(await host.call(chat, 'teamup_register')).chat, chat);
    refused(await host.callNamed(chat, sharedName('teamup_register', 'company_chat')), OWN_TOOL(sharedName('teamup_register')));
  }
  await host.child(C, A);
  refused(await host.callNamed(C, sharedName('teamup_register', 'company_chat')), CHILD);
  refused(await host.callNamed(null, sharedName('teamup_register', 'company_chat')), NOT_STARTED);
  assert.deepEqual(reached(script), [A, B].map((chat) => [chat, connection.socket_path, connection.binding_key]));
  assert.deepEqual(shared.events('call'), []);
  assert.deepEqual(ownLines(host).filter((line) => /no connection|no chat process/i.test(line)), []);
  silent(host, directory);
  // As with a connection in the row, a wake is for open chats only.
  assert.equal((await wake(host, '/wake', { sessionId: A, text: 'for A' })).status, 200);
  assert.equal((await wake(host, '/wake', { sessionId: PINNED, text: 'for nobody' })).status, 404);
}));

test('without DSH_HOME the connection file is in .dsh of the home directory', LONG, (t) => withConnectionFile(undefined, async (_, directory) => {
  const names = ['HOME', 'USERPROFILE', 'DSH_HOME'];
  const before = names.map((name) => process.env[name]);
  const connection = { socket_path: join(directory, 'zq7.sock'), binding_key: FILE_KEY };
  mkdirSync(join(directory, '.dsh'));
  writeFileSync(join(directory, '.dsh', 'teamup-connection.json'), JSON.stringify(connection), { mode: 0o600 });
  process.env.HOME = directory;
  process.env.USERPROFILE = directory;
  delete process.env.DSH_HOME;
  try {
    const script = scripted('file-home');
    const host = await start(t, { plugin: wakeRow(script) });
    await host.chat(A);
    await host.ready(A);
    assert.deepEqual(reached(script), [[A, connection.socket_path, connection.binding_key]]);
  } finally {
    names.forEach((name, at) => {
      if (before[at] === undefined) delete process.env[name];
      else process.env[name] = before[at];
    });
  }
}));

/** A row that names a command and no connection. */
const wakeRow = (script) => without(perChatRow(script), 'TEAMUP_SOCKET', 'TEAMUP_BINDING_KEY');

for (const form of ['a socket and a key', 'a private profile']) {
  for (const damaged of [false, true]) {
    test(`D9: the connection in the row, ${form}, wins over ${damaged ? 'a damaged' : 'the'} connection file`, LONG, (t) => withConnectionFile((connection) => (damaged ? FILE_KEY : connection), async (connection, directory) => {
      const script = scripted('row-wins');
      const row = perChatRow(script);
      if (form === 'a private profile') {
        const path = join(script.directory, 'profile.json');
        writeFileSync(path, JSON.stringify({ socket_path: row.TEAMUP_SOCKET, binding_key: KEY }), { mode: 0o600 });
        without(row, 'TEAMUP_SOCKET', 'TEAMUP_BINDING_KEY');
        row.TEAMUP_PROFILE = row.env.TEAMUP_PROFILE = path;
      }
      const host = await start(t, { plugin: row });
      await host.chat(A);
      await host.ready(A);
      assert.equal(value(await host.call(A, 'teamup_register')).chat, A);
      assert.deepEqual(reached(script), [[A, join(script.directory, 'client.sock'), KEY]]);
      silent(host, directory);
      await host.stop();
      if (damaged) return;

      // The same file is the one that counts as soon as the row names nothing.
      const bare = scripted('row-gone');
      const next = await start(t, { plugin: wakeRow(bare) });
      await next.chat(A);
      await next.ready(A);
      assert.deepEqual(reached(bare), [[A, connection.socket_path, connection.binding_key]]);
    }));
  }
}

for (const missing of ['TEAMUP_SOCKET', 'TEAMUP_BINDING_KEY']) {
  test(`a row that lacks ${missing} uses the connection file, both of its values, and the log says so once`, LONG, (t) => withConnectionFile((connection) => connection, async (connection, directory) => {
    const script = scripted('half-file');
    const shared = scripted('half-file-shared');
    const host = await start(t, { plugin: without(perChatRow(script), missing), shared: { company_chat: sharedEntry(shared) } });
    for (const chat of [A, B]) {
      await host.chat(chat);
      await host.ready(chat);
      assert.equal(value(await host.call(chat, 'teamup_register')).chat, chat);
      refused(await host.callNamed(chat, sharedName('teamup_register', 'company_chat')), OWN_TOOL(sharedName('teamup_register')));
    }
    assert.deepEqual(reached(script), [A, B].map((chat) => [chat, connection.socket_path, connection.binding_key]));
    assert.deepEqual(shared.events('call'), []);
    const log = ownLines(host);
    assert.equal(log.filter((line) => line.includes(missing)).length, 1, host.logs.join('\n'));
    assert.equal(log.filter((line) => line.includes('teamup-connection.json')).length, 1, host.logs.join('\n'));
    assert.deepEqual(log.filter((line) => /no chat process/i.test(line)), []);
    silent(host, directory);
  }));
}

const DAMAGED = [
  ['is a directory', (_, file) => mkdirSync(file)],
  ['is empty', () => ''],
  ['is not JSON', () => FILE_KEY],
  ['ends in the middle', (connection) => JSON.stringify(connection).slice(0, -6)],
  ['holds null', () => 'null'],
  ['holds a list', (connection) => [connection]],
  ['lacks socket_path', ({ binding_key }) => ({ binding_key })],
  ['lacks binding_key', ({ socket_path }) => ({ socket_path })],
  ['has a blank binding_key', (connection) => ({ ...connection, binding_key: ' ' })],
  ['has a socket_path that is not text', (connection) => ({ ...connection, socket_path: 7 })],
];
// Neither Windows nor an administrator is kept out by the mode of a file.
if (process.platform !== 'win32' && process.getuid() !== 0) {
  DAMAGED.push(['may not be read', (connection, file) => {
    writeFileSync(file, JSON.stringify(connection));
    chmodSync(file, 0);
  }]);
}
for (const [what, content] of DAMAGED) {
  for (const missing of [undefined, 'TEAMUP_SOCKET', 'TEAMUP_BINDING_KEY']) {
    // Half a row reaches the same code, so two kinds of damage are enough there.
    if (missing && !['is a directory', 'is not JSON'].includes(what)) continue;
    const title = `a connection file that ${what} is not a missing one${missing ? `, beside a row that lacks ${missing}` : ''}`;
    test(`${title}: the log says so once, no chat starts, and the shared entry is refused`, LONG, (t) => withConnectionFile((connection, file) => content(connection, file), async (_, directory) => {
      const script = scripted('bad-file');
      const shared = scripted('bad-file-shared');
      const row = missing ? without(perChatRow(script), missing) : wakeRow(script);
      const host = await start(t, { plugin: row, shared: { teamup: sharedEntry(shared) } });
      await host.chat(A);
      await host.child(C, A);
      for (const chat of [A, C, null]) refused(await host.callNamed(chat, sharedName('teamup_register')), NOT_CONNECTED);
      await delay(300);
      for (const chat of [A, C]) assert.deepEqual(host.ownTools(chat), {});
      assert.deepEqual([...script.events('start'), ...shared.events('call')], []);
      const log = ownLines(host);
      assert.equal(log.filter((line) => line.includes('teamup-connection.json')).length, 1, host.logs.join('\n'));
      if (missing) assert.equal(log.filter((line) => line.includes(missing)).length, 1, host.logs.join('\n'));
      silent(host, directory);
      assert.equal((await wake(host, '/wake', { sessionId: A, text: 'for A' })).status, 200, 'wakes go on');
    }));
  }
}

for (const kind of ['child agent', 'fork', 'side conversation']) {
  const open = (host, id, parent) => (kind === 'child agent'
    ? host.child(id, parent) : host.fork(id, parent, { side: kind === 'side conversation' }));

  for (const childAgentTools of [false, true]) {
    test(`${kind}, a row only for wakes, childAgentTools ${childAgentTools ? 'on' : 'off'}: uses the shared entry as before`, LONG, async (t) => {
      const script = scripted('child-off');
      const shared = scripted('child-off-shared');
      const host = await start(t, {
        plugin: wakeOnly(perChatRow(script, { childAgentTools })), shared: { teamup: sharedEntry(shared) },
      });
      await host.chat(A);
      await open(host, C, A);
      assert.equal(value(await host.callNamed(C, sharedName('teamup_register'))).chat, PINNED);
      assert.deepEqual(script.events('start'), []);
    });
  }

  test(`${kind}, childAgentTools off: no TeamUp tools and no shared entry`, LONG, async (t) => {
    const script = scripted('child-none');
    const shared = scripted('child-none-shared');
    const host = await start(t, { plugin: perChatRow(script), shared: { teamup: sharedEntry(shared) } });
    await host.chat(A);
    await host.ready(A);
    await open(host, C, A);
    // Give a wrong start the time that the parent's start took, and more.
    await delay(1500);
    assert.deepEqual(host.ownTools(C), {});
    refused(await host.callNamed(C, sharedName('teamup_register')), CHILD);
    assert.deepEqual(script.events('start').map(({ chat }) => chat), [A]);
    assert.deepEqual(shared.events('call'), []);
    assert.equal(value(await host.call(A, 'teamup_register')).chat, A, 'the parent keeps its tools');
  });

  test(`${kind}, childAgentTools on: a process of its own`, LONG, async (t) => {
    const script = scripted('child-own');
    const host = await start(t, { plugin: perChatRow(script, { childAgentTools: true }) });
    await host.chat(A);
    await open(host, C, A);
    await Promise.all([host.ready(A), host.ready(C)]);
    const [parent, child] = (await Promise.all([
      host.call(A, 'teamup_register'), host.call(C, 'teamup_register'),
    ])).map(value);
    assert.deepEqual([parent.chat, child.chat], [A, C]);
    assert.notEqual(parent.pid, child.pid);
  });
}

for (const setting of ['startLimitMs', 'callLimitMs', 'maxFailedStarts']) {
  test(`${setting} that is not a whole number above 0 stops the route, says so and never falls back`, LONG, async (t) => {
    for (const wrong of [0, -1, 1.5, '3']) {
      const script = scripted('limits');
      const shared = scripted('limits-shared');
      const host = await start(t, {
        plugin: perChatRow(script, { [setting]: wrong }), shared: { teamup: sharedEntry(shared) },
      });
      await host.chat(A);
      await settledLog(host, new RegExp(setting), `the reason for ${setting}: ${JSON.stringify(wrong)}`);
      await delay(500);
      assert.deepEqual(host.ownTools(A), {});
      assert.deepEqual(script.events('start'), [], `${setting}: ${JSON.stringify(wrong)} started a process`);
      refused(await host.callNamed(A, sharedName('teamup_register')), NOT_STARTED);
      assert.deepEqual(shared.events('call'), []);
      assert.ok(existsSync(host.statePath), 'wake does not depend on the route');
      await host.stop();
    }
  });
}

for (const guard of ['missing', 'throws']) {
  test(`a DSH whose tool guard ${guard === 'missing' ? 'is missing' : 'throws'}: the route stays off and the log says why once`, LONG, async (t) => {
    const script = scripted('guard');
    const shared = scripted('guard-shared');
    const host = await start(t, { guard, plugin: perChatRow(script), shared: { teamup: sharedEntry(shared) } });
    const { version } = JSON.parse(readFileSync(join(root, 'profile/dsh/node_modules/@deepseek-ai/dsh-tools/package.json'), 'utf8'));
    await host.chat(A);
    await host.chat(B);
    const told = await settledLog(host, /teamup.*guard/i, 'the reason');
    assert.ok(told.includes(version), `the log names DSH ${version}: ${told}`);
    await delay(1000);
    for (const chat of [A, B]) assert.deepEqual(host.ownTools(chat), {});
    for (const chat of [A, B]) assert.deepEqual(host.visible(chat).sort(), host.visible().sort(), 'only the shared entry has TeamUp tools');
    assert.deepEqual(script.events('start'), []);
    assert.equal(host.logs.filter((line) => /teamup.*guard/i.test(line)).length, 1, host.logs.join('\n'));
    assert.ok(!host.logs.join('\n').includes(KEY));
    assert.ok(existsSync(host.statePath), 'the wake bridge does not depend on the guard');
  });
}

for (const missing of ['TEAMUP_SOCKET', 'TEAMUP_BINDING_KEY']) {
  for (const guard of ['missing', 'throws']) {
    test(`a DSH whose tool guard ${guard === 'missing' ? 'is missing' : 'throws'} and a row that lacks ${missing}: the log names both once and nothing starts`, LONG, async (t) => {
      const script = scripted('half-guard');
      const shared = scripted('half-guard-shared');
      const row = without(perChatRow(script), missing);
      const host = await start(t, { guard, plugin: row, shared: { teamup: sharedEntry(shared) } });
      const { version } = JSON.parse(readFileSync(join(root, 'profile/dsh/node_modules/@deepseek-ai/dsh-tools/package.json'), 'utf8'));
      await host.chat(A);
      await settledLog(host, /teamup.*guard/i, 'the guard failure');
      await settledLog(host, new RegExp(missing), 'the missing half');
      await delay(1000);
      const own = ownLines(host);
      assert.equal(own.filter((line) => line.includes(missing)).length, 1, own.join('\n'));
      assert.equal(own.filter((line) => /guard/i.test(line) && line.includes(version)).length, 1, own.join('\n'));
      const kept = Object.entries({ ...row, ...row.env }).filter(([name]) => /^TEAMUP_(SOCKET|BINDING_KEY)$/.test(name));
      assert.equal(kept.length, 1);
      assert.ok(!host.logs.join('\n').includes(kept[0][1]), 'the log shows no value of the connection');
      assert.deepEqual(host.ownTools(A), {});
      assert.deepEqual(script.events('start'), []);
      assert.equal((await wake(host, '/wake', { sessionId: A, text: 'for A' })).status, 200);
      assert.deepEqual(host.prompts.map(({ sessionId }) => sessionId), [A]);
    });
  }
}

test('a DSH without a session controller: every chat still has its own process and the shared entry is refused', LONG, async (t) => {
  const script = scripted('no-controller');
  const shared = scripted('no-controller-shared');
  const host = await start(t, { controller: false, plugin: perChatRow(script), shared: { teamup: sharedEntry(shared) } });
  for (const chat of [A, B]) {
    await host.chat(chat);
    await host.ready(chat);
    assert.equal(value(await host.call(chat, 'teamup_register')).chat, chat);
  }
  refused(await host.callNamed(null, sharedName('teamup_register')), NOT_STARTED);
  assert.deepEqual(shared.events('call'), []);
  assert.ok(host.guards.length > 0);
  assert.ok(!existsSync(host.statePath), 'there is nothing for a wake bridge to prompt');
});

async function wake(host, path, body) {
  const { url, token } = JSON.parse(await until(() => existsSync(host.statePath) && readFileSync(host.statePath, 'utf8'), 'the wake bridge'));
  const response = await fetch(new URL(path, url), {
    method: 'POST', headers: { authorization: `Bearer ${token}`, 'content-type': 'application/json' }, body: JSON.stringify(body),
  });
  return { status: response.status, body: await response.json() };
}

test('a session controller that arrives later: the guard was active all along and the wake bridge starts once', LONG, async (t) => {
  const script = scripted('late-controller');
  const shared = scripted('late-controller-shared');
  const host = await start(t, { controller: false, plugin: perChatRow(script), shared: { teamup: sharedEntry(shared) } });
  await host.chat(A);
  await host.ready(A);
  const { pid } = script.events('start', A)[0];
  const guards = host.guards.length;
  refused(await host.callNamed(null, sharedName('teamup_register')), NOT_STARTED);
  assert.ok(!existsSync(host.statePath));

  host.provideController();
  // Refused while the bridge is starting, too.
  refused(await host.callNamed(null, sharedName('teamup_register')), NOT_STARTED);
  assert.equal((await wake(host, '/wake', { sessionId: A, text: 'for A' })).status, 200);
  const state = readFileSync(host.statePath, 'utf8');
  await delay(1000);
  assert.equal(readFileSync(host.statePath, 'utf8'), state, 'a second bridge would write its own address and token');
  assert.deepEqual(host.prompts.map(({ sessionId }) => sessionId), [A]);
  refused(await host.callNamed(null, sharedName('teamup_register')), NOT_STARTED);
  assert.deepEqual(shared.events('call'), []);
  assert.equal(host.guards.length, guards, 'the guard is not installed a second time');
  assert.deepEqual(script.events('start').map((row) => row.pid), [pid], 'the chat keeps its process');
  assert.equal(value(await host.call(A, 'teamup_register')).chat, A);
});

test('a real DSH that starts normally says nothing about its session controller, and one without it says so once after ten seconds', LONG, async (t) => {
  const waiting = ({ logs }) => logs.filter((line) => /sessionController/i.test(line));
  const normal = await start(t, { plugin: perChatRow(scripted('normal-start')) });
  assert.equal((await wake(normal, '/wake', { sessionId: A, text: 'nobody' })).status, 404);
  assert.deepEqual(waiting(normal), []);
  await normal.stop();

  const mounted = performance.now();
  const host = await start(t, { controller: false, plugin: perChatRow(scripted('no-controller-warning')) });
  await until(() => waiting(host).length, 'the warning');
  const after = performance.now() - mounted;
  assert.ok(after > 9_500, `warned after ${Math.round(after)} ms`);
  host.provideController();
  await host.chat(A);
  assert.equal((await wake(host, '/wake', { sessionId: A, text: 'late' })).status, 200);
  assert.equal(waiting(host).length, 1, host.logs.join('\n'));
  assert.deepEqual(waiting(normal), [], 'a DSH that has ended says nothing later');
});

test('existing setup: with the route off the wake bridge works and no guard is installed', LONG, async (t) => {
  const shared = scripted('off-guard');
  const entry = { teamup: sharedEntry(shared) };
  const without = await start(t, { plugin: false, shared: entry });
  const before = without.guards.length;
  await without.stop();
  for (const plugin of [{}, { perChat: false }]) {
    const host = await start(t, { plugin, shared: entry });
    await host.chat(A);
    assert.equal((await wake(host, '/wake', { sessionId: A, text: 'for A' })).status, 200);
    assert.deepEqual(host.prompts.map(({ sessionId, text }) => [sessionId, text]), [[A, 'for A']]);
    assert.equal(host.guards.length, before);
    assert.equal(value(await host.callNamed(A, sharedName('teamup_register'))).chat, PINNED);
    await host.stop();
  }
});

test('with the route on, a wake reaches its open chat and is refused for a chat without a live agent', LONG, async (t) => {
  const script = scripted('wake');
  const host = await start(t, { plugin: perChatRow(script), tracked: true });
  for (const chat of [A, B]) {
    await host.chat(chat);
    await host.ready(chat);
  }
  assert.equal((await wake(host, '/wake', { sessionId: A, text: 'for A' })).status, 200);
  assert.deepEqual(host.prompts.map(({ sessionId, text }) => [sessionId, text]), [[A, 'for A']]);

  await host.close(A);
  const requestId = `teamup-wake-${'a'.repeat(64)}`;
  for (const sessionId of [A, C]) {
    const plain = await wake(host, '/wake', { sessionId, text: 'for nobody' });
    assert.ok(plain.status >= 400, `${plain.status}`);
    assert.equal(plain.body.ok, false);
    const queued = await wake(host, '/wake/queue', { action: 'submit', sessionId, requestId, text: 'for nobody' });
    assert.ok(queued.status >= 400 || queued.body.status === 'failed', JSON.stringify(queued));
    assert.equal(host.ctx.agents.get(sessionId), undefined, 'a wake opens no chat');
  }
  assert.equal(host.prompts.length, 1, 'the refused wake went to no other chat');
  assert.deepEqual(script.events('start').map(({ chat }) => chat), [A, B], 'a wake starts no process');

  await host.reopen(A);
  assert.equal((await wake(host, '/wake', { sessionId: A, text: 'for A again' })).status, 200);
  assert.equal(host.prompts.at(-1).sessionId, A);
});

test('existing setup: with the route off a wake still opens a stored chat, as DSH does', LONG, async (t) => {
  const host = await start(t, { plugin: {} });
  await host.chat(A);
  await host.close(A);
  assert.equal((await wake(host, '/wake', { sessionId: A, text: 'come back' })).status, 200);
  assert.deepEqual(host.prompts.map(({ sessionId }) => sessionId), [A]);
});

test('the log names a pinned entry that is still there, and a row only for wakes starts nothing', LONG, async (t) => {
  const script = scripted('back');
  const shared = scripted('back-shared');
  const sessions = mkdtempSync(join(root, 'sessions-'));
  const on = await start(t, { sessions, plugin: perChatRow(script), shared: { teamup: sharedEntry(shared) } });
  await on.chat(A);
  await on.ready(A);
  await on.child(C, A);
  await settledLog(on, /teamup.*(?:\bpin|TEAMUP_DSH_SESSION)/i, 'the notice about the pinned entry');
  await on.stop();

  const off = await start(t, {
    sessions, plugin: wakeOnly(perChatRow(script)), shared: { teamup: sharedEntry(shared) },
  });
  await settledLog(off, /teamup.*(?:\bpin|TEAMUP_DSH_SESSION)/i, 'the notice about the pinned entry');
  for (const chat of [A, C]) {
    await off.reopen(chat);
    assert.equal(value(await off.callNamed(chat, sharedName('teamup_register'))).chat, PINNED);
  }
  assert.equal(script.events('start').length, 1, 'only the first run had a process per chat');
  assert.ok(!off.logs.join('\n').includes(KEY));
  await off.stop();

  const on2 = await start(t, { sessions, plugin: perChatRow(script), shared: { teamup: sharedEntry(shared) } });
  await on2.reopen(A);
  await on2.ready(A);
  assert.equal(value(await on2.call(A, 'teamup_register')).chat, A, 'the complete row brings the chat back');
});

test('existing setup: no notice in the log when no shared entry pins a chat', LONG, async (t) => {
  const shared = scripted('no-pin');
  const host = await start(t, { plugin: { perChat: false }, shared: { teamup: sharedEntry(shared, null) } });
  await host.chat(A);
  await delay(500);
  assert.doesNotMatch(host.logs.join('\n'), /\bpin|TEAMUP_DSH_SESSION/i);
});
