import { execFile, spawn } from 'node:child_process';
import { randomBytes, randomUUID, timingSafeEqual } from 'node:crypto';
import { once } from 'node:events';
import { mkdirSync, readFileSync, renameSync, unlinkSync, writeFileSync } from 'node:fs';
import { createServer } from 'node:http';
import { homedir } from 'node:os';
import { dirname, join } from 'node:path';
import { TRACKED_QUEUE_CAPABILITY, handleQueueRequest, supportsTrackedQueue, validQueueIdentity } from './queue.js';

export const name = 'teamup-dsh-wake';
// Guard shared tools even on DSH hosts with no wake service.
export const inject = [];

const SESSION_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
const MAX_BODY_BYTES = 256 * 1024;
const MAX_TEXT_CHARS = 128 * 1024;

function validText(text) {
  return typeof text === 'string' && text.length <= MAX_TEXT_CHARS && text.trim().length > 0;
}

export function defaultStatePath(env = process.env) {
  return join(defaultHome(env), 'teamup-wake.state.json');
}

/** DSH's profile folder: `DSH_HOME` if set, otherwise the usual place. */
function defaultHome(env = process.env) {
  return env.DSH_HOME || join(homedir(), '.dsh');
}

function sendJson(res, status, data) {
  res.writeHead(status, {
    'content-type': 'application/json; charset=utf-8',
    'cache-control': 'no-store',
  });
  res.end(JSON.stringify(data));
}

function isAuthorized(req, expectedToken) {
  const header = req.headers.authorization;
  if (typeof header !== 'string' || !header.startsWith('Bearer ')) return false;
  const given = header.slice(7);
  if (Buffer.byteLength(given) !== Buffer.byteLength(expectedToken)) return false;
  return timingSafeEqual(Buffer.from(given), Buffer.from(expectedToken));
}

async function readJsonBody(req) {
  const chunks = [];
  let total = 0;
  for await (const chunk of req) {
    total += chunk.length;
    if (total > MAX_BODY_BYTES) {
      const err = new Error('Request body too large');
      err.status = 413;
      throw err;
    }
    chunks.push(chunk);
  }
  try {
    return JSON.parse(Buffer.concat(chunks).toString('utf8'));
  } catch {
    const err = new Error('Invalid JSON payload');
    err.status = 400;
    throw err;
  }
}

function writeStateAtomically(statePath, state) {
  mkdirSync(dirname(statePath), { recursive: true });
  const tmpPath = `${statePath}.${process.pid}.${randomBytes(4).toString('hex')}.tmp`;
  try {
    writeFileSync(tmpPath, JSON.stringify(state, null, 2) + '\n', { encoding: 'utf8', mode: 0o600 });
    renameSync(tmpPath, statePath);
  } catch (error) {
    try {
      unlinkSync(tmpPath);
    } catch {
      // Ignore cleanup error if temp file was never created.
    }
    throw error;
  }
}

function cleanupStateIfOwned(statePath, token) {
  try {
    const current = JSON.parse(readFileSync(statePath, 'utf8'));
    if (current && current.pid === process.pid && current.token === token) {
      unlinkSync(statePath);
    }
  } catch {
    // Ignore missing or already-replaced state file.
  }
}

