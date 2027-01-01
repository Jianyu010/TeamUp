// Which key the desktop bridge gives a repeated progress note (#1001,
// docs/modules/room-sync.md, "Durable room command outcomes").
import assert from 'node:assert/strict';
import test from 'node:test';
import {makeConsoleApi} from '../../../../client/windows/desktop/console-api.mjs';

const room='10000000-0000-4000-8000-000000000000';
const me='20000000-0000-4000-8000-000000000000';
const task='40000000-0000-4000-8000-000000000000';
const url=new URL(`/api/tasks/${task}/progress?session=local-mcp&room=${room}`,'http://127.0.0.1');
const outcome=(state,reason,can_retry)=>({state,reason,holds_slot:false,can_retry});
const failure=(code,disposition)=>Object.assign(new Error(code),{code,...(disposition?{disposition}:{})});

// Reports the same note once per answer and returns the answers and the keys that were sent.
async function report(answers) {
  const keys=[],results=[];
  const api=makeConsoleApi(async calls=>calls.map(([tool,args])=>{
    if(tool==='teamup_list_rooms')
      return {rooms:[{room_id:room,name:'Team chat',current_board_version:1,acked_board_version:1}]};
    if(tool==='teamup_find_members')return {members:[{member_id:me,role_description:'Tests'}]};
    assert.equal(tool,'teamup_report_progress');
    assert.equal(args.note,'Half done');
    keys.push(args.client_progress_id);
    const answer=answers[keys.length-1];
    if(answer instanceof Error)throw answer;
    return answer;
  }),{memberId:me});
  for(const _ of answers)results.push(await api('POST',url,async()=>({note:'Half done'})).catch(error=>error));
  return {keys,results};
}

test('after a final refusal the same note goes out with a new key',async()=>{
  for(const [code,reason] of [['not_found','access_lost'],['conflict','server_conflict']]) {
    const final=outcome('refused',reason,false);
    const {keys,results}=await report([failure(code,final),{task_id:task}]);
    assert.deepEqual(results[0],{state:code,disposition:final});
    assert.equal(results[1].state,'ready');
    assert.equal(keys.length,2);
    assert.ok(keys[1]);
    assert.notEqual(keys[1],keys[0],code+': the used key was sent again');
  }
});

// The other side of the rule (#1119, F26): an answer that can no longer be repeated gives the
// next note a new key, so the same words can be sent again.
test('after an answer that is final the same note goes out with a new key',async()=>{
  for(const error of [
    failure('conflict',outcome('confirmed','server_conflict',true)),
    failure('conflict',outcome('confirmed','server_conflict',false)),
    failure('unavailable',outcome('never_sent','unavailable',false)),
    failure('unavailable',outcome('temporary','unavailable',false)),
  ]) {
    const {keys,results}=await report([error,{task_id:task}]);
    assert.equal(keys.length,2);
    assert.ok(keys[1]);
    assert.notEqual(keys[1],keys[0],error.code+' '+JSON.stringify(error.disposition)+': the used key was sent again');
    assert.equal(results[1].state,'ready');
  }
});

// Guards what already works: a new key here could record the note twice.
test('a note that may have arrived or only has to wait keeps its key',async()=>{
  for(const error of [
    failure('command_outcome_unknown',outcome('unknown','outcome_unknown',true)),
    failure('command_outcome_unknown',outcome('unknown','server_conflict',false)),
    failure('unavailable',outcome('temporary','unavailable',true)),
    failure('conflict',outcome('refused','stale_board_version',true)),
    failure('unavailable'),
  ]) {
    const {keys}=await report([error,{task_id:task}]);
    assert.equal(keys.length,2);
    assert.equal(keys[1],keys[0],error.code+' '+JSON.stringify(error.disposition));
  }
});
