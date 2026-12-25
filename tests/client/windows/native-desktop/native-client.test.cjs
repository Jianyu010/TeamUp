const test=require('node:test');
const assert=require('node:assert/strict');
const http=require('node:http');
function waitFor(promise, ms=2000) {
  let timer;
  return Promise.race([promise, new Promise((_,reject)=>{timer=setTimeout(()=>reject(new Error('barrier timed out')),ms);})])
    .finally(()=>clearTimeout(timer));
}
const {NativeClients}=require('../../../../client/windows/native-desktop/native-client.cjs');

test('attachment stays in a private pipe and does not retry authorization denial or writes',async t=>{
  let attachments=0;
  let requests=0;
  const server=http.createServer((req,res)=>{
    requests++;
    assert.equal(req.headers.authorization,'Bearer '+'a'.repeat(43));
    res.writeHead(401,{'Content-Type':'application/json'});
    res.end(JSON.stringify({state:'unauthorized'}));
  });
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  t.after(()=>new Promise(resolve=>{server.closeAllConnections();server.close(resolve);}));
  const clients=new NativeClients('teamup-client.exe',async(exe,args,options)=>{
    attachments++;
    assert.equal(exe,'teamup-client.exe');
    assert.deepEqual(args,['console-endpoint','--config','private-profile.json']);
    assert.equal(options.windowsHide,true);
    return {stdout:`http://127.0.0.1:${server.address().port}/#${'a'.repeat(43)}\n`};
  });
  const profile={key:'worker',config:'private-profile.json'};
  const target=new URL('teamup://console/api/room?session=original');
  const read=await clients.call(profile,new Request(target),target);
  assert.equal(read.status,401);await read.body.cancel();
  assert.equal(attachments,1);assert.equal(requests,1);
  const write=await clients.call(profile,new Request(target,{method:'POST'}),target);
  assert.equal(write.status,401);await write.body.cancel();
  assert.equal(requests,2);assert.equal(attachments,1);
  clients.retain([]);
  assert.equal(clients.endpoints.size,0);
});


test('trusted expected member is sent on scoped requests without retry or renderer header trust',async t=>{
  const seen=[];
  const server=http.createServer((req,res)=>{
    seen.push(req.headers['x-teamup-expected-member']);
    res.writeHead(401,{'Content-Type':'application/json'});
    res.end(JSON.stringify({state:'unauthorized'}));
  });
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  t.after(()=>new Promise(resolve=>{server.closeAllConnections();server.close(resolve);}));
  const clients=new NativeClients('client',async()=>({stdout:`http://127.0.0.1:${server.address().port}/#${'a'.repeat(43)}`}));
  const inventory=new URL('teamup://console/api/workspace');
  const pending=clients.endpoint({key:'a',config:'a'});
  clients.inventoriedEndpoints.set('a',pending);
  const target=new URL('teamup://console/api/room?session=original');
  const request=new Request(target,{headers:{'X-TeamUp-Expected-Member':'untrusted'}});
  const response=await clients.call({key:'a',config:'a'},request,target,'expected');
  assert.equal(response.status,401);await response.body.cancel();
  assert.deepEqual(seen,['expected']);
});


test('a replaced attachment cannot use a previous capability observation',async()=>{
  const clients=new NativeClients('client',async()=>({stdout:`http://127.0.0.1:12345/#${'a'.repeat(43)}`}));
  const profile={key:'a',config:'a'};
  clients.inventoriedEndpoints.set('a',clients.endpoint(profile));
  clients.endpoints.delete('a');
  const target=new URL('teamup://console/api/room?session=original');
  await assert.rejects(()=>clients.call(profile,new Request(target),target,'expected'));
});


