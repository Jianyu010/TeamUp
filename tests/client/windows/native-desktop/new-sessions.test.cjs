// New chats and Remove in the native Windows app (docs/modules/joining.md, "Seeing who joined, and removing a
// chat"). One page shows the sessions of several Clients under IDs of its own, so each request has to reach the
// right Client with that Client's own IDs. The protocol, the router and the forwarding are real.
const test = require('node:test');
const assert = require('node:assert/strict');
const http = require('node:http');
const {createConsoleHandler, forward} = require('../../../../client/windows/native-desktop/console-protocol.cjs');
const {Workspaces} = require('../../../../client/windows/native-desktop/workspaces.cjs');

const MEMBER_A = '93e57f02-b2d7-4145-a968-9f0b60319c71';
const MEMBER_B = 'a4a4610b-42b2-45d3-9002-c4ee89fe3427';
const KNOWN = 'a'.repeat(64), FRESH = 'b'.repeat(64), OTHER = 'c'.repeat(64);

const row = (id, member, label, fresh = true) => ({id, label, harness: 'codex', state: member ? 'ready' : 'not_registered',
  member_id: member, joined_by_itself: fresh, joined_at: fresh ? '2027-01-01T20:00:00+00:00' : null,
  folder: fresh ? '/work/' + label : null, member_name: member ? label : null, member_description: member ? 'Helps.' : null,
  new: fresh});

// A Client of its own for each profile. Both know a session with the local ID KNOWN.
async function app(t) {
  const clients = {};
  for (const [key, sessions] of Object.entries({
    lead: [row(KNOWN, MEMBER_A, 'Lead'), row(FRESH, null, 'Codex')],
    worker: [row(KNOWN, MEMBER_B, 'Worker'), row(OTHER, '1fb1fae4-88ac-4bb8-aec1-be36cb403825', 'Helper', false)],
  })) {
    const client = clients[key] = {sessions, writes: [], removed: new Set(), down: false};
    const server = http.createServer(async (request, response) => {
      const chunks = [];
      for await (const chunk of request) chunks.push(chunk);
      const {pathname, searchParams} = new URL(request.url, 'http://127.0.0.1');
      const answer = (status, value) => {
        response.writeHead(status, {'Content-Type': 'application/json'});
        response.end(JSON.stringify(value));
      };
      if (pathname === '/api/workspace') {
        return answer(200, {sessions: client.sessions, rooms: [], retired_sessions: [], directory_available: true,
          expected_actor_supported: true, room_history_epoch: 'epoch-1'});
      }
      const body = Buffer.concat(chunks).toString();
      const session = searchParams.get('session');
      client.writes.push({path: pathname, session, body: body && JSON.parse(body),
        member: request.headers['x-teamup-expected-member'] ?? null});
      if (client.down) return answer(503, {state: 'unavailable'});
      if (pathname === '/api/sessions/seen') return answer(200, {state: 'ready'});
      if (!client.removed.has(session) && !client.sessions.some(({id}) => id === session)) {
        return answer(404, {state: 'not_found'});
      }
      client.removed.add(session);
      client.sessions = client.sessions.filter(({id}) => id !== session);
      answer(200, {state: 'rejected', server_release: 'pending'});
    });
    await new Promise((done) => server.listen(0, '127.0.0.1', done));
    t.after(() => new Promise((done) => { server.closeAllConnections(); server.close(done); }));
    client.port = server.address().port;
  }
  const profiles = Object.keys(clients).map((key) => ({key, name: key}));
  const workspaces = new Workspaces(profiles, (profile, request, target, expected) =>
    forward(request, target, {port: clients[profile.key].port, token: 'x'.repeat(43)}, expected));
  const handle = createConsoleHandler(__dirname, () => null, () => {}, (request, target) => workspaces.handle(request, target));
  const ask = async (path, {method = 'POST', body, origin = 'teamup://console'} = {}) => {
    const request = new Request('teamup://console' + path, {method,
      ...(body === undefined ? {} : {headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)})});
    const response = await handle(Object.defineProperty(request, 'initiatorOrigin', {value: origin}));
    return [response.status, await response.json()];
  };
  const shown = async () => {
    const [status, page] = await ask('/api/workspace', {method: 'GET'});
    assert.equal(status, 200);
    return new Map(page.sessions.map((session) => [session.label, session]));
  };
  return {...clients, ask, shown, remove: (id, options) => ask('/api/sessions/remove?session=' + id, options)};
}

const REMOVED = [200, {state: 'rejected', server_release: 'pending'}];

