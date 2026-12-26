const test = require('node:test');
const assert = require('node:assert/strict');
const {mkdtemp, rm, writeFile} = require('node:fs/promises');
const http = require('node:http');
const {tmpdir} = require('node:os');
const {join} = require('node:path');
const {createConsoleHandler, forward} = require('../../../../client/windows/native-desktop/console-protocol.cjs');
const {Workspaces} = require('../../../../client/windows/native-desktop/workspaces.cjs');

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


test('transcripts are GET-only and named scoped writes keep protocol authorization', async t => {
  const seen = [];
  const server = http.createServer(async (req, res) => {
    let body = '';
    for await (const chunk of req) body += chunk;
    seen.push({method:req.method, path:req.url, body, authorization:req.headers.authorization, origin:req.headers.origin});
    const denied = req.url.startsWith('/api/child-rooms');
    res.writeHead(denied ? 403 : 200, {'Content-Type':'application/json'});
    res.end(JSON.stringify({state:denied ? 'forbidden' : 'ready'}));
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise(resolve => {server.closeAllConnections();server.close(resolve);}));
  const port = server.address().port;
  const handler = createConsoleHandler(consoleDir, () => ({port, token:'local-secret'}));
  const local = (path, method, origin = 'teamup://console', body) => {
    const req = new Request('teamup://console' + path, {method,
      headers:body ? {'Content-Type':'application/json'} : undefined,
      body:body ? JSON.stringify(body) : undefined});
    Object.defineProperty(req, 'initiatorOrigin', {value:origin});
    return req;
  };
  const query = '?session=actor&room=room';
  assert.equal((await handler(local('/api/room'+query, 'GET'))).status, 200);
  assert.equal((await handler(local('/api/room'+query, 'POST', undefined, {text:'not a Console route'}))).status, 404);
  assert.equal((await handler(local('/api/room-board'+query, 'POST', 'https://untrusted.example', {version:1}))).status, 403);
  assert.equal(seen.length, 1);
  const board = await handler(local('/api/room-board'+query, 'POST', undefined, {version:1, rules:'r', protocol:'p'}));
  assert.equal(board.status, 200);
  const child = await handler(local('/api/child-rooms'+query, 'POST', undefined, {name:'child', client_request_id:'id'}));
  assert.equal(child.status, 403);
  assert.equal((await child.json()).state, 'forbidden');
  assert.deepEqual(seen.map(item=>[item.method,item.path]), [
    ['GET','/api/room'+query], ['POST','/api/room-board'+query], ['POST','/api/child-rooms'+query],
  ]);
  assert.deepEqual(JSON.parse(seen[1].body), {version:1, rules:'r', protocol:'p'});
  assert.deepEqual(JSON.parse(seen[2].body), {name:'child', client_request_id:'id'});
  assert.ok(seen.every(item=>item.authorization==='Bearer local-secret' && item.origin===`http://127.0.0.1:${port}`));
});


test('scoped Board write carries the selected member guard and rejects a replaced actor', async t => {
  const member = '93e57f02-b2d7-4145-a968-9f0b60319c71';
  const room = '247629c4-8e54-4d0e-8b25-7a8c43bf85b2';
  const snapshot = {sessions:[{id:'local',label:'Agent',state:'ready',harness:'codex',member_id:member}],
    rooms:[{id:room,memberships:[{session:'local',member_id:member,membership_id:'one',current:1,acknowledged:1}]}],
    retired_sessions:[],expected_actor_supported:true,room_history_epoch:'epoch'};
  const writes = [];
  const server = http.createServer(async (req,res) => {
    const chunks=[];for await (const chunk of req) chunks.push(chunk);
    res.writeHead(200, {'Content-Type':'application/json'});
    if (req.url === '/api/workspace') return res.end(JSON.stringify(snapshot));
    writes.push({path:req.url, member:req.headers['x-teamup-expected-member'], body:Buffer.concat(chunks).toString()});
    res.end(JSON.stringify({state:'ready'}));
  });
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  t.after(()=>new Promise(resolve=>{server.closeAllConnections();server.close(resolve);}));
  const endpoint={port:server.address().port,token:'secret'};
  const workspace=new Workspaces([{key:'profile',name:'Profile'}], (_profile,req,url,expected)=>forward(req,url,endpoint,expected));
  const handler=createConsoleHandler(consoleDir,()=>null,()=>{},(req,url)=>workspace.handle(req,url));
  const data=await workspace.workspace();
  const path='/api/room-board?session='+data.sessions[0].id+'&room='+room;
  const post=()=>{
    const req=new Request('teamup://console'+path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({version:1,rules:'r',protocol:'p'})});
    Object.defineProperty(req,'initiatorOrigin',{value:'teamup://console'});
    return req;
  };
  assert.equal((await handler(post())).status,200);
  assert.equal(writes.length,1);
  assert.equal(writes[0].member,member);
  assert.equal(new URL(writes[0].path,'http://127.0.0.1').searchParams.get('session'),'local');
  snapshot.sessions[0].member_id='a4a4610b-42b2-45d3-9002-c4ee89fe3427';
  assert.equal((await handler(post())).status,409);
  assert.equal(writes.length,1);
});