export async function startWakeBridge(
  sessionController,
  {
    statePath = defaultStatePath(),
    host = '127.0.0.1',
    port = 0,
    promptTimeoutMs = 15_000,
    logger = undefined,
    isLive = undefined,
  } = {},
) {
  if (!sessionController || typeof sessionController.prompt !== 'function') {
    throw new Error('sessionController.prompt is required');
  }
  const trackedQueue = supportsTrackedQueue(sessionController);
  const token = randomBytes(32).toString('base64url');
  const server = createServer(async (req, res) => {
    try {
      if (!isAuthorized(req, token)) {
        return sendJson(res, 401, { ok: false, error: 'unauthorized' });
      }
      const url = new URL(req.url || '/', 'http://127.0.0.1');
      if (req.method === 'GET' && url.pathname === '/health') {
        return sendJson(res, 200, { ok: true });
      }
      const queueRequest = url.pathname === '/wake/queue' && trackedQueue;
      if (url.pathname !== '/wake' && !queueRequest) {
        return sendJson(res, 404, { ok: false, error: 'not_found' });
      }
      if (req.method !== 'POST') {
        return sendJson(res, 405, { ok: false, error: 'method_not_allowed' });
      }
      const body = await readJsonBody(req);
      const sessionId = body?.sessionId;
      const text = body?.text;
      if (typeof sessionId !== 'string' || !SESSION_ID_RE.test(sessionId)) {
        return sendJson(res, 400, { ok: false, error: 'invalid_session_id' });
      }
      if (isLive && !isLive(sessionId)) {
        return sendJson(res, 404, { ok: false, error: 'not_found' });
      }
      if (queueRequest) {
        if (!validQueueIdentity(body)) {
          return sendJson(res, 400, { ok: false, error: 'invalid_queue_request' });
        }
        if ((body.action === 'submit' || body.action === 'edit') && !validText(text)) {
          return sendJson(res, 400, { ok: false, error: 'invalid_text' });
        }
        const receipt = await handleQueueRequest(sessionController, body, AbortSignal.timeout(promptTimeoutMs));
        return sendJson(res, 200, { ...receipt, sessionId, requestId: body.requestId });
      }
      if (!validText(text)) {
        return sendJson(res, 400, { ok: false, error: 'invalid_text' });
      }
      await sessionController.prompt(
        {
          requestId: randomUUID(),
          sessionId,
          mode: 'queue',
          content: [{ type: 'text', text }],
        },
        AbortSignal.timeout(promptTimeoutMs),
      );
      return sendJson(res, 200, { ok: true, sessionId });
    } catch (error) {
      const message = String(error?.message || '');
      const unknownSession = /not exist|not found|unknown session/i.test(message);
      const isQueue = new URL(req.url || '/', 'http://127.0.0.1').pathname === '/wake/queue';
      if (unknownSession && !isQueue) {
        // Never echo a controller message, session id, text, token or path.
        logger?.warn?.('[teamup-dsh-wake] refused a wake for a session it is not serving');
        return sendJson(res, 404, { ok: false, error: 'not_found' });
      }
      const status =
        typeof error?.status === 'number' ? error.status : unknownSession ? 404 : 500;
      return sendJson(res, status, { ok: false, error: message || 'wake_failed' });
    }
  });

  await new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(port, host, () => {
      server.off('error', reject);
      resolve();
    });
  });

  const actualPort = server.address().port;
  const hostPart = host.includes(':') && !host.startsWith('[') ? `[${host}]` : host;
  const wakeUrl = `http://${hostPart}:${actualPort}/wake`;
  try {
    writeStateAtomically(statePath, {
      version: 1,
      lifecycleStatus: 'running',
      pid: process.pid,
      port: actualPort,
      url: wakeUrl,
      token,
      ...(trackedQueue && { capabilities: [TRACKED_QUEUE_CAPABILITY] }),
    });
  } catch (error) {
    await new Promise((resolve) => server.close(() => resolve()));
    throw error;
  }

  let closed = false;
  async function close() {
    if (closed) return;
    closed = true;
    cleanupStateIfOwned(statePath, token);
    await new Promise((resolve) => server.close(() => resolve()));
  }

  return { port: actualPort, url: wakeUrl, token, statePath, close };
}

