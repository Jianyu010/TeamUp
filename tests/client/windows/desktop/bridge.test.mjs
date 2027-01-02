import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {request} from 'node:http';
import {mkdtemp, readFile, rm, writeFile} from 'node:fs/promises';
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

// One POST to the bridge; without `length` Node frames the body as chunked.
function post(port, token, path, text, {length = false} = {}) {
  return new Promise((resolve, reject) => {
    const headers = {origin:`http://127.0.0.1:${port}`, 'x-teamup-local':token, 'content-type':'application/json'};
    if (length) headers['content-length'] = Buffer.byteLength(text);
    const req = request({host:'127.0.0.1', port, path, method:'POST', headers}, res => {
      let data = '';
      res.on('data', chunk => { data += chunk; });
      res.on('end', () => resolve({status:res.statusCode, body:JSON.parse(data), chunked:!length}));
    });
    req.once('error', reject);
    if (length) req.end(text); else { req.write(text); req.end(); }
  });
}

// A stand-in MCP server: answers every tool call and appends its name and arguments to a log.
const fakeMcp = `
import {appendFileSync} from 'node:fs';
let text = '';
process.stdin.setEncoding('utf8').on('data', data => {
  text += data;
  let end;
  while ((end = text.indexOf('\\n')) >= 0) {
    const row = JSON.parse(text.slice(0, end)); text = text.slice(end + 1);
    if (row.method === 'initialize') process.stdout.write(JSON.stringify({jsonrpc:'2.0',id:row.id,result:{}}) + '\\n');
    if (row.method !== 'tools/call') continue;
    const {name, arguments:args} = row.params;
    appendFileSync(process.argv[2], JSON.stringify([name, args]) + '\\n');
    const data = name === 'teamup_list_rooms' ? {rooms:[{room_id:'10000000-0000-0000-0000-000000000000',name:'Room'}]} : name === 'teamup_find_members' ? {members:[]}
      : {task_id:args.task_id, status:'finished', outcome:args.outcome ?? null};
    process.stdout.write(JSON.stringify({jsonrpc:'2.0',id:row.id,result:{structuredContent:data,
      content:[{type:'text',text:JSON.stringify(data)}]}}) + '\\n');
  }
});
`;