test('only an inventory advertising the guard attests an attachment',async t=>{
  let supported=false;
  const server=http.createServer((req,res)=>{
    if (req.url === '/api/workspace') assert.equal(req.headers['x-teamup-native-workspace'],'1');
    res.writeHead(200,{'Content-Type':'application/json'});
    res.end(JSON.stringify({expected_actor_supported:supported}));
  });
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  t.after(()=>new Promise(resolve=>{server.closeAllConnections();server.close(resolve);}));
  const clients=new NativeClients('client',async()=>({stdout:`http://127.0.0.1:${server.address().port}/#${'a'.repeat(43)}`}));
  const profile={key:'a',config:'a'};
  const inventory=new URL('teamup://console/api/workspace');
  const target=new URL('teamup://console/api/room?session=original');
  await (await clients.call(profile,new Request(inventory),inventory)).body.cancel();
  await assert.rejects(()=>clients.call(profile,new Request(target),target,'expected'));
  supported=true;
  await (await clients.call(profile,new Request(inventory),inventory)).body.cancel();
  assert.equal((await clients.call(profile,new Request(target),target,'expected')).status,200);
  supported=false;
  await (await clients.call(profile,new Request(inventory),inventory)).body.cancel();
  await assert.rejects(()=>clients.call(profile,new Request(target),target,'expected'));
});

test('oversized streamed POST is rejected before forwarding',async()=>{
  const {forward}=require('../../../../client/windows/native-desktop/console-protocol.cjs');
  let produced=0;
  const stream=new ReadableStream({pull(controller){ produced++; controller.enqueue(new Uint8Array(65536)); }});
  const target=new URL('teamup://console/api/room-board');
  const req=new Request(target,{method:'POST',body:stream,duplex:'half',headers:{'Content-Type':'application/json'}});
  const response=await forward(req,target,{port:1,token:'secret'});
  assert.equal(response.status,413);
  assert.ok(produced<=4);
});

test('fresh startup creates userData before Electron setPath',async t=>{
  const {mkdtemp,rm,readFile,stat}=require('node:fs/promises');
  const {tmpdir}=require('node:os');
  const {join}=require('node:path');
  const vm=require('node:vm');
  const root=await mkdtemp(join(tmpdir(),'teamup-first-launch-'));
  t.after(()=>rm(root,{recursive:true,force:true}));
  let chosen;
  const app={isPackaged:false,commandLine:{hasSwitch:()=>false,getSwitchValue:()=>''},getPath:name=>root,setName(){},setPath(_key,value){chosen=value; require('node:fs').statSync(value);},
    requestSingleInstanceLock:()=>false,quit(){}};
  const main=join(__dirname,'../../../../client/windows/native-desktop/main.cjs');
  const source=await readFile(main,'utf8');
  const localRequire=require('node:module').createRequire(main);
  vm.runInNewContext(source,{require:name=>name==='electron'?{app,protocol:{registerSchemesAsPrivileged(){}}}:localRequire(name),
    process,__dirname:require('node:path').dirname(main)});
  assert.equal(chosen,join(root,'TeamUpNativeDesktop'));
  assert.equal((await stat(chosen)).isDirectory(),true);
});

test('old failed request cannot evict an already replaced endpoint',async t=>{
  let closeOld, started;
  const reached=new Promise(resolve=>{started=resolve;});
  const server=http.createServer((req,res)=>{started(); closeOld=()=>req.socket.destroy();});
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  t.after(()=>new Promise(resolve=>{server.closeAllConnections();server.close(resolve);}));
  const clients=new NativeClients('client',async()=>({stdout:`http://127.0.0.1:${server.address().port}/#${'a'.repeat(43)}`}));
  const profile={key:'a',config:'a'};
  const old=clients.endpoint(profile);
  clients.inventoriedEndpoints.set('a',old);
  const target=new URL('teamup://console/api/room?session=original');
  const request=clients.call(profile,new Request(target),target,'expected');
  await waitFor(reached);
  const replacement=Promise.resolve({port:1,token:'new'});
  clients.endpoints.set('a',replacement);
  clients.inventoriedEndpoints.set('a',replacement);
  closeOld();
  await assert.rejects(request);
  assert.equal(clients.endpoints.get('a'),replacement);
  assert.equal(clients.inventoriedEndpoints.get('a'),replacement);
});

