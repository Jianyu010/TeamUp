const test = require('node:test');
const assert = require('node:assert/strict');
const {Workspaces} = require('../../../../client/windows/native-desktop/workspaces.cjs');
const {createConsoleHandler} = require('../../../../client/windows/native-desktop/console-protocol.cjs');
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
    retired_sessions:[],directory_available:true,
  }]));
  const calls=[];const failures=new Set();
  const call=async(profile,req,target)=>{
    calls.push({profile:profile.key,path:target.pathname,session:target.searchParams.get('session'),method:req.method,
      body:req.method==='POST'?await req.json():null});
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
  assert.equal(data.sessions.length,2);assert.equal(new Set(data.sessions.map(s=>s.id)).size,2);
  assert.equal(data.rooms.length,1);assert.equal(data.rooms[0].memberships.length,2);
  assert.deepEqual(new Set(data.rooms[0].memberships.map(m=>m.session)),new Set(data.sessions.map(s=>s.id)));
  assert.equal(data.rooms[0].latest_message_id,'9223372036854775806');
  assert.equal(data.rooms[0].leadership_epoch,2);
  assert.equal(JSON.stringify(data).includes('private-owner'),false);
});
test('selecting a worker forwards its exact original session and never writes through the lead',async()=>{
  const {workspaces,handler,calls}=setup();const data=await workspaces.workspace();
  const worker=data.sessions.find(s=>s.label==='Worker');
  const response=await handler(request('/api/room-board?session='+worker.id+'&room='+ROOM,'POST',{rules:'test',protocol:'test'}));
  assert.equal(response.status,200);
  const writes=calls.filter(c=>c.method==='POST');
  assert.equal(writes.length,1);assert.equal(writes[0].profile,'worker');assert.equal(writes[0].session,'same-local-id');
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

test('an all-source outage invalidates every previously projected actor',async()=>{
  const {workspaces,handler,failures}=setup();
  const first=await workspaces.workspace();
  failures.add('lead');failures.add('worker');
  await assert.rejects(()=>workspaces.workspace());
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
    await wait;
    return Response.json({sessions:[{id:'late',state:'ready'}],rooms:[]});
  });
  const pending=workspaces.workspace();
  profiles.length=0;
  release();
  await assert.rejects(()=>pending);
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