export function apply(ctx, config = {}) {
  // Wake follows the agent, even if its tools are disabled or failed to start.
  // A complete connection in the row wins and the file is not read. Otherwise the file counts,
  // also beside half a connection: both values come from it, never one from each.
  const row = connectionOf(config);
  const file = row.state === 'complete' ? { state: 'not read' } : connectionFile();
  const complete = row.state === 'complete' || file.state === 'complete';
  const half = row.state === 'half' ? 'the plugin row has '
    + (row.missing === 'TEAMUP_SOCKET' ? 'TEAMUP_BINDING_KEY without TEAMUP_SOCKET' : 'TEAMUP_SOCKET without TEAMUP_BINDING_KEY') : '';
  const isLive = row.state === 'none' && file.state === 'missing'
    ? undefined : id => ctx.get('agents')?.get(id)?.id === id;
  if (config.perChat !== undefined) {
    ctx.logger?.warn?.('TeamUp: perChat no longer counts. Every chat gets its own TeamUp process when the row '
      + 'or the connection file carries the connection; remove perChat from the plugin row.');
  }
  if (complete) {
    if (half) ctx.logger?.warn?.('TeamUp: ' + half + '; the connection file teamup-connection.json is used instead.');
    const mount = scope => installPerChat(scope, config, file.state === 'complete' ? file : null);
    if (ctx.inject) ctx.inject(['tools'], mount);
    else mount(ctx);
  } else if (half) {
    // Said here, once, so that it does not depend on the tools scope arriving.
    ctx.logger?.warn?.('TeamUp: no chat process starts: ' + half + (file.state === 'unusable'
      ? ', and teamup-connection.json ' + file.reason : ', and there is no teamup-connection.json') + '.');
    const mount = scope => installGuardOnly(scope, config);
    if (ctx.inject) ctx.inject(['tools'], mount);
    else mount(ctx);
  } else if (file.state === 'unusable') {
    // Not a missing file: say what is wrong with it instead of waking as if there were none.
    ctx.logger?.warn?.('TeamUp: no chat process starts: teamup-connection.json ' + file.reason + '.');
    const mount = scope => installGuardOnly(scope, config);
    if (ctx.inject) ctx.inject(['tools'], mount);
    else mount(ctx);
  } else {
    ctx.logger?.warn?.('TeamUp: no chat process starts: the plugin row has no connection '
      + '(TEAMUP_PROFILE, or TEAMUP_SOCKET with TEAMUP_BINDING_KEY) and DSH\'s profile folder has no teamup-connection.json.'
      + (pinnedSharedEntry(ctx) ? ' A shared entry that pins a chat still answers every chat as that chat.' : ''));
  }
  let mounted = false;
  let warning;
  const wake = scope => {
    mounted = true;
    clearTimeout(warning);
    mountWake(scope, config, isLive);
  };
  if (ctx.inject) ctx.inject(['sessionController'], wake);
  else if (ctx.sessionController) wake(ctx);
  if (!mounted) ctx.effect(() => {
    warning = setTimeout(() => {
      ctx.logger?.warn?.('TeamUp: wake bridge waiting for sessionController.');
    }, 10_000);
    return () => clearTimeout(warning);
  });
}

function mountWake(ctx, config, isLive) {
  const statePath = typeof config?.statePath === 'string' && config.statePath
    ? config.statePath
    : defaultStatePath();
  ctx.effect(() => {
    let bridge;
    const ready = startWakeBridge(ctx.sessionController, { statePath, logger: ctx.logger, isLive })
      .then((instance) => {
        bridge = instance;
      })
      .catch((err) => {
        ctx.logger?.warn?.('[teamup-dsh-wake] failed to start wake bridge:', err?.message || err);
      });
    return () => bridge ? bridge.close() : ready.then(() => bridge?.close());
  });
}

// Per-chat MCP lifecycle. The SDK loads only for an enabled chat.

const REFUSAL = 'TeamUp: this call would reach a shared TeamUp MCP entry, which cannot tell which chat made it.';
// The plugin says which case it is, with exactly one last line (docs/modules/joining.md, "DSH").
const LAST_LINE = {
  ownTool: (tool) => `Next step: use the TeamUp tool ${tool} instead.`,
  ownTools: (prefix) => `Next step: use your own TeamUp tools. Their names start with ${prefix}.`,
  starting: 'Next step: wait ten seconds, then call the same tool again.',
  failed: 'Tell the person: "TeamUp couldn\'t start for this chat. Please quit DeepSeek Harness completely '
    + 'and open it again. If that doesn\'t help, the reason is in its log."',
  child: 'Next step: let the chat that started you make this TeamUp call.',
  // No command is named here, now or after step 6: without a connection the plugin knows neither
  // the path of the Client nor the profile.
  noConnection: 'Tell the person: "DeepSeek Harness isn\'t connected to TeamUp yet. '
    + 'The DeepSeek Harness guide of your TeamUp version shows the one command that connects it."',
};
const refusal = (lastLine) => REFUSAL + '\n' + lastLine;
const UNKNOWN = 'TeamUp: the result is unknown. Check with teamup_read_messages or teamup_binding_status before repeating the call.';
const DEFAULTS = { startLimitMs: 10000, callLimitMs: 300000, maxFailedStarts: 3 };

