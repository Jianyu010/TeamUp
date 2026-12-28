import assert from 'node:assert/strict';
import { existsSync } from 'node:fs';
import { mkdir, mkdtemp, readdir, readFile, rm, stat, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

import {
  DESCRIPTOR_VERSION,
  RequestError,
  isAuthorized,
  listen,
  newToken,
  readJsonBody,
  removeDescriptorIfOwned,
  sendJson,
  wakeDescriptor,
  wakeUrl,
  writeJsonFile,
} from '../../../../../client/shared/harnesses/wake-loopback/loopback.js';

const root = new URL('../../../../../', import.meta.url);
const source = fileURLToPath(new URL('client/shared/harnesses/wake-loopback/loopback.js', root));
const copies = [
  'client/shared/harnesses/dsh-wake-plugin/loopback.js',
  'client/shared/harnesses/zcode-wake-plugin/loopback.js',
];

function request(...parts) {
  const reader = { read: 0 };
  reader.stream = (async function* () {
    for (const part of parts) {
      reader.read += 1;
      yield Buffer.from(part);
    }
  })();
  return reader;
}

async function temporaryDirectory() {
  const directory = await mkdtemp(join(tmpdir(), 'wake-loopback-'));
  return { directory, cleanup: () => rm(directory, { recursive: true, force: true }) };
}

test('every plugin carries the current shared source', async () => {
  const canonical = await readFile(source, 'utf8');
  for (const copy of copies) {
    assert.equal(
      await readFile(new URL(copy, root), 'utf8'),
      canonical,
      `${copy} is out of date; copy ${source} over it`,
    );
  }
});

test('newToken issues a distinct 256-bit bearer per process', () => {
  const token = newToken();
  assert.match(token, /^[A-Za-z0-9_-]{43}$/);
  assert.notEqual(newToken(), token);
});

test('isAuthorized accepts only the exact bearer', () => {
  const token = newToken();
  assert.equal(isAuthorized({ headers: { authorization: `Bearer ${token}` } }, token), true);
  const refused = [
    undefined,
    '',
    token,
    `Bearer ${token}x`,
    `Bearer ${token.slice(1)}`,
    `Bearer  ${token}`,
    `bearer ${token}`,
    `Basic ${token}`,
    42,
  ];
  for (const authorization of refused) {
    assert.equal(isAuthorized({ headers: { authorization } }, token), false, String(authorization));
  }
});

test('readJsonBody parses a body within the byte budget', async () => {
  assert.deepEqual(await readJsonBody(request('{"a":', '1}').stream, 16), { a: 1 });
});

test('readJsonBody refuses an oversized body without reading the rest', async () => {
  const reader = request('{"a":', '"bbbbbbbbbb"', '"ignored"}');
  await assert.rejects(readJsonBody(reader.stream, 8), (error) => {
    assert.ok(error instanceof RequestError);
    assert.equal(error.status, 413);
    assert.equal(error.code, 'too_large');
    assert.equal(error.message, 'Request body too large');
    return true;
  });
  assert.equal(reader.read, 2);
});

test('readJsonBody reports a malformed or empty body as an invalid request', async () => {
  for (const body of [request('{').stream, request('').stream]) {
    await assert.rejects(readJsonBody(body, 64), (error) => {
      assert.ok(error instanceof RequestError);
      assert.equal(error.status, 400);
      assert.equal(error.code, 'invalid_request');
      assert.equal(error.message, 'Invalid JSON payload');
      return true;
    });
  }
});

test('sendJson writes one no-store JSON response', () => {
  const response = {
    status: undefined,
    headers: undefined,
    payload: undefined,
    writeHead(status, headers) {
      this.status = status;
      this.headers = headers;
    },
    end(payload) {
      this.payload = payload;
    },
  };
  sendJson(response, 418, { ok: false, error: 'teapot' });
  assert.equal(response.status, 418);
  assert.deepEqual(response.headers, {
    'content-type': 'application/json; charset=utf-8',
    'cache-control': 'no-store',
  });
  assert.deepEqual(JSON.parse(response.payload), { ok: false, error: 'teapot' });
});

test('wakeUrl brackets an IPv6 host', () => {
  assert.equal(wakeUrl('127.0.0.1', 1234), 'http://127.0.0.1:1234/wake');
  assert.equal(wakeUrl('localhost', 1234), 'http://localhost:1234/wake');
  assert.equal(wakeUrl('::1', 1234), 'http://[::1]:1234/wake');
  assert.equal(wakeUrl('[::1]', 1234), 'http://[::1]:1234/wake');
});

test('wakeDescriptor keeps the version 1 fields the Client adapters validate', () => {
  const token = 't'.repeat(43);
  const descriptor = wakeDescriptor({ port: 4321, url: 'http://127.0.0.1:4321/wake', token });
  assert.deepEqual(Object.keys(descriptor), ['version', 'lifecycleStatus', 'pid', 'port', 'url', 'token']);
  assert.deepEqual(descriptor, {
    version: 1,
    lifecycleStatus: 'running',
    pid: process.pid,
    port: 4321,
    url: 'http://127.0.0.1:4321/wake',
    token,
  });
  assert.equal(DESCRIPTOR_VERSION, 1);

  const capabilities = ['tracked-queue-v1'];
  const tracked = wakeDescriptor({ port: 1, url: 'http://127.0.0.1:1/wake', token, capabilities });
  assert.deepEqual(tracked.capabilities, ['tracked-queue-v1']);
  capabilities.push('later');
  assert.deepEqual(tracked.capabilities, ['tracked-queue-v1']);
  assert.equal(
    wakeDescriptor({ port: 1, url: 'http://127.0.0.1:1/wake', token, capabilities: [] }).capabilities,
    undefined,
  );
});

test('writeJsonFile replaces a file atomically and leaves no temporary file', async () => {
  const { directory, cleanup } = await temporaryDirectory();
  try {
    const path = join(directory, 'nested', 'teamup-wake.state.json');
    await writeJsonFile(path, { version: 1 });
    await writeJsonFile(path, { version: 1, port: 2 });
    assert.equal(await readFile(path, 'utf8'), '{"version":1,"port":2}');
    assert.deepEqual(await readdir(join(directory, 'nested')), ['teamup-wake.state.json']);
    if (process.platform !== 'win32') {
      assert.equal((await stat(path)).mode & 0o777, 0o600);
      assert.equal((await stat(join(directory, 'nested'))).mode & 0o777, 0o700);
    }
  } finally {
    await cleanup();
  }
});

test('writeJsonFile leaves the previous file intact when the replace fails', async () => {
  const { directory, cleanup } = await temporaryDirectory();
  try {
    const path = join(directory, 'target');
    await mkdir(path);
    await assert.rejects(writeJsonFile(path, { version: 1 }));
    assert.deepEqual(await readdir(directory), ['target']);
  } finally {
    await cleanup();
  }
});

test('removeDescriptorIfOwned removes only this process descriptor', async () => {
  const { directory, cleanup } = await temporaryDirectory();
  try {
    const path = join(directory, 'teamup-wake.state.json');
    await writeFile(path, JSON.stringify({ pid: process.pid, token: 'other' }));
    removeDescriptorIfOwned(path, 'mine');
    assert.equal(existsSync(path), true);

    await writeFile(path, JSON.stringify({ pid: process.pid + 1, token: 'mine' }));
    removeDescriptorIfOwned(path, 'mine');
    assert.equal(existsSync(path), true);

    await writeFile(path, 'not json');
    removeDescriptorIfOwned(path, 'mine');
    assert.equal(existsSync(path), true);

    await writeFile(path, JSON.stringify({ pid: process.pid, token: 'mine' }));
    removeDescriptorIfOwned(path, 'mine');
    assert.equal(existsSync(path), false);

    removeDescriptorIfOwned(path, 'mine');
    assert.equal(existsSync(path), false);
  } finally {
    await cleanup();
  }
});

test('listen serves the handler on loopback and reports the wake URL', async () => {
  const { server, port, url } = await listen({
    requestTimeoutMs: 1234,
    handler: (req, res) => sendJson(res, 200, { ok: true }),
  });
  try {
    assert.equal(url, `http://127.0.0.1:${port}/wake`);
    assert.equal(server.requestTimeout, 1234);
    const response = await fetch(url, { method: 'POST' });
    assert.equal(response.status, 200);
    assert.deepEqual(await response.json(), { ok: true });
  } finally {
    server.closeAllConnections();
    await new Promise((resolve) => server.close(resolve));
  }
});

test('listen rejects a port that is already in use', async () => {
  const { server, port } = await listen({ handler: (req, res) => sendJson(res, 200, { ok: true }) });
  try {
    await assert.rejects(listen({ port, handler: (req, res) => sendJson(res, 200, { ok: true }) }));
  } finally {
    server.closeAllConnections();
    await new Promise((resolve) => server.close(resolve));
  }
});
