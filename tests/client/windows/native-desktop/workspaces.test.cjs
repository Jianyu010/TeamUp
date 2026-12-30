const test = require('node:test');
const assert = require('node:assert/strict');
const {Workspaces} = require('../../../../client/windows/native-desktop/workspaces.cjs');
const {createConsoleHandler} = require('../../../../client/windows/native-desktop/console-protocol.cjs');
function waitFor(promise, ms=2000) {
  let timer;
  return Promise.race([promise, new Promise((_,reject)=>{timer=setTimeout(()=>reject(new Error('barrier timed out')),ms);})])
    .finally(()=>clearTimeout(timer));
}
const ROOM = '247629c4-8e54-4d0e-8b25-7a8c43bf85b2';
const MEMBER_A = '93e57f02-b2d7-4145-a968-9f0b60319c71';
const MEMBER_B = 'a4a4610b-42b2-45d3-9002-c4ee89fe3427';
const SUCCESSOR = '1fb1fae4-88ac-4bb8-aec1-be36cb403825';
function request(path,method='GET',body,origin='teamup://console') {
  const value=new Request('teamup://console'+path,{method,headers:body?{'Content-Type':'application/json'}:{},body:body?JSON.stringify(body):undefined});
  Object.defineProperty(value,'initiatorOrigin',{value:origin});
  return value;
}
function setup() {
  const profiles=[{key:'lead',name:'Lead',secret:'private-owner-a'},{key:'worker',name:'Worker',secret:'private-owner-b'}];
  const snapshots=new Map(profiles.map((p,i)=>[p.key,{
    sessions:[{id:'same-local-id',label:p.name,state:'ready',harness:'codex',member_id:i?MEMBER_B:MEMBER_A}],
    rooms:[{id:ROOM,name:'Shared',latest_message_id:i?'9223372036854775806':'1',leadership_epoch:i+1,
      memberships:[{session:'same-local-id',acknowledged:2,current:2}]}],
    retired_sessions:[],directory_available:true,expected_actor_supported:true,room_history_epoch:"epoch-1",
  }]));
  const calls=[];const failures=new Set();
  const call=async(profile,req,target,expectedMember)=>{
    calls.push({profile:profile.key,path:target.pathname,session:target.searchParams.get('session'),method:req.method,
      search:target.search,expectedMember,body:req.method==='POST'?await req.json():null});
    if(failures.has(profile.key)) throw new Error('unavailable');
    if(target.pathname==='/api/workspace') return Response.json(snapshots.get(profile.key));
    return Response.json({state:'ready',source:profile.key,session:target.searchParams.get('session')});
  };
  const workspaces=new Workspaces(profiles,call);
  const handler=createConsoleHandler(__dirname,()=>null,()=>{},(req,target)=>workspaces.handle(req,target));
  return {workspaces,handler,snapshots,calls,failures};
}
test('one inventory merges rooms and namespaces colliding local session IDs',async()=>{
  const {workspaces}=setup();const data=await workspaces.workspace();
  assert.equal(data.native_shell,true);
  assert.equal(data.sessions.length,2);assert.equal(new Set(data.sessions.map(s=>s.id)).size,2);
  assert.equal(data.rooms.length,1);assert.equal(data.rooms[0].memberships.length,2);
  assert.deepEqual(new Set(data.rooms[0].memberships.map(m=>m.session)),new Set(data.sessions.map(s=>s.id)));
  assert.equal(data.rooms[0].latest_message_id,'9223372036854775806');
  assert.equal(data.rooms[0].leadership_epoch,2);
  assert.equal(JSON.stringify(data).includes('private-owner'),false);
});
test('the merged Workspace says for each profile when its session may be missing only for now',async()=>{
  const {workspaces,snapshots,failures}=setup();
  const worker=(await workspaces.workspace()).sessions.find(s=>s.label==='Worker').profile;
  const pending=async()=>{
    const {profiles,sessions}=await workspaces.workspace();
    assert.equal(profiles.length,2);
    assert.equal(sessions.some(s=>s.label==='Lead'&&profiles.find(p=>p.id===s.profile).pending),false);
    assert.equal(JSON.stringify(profiles).includes('worker'),false);  // Opaque, like the session IDs.
    return profiles.find(p=>p.id===worker).pending;
  };
  assert.equal(await pending(),false);
  snapshots.get('worker').bindings_pending=true;
  assert.equal(await pending(),true);
  delete snapshots.get('worker').bindings_pending;
  Object.assign(snapshots.get('worker').sessions[0],{state:'unavailable',member_id:null});
  assert.equal(await pending(),true);
  snapshots.get('worker').sessions=[];
  assert.equal(await pending(),false);
  failures.add('worker');
  assert.equal(await pending(),true);
});
test('selecting a worker forwards its exact original session and never writes through the lead',async()=>{
  const {workspaces,handler,calls}=setup();const data=await workspaces.workspace();
  const worker=data.sessions.find(s=>s.label==='Worker');
  const response=await handler(request('/api/room-board?session='+worker.id+'&room='+ROOM,'POST',{rules:'test',protocol:'test'}));
  assert.equal(response.status,200);
  const writes=calls.filter(c=>c.method==='POST');
  assert.equal(writes.length,1);assert.equal(writes[0].profile,'worker');assert.equal(writes[0].session,'same-local-id');
  assert.equal(writes[0].expectedMember,MEMBER_B);
});
test('a changed member binding blocks a stale write before reaching the provider',async()=>{
  const {workspaces,handler,snapshots,calls}=setup();const first=await workspaces.workspace();
  const worker=first.sessions.find(s=>s.label==='Worker');
  snapshots.get('worker').sessions[0].member_id=SUCCESSOR;
  const response=await handler(request('/api/room-board?session='+worker.id+'&room='+ROOM,'POST',{rules:'test',protocol:'test'}));
  assert.equal(response.status,409);assert.equal((await response.json()).state,'membership_changed');
  assert.equal(calls.filter(c=>c.method==='POST').length,0);
  const fresh=await workspaces.workspace();assert.notEqual(fresh.sessions.find(s=>s.label==='Worker').id,worker.id);
  assert.equal((await handler(request('/api/room?session='+worker.id+'&room='+ROOM))).status,404);
});
test('revocation removes only that source and never borrows another source for a stale ID',async()=>{
  const {workspaces,handler,snapshots,calls}=setup();const first=await workspaces.workspace();
  const worker=first.sessions.find(s=>s.label==='Worker');
  snapshots.get('worker').sessions=[];snapshots.get('worker').rooms[0].memberships=[];
  const fresh=await workspaces.workspace();assert.equal(fresh.sessions.length,1);assert.equal(fresh.rooms[0].memberships.length,1);
  const before=calls.length;assert.equal((await handler(request('/api/room?session='+worker.id+'&room='+ROOM))).status,404);
  assert.equal(calls.length,before);
});
test('one unavailable source keeps the other source usable without retaining a stale actor route',async()=>{
  const {workspaces,handler,failures}=setup();const first=await workspaces.workspace();
  const worker=first.sessions.find(s=>s.label==='Worker');failures.add('worker');
  const fresh=await workspaces.workspace();assert.equal(fresh.sessions.filter(s=>s.state==='ready').length,1);
  assert.equal((await handler(request('/api/room?session='+worker.id+'&room='+ROOM))).status,404);
  failures.add('lead');await assert.rejects(()=>workspaces.workspace());
});
test('untrusted origins and unknown API paths cannot invoke the owner-side router',async()=>{
  const {handler,calls}=setup();
  assert.equal((await handler(request('/api/workspace','GET',undefined,'https://untrusted.example'))).status,403);
  assert.equal((await handler(request('/api/private-secret'))).status,404);
  assert.equal(calls.length,0);
});