test('login compatibility strips only a boolean remember without enabling native login', async t => {
  const bodies=[];
  const server=http.createServer(async (req,res)=>{
    const chunks=[];for await (const chunk of req) chunks.push(chunk);
    bodies.push(JSON.parse(Buffer.concat(chunks).toString()));
    res.writeHead(200,{'Content-Type':'application/json'});res.end(JSON.stringify({state:'ready'}));
  });
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  t.after(()=>new Promise(resolve=>{server.closeAllConnections();server.close(resolve);}));
  const target=new URL('teamup://console/api/login');
  const endpoint={port:server.address().port,token:'secret'};
  const make=body=>new Request(target,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  for (const remember of [undefined,false,true]) {
    const body={username:'u',password:'p'};
    if (remember !== undefined) body.remember=remember;
    assert.equal((await forward(make(body),target,endpoint)).status,200);
  }
  assert.deepEqual(bodies,[{username:'u',password:'p'},{username:'u',password:'p'},{username:'u',password:'p'}]);
  for (const remember of [null,0,1,'true',{},[]]) {
    assert.equal((await forward(make({username:'u',password:'p',remember}),target,endpoint)).status,400);
  }
  assert.equal((await forward(make({username:'u',password:'p',remember:true,remember_scope:'secret'}),target,endpoint)).status,400);
  assert.equal(bodies.length,3);
  const workspace=new Workspaces([],()=>{throw new Error('must not forward login');});
  const handler=createConsoleHandler(consoleDir,()=>null,()=>{},(req,url)=>workspace.handle(req,url));
  const login=make({username:'u',password:'p',remember:true});
  Object.defineProperty(login,'initiatorOrigin',{value:'teamup://console'});
  assert.equal((await handler(login)).status,409);
  assert.equal(bodies.length,3);
});

test('retired history gets the long read deadline without extending writes', async t => {
  const server=http.createServer((req,res)=>{
    req.resume();res.writeHead(200,{'Content-Type':'application/json'});res.end(JSON.stringify({state:'ready'}));
  });
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  t.after(()=>new Promise(resolve=>{server.closeAllConnections();server.close(resolve);}));
  const original=AbortSignal.timeout;
  const durations=[];
  AbortSignal.timeout=ms=>{durations.push(ms);return new AbortController().signal;};
  try {
    for (const [path,method] of [['/api/retired?session=actor','GET'],['/api/team?session=actor','GET'],['/api/retired?session=actor','POST']]) {
      const target=new URL('teamup://console'+path);
      const response=await forward(new Request(target,{method}),target,{port:server.address().port,token:'secret'});
      assert.equal(response.status,200);
    }
    assert.deepEqual(durations,[65000,20000,20000]);
  } finally {AbortSignal.timeout=original;}
});

test('member-scoped invitation, trusted-pool, and retention routes obey protocol method and origin checks', async () => {
  const seen=[];
  const handler=createConsoleHandler(consoleDir,()=>null,()=>{},async (request,target)=>{
    seen.push([request.method,target.pathname,target.search]);
    return Response.json({state:'ready'});
  });
  const local=(path,method='GET',origin='teamup://console')=>{
    const request=new Request('teamup://console'+path,{method,headers:method==='POST'?{'Content-Type':'application/json'}:undefined,
      body:method==='POST'?JSON.stringify({}):undefined});
    Object.defineProperty(request,'initiatorOrigin',{value:origin});
    return request;
  };
  const routes=[
    ['GET','/api/my-invitations?session=actor'],
    ['GET','/api/room-invitations?session=actor&room=room'],
    ['GET','/api/room-trusted-pool?session=actor&room=room'],
    ['GET','/api/private-retention-policy?session=actor'],
    ['GET','/api/room-visible-to?session=actor&room=room'],
    ['POST','/api/room-invitations/accept?session=actor&room=room&expected_member=member'],
    ['POST','/api/room-invitations/revoke?session=actor&room=room&expected_member=member'],
    ['POST','/api/room-trusted-pool/proposals?session=actor&room=room'],
    ['POST','/api/hidden-rooms?session=actor'],
  ];
  for(const [method,path] of routes) {
    assert.equal((await handler(local(path,method))).status,200,path);
  }
  assert.deepEqual(seen,routes.map(([method,path])=>[method,new URL('teamup://console'+path).pathname,
    new URL('teamup://console'+path).search]));
  assert.equal((await handler(local(routes[5][1],'POST','https://untrusted.example'))).status,403);
  assert.equal((await handler(local(routes[0][1],'GET','https://untrusted.example'))).status,403);
  assert.equal((await handler(local('/api/my-invitations?session=actor','POST'))).status,404);
  assert.equal((await handler(local('/api/room-invitations/accept?session=actor&room=room','GET'))).status,404);
  // This shell has no signed-in human route (client-console.md#hidden-rooms-795).
  for (const action of ['grant','revoke']) {
    assert.equal((await handler(local('/api/room-visible-to/'+action+'?room=room','POST'))).status,404);
  }
  assert.equal(seen.length,routes.length);
});
