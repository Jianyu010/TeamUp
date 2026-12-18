const test = require('node:test');
const assert = require('node:assert/strict');
const http = require('node:http');
const {resolve} = require('node:path');
const {pathToFileURL} = require('node:url');
const {Workspaces} = require('../../../../client/windows/native-desktop/workspaces.cjs');
const {createConsoleHandler, forward} = require('../../../../client/windows/native-desktop/console-protocol.cjs');

const ROOM = '247629c4-8e54-4d0e-8b25-7a8c43bf85b2';
const MEMBER_A = '93e57f02-b2d7-4145-a968-9f0b60319c71';
const MEMBER_B = 'a4a4610b-42b2-45d3-9002-c4ee89fe3427';
const SUCCESSOR = '1fb1fae4-88ac-4bb8-aec1-be36cb403825';
const DM = '5c2a0f3d-9a1b-4c7e-8f21-6d0b3c9e4a55';

function request(path, method = 'GET', body, origin = 'teamup://console') {
  const value = new Request('teamup://console' + path, {
    method, headers: body ? {'Content-Type': 'application/json'} : {}, body: body ? JSON.stringify(body) : undefined,
  });
  Object.defineProperty(value, 'initiatorOrigin', {value: origin});
  return value;
}

// Both profiles serve the same local session ID under different members, so a
// read that reaches the wrong source is observable.
function setup(flags = {}) {
  const profiles = [{key: 'lead', name: 'Lead'}, {key: 'worker', name: 'Worker'}];
  const snapshots = new Map(profiles.map((profile, index) => {
    const session = {id: 'same-local-id', label: profile.name, state: 'ready', harness: 'codex',
      member_id: index ? MEMBER_B : MEMBER_A};
    if (flags[profile.key] !== undefined) session.dm_index = flags[profile.key];
    return [profile.key, {
      sessions: [session],
      rooms: [{id: ROOM, name: 'Shared', latest_message_id: index ? '9223372036854775806' : '1',
        memberships: [{session: 'same-local-id', acknowledged: 2, current: 2}]}],
      retired_sessions: [], directory_available: true, expected_actor_supported: true, room_history_epoch: 'epoch-1',
    }];
  }));
  const calls = [];
  const call = async (profile, req, target, expectedMember) => {
    calls.push({profile: profile.key, path: target.pathname, method: req.method, query: target.search,
      session: target.searchParams.get('session'), expectedMember});
    if (target.pathname === '/api/workspace') return Response.json(snapshots.get(profile.key));
    if (target.pathname === '/api/dms') return Response.json({state: 'ready', source: profile.key,
      dms: [{dm_id: DM, peer_member_id: MEMBER_B, retained_message_count: 2, latest_message_id: 7,
        latest_message_at: '2026-12-18T00:00:00Z'}], next_after: null});
    if (target.pathname === '/api/dm-messages') return Response.json({state: 'ready', source: profile.key,
      messages: [{message_id: 7, sender_member_id: MEMBER_A, text: 'hello', created_at: '2026-12-18T00:00:00Z'}],
      expired_through_message_id: null, history_truncated: false});
    return Response.json({state: 'ready', source: profile.key});
  };
  const workspaces = new Workspaces(profiles, call);
  const handler = createConsoleHandler(__dirname, () => null, () => {}, (req, target) => workspaces.handle(req, target));
  return {workspaces, handler, snapshots, calls, profiles};
}

function dmCalls(calls, path) {
  return calls.filter(call => call.path === path);
}

test('the native protocol admits the read-only DM routes and forwards their full query', async () => {
  const seen = [];
  const handler = createConsoleHandler(__dirname, () => null, () => {}, (req, target) => {
    seen.push({method: req.method, path: target.pathname, search: target.search});
    return Response.json({state: 'ready'});
  });
  const list = '/api/dms?session=opaque&expected_member=' + MEMBER_A + '&after=&limit=50';
  const transcript = '/api/dm-messages?session=opaque&expected_member=' + MEMBER_A + '&dm=' + DM + '&limit=100';
  assert.equal((await handler(request(list))).status, 200);
  assert.equal((await handler(request(transcript))).status, 200);
  assert.deepEqual(seen, [
    {method: 'GET', path: '/api/dms', search: '?session=opaque&expected_member=' + MEMBER_A + '&after=&limit=50'},
    {method: 'GET', path: '/api/dm-messages', search: '?session=opaque&expected_member=' + MEMBER_A + '&dm=' + DM + '&limit=100'},
  ]);
  // There is no composer, no conversation creation and no send.
  assert.equal((await handler(request('/api/dms?session=opaque', 'POST', {text: 'no composer'}))).status, 404);
  assert.equal((await handler(request('/api/dm-messages?session=opaque&dm=' + DM, 'POST', {text: 'no send'}))).status, 404);
  assert.equal((await handler(request(list, 'GET', undefined, 'https://untrusted.example'))).status, 403);
  assert.equal((await handler(request('/api/dm?session=opaque&expected_member=' + MEMBER_A))).status, 404);
  assert.equal(seen.length, 2);
});