function pinnedSharedEntry(ctx) {
  return [...(ctx.loader?.entries?.() ?? [])].some(({ options }) =>
    options?.name === '@deepseek-ai/dsh-mcp-client' && options.config?.env?.TEAMUP_DSH_SESSION);
}

function warnSharedPin(ctx) {
  if (pinnedSharedEntry(ctx)) {
    ctx.logger?.warn?.('TeamUp: a shared entry sets TEAMUP_DSH_SESSION. The guard refuses it; remove that entry '
      + 'from the profile\'s cordis.patch.yml and restart DSH Desktop.');
  }
}

/** How the row connects to the Client. There is no switch for the route; the connection decides. */
function connectionOf(config) {
  const settings = config?.env ?? config ?? {};
  const named = (value) => typeof value === 'string' && value.trim().length > 0;
  const profile = named(settings.TEAMUP_PROFILE);
  const socket = named(settings.TEAMUP_SOCKET);
  const key = named(settings.TEAMUP_BINDING_KEY);
  if (profile || (socket && key)) return { state: 'complete' };
  if (socket || key) return { state: 'half', missing: socket ? 'TEAMUP_BINDING_KEY' : 'TEAMUP_SOCKET' };
  return { state: 'none' };
}

/**
 * The connection file that the setup command writes into DSH_HOME (docs/modules/joining.md,
 * "Setting up DSH, and moving an old setup"): `socket_path` and `binding_key`. A file that cannot
 * be read, or that is damaged or incomplete, is not a missing one. The two values reach the
 * environment of the chat's own process and nothing else: never a log, an answer or a refusal.
 */
function connectionFile(env = process.env) {
  let text;
  try {
    text = readFileSync(join(defaultHome(env), 'teamup-connection.json'), 'utf8');
  } catch (error) {
    return error?.code === 'ENOENT'
      ? { state: 'missing' }
      : { state: 'unusable', reason: 'cannot be read (' + (error?.code ?? 'unknown error') + ')' };
  }
  let data;
  try {
    data = JSON.parse(text);
  } catch {
    return { state: 'unusable', reason: 'is damaged (not valid JSON)' };
  }
  const named = (value) => typeof value === 'string' && value.trim().length > 0;
  if (!named(data?.socket_path) || !named(data?.binding_key)) {
    const missing = named(data?.socket_path) ? 'binding_key' : 'socket_path';
    return { state: 'unusable', reason: 'is incomplete (' + missing + ' is missing)' };
  }
  return { state: 'complete', socket: data.socket_path, key: data.binding_key };
}

function guardMissing(ctx) {
  const reason = typeof ctx.tools?.guard === 'function' ? 'failed to install' : 'is missing';
  ctx.logger?.warn?.('TeamUp: DSH ' + hostVersion(ctx) + ' global tools.guard ' + reason
    + '. No chat process starts and no TeamUp tools are registered; a shared TeamUp entry stays outside this plugin.');
}

/** A half connection is a mistake, not a wake-only row: refuse a shared entry and start no chat. */
function installGuardOnly(ctx, config) {
  const prefix = 'mcp__' + (config.serverName ?? 'teamup') + '__';
  const guard = exec => {
    if (!exec.name.startsWith(prefix) && !/^mcp__.+__teamup_/.test(exec.name)) return;
    return { reason: refusal(LAST_LINE.noConnection) };
  };
  let unguard;
  try {
    unguard = ctx.tools.guard(guard);
  } catch {
    guardMissing(ctx);
    return;
  }
  ctx.effect(() => unguard);
}