test('the owner release routes are refused in the native Windows app in this version',async()=>{
  // #951: no allowlist entry, so neither reading nor writing the setting nor the two session
  // routes reaches a profile's Client; the Workspace shows no setting and no button there.
  const {handler,calls}=setup();
  const expected='expected_member=01234567-89ab-4cde-8123-456789abcdef';
  const routes=[
    ['/api/codex-owner-release','GET',undefined],
    ['/api/codex-owner-release','POST',JSON.stringify({enabled:true})],
    [`/api/sessions/release-review?session=local&${expected}`,'POST','{}'],
    [`/api/sessions/release-chat?session=local&${expected}`,'POST',JSON.stringify({token:'0123456789abcdef'.repeat(4),no_turn_running:true,responsibility:true})],
  ];
  for(const [path,method,body] of routes){
    assert.equal((await handler(request(path,method,body))).status,404,path);
  }
  assert.equal(calls.length,0);
});

test('an all-source outage retains the unpublished route but cannot dispatch it',async()=>{
  const {workspaces,handler,failures,snapshots,calls}=setup();
  const first=await workspaces.workspace();
  failures.add('lead');failures.add('worker');
  await assert.rejects(()=>workspaces.workspace());
  assert.equal((await handler(request('/api/room?session='+first.sessions[0].id))).status,503);
  failures.clear();
  snapshots.get('lead').sessions[0].member_id=SUCCESSOR;
  assert.equal((await handler(request('/api/room?session='+first.sessions[0].id))).status,409);
  assert.equal(calls.filter(c=>c.path==='/api/room').length,0);
  snapshots.get('lead').sessions[0].member_id=MEMBER_A;
  await workspaces.workspace();
  assert.equal((await handler(request('/api/room?session='+first.sessions[0].id))).status,200);
  workspaces.profiles=async()=>[];
  const empty=await workspaces.workspace();
  assert.deepEqual(empty.sessions,[]); assert.deepEqual(empty.rooms,[]);
  assert.equal((await handler(request('/api/room?session='+first.sessions[0].id))).status,404);
});

test('a stale read cannot silently use a replacement member at the same local ID',async()=>{
  const {workspaces,handler,snapshots,calls}=setup();
  const first=await workspaces.workspace();
  const worker=first.sessions.find(s=>s.label==='Worker');
  snapshots.get('worker').sessions[0].member_id=SUCCESSOR;
  const response=await handler(request('/api/room?session='+worker.id+'&room='+ROOM));
  assert.equal(response.status,409);
  assert.equal(calls.filter(c=>c.path==='/api/room').length,0);
});

test('a removed profile cannot publish a late inventory',async()=>{
  const profiles=[{key:'worker',name:'Worker'}];
  let release;
  const wait=new Promise(resolve=>{release=resolve;});
  const workspaces=new Workspaces(async()=>[...profiles],async()=>{
    await waitFor(wait);
    return Response.json({sessions:[{id:'late',state:'ready'}],rooms:[]});
  });
  const pending=workspaces.workspace();
  profiles.length=0;
  release();
  const empty=await pending;
  assert.deepEqual(empty.sessions,[]);
  assert.equal(workspaces.routes.size,0);
});

test('a stuck attachment cannot delay new sessions from another Client indefinitely',async()=>{
  const profiles=[{key:'stuck',name:'Stuck'},{key:'new',name:'New worker'}];
  const workspaces=new Workspaces(profiles,async(profile)=>{
    if(profile.key==='stuck') return new Promise(()=>{});
    return Response.json({sessions:[{id:'new',state:'ready',member_id:MEMBER_A}],rooms:[]});
  },{readTimeout:30});
  const fresh=await workspaces.workspace();
  assert.equal(fresh.sessions.filter(s=>s.state==='ready').length,1);
  assert.equal(fresh.sessions.find(s=>s.label==='Stuck').state,'unavailable');
});


test('aggregate history scope changes with source epoch, outage, recovery, and profile removal',async()=>{
  const {workspaces,snapshots,failures}=setup();
  const first=await workspaces.workspace();
  assert.equal((await workspaces.workspace()).room_history_epoch,first.room_history_epoch);
  snapshots.get('worker').room_history_epoch='epoch-2';
  const restored=await workspaces.workspace();
  assert.notEqual(restored.room_history_epoch,first.room_history_epoch);
  failures.add('worker');
  const offline=await workspaces.workspace();
  assert.notEqual(offline.room_history_epoch,restored.room_history_epoch);
  failures.delete('worker');
  assert.equal((await workspaces.workspace()).room_history_epoch,restored.room_history_epoch);
  workspaces.profiles=async()=>[{key:'lead',name:'Lead'}];
  assert.notEqual((await workspaces.workspace()).room_history_epoch,restored.room_history_epoch);
});

test('older clients without actor guard fail closed',async()=>{
  const {workspaces,handler,snapshots,calls}=setup();
  const first=await workspaces.workspace();
  const worker=first.sessions.find(s=>s.label==='Worker');
  delete snapshots.get('worker').expected_actor_supported;
  assert.equal((await handler(request('/api/room?session='+worker.id+'&room='+ROOM))).status,503);
  assert.equal((await handler(request('/api/room-board?session='+worker.id+'&room='+ROOM,'POST',{rules:'test'}))).status,503);
  assert.equal(calls.filter(c=>c.path==='/api/room'||c.path==='/api/room-board').length,0);
});