test('a close is read and refused or forwarded however the request is framed, never downgraded to a plain finish', async () => {
  let token, log;
  const launch = dir => {
    const child = spawn(process.execPath, [bridgePath, dir], {stdio:['ignore','pipe','pipe']});
    child.stdout.on('data', chunk => { token ??= /#([0-9a-f]{64})/.exec(chunk.toString())?.[1]; });
    return child;
  };
  const write = async (path, profile) => {
    const dir = join(path, '..');
    log = join(dir, 'calls.jsonl');
    await writeFile(join(dir, 'mcp.mjs'), fakeMcp);
    await writeFile(log, '');
    await writeFile(path, JSON.stringify({...JSON.parse(profile), args:[join(dir, 'mcp.mjs'), log]}));
  };
  const finishes = async () => (await readFile(log, 'utf8')).split('\n').filter(Boolean).map(line => JSON.parse(line))
    .filter(([name]) => name === 'teamup_finish_task').map(([, args]) => args);
  await withBridge(async port => {
    assert.match(token, /^[0-9a-f]{64}$/);
    const target = {room_id:'10000000-0000-0000-0000-000000000000', task_id:'40000000-0000-4000-8000-000000000000'};
    const finish = `/api/tasks/${target.task_id}/finish?session=local-mcp&room=${target.room_id}`;
    const refused = {status:400, body:{state:'invalid_request'}};
    for (const text of ['{', '{"outcome":"stale"}', '{"outcome":"stale","outcome_reason":"Owner left"}', '[]', '"stale"']) {
      // Sent chunked there is no Content-Length; the close must still be read and refused.
      const {chunked, ...answer} = await post(port, token, finish, text);
      assert.equal(chunked, true);
      assert.deepEqual(answer, refused, 'chunked ' + text);
      const {chunked:_, ...sized} = await post(port, token, finish, text, {length:true});
      assert.deepEqual(sized, refused, 'sized ' + text);
    }
    assert.deepEqual(await finishes(), []);
    // A valid close arrives whole under either framing.
    const close = {outcome:'stale', outcome_reason:'Owner left', expected_version:4};
    for (const length of [false, true]) {
      const sent = await post(port, token, finish, JSON.stringify(close), {length});
      assert.deepEqual([sent.status, sent.body.state, sent.body.task.outcome], [200, 'ready', 'stale']);
    }
    assert.deepEqual(await finishes(), [{...target, ...close}, {...target, ...close}]);
    // Only a request with no bytes is the plain finish.
    const plain = await post(port, token, finish, '', {length:true});
    assert.equal(plain.status, 200);
    assert.deepEqual((await finishes()).at(-1), target);
  }, {launch, write});
});

test('a refused command carries both action flags to the page and never the reference', async () => {
  // docs/modules/mcp-client-v1.md, "Results" (#1001). A stand-in MCP server refuses each finish
  // with the next disposition of the list.
  const known = {state:'unknown', reason:'outcome_unknown', holds_slot:true, can_retry:true};
  const reference = 'a4f0c2f1-6b7e-4d3a-9f1a-2b3c4d5e6f70';
  const none = {can_withdraw:false, can_stop_trying:false};
  const cases = [
    [{...none, operation_ref:reference}, none],
    [{operation_ref:reference}, none],  // An older Client sends neither flag.
    [{can_withdraw:false}, none],
    [{can_stop_trying:false}, none],
    [{can_withdraw:'true', can_stop_trying:1}, none],
    [{can_withdraw:null, can_stop_trying:{}}, none],
    // Each flag is read from its own field.
    [{can_withdraw:true, can_stop_trying:false}, {can_withdraw:true, can_stop_trying:false}],
    [{can_stop_trying:true}, {can_withdraw:false, can_stop_trying:true}],
  ];
  const refusing = `
import {readFileSync, writeFileSync} from 'node:fs';
let text = '';
process.stdin.setEncoding('utf8').on('data', data => {
  text += data;
  let end;
  while ((end = text.indexOf('\\n')) >= 0) {
    const row = JSON.parse(text.slice(0, end)); text = text.slice(end + 1);
    const answer = result => process.stdout.write(JSON.stringify({jsonrpc:'2.0',id:row.id,result}) + '\\n');
    if (row.method === 'initialize') answer({});
    if (row.method !== 'tools/call') continue;
    if (row.params.name !== 'teamup_finish_task') {
      answer({structuredContent:row.params.name === 'teamup_list_rooms'
        ? {rooms:[{room_id:'10000000-0000-0000-0000-000000000000',name:'Room'}]} : {members:[]}, content:[]});
      continue;
    }
    const [disposition, ...rest] = JSON.parse(readFileSync(process.argv[2], 'utf8'));
    writeFileSync(process.argv[2], JSON.stringify(rest));
    answer({isError:true, _meta:{disposition}, content:[{type:'text',text:'command_outcome_unknown: Unknown.'}]});
  }
});
`;
  let token;
  const launch = dir => {
    const child = spawn(process.execPath, [bridgePath, dir], {stdio:['ignore','pipe','pipe']});
    child.stdout.on('data', chunk => { token ??= /#([0-9a-f]{64})/.exec(chunk.toString())?.[1]; });
    return child;
  };
  const write = async (path, profile) => {
    const dir = join(path, '..'), answers = join(dir, 'answers.json');
    await writeFile(join(dir, 'mcp.mjs'), refusing);
    await writeFile(answers, JSON.stringify(cases.map(([sent]) => ({...known, ...sent}))));
    await writeFile(path, JSON.stringify({...JSON.parse(profile), args:[join(dir, 'mcp.mjs'), answers]}));
  };
  await withBridge(async port => {
    const finish = '/api/tasks/40000000-0000-4000-8000-000000000000/finish?session=local-mcp&room=10000000-0000-0000-0000-000000000000';
    for (const [sent, flags] of cases) {
      const {body} = await post(port, token, finish, '', {length:true});
      assert.deepEqual(body, {state:'command_outcome_unknown', disposition:{...known, ...flags}}, JSON.stringify(sent));
    }
  }, {launch, write});
});