test('caller abort does not evict its healthy endpoint',async t=>{
  let started;
  const reached=new Promise(resolve=>{started=resolve;});
  const server=http.createServer((req,res)=>{started(); req.on('close',()=>res.end());});
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  t.after(()=>new Promise(resolve=>{server.closeAllConnections();server.close(resolve);}));
  const clients=new NativeClients('client',async()=>({stdout:`http://127.0.0.1:${server.address().port}/#${'a'.repeat(43)}`}));
  const profile={key:'a',config:'a'}, pending=clients.endpoint(profile);
  clients.inventoriedEndpoints.set('a',pending);
  const target=new URL('teamup://console/api/room?session=original'), controller=new AbortController();
  const result=clients.call(profile,new Request(target,{signal:controller.signal}),target,'expected');
  try { await waitFor(reached); } finally { controller.abort(); }
  await assert.rejects(result);
  assert.equal(clients.endpoints.get('a'),pending);
  assert.equal(clients.inventoriedEndpoints.get('a'),pending);
});

for (const denied of [401,502]) test(`inventory ${denied} clears only its endpoint for a later refresh without retry`,async t=>{
  let count=0, attachments=0;
  const server=http.createServer((req,res)=>{
    count++;
    res.writeHead(count===1?denied:200,{'Content-Type':'application/json'});
    res.end(JSON.stringify(count===1?{state:'unauthorized'}:{expected_actor_supported:true}));
  });
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  t.after(()=>new Promise(resolve=>{server.closeAllConnections();server.close(resolve);}));
  const clients=new NativeClients('client',async()=>{
    attachments++;
    return {stdout:`http://127.0.0.1:${server.address().port}/#${'a'.repeat(43)}`};
  });
  const profile={key:'a',config:'a'}, target=new URL('teamup://console/api/workspace');
  assert.equal((await clients.call(profile,new Request(target),target)).status,denied);
  assert.equal(count,1);assert.equal(attachments,1);
  assert.equal((await clients.call(profile,new Request(target),target)).status,200);
  assert.equal(count,2);assert.equal(attachments,2);
});

test('closed scoped socket reconnects through fresh attested inventory',async t=>{
  const {Workspaces}=require('../../../../client/windows/native-desktop/workspaces.cjs');
  const member='93e57f02-b2d7-4145-a968-9f0b60319c71', seen=[];
  const snapshot={sessions:[{id:'local',member_id:member,state:'ready'}],rooms:[],
    expected_actor_supported:true,room_history_epoch:'epoch'};
  const fresh=http.createServer((req,res)=>{
    seen.push('new:'+req.url);
    res.writeHead(200,{'Content-Type':'application/json'});
    res.end(JSON.stringify(req.url==='/api/workspace'?snapshot:{state:'ready'}));
  });
  const old=http.createServer((req,res)=>{
    seen.push('old:'+req.url);
    if(req.url.startsWith('/api/room?')) {req.socket.destroy();return;}
    res.writeHead(200,{'Content-Type':'application/json'});res.end(JSON.stringify(snapshot));
  });
  for(const server of [old,fresh]) await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  t.after(async()=>{for(const server of [old,fresh]) await new Promise(resolve=>server.close(resolve));});
  let attempts=0;
  const clients=new NativeClients('client',async()=>({stdout:`http://127.0.0.1:${(++attempts===1?old:fresh).address().port}/#${'a'.repeat(43)}`}));
  const profile={key:'profile',config:'config',name:'Profile'};
  const workspaces=new Workspaces([profile],(p,r,u,m,attachment)=>clients.call(p,r,u,m,attachment));
  const initial=await workspaces.workspace();
  const target=new URL('teamup://console/api/room?session='+initial.sessions[0].id);
  const response=await workspaces.handle(new Request(target),target);
  assert.equal(response.status,200);
  assert.equal((await response.json()).state,'ready');
  assert.equal(attempts,2);
  assert.ok(seen.indexOf('new:/api/workspace') < seen.findIndex(s=>s.startsWith('new:/api/room?')));
});

