import { createHash } from 'node:crypto';
import { readFile } from 'node:fs/promises';
import { homedir } from 'node:os';
import { join } from 'node:path';

import {
  RequestError,
  isAuthorized,
  listen,
  newToken,
  readJsonBody,
  removeDescriptorIfOwned,
  sendJson,
  wakeDescriptor,
  writeJsonFile,
} from './loopback.js';

const SESSION_ID = /^(?:sess|session)_[A-Za-z0-9._-]+$/;
const REQUEST_ID = /^[a-f0-9]{64}$/;
const MAX_BODY_BYTES = 1024 * 1024;
const DEFAULT_MAX_RECEIPTS = 1000;
const DEFAULT_RECEIPT_TTL_MS = 7 * 24 * 60 * 60 * 1000;

function validReceipt(receipt, requestId) {
  return receipt && typeof receipt === 'object'
    && Object.keys(receipt).sort().join() === 'admission,delivery,requestId,sessionId'
    && receipt.requestId === requestId
    && typeof receipt.sessionId === 'string' && receipt.sessionId.length <= 128
    && SESSION_ID.test(receipt.sessionId)
    && ((receipt.admission === 'accepted' && ['start_now', 'queued'].includes(receipt.delivery))
      || (receipt.admission === 'rejected' && receipt.delivery === 'none')
      || (receipt.admission === 'unknown' && receipt.delivery === 'unknown'));
}

function validEntry(requestId, entry) {
  if (!REQUEST_ID.test(requestId) || !entry || typeof entry !== 'object' || Array.isArray(entry)) return false;
  const keys = Object.keys(entry).sort().join();
  if (keys !== 'digest,receipt' && keys !== 'digest,receipt,recordedAt') return false;
  if (keys === 'digest,receipt,recordedAt' && (!Number.isSafeInteger(entry.recordedAt) || entry.recordedAt < 0)) {
    return false;
  }
  return typeof entry.digest === 'string' && REQUEST_ID.test(entry.digest) && validReceipt(entry.receipt, requestId);
}