test('guard travels with reads and writes even if member changes after inventory',async()=>{
  for (const method of ['GET','POST']) {
    const {workspaces,handler,snapshots}=setup();
    const first=await workspaces.workspace();
    const worker=first.sessions.find(s=>s.label==='Worker');
    const original=workspaces.call;
    workspaces.call=async(profile,req,target,expected)=>{
      if(target.pathname!=='/api/workspace') {
        snapshots.get('worker').sessions[0].member_id=SUCCESSOR;
        assert.equal(expected,MEMBER_B);
        return Response.json({state:'member_identity_changed'},{status:409});
      }
      return original(profile,req,target,expected);
    };
    const path=method==='GET'?'/api/room':'/api/room-board';
    const response=await handler(request(path+'?session='+worker.id+'&room='+ROOM,method,method==='POST'?{rules:'test'}:undefined));
    assert.equal(response.status,409);
    assert.equal((await response.json()).state,'member_identity_changed');
  }
});


test('a timed out old inventory cannot overwrite a newer source epoch',async()=>{
  let release;
  const delayed=new Promise(resolve=>{release=resolve;});
  let count=0;
  let lateSettled;
  const settled = new Promise(resolve => { lateSettled=resolve; });
  const profile={key:'worker',name:'Worker'};
  const workspaces=new Workspaces([profile],async()=>{
    if(++count===1) {await waitFor(delayed);return {status:200, json:async()=>{try { return {sessions:[{id:'stale',state:'ready',member_id:MEMBER_A}],rooms:[],room_history_epoch:'old'}; } finally { lateSettled(); } }};}
    return Response.json({sessions:[],rooms:[],room_history_epoch:'new'});
  },{readTimeout:20});
  try {
    await assert.rejects(()=>workspaces.workspace());
    const fresh=await waitFor(workspaces.workspace());
    release();
    await Promise.race([settled, new Promise(resolve=>setTimeout(resolve,50))]);
    await new Promise(resolve=>setImmediate(resolve));
    assert.equal(workspaces.routes.size,0);
    assert.equal(count,2);
    assert.ok(fresh.room_history_epoch);
  } finally { release(); }
});


test('sessionless task union and counts fail closed for every source state',async()=>{
  const {workspaces,handler,snapshots,calls,failures}=setup();
  await workspaces.workspace();
  for (const change of [
    ()=>{},
    ()=>{snapshots.get('worker').sessions=[];snapshots.get('worker').rooms[0].memberships=[];},
    ()=>{failures.add('worker');},
  ]) {
    change();
    await workspaces.workspace();
    for (const path of ['/api/tasks?room='+ROOM+'&status=finished&order=desc&before=20&limit=10',
      '/api/task-count?room='+ROOM+'&status=finished']) {
      const before=calls.length;
      const response=await handler(request(path));
      assert.equal(response.status,503);
      assert.deepEqual(await response.json(),{state:'unavailable'});
      assert.equal(calls.length,before);
    }
  }
});


test('task pane reports unavailable instead of showing an empty task list',async()=>{
  const {pathToFileURL}=require('node:url');
  const {resolve}=require('node:path');
  const {taskPanel}=await import(pathToFileURL(resolve(__dirname,'../../../../client/shared/src/teamup_client/console/console-tasks.js')));
  const elements=new Map(['task-lanes','task-status','finished-tasks','task-lane-nav'].map(id=>[id,{
    dataset:{},textContent:'',children:[],addEventListener(){},setAttribute(){},
    replaceChildren(...children){this.children=children;},
  }]));
  const previous=globalThis.document;
  globalThis.document={getElementById:id=>elements.get(id),activeElement:null};
  try {
    const {handler}=setup();
    const panel=taskPanel({active:()=>true,room:()=>ROOM,readOnly:()=>false,
      request:async(path,params)=>{
        const query=new URLSearchParams(Object.entries(params).filter(([,value])=>value!=null));
        const response=await handler(request(path+'?'+query));
        if(!response.ok) throw new Error(response.status>=500?'connection':'request');
        return response.json();
      },
    });
    await panel.refresh({force:true});
    assert.match(elements.get('task-status').textContent,/tasks are unavailable/i);
    assert.deepEqual(elements.get('task-lanes').children,[]);
  } finally {globalThis.document=previous;}
});

test('scoped reconnect re-inventories before retry and fences actor and history changes',async()=>{
  for (const change of ['none','actor','epoch','unsupported','missing','unready','post','abort']) {
    const {workspaces,handler,snapshots,calls}=setup();
    const first=await workspaces.workspace();
    const worker=first.sessions.find(s=>s.label==='Worker');
    const original=workspaces.call;
    let failed=false;
    workspaces.call=async(profile,req,target,expected)=>{
      if(target.pathname!=='/api/workspace' && !failed) {
        failed=true;
        calls.push({path:'transport-failure'});
        if(change==='actor') snapshots.get('worker').sessions[0].member_id=SUCCESSOR;
        if(change==='epoch') snapshots.get('worker').room_history_epoch='epoch-2';
        if(change==='unsupported') snapshots.get('worker').expected_actor_supported=false;
        if(change==='missing') delete snapshots.get('worker').room_history_epoch;
        if(change==='unready') snapshots.get('worker').sessions[0].state='unavailable';
        if(change==='abort') throw Object.assign(new Error('timeout'),{name:'TimeoutError'});
        throw Object.assign(new Error('closed'),{code:'CLIENT_TRANSPORT_CLOSED'});
      }
      return original(profile,req,target,expected);
    };
    const method=change==='post'?'POST':'GET';
    const before=calls.length;
    const response=await handler(request('/api/room-board?session='+worker.id+'&room='+ROOM,method,method==='POST'?{rules:'r'}:undefined));
    const during=calls.slice(before);
    if(change==='none') {
      assert.equal(response.status,200);
      const failureIndex=during.findIndex(c=>c.path==='transport-failure');
      const inventoryIndex=during.findIndex((c,i)=>i>failureIndex && c.path==='/api/workspace');
      const retryIndex=during.findIndex(c=>c.path==='/api/room-board');
      assert.ok(failureIndex>=0 && inventoryIndex>failureIndex && retryIndex>inventoryIndex);
      assert.equal(during.filter(c=>c.path==='/api/room-board').length,1);
    } else {
      assert.equal(response.status,['actor','epoch','unsupported','missing','unready'].includes(change)?409:503);
      assert.equal(during.filter(c=>c.path==='/api/room-board').length,0);
      if(['post','abort'].includes(change)) assert.equal(during.filter(c=>c.path==='/api/workspace').length,1);
    }
  }
});

test('missing history epoch blocks scoped reads and writes',async()=>{
  const {workspaces,handler,snapshots,calls}=setup();
  const data=await workspaces.workspace();
  const worker=data.sessions.find(s=>s.label==='Worker');
  delete snapshots.get('worker').room_history_epoch;
  for (const method of ['GET','POST']) {
    const response=await handler(request('/api/room-board?session='+worker.id+'&room='+ROOM,method,method==='POST'?{rules:'r'}:undefined));
    assert.equal(response.status,503);
  }
  assert.equal(calls.filter(c=>c.path==='/api/room-board').length,0);
});

