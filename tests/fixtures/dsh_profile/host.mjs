// One DeepSeek Harness (DSH) host for the tests of docs/modules/dsh-chat-identity.md.
//
// Everything a chat touches is DSH's own published code at the version in package.json: the
// chats are live Agents of the production AgentLoop, tools go through the real registry and
// execution pipeline, the shared TeamUp entry is a real `dsh-mcp-client` row, and both that row
// and the plugin's row are loaded from a profile file by DSH's loader. No model is involved:
// `call()` issues the tool call that a model step would.
//
// Two things are stand-ins. This file stores the log of a closed chat, because DSH's storage
// backends need a newer Node.js than CI has; a reopened chat still comes back through DSH's own
// restore path, which announces it as resumed. And `sessionController` has only what the wake
// bridge uses; like the real one it RESUMES a stored chat that is closed when it is prompted.
//
// Install it with install.mjs. As a program it answers one JSON request per line on stdin.

import { existsSync, mkdirSync, mkdtempSync, readFileSync, writeFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { dirname, join } from 'node:path';
import { createInterface } from 'node:readline';
import { fileURLToPath, pathToFileURL } from 'node:url';

import { Context } from '@deepseek-ai/cordis';
import Include, { parseEntryYaml } from '@deepseek-ai/cordis-plugin-include';
import Loader from '@deepseek-ai/cordis-plugin-loader';
import AgentRegistry from '@deepseek-ai/dsh-agent';
import AgentLoop from '@deepseek-ai/dsh-agent-loop';
import { MemorySessionDataService } from '@deepseek-ai/dsh-agent-loop-testkit';
import LlmRuntime, { createUserMessage } from '@deepseek-ai/dsh-llm';
import SessionProjectionRegistry from '@deepseek-ai/dsh-session-projection';
import SessionStore from '@deepseek-ai/dsh-session-store';
import SystemPrompt from '@deepseek-ai/dsh-system-prompt';
import * as NativeToolRegistry from '@deepseek-ai/dsh-tool-registry-native';
import ToolRuntime from '@deepseek-ai/dsh-tools';

const PROFILE = dirname(fileURLToPath(import.meta.url));
const TEAMUP_TOOL = /(?:^|__)(teamup(?:_[a-z0-9]+)+)$/;

const installGuard = ToolRuntime.prototype.guard;

/** The public name of a tool in a shared entry, as DSH's own MCP bridge builds it. */
export const sharedName = (tool, server = 'teamup') => `mcp__${server}__${tool}`;

function line(value) {
  if (value instanceof Error) return [value.message, line(value.cause ?? '')].filter(Boolean).join(' | ');
  return typeof value === 'string' ? value : JSON.stringify(value) ?? String(value);
}

/**
 * Start a DSH host.
 *
 * `sessions` is the directory of the stored chats. `patch` is the text of the plugin's own
 * cordis.patch.yml. `plugin` is the config of the plugin's row, or false for a profile without the
 * plugin. `shared` maps a server name to the config of a shared MCP entry. `tracked` gives DSH the
 * queue interface of its current versions; `controller: false` is a DSH that has no
 * session controller until `provideController()` is called. `guard` is 'works', or 'missing' or 'throws' for a DSH whose tool guard does not.
 */
export async function openHost({ sessions, patch, plugin = {}, shared = {}, tracked = false, controller = true, guard = 'works' }) {
  const ctx = new Context();
  const logs = [];
  ctx.logger.exporter({ export: ({ type, name, args }) => logs.push(`${type} ${name}: ${args.map(line).join(' ')}`) });
  const guards = [];
  // One DSH runs at a time in this process, so the last one opened decides.
  Object.defineProperty(ToolRuntime.prototype, 'guard', {
    configurable: true,
    value: guard === 'missing' ? undefined : function install(check) {
      if (guard === 'throws') throw new Error('this guard does not install');
      guards.push(check);
      return installGuard.call(this, check);
    },
  });

  // DSH's base profile: the tool runtime is a row of the loader, and `pluginPackages` finds the
  // package behind a row, which is how DSH itself learns the version of one.
  mkdirSync(join(PROFILE, 'runs'), { recursive: true });
  const run = mkdtempSync(join(PROFILE, 'runs', 'host-'));
  const file = join(run, 'cordis.yml');
  ctx.provide('pluginPackages', {
    packageOf(specifier, parentURL) {
      for (const path of createRequire(parentURL).resolve.paths(specifier)) {
        const manifest = join(path, specifier, 'package.json');
        if (existsSync(manifest)) return JSON.parse(readFileSync(manifest, 'utf8'));
      }
      return undefined;
    },
  });
  await ctx.plugin(Loader, { baseUrl: pathToFileURL(file).href });
  for (const service of [LlmRuntime, SessionStore, MemorySessionDataService, SessionProjectionRegistry, SystemPrompt]) {
    await ctx.plugin(service, {});
  }
  await ctx.loader.create({ name: '@deepseek-ai/dsh-tools', config: {} });
  await ctx.loader.await();
  for (const service of [NativeToolRegistry, AgentRegistry, AgentLoop]) await ctx.plugin(service, {});

  const open = new Map();
  const names = new Map();
  const prompts = [];
  const keep = (handle) => {
    open.set(handle.agent.id, handle);
    return handle.agent.id;
  };
  mkdirSync(sessions, { recursive: true });
  // Hex, because chat IDs differ by case and some file systems do not.
  const stored = (id) => join(sessions, `${Buffer.from(id).toString('hex')}.json`);
  /** Store the finished part of a chat's log, as DSH does while the chat is open. */
  const store = ({ session }) => writeFileSync(stored(session.header.id), JSON.stringify({
    header: session.header, events: session.snapshotEvents(), inheritedEventCount: session.inheritedEventCount,
  }));
  const resume = async (id) => {
    if (!existsSync(stored(id))) throw new Error(`session "${id}" not found`);
    const log = JSON.parse(readFileSync(stored(id), 'utf8'));
    const data = ctx.sessionData.replayDecodedLog({ ...log, eventState: 'detached' });
    return keep(await ctx.agents.createFromData(data, { mode: 'restore' }));
  };
  const agentOf = (id) => {
    const agent = ctx.agents.get(id);
    if (!agent) throw new Error(`chat ${id} is not open`);
    return agent;
  };

  const ordinary = {
    name: 'other_tool', description: 'A tool that has nothing to do with TeamUp.',
    parameters: { type: 'object', properties: {} },
    output: { schema: { type: 'string' }, render: (_args, value) => [{ type: 'text', text: value }] },
    execute: async () => 'other tool answered',
  };
  ctx.tools.register(ordinary);

  const sessionController = {
    async prompt({ sessionId, requestId, content, mode }) {
      if (!ctx.agents.get(sessionId)) {
        if (!existsSync(stored(sessionId))) {
          throw Object.assign(new Error(`session "${sessionId}" not found`), { code: 'session/not-found' });
        }
        await resume(sessionId);
      }
      prompts.push({ sessionId, requestId, mode, text: content.map(({ text }) => text).join('') });
      return { accepted: true };
    },
  };
  if (tracked) {
    // What the wake bridge asks of a DSH that can say what became of a prompt. Here a prompt is
    // taken from the queue at once and becomes a finished turn in the chat's own log.
    const { prompt } = sessionController;
    const eventsOf = (id) => ctx.agents.get(id)?.session.snapshotEvents() ?? JSON.parse(readFileSync(stored(id), 'utf8')).events;
    Object.assign(sessionController, {
      async prompt(request) {
        const reply = await prompt(request);
        const { session } = agentOf(request.sessionId);
        const turn = 1 + session.snapshotEvents().filter(({ type }) => type === 'turn/start').length;
        session.append('turn/start', { turn });
        session.append('user/message', createUserMessage({
          content: request.content, source: { kind: 'user', rpcId: request.requestId },
        }), { surfaceOp: 'append' });
        session.append('turn/end', { turn, reason: { kind: 'completed' } });
        store(agentOf(request.sessionId));
        return reply;
      },
      async state({ sessionId }) {
        return { cursor: eventsOf(sessionId).length - 1, active: false, running: false, queue: [], pendingInput: [] };
      },
      async events({ address, throughSeq, beforeSeq, maxMessages }) {
        const events = eventsOf(address.sessionId);
        const cursor = throughSeq ?? events.length - 1;
        const end = beforeSeq ?? cursor + 1;
        const first = Math.max(0, end - maxMessages);
        return { cursor, records: events.slice(first, end).map((event) => ({ type: 'event', event })), hasMore: first > 0 };
      },
      async updateQueue() {
        throw Object.assign(new Error('queued item not found'), { code: 'session/queue-item-not-found' });
      },
    });
  }
  const provideController = () => ctx.provide('sessionController', sessionController);
  if (controller) provideController();

  // The profile file: the shared entries first, then the plugin through its bundle's own patch and
  // the row settings a user writes.
  writeFileSync(file, JSON.stringify(Object.entries(shared).map(([serverName, config]) => ({
    id: `shared-${serverName}`,
    name: '@deepseek-ai/dsh-mcp-client',
    config: { transport: 'stdio', serverName, reconnect: { enabled: false }, ...config },
  }))));
  const patches = plugin === false ? [] : [
    ...parseEntryYaml(patch),
    ...(Object.keys(plugin).length ? [{ id: 'teamup-dsh-wake', config: plugin }] : []),
  ];
  const mount = async () => {
    await ctx.loader.create({ name: '@deepseek-ai/cordis-plugin-include', config: { path: file, patches } });
    await ctx.loader.await();
  };

  const globals = () => new Set(ctx.tools.getAll());
  /** TeamUp tools that belong to this chat alone, by their TeamUp name. */
  const ownTools = (id) => {
    const everywhere = globals();
    const found = {};
    for (const tool of ctx.tools.getAll(agentOf(id))) {
      const match = TEAMUP_TOOL.exec(tool.name);
      if (match && !everywhere.has(tool)) found[match[1]] = tool.name;
    }
    if (Object.keys(found).length) names.set(id, found);
    return found;
  };

  const execute = async (name, args, { agent, signal = new AbortController().signal } = {}) => {
    const batch = await ctx.tools.execute({
      calls: [{ type: 'tool-call', id: `call-${Math.random().toString(36).slice(2)}`, name, arguments: JSON.stringify(args) }],
      signal,
      ...(agent && { agent }),
    });
    const { isError, content } = batch.results[0].result;
    return { isError: Boolean(isError), text: content.map((part) => part.text ?? '').join('\n') };
  };

  const host = {
    ctx,
    logs,
    prompts,
    /** Every tool guard that was installed in this DSH. */
    guards,
    provideController,
    mount,
    /** Open a new chat and give it one finished turn, so that it can be stored and forked. */
    async chat(id, meta = {}) {
      const handle = await ctx.agents.create({ sessionId: id, meta: { cwd: run, ...meta } });
      keep(handle);
      const { session } = handle.agent;
      session.append('turn/start', { turn: 1 });
      session.append('user/message', createUserMessage({
        content: [{ type: 'text', text: 'hello' }], source: { kind: 'user' },
      }), { surfaceOp: 'append' });
      session.append('turn/end', { turn: 1, reason: { kind: 'completed' } });
      store(handle.agent);
      return id;
    },
    /** A child agent, with the metadata that DSH's subagent tool writes. */
    child: (id, parent) => host.chat(id, { parentSession: parent, origin: 'subagent', delegationDepth: 1 }),
    /**
     * A fork at the end of the finished turn, with the metadata that DSH's session controller
     * writes: an ordinary fork is marked as seeded and does not name its source, a side
     * conversation does.
     */
    async fork(id, parent, { side = false } = {}) {
      const seed = agentOf(parent).session.snapshotEvents().slice(0, 3);
      const handle = await ctx.agents.create({
        sessionId: id, seed, inheritedEventCount: seed.length,
        meta: { cwd: run, isSeeded: true, ...(side && { origin: 'side', parentSession: parent }) },
      });
      store(handle.agent);
      return keep(handle);
    },
    async close(id) {
      const handle = open.get(id);
      open.delete(id);
      await handle.dispose();
    },
    reopen: resume,
    ownTools,
    /** Every TeamUp tool name that the model of this chat would be offered. */
    visible: (id) => ctx.tools.getAll(id === undefined ? undefined : agentOf(id))
      .map(({ name }) => name).filter((name) => TEAMUP_TOOL.test(name)),
    /** Wait until the chat has its own TeamUp tools. */
    async ready(id, limitMs = 15_000) {
      const deadline = Date.now() + limitMs;
      while (!Object.keys(ownTools(id)).length) {
        if (Date.now() > deadline) {
          throw new Error(`chat ${id} has no TeamUp tools of its own after ${limitMs} ms. DSH log:\n${logs.join('\n')}`);
        }
        await new Promise((resolve) => setTimeout(resolve, 20));
      }
      return ownTools(id);
    },
    /** Call one of the chat's own TeamUp tools, by its TeamUp name. */
    async call(id, tool, args = {}, signal) {
      const name = ownTools(id)[tool] ?? names.get(id)?.[tool];
      if (!name) throw new Error(`chat ${id} has never had its own ${tool}. DSH log:\n${logs.join('\n')}`);
      return execute(name, args, { agent: agentOf(id), signal });
    },
    /** Call a tool by its full public name, from a chat or, without an ID, from no chat at all. */
    callNamed: (id, name, args = {}, signal) =>
      execute(name, args, { agent: id === undefined || id === null ? undefined : agentOf(id), signal }),
    /** Unload the plugin and the shared entries, close every chat and end the host. */
    async stop() {
      await ctx.fiber.dispose();
    },
  };
  return host;
}

async function serve(options) {
  const host = await openHost(options);
  const operations = {
    mount: () => host.mount(),
    chat: ({ chat }) => host.chat(chat),
    child: ({ chat, parent }) => host.child(chat, parent),
    fork: ({ chat, parent, side }) => host.fork(chat, parent, { side }),
    close: ({ chat }) => host.close(chat),
    reopen: ({ chat }) => host.reopen(chat),
    ready: ({ chat }) => host.ready(chat),
    own_tools: ({ chat }) => host.ownTools(chat),
    visible: ({ chat }) => host.visible(chat ?? undefined),
    call: ({ chat, tool, args }) => host.call(chat, tool, args),
    call_named: ({ chat, name, args }) => host.callNamed(chat, name, args),
    prompts: () => host.prompts,
    logs: () => host.logs,
    stop: () => host.stop(),
  };
  const send = (value) => process.stdout.write(`${JSON.stringify(value)}\n`);
  const requests = createInterface({ input: process.stdin });
  requests.on('line', async (text) => {
    const { id, op, ...params } = JSON.parse(text);
    try {
      send({ id, value: (await operations[op](params)) ?? null });
    } catch (error) {
      send({ id, error: error.stack ?? String(error) });
    }
    if (op === 'stop') process.exit(0);
  });
  send({ id: 0, value: 'ready' });
}

if (process.argv[2] === 'serve') await serve(JSON.parse(process.argv[3]));
