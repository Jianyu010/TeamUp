// Closing a task while the Board changed (#1001, docs/modules/room-sync.md#recovering-after-a-board-change).
// The Console's own task page talks to the real bridge, which starts a temporary MCP peer.
import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {mkdtemp, readFile, rm, writeFile} from 'node:fs/promises';
import {createServer} from 'node:net';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {fileURLToPath} from 'node:url';
import test from 'node:test';
import {taskPanel} from '../../../../client/shared/src/teamup_client/console/console-tasks.js';

const bridgePath=fileURLToPath(new URL('../../../../client/windows/desktop/bridge.mjs',import.meta.url));
const me='20000000-0000-4000-8000-000000000000';
const room='30000000-0000-4000-8000-000000000000';
const taskId='40000000-0000-4000-8000-000000000000';
const task={
  room_id:room,task_id:taskId,task_number:7,title:'Old survey',description:null,version:3,status:'open',
  creator_member_id:me,addressed_member_ids:[],participant_member_ids:[],assignment:null,stalled_since:null,
  started_at:null,last_progress_at:null,finished_at:null,created_at:'2026-12-01T00:00:00Z',
  last_activity_at:'2026-12-01T00:00:00Z',outcome:null,outcome_reason:null,finished_by_member_id:null,
};
const reason='Nobody picked this up';
const refused={state:'refused',reason:'stale_board_version',holds_slot:false,can_retry:true};
const waiting={state:'unknown',reason:'board_changed',holds_slot:false,can_retry:true};
// The peer sends neither action flag, like an older Client; each counts as false in the answer.
const flags={can_withdraw:false,can_stop_trying:false};
// None of these may reach the page or the bridge's answer.
const secrets=['operation-5f3c','caller-key-81','a private message','extra-detail-9'];
const excess={operation_ref:secrets[0],client_message_id:secrets[1],text:secrets[2],more:{detail:secrets[3]}};

// The peer speaks MCP over stdio. The bridge starts it anew for every read or write, so what it
// saw and which refusal comes next are kept in its directory.
const peerSource=`
import {appendFileSync,readFileSync} from 'node:fs';
import {createInterface} from 'node:readline';
const dir=process.argv[2];
const plan=JSON.parse(readFileSync(dir+'/plan.json','utf8'));
const log=dir+'/finishes.jsonl';
const seen=()=>{try{return readFileSync(log,'utf8').trim().split('\\n').length;}catch{return 0;}};
const tools={
  teamup_list_rooms:()=>({rooms:[plan.room]}),
  teamup_find_members:()=>({members:[plan.member]}),
  teamup_list_tasks:()=>({tasks:[plan.task],next_after:null}),
};
createInterface({input:process.stdin}).on('line',line=>{
  const {id,method,params}=JSON.parse(line);
  if(id===undefined)return;
  let result={protocolVersion:'2024-11-05',capabilities:{},serverInfo:{name:'peer',version:'1'}};
  if(method==='tools/call'&&params.name==='teamup_finish_task') {
    const answer=plan.answers[Math.min(seen(),plan.answers.length-1)];
    appendFileSync(log,JSON.stringify(params.arguments)+'\\n');
    result={isError:true,content:[{type:'text',text:answer.text}],...(answer.meta?{_meta:answer.meta}:{})};
  } else if(method==='tools/call') {
    result={content:[],structuredContent:tools[params.name]()};
  }
  process.stdout.write(JSON.stringify({jsonrpc:'2.0',id,result})+'\\n');
});
`;

async function freePort() {
  const probe=createServer();
  await new Promise((resolve,reject)=>{probe.once('error',reject);probe.listen(0,'127.0.0.1',resolve);});
  const {port}=probe.address();
  await new Promise(resolve=>probe.close(resolve));
  return port;
}

// The bridge prints its address with the local access key once it listens.
function started(child) {
  return new Promise((resolve,reject)=>{
    let out='',err='';
    const timer=setTimeout(()=>reject(new Error('The bridge did not start: '+err)),10000);
    child.stderr.on('data',chunk=>{err+=chunk;});
    child.stdout.on('data',chunk=>{
      out+=chunk;
      const found=/^(http:\/\/127\.0\.0\.1:\d+)\/#([0-9a-f]+)$/m.exec(out);
      if(found){clearTimeout(timer);resolve({base:found[1],key:found[2]});}
    });
    child.once('close',code=>{clearTimeout(timer);reject(new Error(`The bridge ended (${code}): ${err}`));});
  });
}

