const test=require('node:test');
const assert=require('node:assert/strict');
const {readFileSync}=require('node:fs');
const {join}=require('node:path');
const vm=require('node:vm');

test('only advertised native shell changes read deadlines and focus refresh',()=>{
  const source=readFileSync(join(__dirname,'../../../../client/shared/src/teamup_client/console/console.js'),'utf8');
  const snippet=source.slice(source.indexOf('const slowDesktopReads ='),source.indexOf('const transcriptCatchUpDelay ='));
  const {timeout,focus}=vm.runInNewContext(snippet+';({timeout:consoleReadTimeout,focus:shouldRefreshOnFocus})');
  for (const workspace of [{}, {workspace_poll_supported:true}]) {
    assert.equal(timeout(workspace,'/api/room',null),21000);
    assert.equal(timeout(workspace,'/api/room',{body:{}}),21000);
  }
  assert.equal(timeout({native_shell:true},'/api/room',null),70000);
  assert.equal(timeout({native_shell:true},'/api/team',null),21000);
  assert.equal(focus(true,false,{}),false);
  assert.equal(focus(true,false,{native_shell:true}),true);
  assert.equal(focus(true,false,{workspace_poll_supported:true}),true);
  assert.equal(focus(false,true,{}),true);
});