test('a DM read reaches only its own source Client with the full query and the expected-member header', async t => {
  const serve = async member => {
    const seen = [];
    const snapshot = {sessions: [{id: 'same-local-id', label: member === MEMBER_A ? 'Lead' : 'Worker', state: 'ready',
      harness: 'codex', member_id: member, dm_index: true}],
      rooms: [], retired_sessions: [], directory_available: true, expected_actor_supported: true, room_history_epoch: 'epoch-1'};
    const server = http.createServer((req, res) => {
      seen.push({path: req.url, member: req.headers['x-teamup-expected-member']});
      res.writeHead(200, {'Content-Type': 'application/json'});
      res.end(JSON.stringify(req.url.startsWith('/api/workspace') ? snapshot : {state: 'ready'}));
    });
    await new Promise(done => server.listen(0, '127.0.0.1', done));
    t.after(() => new Promise(done => { server.closeAllConnections(); server.close(done); }));
    return {port: server.address().port, seen};
  };
  const lead = await serve(MEMBER_A);
  const worker = await serve(MEMBER_B);
  const endpoints = new Map([['lead', lead], ['worker', worker]]);
  const profiles = [{key: 'lead', name: 'Lead'}, {key: 'worker', name: 'Worker'}];
  const workspaces = new Workspaces(profiles, (profile, req, url, expected) =>
    forward(req, url, {port: endpoints.get(profile.key).port, token: 'secret'}, expected));
  const handler = createConsoleHandler(__dirname, () => null, () => {}, (req, target) => workspaces.handle(req, target));
  const data = await workspaces.workspace();
  const session = data.sessions.find(item => item.label === 'Lead');
  assert.equal(session.dm_index, true);

  const list = await handler(request('/api/dms?session=' + session.id + '&expected_member=' + MEMBER_A + '&after=&limit=50'));
  assert.equal(list.status, 200);
  assert.deepEqual(lead.seen.filter(entry => !entry.path.startsWith('/api/workspace')), [
    {path: '/api/dms?session=same-local-id&expected_member=' + MEMBER_A + '&after=&limit=50', member: MEMBER_A},
  ]);
  const transcript = await handler(request('/api/dm-messages?session=' + session.id + '&expected_member=' + MEMBER_A + '&dm=' + DM + '&limit=100'));
  assert.equal(transcript.status, 200);
  assert.deepEqual(lead.seen.filter(entry => !entry.path.startsWith('/api/workspace'))[1], {
    path: '/api/dm-messages?session=same-local-id&expected_member=' + MEMBER_A + '&dm=' + DM + '&limit=100', member: MEMBER_A,
  });
  // The other profile never saw a DM read, only its own Workspace inventory.
  assert.deepEqual(worker.seen.filter(entry => !entry.path.startsWith('/api/workspace')), []);
});

test('the merged Workspace advertises DM eligibility per source session and never synthesizes it', async () => {
  for (const flag of [undefined, false, 'true', 1, null, {}]) {
    const {workspaces} = setup({lead: true, worker: flag});
    const data = await workspaces.workspace();
    const lead = data.sessions.find(item => item.label === 'Lead');
    const worker = data.sessions.find(item => item.label === 'Worker');
    assert.equal(lead.dm_index, true);
    assert.equal(lead.member_id, MEMBER_A);
    assert.equal('dm_index' in worker, false, String(flag));
    assert.equal(data.capabilities?.includes?.('dm_index') ?? false, false);
  }
});

