// Shared loopback transport for the TeamUp wake plugins.
//
// A plugin keeps its own routes, request validation, host capability and
// outcome semantics. This module owns only the shell every plugin repeats: the
// per-process bearer token, request authentication, bounded JSON body reads,
// JSON responses, the loopback listener, and the version 1 wake descriptor
// that the Client adapters read.
//
// A plugin ships as a standalone package, so each one carries a byte-identical
// copy of this file as `loopback.js`. The copies are checked by
// tests/client/shared/harnesses/wake-loopback; copy this file over a plugin's
// copy after changing it.

import { randomBytes, timingSafeEqual } from 'node:crypto';
import { readFileSync, unlinkSync } from 'node:fs';
import { mkdir, open, rename, unlink } from 'node:fs/promises';
import { createServer } from 'node:http';
import { dirname } from 'node:path';

export const DESCRIPTOR_VERSION = 1;

/** A request the plugin must refuse before it reads any harness state. */
export class RequestError extends Error {
  constructor(status, code, message) {
    super(message);
    this.name = 'RequestError';
    this.status = status;
    this.code = code;
  }
}

export function newToken() {
  return randomBytes(32).toString('base64url');
}

export function isAuthorized(req, token) {
  const header = req.headers.authorization;
  if (typeof header !== 'string' || !header.startsWith('Bearer ')) return false;
  const given = Buffer.from(header.slice(7));
  const expected = Buffer.from(token);
  return given.length === expected.length && timingSafeEqual(given, expected);
}

export async function readJsonBody(req, maxBytes) {
  const chunks = [];
  let size = 0;
  for await (const chunk of req) {
    size += chunk.length;
    if (size > maxBytes) throw new RequestError(413, 'too_large', 'Request body too large');
    chunks.push(chunk);
  }
  try {
    return JSON.parse(Buffer.concat(chunks).toString('utf8'));
  } catch {
    throw new RequestError(400, 'invalid_request', 'Invalid JSON payload');
  }
}

export function sendJson(res, status, body) {
  res.writeHead(status, { 'content-type': 'application/json; charset=utf-8', 'cache-control': 'no-store' });
  res.end(JSON.stringify(body));
}

export function wakeUrl(host, port) {
  const hostPart = host.includes(':') && !host.startsWith('[') ? `[${host}]` : host;
  return `http://${hostPart}:${port}/wake`;
}

/** The version 1 descriptor fields the Client adapters validate. */
export function wakeDescriptor({ port, url, token, capabilities = [] }) {
  return {
    version: DESCRIPTOR_VERSION,
    lifecycleStatus: 'running',
    pid: process.pid,
    port,
    url,
    token,
    ...(capabilities.length > 0 && { capabilities: [...capabilities] }),
  };
}

async function fsyncDir(dir) {
  if (process.platform === 'win32') return;
  let handle;
  try {
    handle = await open(dir, 'r');
    await handle.sync();
  } catch {
    // The file is already fsynced and atomically renamed; do not undo a committed write.
  } finally {
    await handle?.close().catch(() => {});
  }
}

/** Replace `path` with compact JSON in one durable, atomic step. */
export async function writeJsonFile(path, value) {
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

/** Remove a descriptor only while this process still owns it. */
export function removeDescriptorIfOwned(statePath, token) {
  try {
    const current = JSON.parse(readFileSync(statePath, 'utf8'));
    if (current && current.pid === process.pid && current.token === token) unlinkSync(statePath);
  } catch {
    // A missing or already replaced descriptor is not ours to remove.
  }
}

export async function listen({ host = '127.0.0.1', port = 0, handler, requestTimeoutMs } = {}) {
  const server = createServer(handler);
  if (requestTimeoutMs !== undefined) server.requestTimeout = requestTimeoutMs;
  await new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(port, host, resolve);
  });
  const actualPort = server.address().port;
  return { server, port: actualPort, url: wakeUrl(host, actualPort) };
}
