import { randomBytes, randomUUID, timingSafeEqual } from 'node:crypto';
import { mkdirSync, readFileSync, renameSync, unlinkSync, writeFileSync } from 'node:fs';
import { createServer } from 'node:http';
import { homedir } from 'node:os';
import { dirname, join } from 'node:path';
import { TRACKED_QUEUE_CAPABILITY, handleQueueRequest, supportsTrackedQueue, validQueueIdentity } from './queue.js';

export const name = 'teamup-dsh-wake';
export const inject = ['sessionController'];

const SESSION_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
const MAX_BODY_BYTES = 256 * 1024;
const MAX_TEXT_CHARS = 128 * 1024;

function validText(text) {
  return typeof text === 'string' && text.length <= MAX_TEXT_CHARS && text.trim().length > 0;
}

export function defaultStatePath(env = process.env) {
  const base = env.DSH_HOME || join(homedir(), '.dsh');
  return join(base, 'teamup-wake.state.json');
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
  const statePath = typeof config?.statePath === 'string' && config.statePath
    ? config.statePath
    : defaultStatePath();
  ctx.effect(() => {
    let bridge;
    const ready = startWakeBridge(ctx.sessionController, { statePath, logger: ctx.logger })
      .then((instance) => {
        bridge = instance;
      })
      .catch((err) => {
        ctx.logger?.warn?.('[teamup-dsh-wake] failed to start wake bridge:', err?.message || err);
      });
    return () => bridge ? bridge.close() : ready.then(() => bridge?.close());
  });
}