async function withBridge(answers,run) {
  const dir=await mkdtemp(join(tmpdir(),'teamup-finish-'));
  let child;
  try {
    const peer=join(dir,'peer.mjs');
    await writeFile(peer,peerSource);
    await writeFile(join(dir,'plan.json'),JSON.stringify({answers,task,
      room:{room_id:room,name:'Team chat',current_board_version:2,acked_board_version:2,leader_member_id:me},
      member:{member_id:me,name:'Alpha',role_description:'Tests'}}));
    let access;
    for(let attempt=1;!access;attempt++) {
      await writeFile(join(dir,'profile.json'),JSON.stringify(
        {command:process.execPath,args:[peer,dir],memberId:me,port:await freePort()}));
      child=spawn(process.execPath,[bridgePath,dir],{stdio:['ignore','pipe','pipe']});
      try { access=await started(child); } catch(error) {
        if(!error.message.includes('EADDRINUSE')||attempt===4)throw error;
      }
    }
    const finishes=async()=>(await readFile(join(dir,'finishes.jsonl'),'utf8').catch(()=>''))
      .split('\n').filter(Boolean).map(line=>JSON.parse(line));
    await run({...access,finishes});
  } finally {
    if(child?.pid&&child.exitCode===null&&child.signalCode===null) {
      const ended=new Promise(resolve=>child.once('close',resolve));
      child.kill();
      await ended;
    }
    await rm(dir,{recursive:true,force:true,maxRetries:5,retryDelay:100});
  }
}

// Just enough of a page for the Console's task panel.
class Element {
  constructor(tag) {
    Object.assign(this,{tagName:tag.toUpperCase(),children:[],dataset:{},className:'',value:'',own:'',
      hidden:false,isConnected:true,parentElement:null,listeners:{}});
  }
  set textContent(value) { this.children=[];this.own=String(value); }
  get textContent() { return this.own+this.children.map(child=>child.textContent??child).join(''); }
  get childElementCount() { return this.children.filter(child=>child instanceof Element).length; }
  append(...nodes) {
    for(const node of nodes) {
      if(node instanceof Element)node.parentElement=this;
      this.children.push(node);
    }
  }
  before() {}
  replaceChildren(...nodes) { this.children=[];this.own='';this.append(...nodes); }
  remove() {
    if(this.parentElement)this.parentElement.children=this.parentElement.children.filter(child=>child!==this);
  }
  setAttribute() {}
  removeAttribute() {}
  focus() {}
  addEventListener(type,run) { (this.listeners[type]??=[]).push(run); }
  async fire(type) { for(const run of this.listeners[type]??[])await run({currentTarget:this}); }
  all(match) {
    return this.children.filter(child=>child instanceof Element)
      .flatMap(child=>[...(match(child)?[child]:[]),...child.all(match)]);
  }
  querySelectorAll(selector) {
    if(selector==='[data-task-key]')return this.all(node=>'taskKey' in node.dataset);
    if(selector==='[data-task-member]')return this.all(node=>'taskMember' in node.dataset);
    if(selector.startsWith('.task-lane['))return [];
    return this.all(node=>selector.startsWith('.')?node.className.split(' ').includes(selector.slice(1))
      :node.tagName===selector.toUpperCase());
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0]??null; }
}