test('first ready observation does not wait for another profile',async()=>{
  const workspaces=new Workspaces([{key:'slow'},{key:'ready'}],async profile=>{
    if(profile.key==='slow') return new Promise(()=>{});
    return Response.json({state:'ready',source:'ready'});
  },{readTimeout:100});
  const result=await Promise.race([workspaces.first('/api/versions'),new Promise((_,reject)=>setTimeout(()=>reject(new Error('blocked')),50))]);
  assert.equal(result.source,'ready');
});

test('targeted retry ignores unrelated stuck refresh and respects caller cancellation',async()=>{
  const {workspaces,snapshots}=setup();
  const first=await workspaces.workspace();
  const worker=first.sessions.find(s=>s.label==='Worker');
  let entered,release;
  const started=new Promise(resolve=>{entered=resolve;});
  const blocked=new Promise(resolve=>{release=resolve;});
  const original=workspaces.call;
  let failed=false, inventories=0, replayed=0;
  workspaces.call=async(profile,req,target,expected)=>{
    if(target.pathname==='/api/workspace' && profile.key==='worker') {
      inventories++;
      if(inventories===2) {entered(); await waitFor(blocked);}
    }
    if(target.pathname==='/api/room') {
      if(!failed) {failed=true;throw Object.assign(new Error('closed'),{code:'CLIENT_TRANSPORT_CLOSED'});}
      replayed++;
    }
    return original(profile,req,target,expected);
  };
  workspaces.refreshing=new Promise(()=>{});
  const controller=new AbortController();
  const target=new URL('teamup://console/api/room?session='+worker.id+'&room='+ROOM);
  const task=workspaces.handle(new Request(target,{signal:controller.signal}),target);
  try {
    await waitFor(started);
    controller.abort();
    await assert.rejects(waitFor(task), error=>error.name==='AbortError');
  } finally { controller.abort(); release(); }
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(replayed,0);
  assert.equal(snapshots.get('worker').sessions[0].member_id,MEMBER_B);
});

test('targeted retry refuses changed room membership, profile revision, or concurrently removed route',async()=>{
  for(const change of ['membership','revision','removed']) {
    const {workspaces,snapshots}=setup();
    const first=await workspaces.workspace();
    const worker=first.sessions.find(s=>s.label==='Worker');
    const original=workspaces.call;
    let failed=false, replayed=0;
    workspaces.call=async(profile,req,target,expected)=>{
      if(target.pathname==='/api/room' && !failed) {
        failed=true;
        if(change==='membership') snapshots.get('worker').rooms[0].memberships[0].membership_id='replacement';
        if(change==='revision') workspaces.profiles=async()=>[{key:'lead',name:'Lead'},{key:'worker',name:'Worker',revision:'new'}];
        if(change==='removed') workspaces.routes.delete(worker.id);
        throw Object.assign(new Error('closed'),{code:'CLIENT_TRANSPORT_CLOSED'});
      }
      if(target.pathname==='/api/room') replayed++;
      return original(profile,req,target,expected);
    };
    const target=new URL('teamup://console/api/room?session='+worker.id+'&room='+ROOM);
    assert.equal((await workspaces.handle(new Request(target),target)).status,409);
    assert.equal(replayed,0);
  }
});

test('a source removed while a scoped response is in flight cannot publish it',async()=>{
  const {workspaces}=setup();
  const first=await workspaces.workspace();
  const worker=first.sessions.find(s=>s.label==='Worker');
  let entered,release;
  const started=new Promise(resolve=>{entered=resolve;});
  const gate=new Promise(resolve=>{release=resolve;});
  const original=workspaces.call;
  workspaces.call=async(profile,req,target,expected)=>{
    if(target.pathname==='/api/room') {entered();await waitFor(gate);}
    return original(profile,req,target,expected);
  };
  const target=new URL('teamup://console/api/room?session='+worker.id+'&room='+ROOM);
  const pending=workspaces.handle(new Request(target),target);
  try {
    await waitFor(started);
    workspaces.profiles=async()=>[{key:'lead',name:'Lead'}];
  } finally { release(); }
  assert.equal((await waitFor(pending)).status,409);
});

test('an unchanged refresh does not discard in-flight scoped reads or writes',async()=>{
  for (const method of ['GET','POST']) {
    const {workspaces}=setup();
    const first=await workspaces.workspace();
    const worker=first.sessions.find(s=>s.label==='Worker');
    let entered,release;
    const started=new Promise(resolve=>{entered=resolve;});
    const gate=new Promise(resolve=>{release=resolve;});
    const original=workspaces.call;
    workspaces.call=async(profile,req,target,expected)=>{
      if(target.pathname==='/api/room-board') {entered();await waitFor(gate);}
      return original(profile,req,target,expected);
    };
    const target=new URL('teamup://console/api/room-board?session='+worker.id+'&room='+ROOM);
    const req=request(target.pathname+target.search,method,method==='POST'?{rules:'r'}:undefined);
    const pending=workspaces.handle(req,target);
    try {
      await waitFor(started);
      await waitFor(workspaces.workspace());
    } finally { release(); }
    assert.equal((await waitFor(pending)).status,200);
  }
});

test('changed room membership while a scoped response is in flight discards the response',async()=>{
  const {workspaces,snapshots}=setup();
  const first=await workspaces.workspace();
  const worker=first.sessions.find(s=>s.label==='Worker');
  let entered,release;
  const started=new Promise(resolve=>{entered=resolve;});
  const gate=new Promise(resolve=>{release=resolve;});
  const original=workspaces.call;
  workspaces.call=async(profile,req,target,expected)=>{
    if(target.pathname==='/api/room') {entered();await waitFor(gate);}
    return original(profile,req,target,expected);
  };
  const target=new URL('teamup://console/api/room?session='+worker.id+'&room='+ROOM);
  const pending=workspaces.handle(new Request(target),target);
  try {
    await waitFor(started);
    snapshots.get('worker').rooms[0].memberships[0].membership_id='replacement';
    await waitFor(workspaces.workspace());
  } finally { release(); }
  assert.equal((await waitFor(pending)).status,409);
});