export async function startWakeBridge(sessions, {
  statePath = join(homedir(), '.zcode', 'teamup-wake.state.json'),
  ledgerPath,
  submitTimeoutMs = 10000,
  maxReceipts = DEFAULT_MAX_RECEIPTS,
  receiptTtlMs = DEFAULT_RECEIPT_TTL_MS,
  now = () => Date.now(),
} = {}) {
  if (!ledgerPath || typeof sessions?.sendToSession !== 'function') {
    throw new Error('Missing ZCode session capability or ledger path');
  }
  if (!Number.isSafeInteger(maxReceipts) || maxReceipts < 1) {
    throw new Error('maxReceipts must be a positive integer');
  }
  if (!Number.isFinite(receiptTtlMs) || receiptTtlMs <= 0) {
    throw new Error('receiptTtlMs must be a positive number');
  }
  let ledger;
  try { ledger = JSON.parse(await readFile(ledgerPath, 'utf8')); }
  catch (error) { if (error.code !== 'ENOENT') throw error; ledger = {}; }
  if (!ledger || typeof ledger !== 'object' || Array.isArray(ledger)) throw new Error('Invalid wake receipt ledger');
  for (const [requestId, entry] of Object.entries(ledger)) {
    if (!validEntry(requestId, entry)) throw new Error('Invalid wake receipt ledger');
  }
  const token = newToken();
  const sessionQueues = new Map();
  const inFlight = new Map();
  let saveQueue = Promise.resolve();

  function pruneLedger(currentTime) {
    const cutoff = currentTime - receiptTtlMs;
    for (const [id, entry] of Object.entries(ledger)) {
      if (inFlight.has(id)) continue;
      if (entry.receipt.admission === 'unknown') continue;
      if (entry.recordedAt !== undefined && entry.recordedAt < cutoff) delete ledger[id];
    }
    const keys = Object.keys(ledger);
    if (keys.length <= maxReceipts) return;
    // Evict only definite rejections early under count pressure; preserve recent accepted
    // receipts for their full TTL and never evict unknown receipts.
    const evictable = keys
      .filter(id => !inFlight.has(id) && ledger[id].receipt.admission === 'rejected')
      .sort((a, b) => (ledger[a].recordedAt ?? 0) - (ledger[b].recordedAt ?? 0));
    let excess = keys.length - maxReceipts;
    for (const id of evictable) {
      if (excess <= 0) break;
      delete ledger[id];
      excess--;
    }
  }

  function persistLedger() {
    const snapshot = structuredClone(ledger);
    const write = saveQueue.then(() => writeJsonFile(ledgerPath, snapshot));
    saveQueue = write.catch(() => {});
    return write;
  }

  const { server, port, url } = await listen({
    requestTimeoutMs: 20000,
    handler: async (req, res) => {
      if (!isAuthorized(req, token)) return sendJson(res, 401, { error: 'unauthorized' });
      if (req.url !== '/wake') return sendJson(res, 404, { error: 'not_found' });
      if (req.method !== 'POST') return sendJson(res, 405, { error: 'method_not_allowed' });
      try {
        const body = await readJsonBody(req, MAX_BODY_BYTES);
        const { sessionId, text, requestId } = body || {};
        if (!body || Object.keys(body).sort().join() !== 'requestId,sessionId,text'
          || typeof sessionId !== 'string' || sessionId.length > 128 || !SESSION_ID.test(sessionId)
          || typeof text !== 'string' || !text.trim() || text.length > 256 * 1024
          || typeof requestId !== 'string' || !REQUEST_ID.test(requestId)) {
          return sendJson(res, 400, { error: 'invalid_request' });
        }
        const digest = createHash('sha256').update(`${sessionId}\0${text}`).digest('hex');
        const running = inFlight.get(requestId);
        if (running) {
          if (running.digest !== digest) return sendJson(res, 409, { error: 'request_conflict' });
          const outcome = await running.promise;
          return sendJson(res, outcome.status, outcome.body);
        }
        const existing = ledger[requestId];
        if (existing) {
          if (existing.digest !== digest) return sendJson(res, 409, { error: 'request_conflict' });
          return sendJson(res, 200, existing.receipt);
        }
        const receipt = { sessionId, requestId, admission: 'unknown', delivery: 'unknown' };
        const previous = sessionQueues.get(sessionId) ?? Promise.resolve();
        const work = previous.then(async () => {
          const timestamp = Math.max(0, Math.trunc(now()));
          ledger[requestId] = { digest, receipt, recordedAt: timestamp };
          pruneLedger(timestamp);
          // Persist uncertainty before calling the host: a crash must never replay an input.
          try {
            await persistLedger();
          } catch (error) {
            delete ledger[requestId];
            throw error;
          }
          try {
            let timer;
            const result = await Promise.race([
              sessions.sendToSession({ sessionId, prompt: text, requestId }),
              new Promise((_, reject) => { timer = setTimeout(() => reject(new Error('Host outcome unknown')), submitTimeoutMs); }),
            ]).finally(() => clearTimeout(timer));
            if (result?.session?.sessionId === sessionId) {
              if (result.admission === 'accepted' && ['start_now', 'queued'].includes(result.delivery)) {
                receipt.admission = result.admission;
                receipt.delivery = result.delivery;
              } else if (result.admission === 'rejected' && result.delivery === 'none') {
                receipt.admission = 'rejected';
                receipt.delivery = 'none';
              }
            }
          } catch (error) {
            // These SDK guards reject before admission. Other exceptions are uncertain.
            if (['not-granted', 'not-declared', 'disposed', 'invalid-input'].includes(error?.code)) {
              receipt.admission = 'rejected';
              receipt.delivery = 'none';
            }
          }
          ledger[requestId].recordedAt = Math.max(0, Math.trunc(now()));
          await persistLedger();
          return { status: 200, body: receipt };
        });
        let tail;
        const settled = work.finally(() => {
          inFlight.delete(requestId);
          if (sessionQueues.get(sessionId) === tail) sessionQueues.delete(sessionId);
        });
        tail = settled.catch(() => {});
        sessionQueues.set(sessionId, tail);
        inFlight.set(requestId, { digest, promise: settled });
        const outcome = await settled;
        return sendJson(res, outcome.status, outcome.body);
      } catch (error) {
        if (error instanceof RequestError) return sendJson(res, error.status, { error: error.code });
        return sendJson(res, 500, { error: 'wake_outcome_unknown' });
      }
    },
  });

  try {
    await writeJsonFile(statePath, wakeDescriptor({ port, url, token }));
  } catch (error) {
    server.close();
    throw error;
  }

  return {
    url, token,
    async close() {
      removeDescriptorIfOwned(statePath, token);
      const closing = new Promise((resolve) => server.close(resolve));
      while (inFlight.size > 0) {
        await Promise.allSettled(Array.from(inFlight.values(), (item) => item.promise));
      }
      await saveQueue.catch(() => {});
      server.closeAllConnections();
      await closing;
    },
  };
}