test('the page gets what each Client says about its new chats', async (t) => {
  const c = await app(t);
  const rows = await c.shown();
  for (const client of [c.lead, c.worker]) {
    for (const {id, ...local} of client.sessions) {
      const row = rows.get(local.label);
      assert.notEqual(row.id, id);
      assert.deepEqual(Object.fromEntries(Object.keys(local).map((name) => [name, row[name]])), local);
    }
  }
});

test('Remove reaches only the Client of that chat, under its own ID and with the member that was shown', async (t) => {
  const c = await app(t);
  const rows = await c.shown();
  assert.deepEqual(await c.remove(rows.get('Worker').id), REMOVED);
  assert.deepEqual(c.worker.writes, [{path: '/api/sessions/remove', session: KNOWN, body: '', member: MEMBER_B}]);
  assert.deepEqual(c.lead.writes, []);
});

test('a chat without a member is removed without naming one', async (t) => {
  const c = await app(t);
  const rows = await c.shown();
  assert.deepEqual(await c.remove(rows.get('Codex').id), REMOVED);
  assert.deepEqual(c.lead.writes, [{path: '/api/sessions/remove', session: FRESH, body: '', member: null}]);
});

test('a chat that registered after the page was shown is not removed', async (t) => {
  const c = await app(t);
  const id = (await c.shown()).get('Codex').id;
  c.lead.sessions = [row(FRESH, MEMBER_A, 'Codex')];
  assert.equal((await c.remove(id))[0], 409);
  assert.deepEqual(c.lead.writes, []);
  assert.deepEqual(await c.remove((await c.shown()).get('Codex').id), REMOVED);  // The page shows the new state.
});

test('a second Remove of the same row gets the same answer', async (t) => {
  const c = await app(t);
  const rows = await c.shown();
  for (const label of ['Worker', 'Codex']) {
    assert.deepEqual(await c.remove(rows.get(label).id), REMOVED, label);
    assert.deepEqual(await c.remove(rows.get(label).id), REMOVED, label + ', again');
  }
});

test('Remove refuses another origin, an unknown ID and a read', async (t) => {
  const c = await app(t);
  const {id} = (await c.shown()).get('Lead');
  assert.equal((await c.remove(id, {origin: 'https://example.com'}))[0], 403);
  assert.equal((await c.remove(id, {method: 'GET'}))[0], 404);
  assert.deepEqual(await c.remove('d'.repeat(64)), [404, {state: 'not_found'}]);
  assert.deepEqual(await c.remove(KNOWN), [404, {state: 'not_found'}]);  // A Client's own ID isn't one of the page.
  assert.deepEqual([...c.lead.writes, ...c.worker.writes], []);
});

test('each Client is told only which of its own chats were shown', async (t) => {
  const c = await app(t);
  const rows = await c.shown();
  const sessions = ['Lead', 'Codex', 'Worker'].map((label) => rows.get(label).id);
  assert.deepEqual(await c.ask('/api/sessions/seen', {body: {sessions: [...sessions, 'd'.repeat(64)]}}), [200, {state: 'ready'}]);
  const told = (client) => client.writes.map(({path, session, body}) => [path, session, body.sessions.toSorted()]);
  assert.deepEqual(told(c.lead), [['/api/sessions/seen', null, [KNOWN, FRESH]]]);
  assert.deepEqual(told(c.worker), [['/api/sessions/seen', null, [KNOWN]]]);

  assert.equal((await c.ask('/api/sessions/seen', {body: {sessions: [rows.get('Worker').id]}}))[0], 200);
  assert.equal(c.lead.writes.length, 1, 'a Client without a shown chat was asked');
});

test('a Client that does not answer keeps nobody else from being marked', async (t) => {
  for (const down of ['lead', 'worker']) {
    const c = await app(t);
    const rows = await c.shown();
    c[down].down = true;
    await c.ask('/api/sessions/seen', {body: {sessions: ['Lead', 'Worker'].map((label) => rows.get(label).id)}});
    for (const client of [c.lead, c.worker]) assert.deepEqual(client.writes.map(({body}) => body), [{sessions: [KNOWN]}]);
  }
});

test('a bad request about seen chats reaches no Client', async (t) => {
  const c = await app(t);
  const {id} = (await c.shown()).get('Lead');
  const path = '/api/sessions/seen';
  assert.equal((await c.ask(path, {body: {sessions: [id]}, origin: 'https://example.com'}))[0], 403);
  assert.equal((await c.ask(path, {method: 'GET'}))[0], 404);
  for (const body of [undefined, {}, {sessions: id}, {sessions: [id, 7]}]) {
    assert.equal((await c.ask(path, {body}))[0], 400, JSON.stringify(body));
  }
  assert.deepEqual([...c.lead.writes, ...c.worker.writes], []);
});