async function stopTree(child, windows) {
  if (!child?.pid) return;
  try {
    if (!windows) {
      process.kill(-child.pid, 'SIGKILL');
    } else if (child.exitCode === null && child.signalCode === null) {
      // Keep the launcher alive until taskkill has had a chance to find its children.
      await new Promise((resolve, reject) => {
        execFile('taskkill.exe', ['/PID', String(child.pid), '/T', '/F'],
          { windowsHide: true, timeout: 2000 }, error => error ? reject(error) : resolve());
      });
    }
  } catch (error) {
    if (windows || error.code !== 'ESRCH') throw error;
  } finally {
    if (child.exitCode === null && child.signalCode === null && child.kill('SIGKILL')) {
      await once(child, 'exit');
    }
  }
}

// The SDK handles MCP framing and requests. Own the spawn so that closing a
// chat also stops descendants of its launcher, even during initialization.
function transportFor(sdk, config, id, cleanup, file) {
  const input = new sdk.ReadBuffer();
  const env = {};
  for (const key of ['PATH', 'HOME', 'USERPROFILE', 'SystemRoot', 'TEMP', 'TMP', 'TMPDIR', 'LANG']) {
    if (process.env[key]) env[key] = process.env[key];
  }
  const settings = config.env ?? config;
  if (file) {
    // Both values come from the file; nothing in the row is taken.
    env.TEAMUP_SOCKET = file.socket;
    env.TEAMUP_BINDING_KEY = file.key;
  } else {
    for (const key of ['TEAMUP_PROFILE', 'TEAMUP_SOCKET', 'TEAMUP_BINDING_KEY']) {
      if (settings[key]) env[key] = settings[key];
    }
  }
  env.TEAMUP_DSH_SESSION = id;
  const windows = process.platform === 'win32';
  let child;
  let closing;
  return {
    async start() {
      if (closing || child) throw new Error('Transport unavailable');
      child = spawn(config.command ?? 'teamup-mcp', [...(config.args ?? []), '--identity-source', 'dsh'], {
        env, cwd: config.cwd, detached: !windows, windowsHide: true, stdio: ['pipe', 'pipe', 'ignore'],
      });
      const stop = () => void this.close();
      child.once('error', stop);
      child.once('exit', stop);
      child.stdin.on('error', stop);
      child.stdout.on('error', stop);
      child.stdout.once('end', stop);
      child.stdout.on('data', chunk => {
        try {
          input.append(chunk);
          let message;
          while (!closing && (message = input.readMessage()) !== null) this.onmessage?.(message);
        } catch {
          stop();
        }
      });
    },
    async send(message) {
      if (closing || !child) throw new Error('Transport closed');
      await new Promise((resolve, reject) => {
        child.stdin.write(sdk.serializeMessage(message), error => error ? reject(error) : resolve());
      });
    },
    close() {
      if (!closing) {
        closing = cleanup(child, windows);
        this.onclose?.();
      }
      return closing;
    },
  };
}

function bounded(work, signal) {
  if (signal.aborted) return Promise.reject(signal.reason);
  let abort;
  const cancelled = new Promise((_, reject) => {
    abort = () => reject(signal.reason);
    signal.addEventListener('abort', abort, { once: true });
  });
  return Promise.race([work, cancelled]).finally(() => signal.removeEventListener('abort', abort));
}