test('one scoped deadline bounds every profile, inventory, transport, and publish phase',async()=>{
  for(const stage of ['lookup','inventory','before','initial-call','publish','retry-inventory','retry-lookup','retry-call','retry-publish']) {
    const {workspaces}=setup();
    const initial=await waitFor(workspaces.workspace());
    const worker=initial.sessions.find(s=>s.label==='Worker');
    workspaces.scopedTimeout=80;workspaces.slowScopedTimeout=80;
    const originalCall=workspaces.call, originalProfiles=workspaces.profiles;
    let profileCalls=0, inventories=0, attempts=0, release, forwardedSignal;
    const gate=new Promise(resolve=>{release=resolve;});
    const retry=stage.startsWith('retry-');
    workspaces.profiles=async()=>{
      profileCalls++;
      const stop=stage==='lookup'?1:stage==='before'?2:stage==='publish'?3:stage==='retry-lookup'?3:stage==='retry-publish'?4:0;
      if(profileCalls===stop) await waitFor(gate);
      return originalProfiles();
    };
    workspaces.call=async(profile,req,target,expected)=>{
      if(target.pathname==='/api/workspace') {
        inventories++;
        if((stage==='inventory' && inventories===1)||(stage==='retry-inventory' && inventories===2)) {
          forwardedSignal=req.signal;
          await waitFor(gate);
        }
      }
      if(target.pathname==='/api/team') {
        attempts++;
        if(retry && attempts===1) throw Object.assign(new Error('closed'),{code:'CLIENT_TRANSPORT_CLOSED'});
        if(stage==='initial-call'||(stage==='retry-call' && attempts===2)) {
          forwardedSignal=req.signal;
          await waitFor(gate);
        }
      }
      return originalCall(profile,req,target,expected);
    };
    const target=new URL('teamup://console/api/team?session='+worker.id);
    try {
      await assert.rejects(waitFor(workspaces.handle(new Request(target),target)), error=>error.name==='TimeoutError',stage);
      assert.ok(attempts <= (retry?2:1));
      if (forwardedSignal) assert.equal(forwardedSignal.aborted,true,stage);
    } finally { release(); }
  }
});


test('response arriving after deadline is cancelled and never published',async()=>{
  const {workspaces}=setup();
  const initial=await waitFor(workspaces.workspace());
  const worker=initial.sessions.find(s=>s.label==='Worker');
  workspaces.scopedTimeout=60;
  let release,cancelled=false;
  const gate=new Promise(resolve=>{release=resolve;});
  const original=workspaces.call;
  workspaces.call=async(profile,req,target,expected)=>{
    if(target.pathname!=='/api/team') return original(profile,req,target,expected);
    await waitFor(gate);
    return new Response(new ReadableStream({cancel(){cancelled=true;}}),{status:200});
  };
  const target=new URL('teamup://console/api/team?session='+worker.id);
  try {
    await assert.rejects(waitFor(workspaces.handle(new Request(target),target)), error=>error.name==='TimeoutError');
  } finally {release();}
  await waitFor(new Promise(resolve=>setImmediate(resolve)));
  assert.equal(cancelled,true);
});

test('displayed membership is revalidated before the first scoped read or write',async()=>{
  for (const method of ['GET','POST']) {
    const {workspaces,handler,snapshots,calls}=setup();
    snapshots.get('worker').rooms[0].memberships[0].membership_id='first';
    const first=await workspaces.workspace();
    const worker=first.sessions.find(s=>s.label==='Worker');
    snapshots.get('worker').rooms[0].memberships[0].membership_id='second';
    const response=await handler(request('/api/room-board?session='+worker.id+'&room='+ROOM,method,method==='POST'?{rules:'r'}:undefined));
    assert.equal(response.status,409);
    assert.equal((await response.json()).state,'membership_changed');
    assert.equal(calls.filter(c=>c.path==='/api/room-board').length,0);
  }
});

test('recovery compares fresh membership with displayed route, not only the first inventory',async()=>{
  const {workspaces,handler,snapshots}=setup();
  snapshots.get('worker').rooms[0].memberships[0].membership_id='first';
  const first=await workspaces.workspace();
  const worker=first.sessions.find(s=>s.label==='Worker');
  const original=workspaces.call;
  let forwards=0;
  workspaces.call=async(profile,req,target,expected)=>{
    if(target.pathname==='/api/room') {
      forwards++;
      if (forwards===1) {
        snapshots.get('worker').rooms[0].memberships[0].membership_id='second';
        throw Object.assign(new Error('closed'),{code:'CLIENT_TRANSPORT_CLOSED'});
      }
    }
    return original(profile,req,target,expected);
  };
  const response=await handler(request('/api/room?session='+worker.id+'&room='+ROOM));
  assert.equal(response.status,409);
  assert.equal((await response.json()).state,'membership_changed');
  assert.equal(forwards,1);
});

test('legacy membership without an ID remains routable when the displayed scope matches',async()=>{
  const {workspaces,handler,calls}=setup();
  const first=await workspaces.workspace();
  const worker=first.sessions.find(s=>s.label==='Worker');
  const response=await handler(request('/api/room?session='+worker.id+'&room='+ROOM));
  assert.equal(response.status,200);
  assert.equal(calls.filter(c=>c.path==='/api/room').length,1);
});

test('membership projection binds the unique source actor and rejects ambiguous entries',async()=>{
  for (const variant of ['legacy','matching','conflict','duplicate']) {
    const {workspaces,handler,snapshots,calls}=setup();
    const membership=snapshots.get('worker').rooms[0].memberships[0];
    if(variant==='matching') membership.member_id=MEMBER_B;
    if(variant==='conflict') membership.member_id=SUCCESSOR;
    if(variant==='duplicate') snapshots.get('worker').rooms[0].memberships.push({...membership,member_id:SUCCESSOR});
    const first=await workspaces.workspace();
    const worker=first.sessions.find(s=>s.label==='Worker');
    const shown=first.rooms[0].memberships.filter(m=>m.session===worker.id);
    const response=await handler(request('/api/room?session='+worker.id+'&room='+ROOM));
    assert.equal(response.status,['legacy','matching'].includes(variant)?200:409,variant);
    assert.equal(shown.length,['legacy','matching'].includes(variant)?1:0,variant);
    assert.equal(calls.filter(c=>c.path==='/api/room').length,['legacy','matching'].includes(variant)?1:0,variant);
  }
});

test('duplicate session descriptors are omitted without affecting another Client with the same local ID',async()=>{
  const {workspaces,handler,snapshots}=setup();
  snapshots.get('worker').sessions.push({...snapshots.get('worker').sessions[0],member_id:SUCCESSOR});
  const first=await workspaces.workspace();
  assert.deepEqual(first.sessions.map(s=>s.label),['Lead']);
  assert.equal(first.rooms[0].memberships.length,1);
  assert.equal((await handler(request('/api/room?session='+first.sessions[0].id+'&room='+ROOM))).status,200);
});

test('new ambiguity blocks both initial dispatch and recovery',async()=>{
  for(const recovery of [false,true]) {
    const {workspaces,handler,snapshots}=setup();
    const first=await workspaces.workspace();
    const worker=first.sessions.find(s=>s.label==='Worker');
    const entries=snapshots.get('worker').rooms[0].memberships;
    const original=workspaces.call;
    let forwards=0;
    if(!recovery) entries.push({...entries[0],member_id:SUCCESSOR});
    workspaces.call=async(profile,req,target,expected)=>{
      if(target.pathname==='/api/room') {
        forwards++;
        if(recovery && forwards===1) {
          entries.push({...entries[0],member_id:SUCCESSOR});
          throw Object.assign(new Error('closed'),{code:'CLIENT_TRANSPORT_CLOSED'});
        }
      }
      return original(profile,req,target,expected);
    };
    const response=await handler(request('/api/room?session='+worker.id+'&room='+ROOM));
    assert.equal(response.status,409);
    assert.equal(forwards,recovery?1:0);
  }
});