test('scoped request cannot use replacement attachment after another inventory',async()=>{
  const clients=new NativeClients('client',async()=>({stdout:`http://127.0.0.1:12345/#${'a'.repeat(43)}`}));
  const profile={key:'profile',config:'profile'};
  const old=clients.endpoint(profile);
  clients.inventoriedEndpoints.set(profile.key,old);
  clients.endpoints.delete(profile.key);
  const replacement=clients.endpoint(profile);
  clients.inventoriedEndpoints.set(profile.key,replacement);
  const target=new URL('teamup://console/api/room?session=original');
  await assert.rejects(()=>clients.call(profile,new Request(target),target,'expected',old),/Client changed/);
  assert.equal(clients.endpoints.get(profile.key),replacement);
});


test('abort during shared discovery stops only that caller and removes its listener',async t=>{
  let finish, attachments=0, requests=0;
  const server=http.createServer((req,res)=>{requests++;res.writeHead(200,{'Content-Type':'application/json'});res.end('{}');});
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  t.after(()=>new Promise(resolve=>{server.closeAllConnections();server.close(resolve);}));
  const clients=new NativeClients('client',()=>{attachments++;return new Promise(resolve=>{finish=resolve;});});
  const profile={key:'shared',config:'shared'}, target=new URL('teamup://console/api/workspace');
  const controller=new AbortController(), request=new Request(target,{signal:controller.signal});
  let added=0, removed=0;
  const add=request.signal.addEventListener.bind(request.signal), remove=request.signal.removeEventListener.bind(request.signal);
  request.signal.addEventListener=(...args)=>{if(args[0]==='abort') added++;return add(...args);};
  request.signal.removeEventListener=(...args)=>{if(args[0]==='abort') removed++;return remove(...args);};
  const cancelled=clients.call(profile,request,target);
  const remaining=clients.call(profile,new Request(target),target);
  const reason=new Error('caller cancelled');
  controller.abort(reason);
  await assert.rejects(waitFor(cancelled),error=>error===reason);
  assert.equal(added,1);assert.equal(removed,1);
  assert.equal(attachments,1);assert.equal(requests,0);
  finish({stdout:`http://127.0.0.1:${server.address().port}/#${'a'.repeat(43)}`});
  const response=await waitFor(remaining);
  assert.equal(response.status,200);await response.body.cancel();
  assert.equal(requests,1);assert.equal(attachments,1);assert.equal(removed,1);
});

test('failed discovery removes the abort listener and an aborted waiter handles late failure',async()=>{
  let fail;
  const clients=new NativeClients('client',()=>new Promise((_,reject)=>{fail=reject;}));
  const profile={key:'a',config:'a'}, target=new URL('teamup://console/api/workspace');
  const cancelledController=new AbortController(), cancelledRequest=new Request(target,{signal:cancelledController.signal});
  const waitingRequest=new Request(target);
  let added=0,removed=0;
  const add=waitingRequest.signal.addEventListener.bind(waitingRequest.signal), remove=waitingRequest.signal.removeEventListener.bind(waitingRequest.signal);
  waitingRequest.signal.addEventListener=(...args)=>{if(args[0]==='abort') added++;return add(...args);};
  waitingRequest.signal.removeEventListener=(...args)=>{if(args[0]==='abort') removed++;return remove(...args);};
  const cancelled=clients.call(profile,cancelledRequest,target);
  const waiting=clients.call(profile,waitingRequest,target);
  cancelledController.abort();
  await assert.rejects(waitFor(cancelled),{name:'AbortError'});
  fail(new Error('discovery failed'));
  await assert.rejects(waitFor(waiting),/Client unavailable/);
  assert.equal(added,1);assert.equal(removed,1);
  assert.equal(clients.endpoints.size,0);
  await new Promise(resolve=>setImmediate(resolve));
});


test('late discovery rejection after the only caller aborts is consumed',async()=>{
  let fail;
  const clients=new NativeClients('client',()=>new Promise((_,reject)=>{fail=reject;}));
  const target=new URL('teamup://console/api/workspace'), controller=new AbortController();
  const result=clients.call({key:'a',config:'a'},new Request(target,{signal:controller.signal}),target);
  controller.abort();
  await assert.rejects(waitFor(result),{name:'AbortError'});
  fail(new Error('late failure'));
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(clients.endpoints.size,0);
});
