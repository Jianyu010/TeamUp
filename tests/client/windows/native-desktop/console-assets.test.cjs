const test = require('node:test');
const assert = require('node:assert/strict');
const {mkdtemp, rm, writeFile} = require('node:fs/promises');
const {tmpdir} = require('node:os');
const {join} = require('node:path');
const {createConsoleHandler} = require('../../../../client/windows/native-desktop/console-protocol.cjs');

const consoleDir = process.env.TEAMUP_TEST_CONSOLE_ASSETS ||
  join(__dirname, '../../../../client/shared/src/teamup_client/console');

function request(path, method = 'GET') {
  const value = new Request('teamup://console' + path, {method});
  Object.defineProperty(value, 'initiatorOrigin', {value: 'teamup://console'});
  return value;
}

test('shared Console static dependency graph is served by the native protocol', async () => {
  const handler = createConsoleHandler(consoleDir, () => null);
  const pending = ['/'];
  const visited = new Set();
  while (pending.length) {
    const path = pending.pop();
    if (visited.has(path)) continue;
    const response = await handler(request(path));
    assert.equal(response.status, 200, path);
    visited.add(path);
    const type = response.headers.get('content-type');
    if (!type?.startsWith('text/')) continue;
    const source = await response.text();
    if (path === '/') {
      for (const match of source.matchAll(/<(?:script|link)\b[^>]*\b(?:src|href)=["']([^"']+)["']/gi)) {
        if (match[1].startsWith('/')) pending.push(match[1]);
      }
    } else if (/javascript/.test(type)) {
      for (const match of source.matchAll(/(?:\bfrom\s*|\bimport\s*(?:\(\s*)?)["']([^"']+)["']/g)) {
        const dependency = new URL(match[1], 'teamup://console' + path);
        assert.equal(dependency.origin, 'null'); // Node reports custom schemes as opaque.
        assert.equal(dependency.protocol, 'teamup:');
        assert.equal(dependency.host, 'console');
        pending.push(dependency.pathname);
      }
    } else if (/css/.test(type)) {
      for (const match of source.matchAll(/url\(\s*["']?([^"')]+)["']?\s*\)/g)) {
        const dependency = new URL(match[1], 'teamup://console' + path);
        if (dependency.protocol === 'teamup:' && dependency.host === 'console') pending.push(dependency.pathname);
      }
    }
  }
  assert.ok(visited.has('/console.js'));
});

test('settings module is served without exposing the privileged Settings API', async () => {
  const dir = await mkdtemp(join(tmpdir(), 'teamup-assets-'));
  try {
    await writeFile(join(dir, 'console-settings.mjs'), 'export const settings = true;');
    let calls = 0;
    const handler = createConsoleHandler(dir, () => null, () => {}, () => { calls++; });
    const module = await handler(request('/console-settings.mjs'));
    assert.equal(module.status, 200);
    assert.match(module.headers.get('content-type'), /javascript/);
    assert.match(await module.text(), /settings = true/);
    assert.equal((await handler(request('/api/settings', 'POST'))).status, 404);
    assert.equal((await handler(request('/api/settings'))).status, 404);
    assert.equal(calls, 0);
  } finally {
    await rm(dir, {recursive: true, force: true});
  }
});
