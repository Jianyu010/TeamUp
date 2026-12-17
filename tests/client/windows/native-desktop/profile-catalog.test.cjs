const test = require('node:test');
const assert = require('node:assert/strict');
const { mkdtemp, mkdir, writeFile, rm, symlink, realpath } = require('node:fs/promises');
const { tmpdir } = require('node:os');
const { join } = require('node:path');
const { ProfileCatalog, transport } = require('../../../../client/windows/native-desktop/profile-catalog.cjs');
const { Workspaces } = require('../../../../client/windows/native-desktop/workspaces.cjs');

async function setup(t) {
  const root = await mkdtemp(join(tmpdir(), 'teamup-catalog-'));
  t.after(() => rm(root, {recursive:true,force:true}));
  async function profile(folder, url='http://127.0.0.1:8765') {
    const path = join(root, folder, 'client.json');
    await mkdir(join(root,folder), {recursive:true});
    await writeFile(path, JSON.stringify({server_url:url,account_token:'never-project-this'}));
    return path;
  }
  return {root,profile,catalog:new ProfileCatalog(root)};
}

test('new profiles and sessions appear in the next full refresh without relaunching', async t => {
  const {root,profile,catalog}=await setup(t);
  await profile('');
  const states=new Map();
  const call=async(p)=>Response.json({sessions:states.get(p.name)??[],rooms:[]});
  const workspaces=new Workspaces(()=>catalog.discover(),call);
  assert.equal((await workspaces.workspace()).sessions.length,0);
  await profile('new-worker');
  states.set('new-worker',[{id:'local',member_id:'worker',state:'ready',label:'New worker'}]);
  const first=await workspaces.workspace();
  assert.equal(first.sessions[0].label,'New worker');
  const id=first.sessions[0].id;
  states.get('new-worker').push({id:'second',member_id:'worker-2',state:'ready',label:'Second session'});
  const second=await workspaces.workspace();
  assert.equal(second.sessions.length,2);
  assert.equal(second.sessions[0].id,id);
  assert.equal(JSON.stringify(second).includes('never-project-this'),false);
  await rm(join(root,'new-worker'),{recursive:true});
  const response=await workspaces.handle(new Request('teamup://console/api/room?session='+id),
    new URL('teamup://console/api/room?session='+id));
  assert.equal(response.status,404);
  assert.equal((await workspaces.workspace()).sessions.length,0);
});

test('the Server remains pinned when the primary profile disappears or changes transport', async t => {
  const {root,profile,catalog}=await setup(t);
  const primary=await profile('');
  await profile('same-server');
  await profile('foreign','http://127.0.0.1:9999');
  assert.equal((await catalog.discover()).length,2);
  await rm(primary);
  assert.deepEqual((await catalog.discover()).map(p=>p.name),['same-server']);
  await profile('same-server','http://127.0.0.1:9999');
  assert.deepEqual(await catalog.discover(),[]);
  await writeFile(join(root,'client.json'),'{incomplete');
  assert.deepEqual(await catalog.discover(),[]);
});

test('linked profile directories and nested histories are not discovered', async t => {
  const {root,profile,catalog}=await setup(t);
  await profile('');
  await profile('backups/older');
  const outside=await mkdtemp(join(tmpdir(),'teamup-outside-'));
  t.after(()=>rm(outside,{recursive:true,force:true}));
  await writeFile(join(outside,'client.json'),JSON.stringify({server_url:'http://127.0.0.1:8765'}));
  await symlink(outside,join(root,'linked'),process.platform==='win32'?'junction':'dir');
  assert.equal((await catalog.discover()).length,1);
});

test('same-path replacement preserves profile identity while changing its revision',async t=>{
  const {root,profile,catalog}=await setup(t);
  const path=await profile('worker');
  const old=(await catalog.discover())[0];
  await writeFile(path,JSON.stringify({server_url:'http://127.0.0.1:8765',account_token:'replacement-secret'}));
  const fresh=(await catalog.discover())[0];
  assert.equal(old.key,fresh.key);
  assert.notEqual(old.revision,fresh.revision);
  assert.equal(fresh.config,await realpath(path));
  assert.equal(JSON.stringify(fresh).includes('replacement-secret'),false);
});

test('rewriting a profile preserves session ID but rejects its previously issued route',async t=>{
  const {profile,catalog}=await setup(t);
  const path=await profile('worker');
  const workspaces=new Workspaces(()=>catalog.discover(),async()=>Response.json({
    sessions:[{id:'local',member_id:'member',state:'ready'}],rooms:[],
    expected_actor_supported:true,room_history_epoch:'epoch'}));
  const first=await workspaces.workspace();
  await writeFile(path,JSON.stringify({server_url:'http://127.0.0.1:8765',account_token:'replacement'}));
  const old=new URL('teamup://console/api/team?session='+first.sessions[0].id);
  assert.equal((await workspaces.handle(new Request(old),old)).status,404);
  const fresh=await workspaces.workspace();
  assert.equal(fresh.sessions[0].id,first.sessions[0].id);
});

test('CA transport resolves relative paths per profile and canonicalizes the same file',async t=>{
  const {root,profile}=await setup(t);
  const rootConfig=await profile('');
  const workerConfig=await profile('worker');
  const rootCA=join(root,'ca.pem');
  const workerCA=join(root,'worker','ca.pem');
  await writeFile(rootCA,'root CA');
  await writeFile(workerCA,'worker CA');
  const config=ca=>JSON.stringify({server_url:'https://example.test',ca_file:ca});
  await writeFile(rootConfig,config('ca.pem'));
  await writeFile(workerConfig,config('ca.pem'));
  const isolated=new ProfileCatalog(root);
  assert.deepEqual((await isolated.discover()).map(p=>p.name),['Windows Client']);
  await writeFile(workerConfig,config(rootCA));
  assert.deepEqual((await isolated.discover()).map(p=>p.name),['Windows Client','worker']);
  await writeFile(workerConfig,config('../ca.pem'));
  assert.deepEqual((await isolated.discover()).map(p=>p.name),['Windows Client','worker']);
  await writeFile(workerConfig,config('missing-ca.pem'));
  assert.deepEqual((await isolated.discover()).map(p=>p.name),['Windows Client']);
});


test('CA field follows Client validation and invalid profiles fail closed', async t => {
  const {root,profile,catalog}=await setup(t);
  await profile('');
  const path=await profile('worker');
  const base={server_url:'http://127.0.0.1:8765'};
  assert.equal(typeof await transport(base,path),'string');
  for (const value of [null, '', '   ', '\u0085', '\u001c', '\0', '\ud800', false, 0, []]) {
    await writeFile(path,JSON.stringify({...base,ca_file:value}));
    await assert.rejects(()=>transport({...base,ca_file:value},path));
    assert.deepEqual((await catalog.discover()).map(p=>p.name),['Windows Client']);
  }
  await writeFile(join(root,'worker','ca.pem'),'test CA');
  assert.equal(typeof await transport({...base,ca_file:'ca.pem'},path),'string');
  await writeFile(join(root,'worker','\ufeff'),'test CA');
  assert.equal(typeof await transport({...base,ca_file:'\ufeff'},path),'string');
});
