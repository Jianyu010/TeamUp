import { createHash, randomBytes, timingSafeEqual } from 'node:crypto';
import { mkdir, readFile, rename, unlink, writeFile } from 'node:fs/promises';
import { createServer } from 'node:http';
import { homedir } from 'node:os';
import { dirname, join } from 'node:path';

const SESSION_ID = /^(?:sess|session)_[A-Za-z0-9._-]+$/;
const REQUEST_ID = /^[a-f0-9]{64}$/;

async function save(path, value) {
  await mkdir(dirname(path), { recursive: true, mode: 0o700 });
  const temp = `${path}.${process.pid}.${randomBytes(8).toString('hex')}.tmp`;
  try {
    await writeFile(temp, JSON.stringify(value), { mode: 0o600, flag: 'wx' });
    await rename(temp, path);
  } finally {
    await unlink(temp).catch(() => {});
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

export async function startWakeBridge(sessions, {
  statePath = join(homedir(), '.zcode', 'teamup-wake.state.json'),
  ledgerPath,
  submitTimeoutMs = 10000,
} = {}) {
  if (!ledgerPath || typeof sessions?.sendToSession !== 'function') throw new Error('Missing ZCode session capability or ledger path');
  let ledger;
  try { ledger = JSON.parse(await readFile(ledgerPath, 'utf8')); }
  catch (error) { if (error.code !== 'ENOENT') throw error; ledger = {}; }
  if (!ledger || typeof ledger !== 'object' || Array.isArray(ledger)) throw new Error('Invalid wake receipt ledger');
  for (const [requestId, entry] of Object.entries(ledger)) {
    if (!REQUEST_ID.test(requestId) || !entry || typeof entry !== 'object'
      || Object.keys(entry).sort().join() !== 'digest,receipt'
      || typeof entry.digest !== 'string' || !REQUEST_ID.test(entry.digest)
      || !validReceipt(entry.receipt, requestId)) throw new Error('Invalid wake receipt ledger');
  }
  const token = randomBytes(32).toString('base64url');
  let serial = Promise.resolve();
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
      const processWake = async () => {
        const existing = ledger[requestId];
        if (existing) {
          if (existing.digest !== digest) return respond(res, 409, { error: 'request_conflict' });
          return respond(res, 200, existing.receipt);
        }
        const receipt = { sessionId, requestId, admission: 'unknown', delivery: 'unknown' };
        ledger[requestId] = { digest, receipt };
        // Persist uncertainty before calling the host: a crash must never replay an input.
        await save(ledgerPath, ledger);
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
        await save(ledgerPath, ledger);
        return respond(res, 200, receipt);
      };
      const operation = serial.then(processWake);
      serial = operation.catch(() => {});
      await operation;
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
      server.closeAllConnections();
      await new Promise(resolve => server.close(resolve));
    },
  };
}