function chatProcess(ctx, config, limits, id, cleanup, file) {
  let client;
  let transport;
  let starting;
  let failures = 0;
  let lastReason;
  const lifetime = new AbortController();

  async function start() {
    const timeout = AbortSignal.timeout(limits.startLimitMs);
    const signal = AbortSignal.any([timeout, lifetime.signal]);
    const deadline = performance.now() + limits.startLimitMs;
    let phase = 'loading the MCP client';
    try {
      const sdk = await bounded(import('@modelcontextprotocol/client'), signal);
      signal.throwIfAborted();
      phase = 'connecting to teamup-mcp';
      const connection = new sdk.Client({ name: 'teamup-dsh-wake', version: '0.1.5' }, {
        capabilities: {}, versionNegotiation: { mode: 'auto' },
      });
      const wire = transportFor(sdk, config, id, cleanup, file);
      transport = wire;
      connection.onclose = () => {
        if (transport === wire) client = transport = undefined;
      };
      await bounded(connection.connect(wire), signal);
      phase = 'listing TeamUp tools';
      const { tools } = await bounded(connection.listTools(undefined, { signal, cacheMode: 'refresh' }), signal);
      if (performance.now() >= deadline || signal.aborted || transport !== wire || !tools.length) {
        throw new Error('Start incomplete');
      }
      client = connection;
      failures = 0;
      return tools;
    } catch {
      void transport?.close();
      failures++;
      lastReason = (timeout.aborted || performance.now() >= deadline ? 'timeout while ' : 'failed while ') + phase;
      ctx.logger?.warn?.('TeamUp: ' + lastReason);
      throw new Error('TeamUp: call was not sent. ' + lastReason);
    }
  }

  function ensureStarted() {
    if (starting) return starting;
    if (failures >= limits.maxFailedStarts) {
      throw new Error('TeamUp: call was not sent. Reopen this chat after repeated start failures. Last reason: ' + lastReason);
    }
    starting = start().finally(() => { starting = undefined; });
    return starting;
  }

  return {
    ensureStarted,
    stop() {
      lifetime.abort();
      void transport?.close();
    },
    async call(name, args, caller) {
      const deadline = performance.now() + limits.callLimitMs;
      const signal = AbortSignal.any([lifetime.signal, AbortSignal.timeout(limits.callLimitMs), ...(caller ? [caller] : [])]);
      if (signal.aborted) throw new Error('TeamUp: call was not sent.');
      if (!client) {
        try {
          await bounded(ensureStarted(), signal);
        } catch (error) {
          if (signal.aborted) throw new Error('TeamUp: call was not sent. Startup wait ended.');
          throw error;
        }
      }
      const remaining = Math.ceil(deadline - performance.now());
      if (!client || signal.aborted || remaining <= 0) throw new Error('TeamUp: call was not sent.');
      let result;
      try {
        result = await bounded(client.callTool({ name, arguments: args ?? {} }, { signal, timeout: remaining }), signal);
      } catch {
        throw new Error(UNKNOWN);
      }
      if (signal.aborted || performance.now() >= deadline) throw new Error(UNKNOWN);
      if (result.isError) throw new Error(textOf(result.content));
      return { content: result.content, structuredContent: result.structuredContent };
    },
  };
}

function textOf(content) {
  return (content ?? []).filter(block => block.type === 'text').map(block => block.text).join('\n');
}

function definition(prefix, tool, chat) {
  return {
    name: prefix + tool.name,
    description: tool.description ?? '',
    parameters: tool.inputSchema,
    output: {
      schema: {
        type: 'object', required: ['content'], additionalProperties: false,
        properties: { content: { type: 'array', items: {} }, structuredContent: {} },
      },
      render: (_, value) => [{ type: 'text', text: textOf(value.content) }],
    },
    execute: (args, exec) => chat.call(tool.name, args, exec.signal),
  };
}

function hostVersion(ctx) {
  try {
    const tools = [...(ctx.loader?.entries?.() ?? [])].find(row => row.options?.name === '@deepseek-ai/dsh-tools');
    const source = tools?.parent?.tree?.ctx?.baseUrl;
    if (source) {
      const version = ctx.get('pluginPackages')?.packageOf(tools.options.name, source)?.version;
      if (version) return version;
    }
  } catch { /* Older hosts may not expose package metadata. */ }
  return ctx.dshVersion ?? ctx.version ?? process.env.DSH_VERSION ?? 'version unavailable';
}

