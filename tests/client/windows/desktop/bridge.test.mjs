import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {mkdtemp, rm, writeFile} from 'node:fs/promises';
import {createServer} from 'node:net';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {fileURLToPath} from 'node:url';
import test from 'node:test';

const bridgePath = fileURLToPath(new URL('../../../../client/windows/desktop/bridge.mjs', import.meta.url));
const maxAttempts = 4;

async function freePort() {
  const probe = createServer();
  try {
    await new Promise((resolve, reject) => {
      probe.once('error', reject);
      probe.listen(0, '127.0.0.1', resolve);
    });
    return probe.address().port;
  } finally {
    if (probe.listening) await new Promise((resolve, reject) => probe.close(error => error ? reject(error) : resolve()));
  }
}

function startup(child, timeoutMs) {
  return new Promise((resolve, reject) => {
    let stderr = '';
    const timer = setTimeout(() => finish(new Error('bridge startup timed out')), timeoutMs);
    const onData = () => finish();
    const onError = error => finish(error);
    const onExit = (code, signal) => {
      const error = new Error(`bridge exited (${code ?? signal}): ${stderr}`);
      if (stderr.includes('EADDRINUSE')) error.code = 'EADDRINUSE';
      finish(error);
    };
    const onStderr = chunk => { stderr += chunk.toString(); };
    function finish(error) {
      clearTimeout(timer);
      child.stdout.off('data', onData);
      child.stderr.off('data', onStderr);
      child.stderr.resume();
      child.off('error', onError);
      child.off('close', onExit);
      if (error) reject(error); else resolve();
    }
    child.stdout.once('data', onData);
    child.stderr.on('data', onStderr);
    child.once('error', onError);
    child.once('close', onExit);
  });
}

async function stop(child) {
  if (!child || child.exitCode !== null || child.signalCode !== null || !child.pid) return;
  await new Promise((resolve, reject) => {
    let finalTimer;
    const timer = setTimeout(() => {
      child.kill('SIGKILL');
      finalTimer = setTimeout(() => reject(new Error('bridge did not exit after termination')), 5000);
    }, 5000);
    child.once('close', () => { clearTimeout(timer); clearTimeout(finalTimer); resolve(); });
    child.kill();
  });
}

async function withBridge(run, {port = freePort, launch = (dir) => spawn(process.execPath, [bridgePath, dir], {stdio:['ignore','pipe','pipe']}),
  write = writeFile, onDirectory = () => {}, timeout = 10000} = {}) {
  const dir = await mkdtemp(join(tmpdir(), 'teamup-bridge-'));
  let child;
  try {
    onDirectory(dir);
    for (let attempt = 0; attempt < maxAttempts; attempt++) {
      const selected = await port();
      await write(join(dir, 'profile.json'), JSON.stringify({command:process.execPath,args:[],memberId:'20000000-0000-0000-0000-000000000000',port:selected}));
      child = launch(dir);
      try {
        await startup(child, timeout);
      } catch (error) {
        await stop(child);
        child = null;
        if (error.code !== 'EADDRINUSE' || attempt === maxAttempts - 1) throw error;
        continue;
      }
      return await run(selected);
    }
  } finally {
    try { await stop(child); }
    finally { await rm(dir, {recursive:true, force:true}); }
  }
}

test('desktop serves the complete renderer module graph, including session list logic', async () => {
  await withBridge(async port => {
    const base = `http://127.0.0.1:${port}`;
    const desktop = await fetch(base + '/desktop');
    assert.equal(desktop.status, 200);
    const html = await desktop.text();
    const pending = [...html.matchAll(/<script[^>]+src="([^"]+)"/g)].map(m => m[1]);
    assert.ok(pending.includes('/console.js'));
    const visited = new Map();
    while (pending.length) {
      const path = pending.pop();
      if (visited.has(path)) continue;
      const response = await fetch(new URL(path, base));
      assert.equal(response.status, 200, path);
      assert.match(response.headers.get('content-type'), /javascript/);
      const source = await response.text();
      visited.set(path, source);
      for (const match of source.matchAll(/(?:from\s*|import\s*)["']([^"']+)["']/g)) {
        const dependency = new URL(match[1], new URL(path, base));
        assert.equal(dependency.origin, base);
        pending.push(dependency.pathname);
      }
    }
    assert.ok(visited.has('/console-sessions.mjs'));
    const module = await import('data:text/javascript;base64,' + Buffer.from(visited.get('/console-sessions.mjs')).toString('base64'));
    const sessions = Array.from({length: 25}, (_, i) => ({id:String(i),label:`Session ${i}`,harness:'codex',state:'ready'}));
    assert.equal(module.sessionPage({rooms:[], sessions}).sessions.length, 25);
  });
});

test('retries a port collision but does not retry other startup errors', async () => {
  const occupied = createServer();
  await new Promise(resolve => occupied.listen(0, '127.0.0.1', resolve));
  const taken = occupied.address().port;
  let calls = 0;
  try {
    await withBridge(async port => assert.notEqual(port, taken), {port: async () => ++calls === 1 ? taken : freePort()});
    assert.equal(calls, 2);
    calls = 0;
    await assert.rejects(withBridge(() => {}, {port: async () => {calls++; return taken;}}), {code:'EADDRINUSE'});
    assert.equal(calls, maxAttempts);
  } finally {
    await new Promise(resolve => occupied.close(resolve));
  }
  calls = 0;
  await assert.rejects(withBridge(() => {}, {port: async () => { calls++; return freePort(); },
    launch: () => spawn(process.execPath, ['-e', "console.error('invalid config');process.exit(2)"], {stdio:['ignore','pipe','pipe']})}), /invalid config/);
  assert.equal(calls, 1);
  calls = 0;
  await assert.rejects(withBridge(() => {const error = new Error('test failure'); error.code = 'EADDRINUSE'; throw error;},
    {port: async () => {calls++; return freePort();}}), /test failure/);
  assert.equal(calls, 1);
});

test('cleans temporary profiles on setup, spawn, and startup timeout errors', async () => {
  for (const options of [
    {write: async () => {throw new Error('write failed');}},
    {launch: () => {throw new Error('spawn failed');}},
    {launch: () => spawn(process.execPath, ['-e', 'setInterval(()=>{},1000)'], {stdio:['ignore','pipe','pipe']}), timeout: 100},
    {launch: () => spawn(join(tmpdir(), 'missing-teamup-test-executable'), [], {stdio:['ignore','pipe','pipe']})},
  ]) {
    let dir;
    await assert.rejects(withBridge(() => {}, {...options,onDirectory: value => {dir = value;}}));
    await assert.rejects(import('node:fs/promises').then(fs => fs.stat(dir)), {code:'ENOENT'});
  }
});