test('both DM reads on an eligible session stay on that session and that profile', async () => {
  const {workspaces, handler, calls} = setup({lead: true, worker: true});
  const data = await workspaces.workspace();
  const lead = data.sessions.find(item => item.label === 'Lead');
  const worker = data.sessions.find(item => item.label === 'Worker');

  const list = await handler(request('/api/dms?session=' + lead.id + '&expected_member=' + MEMBER_A + '&after=&limit=50'));
  assert.equal(list.status, 200);
  assert.equal((await list.json()).source, 'lead');
  const transcript = await handler(request('/api/dm-messages?session=' + lead.id + '&expected_member=' + MEMBER_A + '&dm=' + DM + '&limit=100'));
  assert.equal(transcript.status, 200);
  assert.equal((await transcript.json()).source, 'lead');

  const lists = dmCalls(calls, '/api/dms');
  const transcripts = dmCalls(calls, '/api/dm-messages');
  assert.equal(lists.length, 1);
  assert.equal(transcripts.length, 1);
  assert.equal(lists[0].profile, 'lead');
  assert.equal(transcripts[0].profile, 'lead');
  assert.equal(lists[0].session, 'same-local-id');
  assert.equal(transcripts[0].session, 'same-local-id');
  assert.equal(lists[0].expectedMember, MEMBER_A);
  assert.equal(transcripts[0].expectedMember, MEMBER_A);
  assert.deepEqual(Object.fromEntries(new URLSearchParams(lists[0].query)),
    {session: 'same-local-id', expected_member: MEMBER_A, after: '', limit: '50'});
  assert.deepEqual(Object.fromEntries(new URLSearchParams(transcripts[0].query)),
    {session: 'same-local-id', expected_member: MEMBER_A, dm: DM, limit: '100'});
  // A read for the worker session is routed to the worker profile alone.
  const other = await handler(request('/api/dms?session=' + worker.id + '&expected_member=' + MEMBER_B));
  assert.equal(other.status, 200);
  assert.equal(dmCalls(calls, '/api/dms').filter(call => call.profile === 'worker').length, 1);
  assert.equal(dmCalls(calls, '/api/dms').filter(call => call.profile === 'lead').length, 1);
});

test('a session whose source cannot serve the index is denied before forwarding', async () => {
  for (const flag of [undefined, false, 'true', 1, null]) {
    const {workspaces, handler, calls} = setup({lead: true, worker: flag});
    const data = await workspaces.workspace();
    const worker = data.sessions.find(item => item.label === 'Worker');
    assert.equal('dm_index' in worker, false);
    const before = calls.length;
    for (const path of ['/api/dms?session=' + worker.id + '&expected_member=' + MEMBER_B,
      '/api/dm-messages?session=' + worker.id + '&expected_member=' + MEMBER_B + '&dm=' + DM]) {
      const response = await handler(request(path));
      assert.equal(response.status, 404, String(flag));
      assert.deepEqual(await response.json(), {state: 'not_found'});
    }
    // Only the source Workspace was read; no DM request was forwarded.
    assert.deepEqual(calls.slice(before).map(call => call.path), ['/api/workspace', '/api/workspace']);
  }
});

test('a source that stops serving the index is denied before forwarding and loses its entry', async () => {
  const {workspaces, handler, snapshots, calls} = setup({lead: true, worker: true});
  const first = await workspaces.workspace();
  const lead = first.sessions.find(item => item.label === 'Lead');
  assert.equal(lead.dm_index, true);
  delete snapshots.get('lead').sessions[0].dm_index;
  const before = calls.length;
  const response = await handler(request('/api/dms?session=' + lead.id + '&expected_member=' + MEMBER_A));
  assert.equal(response.status, 404);
  assert.deepEqual(await response.json(), {state: 'not_found'});
  assert.deepEqual(calls.slice(before).map(call => call.path), ['/api/workspace']);
  const fresh = await workspaces.workspace();
  assert.equal('dm_index' in fresh.sessions.find(item => item.label === 'Lead'), false);
});

