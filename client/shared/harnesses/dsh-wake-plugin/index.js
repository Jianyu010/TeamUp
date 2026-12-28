import { randomUUID } from 'node:crypto';
import { homedir } from 'node:os';
import { join } from 'node:path';

import {
  isAuthorized,
  listen,
  newToken,
  readJsonBody,
  removeDescriptorIfOwned,
  sendJson,
  wakeDescriptor,
  writeJsonFile,
} from './loopback.js';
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
  const token = newToken();
  const { server, port: actualPort, url: wakeUrl } = await listen({
    host,
    port,
    handler: async (req, res) => {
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
        const body = await readJsonBody(req, MAX_BODY_BYTES);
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
    },
  });

  try {
    await writeJsonFile(statePath, wakeDescriptor({
      port: actualPort,
      url: wakeUrl,
      token,
      capabilities: trackedQueue ? [TRACKED_QUEUE_CAPABILITY] : [],
    }));
  } catch (error) {
    await new Promise((resolve) => server.close(() => resolve()));
    throw error;
  }

  let closed = false;
  async function close() {
    if (closed) return;
    closed = true;
    removeDescriptorIfOwned(statePath, token);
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
