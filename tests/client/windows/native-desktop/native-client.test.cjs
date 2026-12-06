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
