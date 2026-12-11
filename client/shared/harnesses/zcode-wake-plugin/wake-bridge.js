import { createHash, randomBytes, timingSafeEqual } from 'node:crypto';
import { mkdir, open, readFile, rename, unlink } from 'node:fs/promises';
import { createServer } from 'node:http';
import { homedir } from 'node:os';
import { dirname, join } from 'node:path';

const SESSION_ID = /^(?:sess|session)_[A-Za-z0-9._-]+$/;
const REQUEST_ID = /^[a-f0-9]{64}$/;
const DEFAULT_MAX_RECEIPTS = 1000;
const DEFAULT_RECEIPT_TTL_MS = 7 * 24 * 60 * 60 * 1000;

async function fsyncDir(dir) {
  if (process.platform === 'win32') return;
  let handle;
  try {
    handle = await open(dir, 'r');
    await handle.sync();
  } catch {
    // Temp file is already fsynced and atomically renamed; do not undo a committed receipt.
  } finally {
    await handle?.close().catch(() => {});
  }
}

async function save(path, value) {
  const dir = dirname(path);
  await mkdir(dir, { recursive: true, mode: 0o700 });
  const temp = `${path}.${process.pid}.${randomBytes(8).toString('hex')}.tmp`;
  let renamed = false;
  try {
    const handle = await open(temp, 'wx', 0o600);
    try {
      await handle.writeFile(JSON.stringify(value), 'utf8');
      await handle.sync();
    } finally {
      await handle.close();
    }
    await rename(temp, path);
    renamed = true;
    await fsyncDir(dir);
  } finally {
    if (!renamed) await unlink(temp).catch(() => {});
  }
}

function respond(res, status, body) {
  res.writeHead(status, { 'content-type': 'application/json', 'cache-control': 'no-store' });
  res.end(JSON.stringify(body));
}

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
  const token = randomBytes(32).toString('base64url');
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
    const write = saveQueue.then(() => save(ledgerPath, snapshot));
    saveQueue = write.catch(() => {});
    return write;
  }

  const server = createServer(async (req, res) => {
    const auth = Buffer.from(req.headers.authorization || '');
    const expected = Buffer.from(`Bearer ${token}`);
    if (auth.length !== expected.length || !timingSafeEqual(auth, expected)) return respond(res, 401, { error: 'unauthorized' });
    if (req.url !== '/wake') return respond(res, 404, { error: 'not_found' });
    if (req.method !== 'POST') return respond(res, 405, { error: 'method_not_allowed' });
    try {
      let size = 0;
      const chunks = [];
      for await (const chunk of req) {
        size += chunk.length;
        if (size > 1024 * 1024) return respond(res, 413, { error: 'too_large' });
        chunks.push(chunk);
      }
      const body = JSON.parse(Buffer.concat(chunks).toString('utf8'));
      const { sessionId, text, requestId } = body || {};
      if (!body || Object.keys(body).sort().join() !== 'requestId,sessionId,text'
        || typeof sessionId !== 'string' || sessionId.length > 128 || !SESSION_ID.test(sessionId)
        || typeof text !== 'string' || !text.trim() || text.length > 256 * 1024
        || typeof requestId !== 'string' || !REQUEST_ID.test(requestId)) {
        return respond(res, 400, { error: 'invalid_request' });
      }
      const digest = createHash('sha256').update(`${sessionId}\0${text}`).digest('hex');
      const running = inFlight.get(requestId);
      if (running) {
        if (running.digest !== digest) return respond(res, 409, { error: 'request_conflict' });
        const outcome = await running.promise;
        return respond(res, outcome.status, outcome.body);
      }
      const existing = ledger[requestId];
      if (existing) {
        if (existing.digest !== digest) return respond(res, 409, { error: 'request_conflict' });
        return respond(res, 200, existing.receipt);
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
      return respond(res, outcome.status, outcome.body);
    } catch (error) {
      respond(res, error instanceof SyntaxError ? 400 : 500,
        { error: error instanceof SyntaxError ? 'invalid_request' : 'wake_outcome_unknown' });
    }
  });
  server.requestTimeout = 20000;
  await new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(0, '127.0.0.1', resolve);
  });
  const port = server.address().port;
  const url = `http://127.0.0.1:${port}/wake`;
  try {
    await save(statePath, { version: 1, lifecycleStatus: 'running', pid: process.pid, port, url, token });
  } catch (error) {
    server.close();
    throw error;
  }
  return {
    url, token,
    async close() {
      const current = await readFile(statePath, 'utf8').then(JSON.parse).catch(() => null);
      if (current?.token === token) await unlink(statePath).catch(() => {});
      const closing = new Promise(resolve => server.close(resolve));
      while (inFlight.size > 0) {
        await Promise.allSettled(Array.from(inFlight.values(), item => item.promise));
      }
      await saveQueue.catch(() => {});
      server.closeAllConnections();
      await closing;
    },
  };
}