test('retired identity is confined to history and never borrows a live room membership',async()=>{
  const {workspaces,handler,snapshots}=setup();
  snapshots.get('worker').retired_sessions=[{id:'same-local-id',member_id:SUCCESSOR,label:'Retired'}];
  const first=await workspaces.workspace();
  const retired=first.retired_sessions[0];
  const active=first.sessions.find(s=>s.label==='Worker');
  assert.notEqual(retired.id,active.id);
  assert.equal(first.rooms[0].memberships.some(m=>m.session===retired.id),false);
  assert.equal((await handler(request('/api/room?session='+retired.id+'&room='+ROOM))).status,404);
  assert.equal((await handler(request('/api/retired?session='+retired.id))).status,200);
});

test('leadership merge uses the greatest numeric epoch and replaces incompatible fields',async()=>{
  const sources=[
    {key:'a',name:'A', room:{leadership:{leadership_epoch:2,leader:{member_id:'old'}},leadership_epoch:2,leader_member_id:'old'}},
    {key:'b',name:'B', room:{leadership_epoch:'10',leader_member_id:'new'}},
    {key:'c',name:'C', room:{leadership_epoch:'9',leader_member_id:'middle'}},
  ];
  const workspaces=new Workspaces(sources,async profile=>Response.json({sessions:[],
    rooms:[{id:ROOM,name:'Shared',memberships:[],...profile.room}]}));
  let room=(await workspaces.workspace()).rooms[0];
  assert.equal(room.leadership_epoch,'10');
  assert.equal(room.leader_member_id,'new');
  assert.equal('leadership' in room,false);
  sources[2].room={leadership:{leadership_epoch:11,leader:{member_id:'latest'}}};
  room=(await workspaces.workspace()).rooms[0];
  assert.equal(room.leadership.leadership_epoch,11);
  assert.equal(room.leadership.leader.member_id,'latest');
  assert.equal('leadership_epoch' in room,false);
  assert.equal('leader_member_id' in room,false);
});

test('a single source with inconsistent leadership shapes keeps only its greatest valid epoch',async()=>{
  const workspaces=new Workspaces([{key:'a'}],async()=>Response.json({sessions:[],rooms:[{
    id:ROOM,memberships:[],leadership:{leadership_epoch:2,leader:{member_id:'old'}},
    leadership_epoch:10,leader_member_id:'new',
  }]}));
  const room=(await workspaces.workspace()).rooms[0];
  assert.equal(room.leadership_epoch,10);
  assert.equal(room.leader_member_id,'new');
  assert.equal('leadership' in room,false);
});

test('duplicate source room descriptors cannot ambiguously authorize a scoped request',async()=>{
  const {workspaces,handler,snapshots}=setup();
  const room=snapshots.get('worker').rooms[0];
  snapshots.get('worker').rooms.push({...room,memberships:[...room.memberships]});
  const first=await workspaces.workspace();
  const worker=first.sessions.find(s=>s.label==='Worker');
  assert.equal(first.rooms[0].memberships.some(item=>item.session===worker.id),false);
  assert.equal((await handler(request('/api/room?session='+worker.id+'&room='+ROOM))).status,409);
});

test('a unique explicit UUID with different letter case remains the same membership',async()=>{
  const {workspaces,handler,snapshots}=setup();
  snapshots.get('worker').rooms[0].memberships[0].member_id=MEMBER_B.toUpperCase();
  const first=await workspaces.workspace();
  const worker=first.sessions.find(s=>s.label==='Worker');
  assert.equal((await handler(request('/api/room?session='+worker.id+'&room='+ROOM))).status,200);
});

test('retired history is independent of active membership on dispatch and recovery',async()=>{
  const {workspaces,handler,snapshots}=setup();
  snapshots.get('worker').retired_sessions=[{id:'same-local-id',member_id:SUCCESSOR}];
  const retired=(await workspaces.workspace()).retired_sessions[0];
  let calls=0; const original=workspaces.call;
  workspaces.call=async(profile,req,target,expected)=>{
    if(target.pathname==='/api/retired') {
      calls++; assert.equal(expected,SUCCESSOR);
      if(calls===1) {
        snapshots.get('worker').rooms[0].memberships=[];
        throw Object.assign(new Error('closed'),{code:'CLIENT_TRANSPORT_CLOSED'});
      }
      if(target.searchParams.has('room')) return Response.json({state:'invalid_request'},{status:400});
    }
    return original(profile,req,target,expected);
  };
  const path='/api/retired?session='+retired.id+'&kind=room&conversation='+ROOM;
  assert.equal((await handler(request(path))).status,200);
  assert.equal(calls,2);
  assert.equal((await handler(request(path+'&room='+ROOM))).status,400);
  assert.equal(calls,3);
  snapshots.get('worker').retired_sessions[0].member_id=MEMBER_B;
  assert.equal((await handler(request(path))).status,409);
  assert.equal(calls,3);
});

test('legacy and complementary leadership preserve identities without downgrade or conflicts',async()=>{
  const sources=[{key:'a',room:{}},{key:'b',room:{}}];
  const workspaces=new Workspaces(sources,async p=>Response.json({sessions:[],rooms:[{id:ROOM,memberships:[],...p.room}]}));
  sources[0].room={leader_member_id:'old'};
  assert.equal((await workspaces.workspace()).rooms[0].leader_member_id,'old');
  for(const reverse of [false,true]) {
    const top={leadership_epoch:4,leader_member_id:'same'};
    const nested={leadership:{leadership_epoch:4,leader:{member_id:'same'}}};
    [sources[0].room,sources[1].room]=reverse?[nested,top]:[top,nested];
    const room=(await workspaces.workspace()).rooms[0];
    assert.equal(room.leader_member_id,'same'); assert.equal(room.leadership.leader.member_id,'same');
  }
  sources[0].room={leadership_epoch:4,leader_member_id:'same'};
  sources[1].room={leadership:{leadership_epoch:4,leader:{member_id:'other'}}};
  let room=(await workspaces.workspace()).rooms[0];
  assert.equal(room.leader_member_id,'same'); assert.equal('leadership' in room,false);
  sources[1].room={leader_member_id:'stale'};
  room=(await workspaces.workspace()).rooms[0]; assert.equal(room.leader_member_id,'same');
  sources[0].room={leadership_epoch:4,leader_member_id:'one',leadership:{leadership_epoch:4,leader:{member_id:'two'}}};
  sources[1].room={}; room=(await workspaces.workspace()).rooms[0];
  assert.equal('leader_member_id' in room,false); assert.equal('leadership' in room,false);
  sources[1].room={leadership_epoch:3,leader_member_id:'stale'};
  room=(await workspaces.workspace()).rooms[0];
  assert.equal(room.leadership_epoch,4); assert.equal('leader_member_id' in room,false);
});

