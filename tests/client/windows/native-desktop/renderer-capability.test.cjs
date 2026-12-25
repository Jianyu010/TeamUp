const test=require('node:test');
const assert=require('node:assert/strict');
const {readFileSync}=require('node:fs');
const {join}=require('node:path');
const vm=require('node:vm');

test('only advertised native shell changes read deadlines and focus refresh',()=>{
  const source=readFileSync(join(__dirname,'../../../../client/shared/src/teamup_client/console/console.js'),'utf8');
  const snippet=source.slice(source.indexOf('const slowDesktopReads ='),source.indexOf('const transcriptCatchUpDelay ='));
  const {timeout,focus,sameEpoch,changedEpoch}=vm.runInNewContext(snippet+
    ';({timeout:consoleReadTimeout,focus:shouldRefreshOnFocus,sameEpoch:sameWorkspaceHistory,changedEpoch:workspaceHistoryChanged})');
  for (const workspace of [undefined, null, {}, {sessions:[],rooms:[]}, {workspace_poll_supported:true}]) {
    assert.equal(timeout(workspace,'/api/room',null),21000);
    assert.equal(timeout(workspace,'/api/room',{body:{}}),21000);
  }
  for (const workspace of [undefined, null, {}, {sessions:[],rooms:[]}]) {
    assert.equal(focus(false,true,workspace),true);
    assert.equal(focus(true,false,workspace),false);
    assert.equal(changedEpoch(workspace,{room_history_epoch:'new'}),workspace != null);
  }
  assert.equal(sameEpoch(null,{}),false);
  assert.equal(sameEpoch(undefined,{}),false);
  assert.equal(sameEpoch({},{}),true);
  assert.equal(sameEpoch(null,{room_history_epoch:'new'}),false);
  assert.equal(changedEpoch({room_history_epoch:'old'},{room_history_epoch:'old'}),false);
  assert.equal(changedEpoch({room_history_epoch:'old'},{room_history_epoch:'new'}),true);
  assert.equal(changedEpoch({room_history_epoch:'old'},null),true);
  assert.equal(changedEpoch({room_history_epoch:0},{room_history_epoch:1}),true);
  assert.equal(changedEpoch({room_history_epoch:0},{room_history_epoch:0}),false);
  assert.equal(changedEpoch({room_history_epoch:0},{}),true);
  assert.equal(changedEpoch({},{}),false);
  assert.equal(timeout({native_shell:true},'/api/room',null),70000);
  assert.equal(timeout({native_shell:true},'/api/retired',null),70000);
  assert.equal(timeout({},'/api/retired',null),21000);
  assert.equal(timeout({native_shell:true},'/api/retired',{body:{}}),21000);
  assert.equal(timeout({native_shell:true},'/api/team',null),21000);
  assert.equal(focus(true,false,{}),false);
  assert.equal(focus(true,false,{native_shell:true}),true);
  assert.equal(focus(true,false,{workspace_poll_supported:true}),true);
  assert.equal(focus(false,true,{}),true);
});


test('native startup enables shared Settings and retains legacy fragment behavior',()=>{
  const renderer=readFileSync(join(__dirname,'../../../../client/shared/src/teamup_client/console/console.js'),'utf8');
  const main=readFileSync(join(__dirname,'../../../../client/windows/native-desktop/main.cjs'),'utf8');
  const html=readFileSync(join(__dirname,'../../../../client/shared/src/teamup_client/console/index.html'),'utf8');
  assert.match(main, /loadURL\(CONSOLE_URL\)/);
  assert.match(html, /<button\b[^>]*id="open-settings"[^>]*\bhidden\b/);
  // The first-run connection screen (#571) stays hidden unless a host reports
  // the setup state, and the native shell publishes no connection route.
  assert.match(html, /<section\b[^>]*id="connection-setup"[^>]*\bhidden\b/);
  const native=readFileSync(join(__dirname,'../../../../client/windows/native-desktop/console-protocol.cjs'),'utf8');
  assert.doesNotMatch(native, /\/api\/connection/);
  assert.doesNotMatch(main, /reopen|setup_required/);
  const start=renderer.lastIndexOf('if (desktop || key) {');
  assert.ok(start >= 0);
  const startup=renderer.slice(start);
  for (const [desktop,key,hash,expectedSettings,expectedVersions] of [
    [true,undefined,'#no-host-settings',0,false],
    [true,undefined,'',1,false],
    [true,undefined,'#other',1,false],
    [false,'credential','#no-host-settings',0,true],
  ]) {
    const versions={hidden:true};
    const calls=[];
    vm.runInNewContext(startup,{desktop,key,location:{hash},
      get:id=>{assert.equal(id,'versions');return versions;},
      showConnection:value=>calls.push(value.connection),
      startSettings:()=>{calls.push('settings');versions.hidden=false;},
      refresh:()=>calls.push('refresh'),
      setConnection:()=>calls.push('missing-credential'),renderWorkspace:()=>{},
    });
    assert.equal(calls.filter(item=>item==='settings').length,expectedSettings);
    assert.equal(versions.hidden,expectedVersions);
    assert.equal(calls.filter(item=>item==='refresh').length,1);
    if (desktop) assert.equal(calls[0],'connecting');
  }
});


test('empty startup Workspace keeps preview and poll capabilities disabled',()=>{
  const source=readFileSync(join(__dirname,'../../../../client/shared/src/teamup_client/console/console.js'),'utf8');
  assert.match(source,/workspace:\s*\{sessions:\s*\[\],\s*rooms:\s*\[\]\}/);
  const normalize=source.match(/const previousWorkspace = state\.workspace;\s*state\.workspace \?\?= \{sessions: \[\], rooms: \[\]\};/)?.[0];
  assert.ok(normalize);
  for (const missing of [null, undefined]) {
    const state={workspace:missing};
    const previous=vm.runInNewContext(normalize+';previousWorkspace', {state});
    assert.equal(previous,missing);
    assert.equal(JSON.stringify(state.workspace),'{"sessions":[],"rooms":[]}');
  }
  const warm=source.match(/const warmRooms = .*?;/)?.[0];
  const poll=source.match(/const params = poll && .*?;/)?.[0];
  assert.ok(warm && poll);
  for(const workspace of [undefined,null,{}, {sessions:[],rooms:[]}]) {
    assert.equal(vm.runInNewContext(warm+';warmRooms()', {desktop:true,state:{workspace}}),false);
    assert.equal(vm.runInNewContext(poll+';params', {poll:true,state:{workspace}}),undefined);
  }
  assert.equal(vm.runInNewContext(warm+';warmRooms()', {desktop:true,state:{workspace:{room_previews_supported:true}}}),true);
  assert.equal(vm.runInNewContext(poll+';params.poll', {poll:true,state:{workspace:{workspace_poll_supported:true}}}),'1');
});