test('a profile swap never routes a stale DM session through the replacement profile', async () => {
  const {workspaces, handler, snapshots, calls} = setup({lead: true, worker: true});
  const first = await workspaces.workspace();
  const lead = first.sessions.find(item => item.label === 'Lead');
  assert.equal((await handler(request('/api/dms?session=' + lead.id + '&expected_member=' + MEMBER_A))).status, 200);
  assert.equal(dmCalls(calls, '/api/dms').filter(call => call.profile === 'worker').length, 0);

  // The lead profile is replaced by another profile key with the same local session and member.
  const replacement = JSON.parse(JSON.stringify(snapshots.get('lead')));
  replacement.sessions[0].label = 'Replacement';
  snapshots.set('replacement', replacement);
  workspaces.profiles = async () => [{key: 'replacement', name: 'Replacement'}, {key: 'worker', name: 'Worker'}];
  const second = await workspaces.workspace();
  const swapped = second.sessions.find(item => item.label === 'Replacement');
  assert.notEqual(swapped.id, lead.id);
  assert.equal(swapped.dm_index, true);

  const before = calls.length;
  const stale = await handler(request('/api/dms?session=' + lead.id + '&expected_member=' + MEMBER_A));
  assert.equal(stale.status, 404);
  assert.deepEqual(await stale.json(), {state: 'not_found'});
  assert.deepEqual(calls.slice(before), []);

  const fresh = await handler(request('/api/dms?session=' + swapped.id + '&expected_member=' + MEMBER_A));
  assert.equal(fresh.status, 200);
  const routed = dmCalls(calls, '/api/dms').slice(-1)[0];
  assert.equal(routed.profile, 'replacement');
  assert.equal(routed.session, 'same-local-id');
  assert.equal(dmCalls(calls, '/api/dms').filter(call => call.profile === 'worker').length, 0);
});

test('DM reads keep the expected-actor and epoch checks on both sides of the request', async () => {
  for (const change of ['actor', 'epoch']) {
    const {workspaces, handler, snapshots, calls} = setup({lead: true, worker: true});
    const first = await workspaces.workspace();
    const lead = first.sessions.find(item => item.label === 'Lead');
    if (change === 'actor') snapshots.get('lead').sessions[0].member_id = SUCCESSOR;
    else snapshots.get('lead').room_history_epoch = 'epoch-2';
    const before = calls.length;
    const response = await handler(request('/api/dms?session=' + lead.id + '&expected_member=' + MEMBER_A));
    assert.equal(response.status, 409, change);
    assert.deepEqual(await response.json(), {state: 'membership_changed'});
    assert.deepEqual(calls.slice(before).map(call => call.path), ['/api/workspace']);
  }
  // The after-side check discards a DM answer whose route changed in flight.
  const {workspaces, handler, snapshots} = setup({lead: true, worker: true});
  const first = await workspaces.workspace();
  const lead = first.sessions.find(item => item.label === 'Lead');
  let entered, release;
  const started = new Promise(done => { entered = done; });
  const gate = new Promise(done => { release = done; });
  const original = workspaces.call;
  workspaces.call = async (profile, req, target, expected) => {
    if (target.pathname === '/api/dms') { entered(); await gate; }
    return original(profile, req, target, expected);
  };
  const pending = handler(request('/api/dms?session=' + lead.id + '&expected_member=' + MEMBER_A));
  try {
    await started;
    snapshots.get('lead').sessions[0].member_id = SUCCESSOR;
    await workspaces.workspace();
  } finally { release(); }
  const response = await pending;
  assert.equal(response.status, 409);
  assert.deepEqual(await response.json(), {state: 'membership_changed'});
});

test('a DM read replays once after a closed transport only while the fresh source still serves the index', async () => {
  for (const lost of [false, true]) {
    const {workspaces, handler, snapshots} = setup({lead: true, worker: true});
    const first = await workspaces.workspace();
    const lead = first.sessions.find(item => item.label === 'Lead');
    const original = workspaces.call;
    let forwards = 0;
    workspaces.call = async (profile, req, target, expected) => {
      if (target.pathname === '/api/dms') {
        forwards++;
        if (forwards === 1) {
          if (lost) delete snapshots.get('lead').sessions[0].dm_index;
          throw Object.assign(new Error('closed'), {code: 'CLIENT_TRANSPORT_CLOSED'});
        }
      }
      return original(profile, req, target, expected);
    };
    const response = await handler(request('/api/dms?session=' + lead.id + '&expected_member=' + MEMBER_A));
    assert.equal(response.status, lost ? 409 : 200);
    assert.equal(forwards, lost ? 1 : 2);
  }
});