test('workspace indexes memberships once while preserving all projected routes',async()=>{
  let reads=0; const count=300;
  const sessions=Array.from({length:count},(_,i)=>({id:'s'+i,member_id:'m'+i,state:'ready'}));
  const memberships=sessions.map(session=>({get session(){reads++;return session.id;}}));
  const snapshot={sessions,rooms:[{id:ROOM,memberships}],expected_actor_supported:true,room_history_epoch:'epoch'};
  const workspaces=new Workspaces([{key:'a'}],async()=>{throw new Error('unexpected');});
  workspaces.read=async()=>snapshot;
  const data=await workspaces.workspace();
  assert.equal(data.rooms[0].memberships.length,count);
  assert.ok(reads < count*8,`membership entries read ${reads} times`);
});

test('initial dispatch and recovery use fresh readiness and guard capability',async()=>{
  for(const stale of ['ready','supported']) {
    const {workspaces,handler,snapshots,calls}=setup();
    const snapshot=snapshots.get('worker');
    if(stale==='ready') snapshot.sessions[0].state='starting';
    else snapshot.expected_actor_supported=false;
    const worker=(await workspaces.workspace()).sessions.find(s=>s.label==='Worker');
    snapshot.sessions[0].state='ready'; snapshot.expected_actor_supported=true;
    const path='/api/room?session='+worker.id+'&room='+ROOM;
    assert.equal((await handler(request(path))).status,200);
    assert.equal(calls.filter(c=>c.path==='/api/room').length,1);
    let attempts=0; const original=workspaces.call;
    workspaces.call=async(...args)=>{
      if(args[2].pathname==='/api/room' && ++attempts===1)
        throw Object.assign(new Error('closed'),{code:'CLIENT_TRANSPORT_CLOSED'});
      return original(...args);
    };
    assert.equal((await handler(request(path))).status,200);
    assert.equal(attempts,2);
  }
  for(const changed of ['ready','supported']) {
    const {workspaces,handler,snapshots,calls}=setup();
    const worker=(await workspaces.workspace()).sessions.find(s=>s.label==='Worker');
    const snapshot=snapshots.get('worker');
    if(changed==='ready') snapshot.sessions[0].state='starting';
    else snapshot.expected_actor_supported=false;
    const path='/api/room?session='+worker.id+'&room='+ROOM;
    const initial=await handler(request(path));
    assert.equal(initial.status,changed==='ready'?409:503);
    // Before any dispatch, missing guard support means the source is unavailable.
    assert.equal((await initial.json()).state,changed==='ready'?'membership_changed':'unavailable');
    assert.equal(calls.filter(c=>c.path==='/api/room').length,0);
    snapshot.sessions[0].state='ready'; snapshot.expected_actor_supported=true;
    await workspaces.workspace();
    let attempts=0; const original=workspaces.call;
    workspaces.call=async(...args)=>{
      if(args[2].pathname==='/api/room') {
        attempts++;
        if(changed==='ready') snapshots.get('worker').sessions[0].state='starting';
        else snapshots.get('worker').expected_actor_supported=false;
        throw Object.assign(new Error('closed'),{code:'CLIENT_TRANSPORT_CLOSED'});
      }
      return original(...args);
    };
    const recovery=await handler(request('/api/room?session='+worker.id+'&room='+ROOM));
    assert.equal(recovery.status,409);
    // Recovery had verified the guard; losing it changes the protected route and forbids replay.
    assert.equal((await recovery.json()).state,'membership_changed');
    assert.equal(attempts,1);
  }
});

test('recovery tolerates a concurrent stale readiness refresh when the fresh source permits it',async()=>{
  for(const stale of ['ready','supported']) {
    const {workspaces,handler,snapshots}=setup();
    const worker=(await workspaces.workspace()).sessions.find(s=>s.label==='Worker');
    const snapshot=snapshots.get('worker');
    let attempts=0; const original=workspaces.call;
    workspaces.call=async(...args)=>{
      if(args[2].pathname==='/api/room' && ++attempts===1) {
        if(stale==='ready') snapshot.sessions[0].state='starting';
        else snapshot.expected_actor_supported=false;
        await waitFor(workspaces.workspace());
        snapshot.sessions[0].state='ready'; snapshot.expected_actor_supported=true;
        throw Object.assign(new Error('closed'),{code:'CLIENT_TRANSPORT_CLOSED'});
      }
      return original(...args);
    };
    assert.equal((await waitFor(handler(request('/api/room?session='+worker.id+'&room='+ROOM)))).status,200);
    assert.equal(attempts,2);
  }
});