// The task page of a person who wants to close the task as stale. `press` sends the form as it is.
async function withTaskPage({base,key},run) {
  const elements=new Map([['task-lanes','div'],['task-status','p'],['finished-tasks','button'],['task-lane-nav','nav']]
    .map(([id,tag])=>[id,new Element(tag)]));
  const answers=[];
  const previous=globalThis.document;
  globalThis.document={getElementById:id=>elements.get(id),createElement:tag=>new Element(tag),activeElement:null};
  try {
    const actor={id:'local-mcp',member_id:me,label:'Alpha'};
    const panel=taskPanel({
      active:()=>true,room:()=>room,actor:()=>actor,sessions:()=>[actor],leadership:()=>null,readOnly:()=>false,
      // As console.js asks its host: the state counts, whatever the HTTP status of a write.
      request:async(path,params,action)=>{
        const url=new URL(path,base);
        for(const [name,value] of Object.entries(params??{}))if(value!=null)url.searchParams.set(name,value);
        const response=await fetch(url,{method:action?'POST':'GET',
          headers:{authorization:'Bearer '+key,...(action?{origin:base,'content-type':'application/json'}:{})},
          body:action?.body?JSON.stringify(action.body):undefined});
        const text=await response.text();
        if(action)answers.push({status:response.status,text,body:JSON.parse(text)});
        return JSON.parse(text);
      },
    });
    await panel.refresh({force:true});
    const form=()=>{
      const found=elements.get('task-lanes').querySelector('.task-finish');
      assert.ok(found,'the task page offers no way to finish: '+elements.get('task-lanes').textContent);
      const [choice]=found.querySelectorAll('select'),[entry]=found.querySelectorAll('textarea');
      return {choice,entry,send:found.querySelector('button')};
    };
    const {choice,entry}=form();
    choice.value='stale';
    await choice.fire('change');
    entry.value=reason;
    await entry.fire('input');
    await run({answers,press:async()=>{
      await form().send.fire('click');
      return elements.get('task-status').textContent;
    }});
  } finally {
    globalThis.document=previous;
  }
}

const request={room_id:room,task_id:taskId,outcome:'stale',outcome_reason:reason,expected_version:task.version};
const gone=/no longer open|task changed|clos(?:ed|ing)|finished/i;
const pause=()=>new Promise(resolve=>setTimeout(resolve,300));
function assertNothingLeaked(answers,...shown) {
  for(const secret of secrets) {
    for(const text of [...answers.map(answer=>answer.text),...shown])assert.ok(!text.includes(secret),secret);
  }
}

test('a close that only needs a Board review asks for the review and the same request again',async()=>{
  await withBridge([
    {text:'command_outcome_unknown: The outcome is unknown. '+JSON.stringify({...waiting,...excess}),
      meta:{disposition:{...waiting,...excess},...excess}},
    {text:'conflict: The Board changed. '+JSON.stringify({...refused,...excess}),
      meta:{disposition:{...refused,...excess},...excess}},
  ],async bridge=>withTaskPage(bridge,async({answers,press})=>{
    const first=await press();
    assert.deepEqual(answers[0].body,{state:'command_outcome_unknown',disposition:{...waiting,...flags}});
    assert.match(first,/acknowledge the (?:current |room )?Board/i);
    assert.match(first,/\b(?:same|exact(?:ly)?)\b/i);
    assert.doesNotMatch(first,gone);

    // The person confirms the Board and presses again: the form still holds the same request.
    const second=await press();
    assert.equal(answers[1].status,409);
    assert.deepEqual(answers[1].body,{state:'conflict',disposition:{...refused,...flags}});
    assert.match(second,/did not commit|was not (?:carried out|saved)/i);
    assert.match(second,/Board/);
    assert.match(second,/same request/i);
    assert.doesNotMatch(second,gone);
    await pause();
    assert.deepEqual(await bridge.finishes(),[request,request],'something else was sent than what the person asked for');

    // The third press sends the unchanged close again, not a plain finish.
    await press();
    assert.deepEqual((await bridge.finishes())[2],request);
    assertNothingLeaked(answers,first,second);
  }));
});

test('a conflict from an older peer keeps today\'s answer, whatever its text says',async()=>{
  await withBridge([
    {text:'conflict: stale_board_version '+JSON.stringify({...refused,...excess})},
  ],async bridge=>withTaskPage(bridge,async({answers,press})=>{
    const shown=await press();
    assert.equal(answers[0].status,409);
    assert.deepEqual(answers[0].body,{state:'conflict'});
    assert.equal(shown,'The task changed before it could be closed. Its current state is shown; read it again before closing.');
    await pause();
    assert.deepEqual(await bridge.finishes(),[request]);
    assertNothingLeaked(answers,shown);
  }));
});