test('a retired identity and a missing session cannot read direct messages', async () => {
  const {workspaces, handler, snapshots, calls} = setup({lead: true, worker: true});
  snapshots.get('lead').retired_sessions = [{id: 'retired-local', member_id: SUCCESSOR, label: 'Retired', dm_index: true}];
  const data = await workspaces.workspace();
  const retired = data.retired_sessions[0];
  const before = calls.length;
  assert.equal((await handler(request('/api/dms?session=' + retired.id + '&expected_member=' + SUCCESSOR))).status, 404);
  assert.equal((await handler(request('/api/dms?expected_member=' + MEMBER_A))).status, 404);
  assert.deepEqual(calls.slice(before), []);
});

test('the shared DM view navigates and reads through the exact eligible source', async () => {
  const {directMessages} = await import(pathToFileURL(resolve(__dirname,
    '../../../../client/shared/src/teamup_client/console/console-dms.mjs')));
  const {workspaces, handler, calls} = setup({lead: true, worker: undefined});
  const data = await workspaces.workspace();
  const lead = data.sessions.find(item => item.label === 'Lead');
  const worker = data.sessions.find(item => item.label === 'Worker');

  function node(tag = 'div', depth = 0) {
    const element = {tag, dataset: {}, hidden: false, title: '', textContent: '', className: '', children: [], listeners: {},
      addEventListener(type, listener) { this.listeners[type] = listener; },
      setAttribute() {}, append(child) { this.children.push(child); },
      replaceChildren(...children) { this.children = children; },
      closest() { return null; }};
    element.firstElementChild = depth < 2 ? node('span', depth + 1) : null;
    return element;
  }
  const elements = new Map();
  const previous = globalThis.document;
  globalThis.document = {getElementById: id => {
    if (!elements.has(id)) elements.set(id, node());
    return elements.get(id);
  }, createElement: tag => node(tag)};
  try {
    const sent = [];
    let last;
    const read = (path, params) => (last = (async () => {
      const query = new URLSearchParams(Object.entries(params).filter(([, value]) => value != null));
      sent.push({path, params: Object.fromEntries(query)});
      const response = await handler(request(path + '?' + query));
      if (!response.ok) throw new Error(response.status >= 500 ? 'connection' : 'request');
      return response.json();
    })());
    const view = directMessages({
      read,
      card: (peer, summary) => { const card = node('button'); card.textContent = peer + ' ' + summary; return card; },
      messageRow: (create, message) => create('div', message.text),
      reader: () => lead,
    });
    const settle = async () => { await last; await new Promise(done => setImmediate(done)); };

    view.enter();
    await settle();
    assert.equal(elements.get('dm-status').textContent, '');
    assert.equal(elements.get('dm-list').children.length, 1);
    assert.equal(elements.get('dm-list').children[0].dataset.dm, DM);
    assert.equal(sent.length, 1);
    assert.equal(sent[0].path, '/api/dms');
    const listCall = dmCalls(calls, '/api/dms')[0];
    assert.equal(listCall.profile, 'lead');
    assert.equal(listCall.session, 'same-local-id');
    const forwardedList = Object.fromEntries(new URLSearchParams(listCall.query));
    for (const [name, value] of Object.entries(sent[0].params)) {
      assert.equal(forwardedList[name], name === 'session' ? 'same-local-id' : value);
    }

    elements.get('dm-list').listeners.click({target: {closest: () => ({dataset: {dm: DM}})}});
    await settle();
    assert.equal(sent[1].path, '/api/dm-messages');
    assert.equal(sent[1].params.dm, DM);
    const transcriptCall = dmCalls(calls, '/api/dm-messages')[0];
    assert.equal(transcriptCall.profile, 'lead');
    assert.equal(transcriptCall.session, 'same-local-id');
    const forwardedTranscript = Object.fromEntries(new URLSearchParams(transcriptCall.query));
    for (const [name, value] of Object.entries(sent[1].params)) {
      assert.equal(forwardedTranscript[name], name === 'session' ? 'same-local-id' : value);
    }
    assert.equal(elements.get('dm-transcript').hidden, false);
    assert.equal(elements.get('dm-transcript').children.length, 1);

    // The unsupported session has no entry and its own read is denied.
    assert.equal('dm_index' in worker, false);
    const denied = await handler(request('/api/dms?session=' + worker.id + '&expected_member=' + MEMBER_B));
    assert.equal(denied.status, 404);
    assert.equal(dmCalls(calls, '/api/dms').filter(call => call.profile === 'worker').length, 0);
  } finally {
    globalThis.document = previous;
  }
});