test('retired history uses the slow scoped deadline',async()=>{
  const {workspaces,handler,snapshots}=setup();
  workspaces.scopedTimeout=20; workspaces.slowScopedTimeout=500;
  snapshots.get('worker').retired_sessions=[{id:'retired',member_id:SUCCESSOR}];
  const retired=(await workspaces.workspace()).retired_sessions[0];
  const original=workspaces.call;
  workspaces.call=async(...args)=>{
    if(args[2].pathname==='/api/retired') await new Promise(resolve=>setTimeout(resolve,60));
    return original(...args);
  };
  assert.equal((await waitFor(handler(request('/api/retired?session='+retired.id)),1000)).status,200);
});
test('member-scoped invitation and retention reads stay on the selected source session',async()=>{
  const profile={key:'account',name:'Account'};
  const snapshot={
    sessions:[
      {id:'sibling-a',label:'Sibling A',state:'ready',harness:'codex',member_id:MEMBER_A},
      {id:'sibling-b',label:'Sibling B',state:'ready',harness:'codex',member_id:MEMBER_B},
    ],
    rooms:[{id:ROOM,name:'Shared',latest_message_id:'1',memberships:[
      {session:'sibling-a',acknowledged:1,current:1},
      {session:'sibling-b',acknowledged:1,current:1},
    ]}],
    retired_sessions:[],directory_available:true,expected_actor_supported:true,room_history_epoch:'epoch-1',
  };
  const calls=[];
  const workspaces=new Workspaces([profile],async (p,req,target,expected)=>{
    calls.push({path:target.pathname,session:target.searchParams.get('session'),member:expected});
    if(target.pathname==='/api/workspace') return Response.json(snapshot);
    if(target.pathname==='/api/my-invitations') {
      const session=target.searchParams.get('session');
      return Response.json({state:'ready',invitations:[{invitation_id:'inv-'+session,room_id:ROOM,status:'pending'}]});
    }
    if(target.pathname==='/api/private-retention-policy') {
      return Response.json({state:'ready',policy_digest:'digest-'+target.searchParams.get('session')});
    }
    return Response.json({state:'ready'});
  });
  const handler=createConsoleHandler(__dirname,()=>null,()=>{},(req,target)=>workspaces.handle(req,target));
  const data=await workspaces.workspace();
  const siblingA=data.sessions.find(s=>s.label==='Sibling A');
  const siblingB=data.sessions.find(s=>s.label==='Sibling B');
  for(const [session,local,other,member] of [
    [siblingA,'sibling-a','inv-sibling-b',MEMBER_A],
    [siblingB,'sibling-b','inv-sibling-a',MEMBER_B],
  ]) {
    const invitations=await handler(request('/api/my-invitations?session='+session.id));
    assert.equal(invitations.status,200);
    const invitationBody=await invitations.json();
    assert.deepEqual(invitationBody,{state:'ready',invitations:[{invitation_id:'inv-'+local,room_id:ROOM,status:'pending'}]});
    assert.equal(JSON.stringify(invitationBody).includes(other),false);
    const retention=await handler(request('/api/private-retention-policy?session='+session.id));
    assert.equal(retention.status,200);
    assert.deepEqual(await retention.json(),{state:'ready',policy_digest:'digest-'+local});
    assert.equal(calls.at(-1).member,member);
  }
  assert.deepEqual(calls.filter(c=>c.path==='/api/my-invitations').map(c=>[c.session,c.member]),[
    ['sibling-a',MEMBER_A],['sibling-b',MEMBER_B],
  ]);
  assert.deepEqual(calls.filter(c=>c.path==='/api/private-retention-policy').map(c=>[c.session,c.member]),[
    ['sibling-a',MEMBER_A],['sibling-b',MEMBER_B],
  ]);
});

test('invitation accept and revoke require the source session expected_member and strip it before forwarding',async()=>{
  const {workspaces,handler,calls}=setup();
  const data=await workspaces.workspace();
  const worker=data.sessions.find(s=>s.label==='Worker');
  const before=calls.length;
  for(const path of ['/api/room-invitations/accept','/api/room-invitations/revoke']) {
    for(const query of [
      '?room='+ROOM+'&expected_member='+MEMBER_B,
      '?session='+worker.id+'&room='+ROOM,
      '?session='+worker.id+'&room='+ROOM+'&expected_member='+MEMBER_A,
      '?session='+worker.id+'&room='+ROOM+'&expected_member='+MEMBER_B+'&expected_member='+MEMBER_B,
      '?session='+worker.id+'&session='+worker.id+'&room='+ROOM+'&expected_member='+MEMBER_B,
      '?session=unknown&session='+worker.id+'&room='+ROOM+'&expected_member='+MEMBER_B,
    ]) {
      const response=await handler(request(path+query,'POST',{invitation_id:'inv-1'}));
      assert.equal(response.status,409,path+query);
      assert.equal((await response.json()).state,'membership_changed');
    }
  }
  assert.equal(calls.length,before);
  for(const [path,body] of [
    ['/api/room-invitations/accept',{invitation_id:'inv-1'}],
    ['/api/room-invitations/revoke',{invitation_id:'inv-2'}],
  ]) {
    const response=await handler(request(
      path+'?session='+worker.id+'&room='+ROOM+'&expected_member='+MEMBER_B,'POST',body,
    ));
    assert.equal(response.status,200);
    const forwarded=calls.at(-1);
    const query=new URLSearchParams(forwarded.search);
    assert.equal(forwarded.path,path);
    assert.equal(forwarded.method,'POST');
    assert.equal(forwarded.profile,'worker');
    assert.equal(forwarded.session,'same-local-id');
    assert.equal(forwarded.expectedMember,MEMBER_B);
    assert.equal(query.get('session'),'same-local-id');
    assert.equal(query.get('room'),ROOM);
    assert.equal(query.has('expected_member'),false);
    assert.deepEqual(forwarded.body,body);
  }
});
test('room shares stay on the selected profile and reject a stale or ambiguous actor before forwarding', async () => {
  const {handler, workspaces, calls, snapshots} = setup();
  snapshots.get('worker').sessions[0].profile_name = 'Not authoritative';
  snapshots.get('worker').rooms = []; // A recipient need not have joined or seen the room.
  const worker = (await workspaces.workspace()).sessions.find(item => item.label === 'Worker');
  assert.equal(worker.profile_name, 'Worker');
  const base = '/api/room-share-tokens';
  const query = '?session=' + worker.id + '&room=' + ROOM + '&expected_member=' + MEMBER_B;
  for (const [method, suffix, body] of [
    ['GET', ''], ['POST', '', {username: 'account', client_request_id: SUCCESSOR}],
    ['POST', '/revoke', {share_id: SUCCESSOR}], ['POST', '/redeem', {share_token: 'synthetic'}],
  ]) {
    const path = base + suffix;
    const result = await handler(request(path + query, method, body));
    assert.equal((await result.json()).source, 'worker');
    const last = calls.at(-1);
    const {search, ...forwarded} = last;
    assert.equal(new URLSearchParams(search).get('session'), 'same-local-id');
    assert.deepEqual(forwarded, {profile: 'worker', path, method, body: body ?? null,
      session: 'same-local-id', expectedMember: MEMBER_B});
  }
  const count = calls.length;
  for (const stale of [query.replace(MEMBER_B, MEMBER_A), query + '&session=other', query + '&expected_member=' + MEMBER_A]) {
    assert.equal((await handler(request(base + '/redeem' + stale, 'POST', {share_token: 'synthetic'}))).status, 409);
  }
  assert.equal(calls.length, count);
});
test('a revoked profile clears its rooms, also when no other profile is available', async () => {
  const profiles = [{key: 'lead', name: 'Lead'}];
  let answer = () => Response.json({rooms: [{id: ROOM, name: 'Protected', memberships: []}], sessions: [], retired_sessions: []});
  const workspaces = new Workspaces(profiles, async () => answer());
  assert.equal((await workspaces.workspace()).rooms.length, 1);
  answer = () => Response.json({state: 'sign_in_required', reason: 'session_revoked'}, {status: 409});
  const cleared = await workspaces.workspace();
  assert.deepEqual(cleared.rooms, []);
  assert.deepEqual(cleared.sessions.map(item => item.state), ['unavailable']);
  // Its sessions have ended: nobody waits for them, unlike for a profile that cannot be read.
  assert.deepEqual(cleared.profiles.map(item => item.pending), [false]);
  answer = () => Response.json({state: 'unavailable'}, {status: 503});
  await assert.rejects(workspaces.workspace(), /unavailable/);
});