function installPerChat(ctx, config, file) {
  const prefix = 'mcp__' + (config.serverName ?? 'teamup') + '__';
  const entries = new Map();
  const failed = new Set();
  const limits = { ...DEFAULTS };
  // Which case a refused call is in. Its own tools are ready, its process is still starting, its
  // process failed to start, it is a child agent without tools, or the row has no connection.
  function refusalFor(exec) {
    const agent = exec.agent;
    const entry = entries.get(agent?.id);
    if (entry && entry.agent === agent) {
      const own = [...entry.definitions.keys()].map(item => item.name);
      if (own.length) {
        // Never a tool that the chat doesn't have: its own one of that name, or the prefix of all.
        const tool = exec.name.slice(exec.name.lastIndexOf('__') + 2);
        return refusal(own.includes(prefix + tool) ? LAST_LINE.ownTool(prefix + tool) : LAST_LINE.ownTools(prefix + 'teamup_'));
      }
      return refusal(entry.starting ? LAST_LINE.starting : LAST_LINE.failed);
    }
    if (agent && failed.has(agent.id)) return refusal(LAST_LINE.failed);
    const header = agent?.session?.header;
    if (agent && config.childAgentTools !== true
        && (header?.parentSession || header?.isSeeded || ['subagent', 'fork'].includes(header?.origin))) {
      return refusal(LAST_LINE.child);
    }
    // No chat behind the call, or no start running for this chat.
    return refusal(LAST_LINE.failed);
  }
  // Install before validating or starting anything. A shared entry may have a different name.
  const guard = exec => {
    if (!exec.name.startsWith(prefix) && !/^mcp__.+__teamup_/.test(exec.name)) return;
    const entry = entries.get(exec.agent?.id);
    if (entry && entry.agent === exec.agent && exec.definition?.name === exec.name
        && entry.definitions.has(exec.definition)) return;
    return { reason: refusalFor(exec) };
  };
  let unguard;
  try {
    unguard = ctx.tools.guard(guard);
  } catch {
    guardMissing(ctx);
    return;
  }
  ctx.effect(() => unguard);
  // Only now does the guard refuse a pinned shared entry, so only now is the notice true.
  warnSharedPin(ctx);
  for (const key of Object.keys(limits)) {
    if (config[key] !== undefined) limits[key] = config[key];
    if (!Number.isSafeInteger(limits[key]) || limits[key] <= 0) {
      ctx.logger?.warn?.('TeamUp: ' + key + ' must be a positive whole number.');
      return;
    }
  }

  // A disposed chat leaves entries immediately, but shutdown still owns its cleanup.
  const pending = new Set();
  function cleanup(child, windows) {
    const done = stopTree(child, windows).catch(() => {
      ctx.logger?.warn?.('TeamUp: could not stop the entire chat process tree.');
    }).finally(() => {
      child?.stdin.destroy();
      child?.stdout.destroy();
      pending.delete(done);
    });
    pending.add(done);
    return done;
  }

  function disposed({ agent }) {
    const entry = entries.get(agent.id);
    if (!entry || entry.agent !== agent) return;
    entries.delete(agent.id);
    entry.chat.stop();
    for (const dispose of entry.definitions.values()) dispose();
  }

  async function created({ agent }) {
    if (typeof agent?.id !== 'string' || !SESSION_ID_RE.test(agent.id) || entries.has(agent.id)) return;
    const header = agent.session?.header;
    const child = header?.parentSession || header?.isSeeded || ['subagent', 'fork'].includes(header?.origin);
    if (config.childAgentTools !== true && child) return;
    const chat = chatProcess(ctx, config, limits, agent.id, cleanup, file);
    const entry = { agent, chat, definitions: new Map(), starting: true };
    entries.set(agent.id, entry);
    failed.delete(agent.id);
    try {
      const tools = await chat.ensureStarted();
      if (entries.get(agent.id) !== entry) return;
      for (const tool of tools) {
        const item = definition(prefix, tool, chat);
        entry.definitions.set(item, agent.ctx.tools.register(item));
      }
    } catch {
      if (entries.get(agent.id) === entry) failed.add(agent.id);
      disposed({ agent });
      ctx.logger?.warn?.('TeamUp: chat tools unavailable. Check the plugin installation and launch configuration.');
    } finally {
      // Only a start that is under way tells a chat to wait.
      entry.starting = false;
    }
  }

  ctx.effect(() => {
    const stopCreated = ctx.on('agent/created', created);
    const stopDisposed = ctx.on('agent/disposed', disposed);
    // Subscribe before enumerating so a chat opened during startup is not lost.
    for (const agent of ctx.get('agents')?.list() ?? []) void created({ agent });
    return () => {
      stopCreated();
      stopDisposed();
      for (const entry of entries.values()) disposed(entry);
      return Promise.all(pending);
    };
  });
}
