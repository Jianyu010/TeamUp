import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {mkdtemp, rm, writeFile} from 'node:fs/promises';
import {createServer} from 'node:net';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {fileURLToPath} from 'node:url';
import {once} from 'node:events';
import test from 'node:test';

test('desktop serves the complete renderer module graph, including session list logic', async () => {
  const dir = await mkdtemp(join(tmpdir(), 'teamup-bridge-'));
  const probe = createServer();
  await new Promise(r => probe.listen(0, '127.0.0.1', r));
  const port = probe.address().port;
  await new Promise(r => probe.close(r));
  await writeFile(join(dir, 'profile.json'), JSON.stringify({command:process.execPath,args:[],memberId:'20000000-0000-0000-0000-000000000000',port}));
  const child = spawn(process.execPath, [fileURLToPath(new URL('../../../../client/windows/desktop/bridge.mjs', import.meta.url)), dir], {stdio:['ignore','pipe','pipe']});
  try {
    await Promise.race([once(child.stdout, 'data'), once(child, 'exit').then(() => {throw new Error('bridge exited');})]);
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
  } finally {
    if (child.exitCode === null && child.signalCode === null) {
      const exited = once(child, 'exit');
      child.kill();
      await exited;
    }
    await rm(dir, {recursive:true, force:true});
  }
});
