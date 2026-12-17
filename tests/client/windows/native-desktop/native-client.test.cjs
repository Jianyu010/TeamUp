const test=require('node:test');
const assert=require('node:assert/strict');
const http=require('node:http');
const {NativeClients}=require('../../../../client/windows/native-desktop/native-client.cjs');

test('attachment stays in a private pipe, reconnects reads once and never replays a write',async t=>{
  let attachments=0;
  let requests=0;
  const server=http.createServer((req,res)=>{
    requests++;
    assert.equal(req.headers.authorization,'Bearer '+'a'.repeat(43));
    res.writeHead(401,{'Content-Type':'application/json'});
    res.end(JSON.stringify({state:'unauthorized'}));
  });
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  t.after(()=>new Promise(resolve=>server.close(resolve)));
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
  assert.equal(attachments,2);assert.equal(requests,2);
  const write=await clients.call(profile,new Request(target,{method:'POST'}),target);
  assert.equal(write.status,401);await write.body.cancel();
  assert.equal(requests,3);assert.equal(attachments,2);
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
  t.after(()=>new Promise(resolve=>server.close(resolve)));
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
  t.after(()=>new Promise(resolve=>server.close(resolve)));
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
