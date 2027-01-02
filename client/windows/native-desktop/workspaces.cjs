const { createHash } = require('node:crypto');
const { failure, headers } = require('./console-protocol.cjs');
const { attachmentKey, inventoryAttachment, attachmentCurrent } = require('./native-client.cjs');

function identifier(profile, local, member = '', retired = false) {
  return createHash('sha256').update(JSON.stringify([profile.key, local, member, retired])).digest('hex');
}
function reply(value, status = 200) { return Response.json(value, { status, headers }); }
function number(value) { try { return BigInt(value ?? 0); } catch { return 0n; } }
const slowScopedReads = new Set(['/api/room', '/api/room-members', '/api/room-board', '/api/tasks', '/api/task-events', '/api/room-archive', '/api/retired']);
// Read-only DM index and transcript reads (client-console.md#direct-messages-read-only).
const dmReads = new Set(['/api/dms', '/api/dm-messages']);
const invitationActions = new Set(['/api/room-invitations/accept', '/api/room-invitations/revoke']);
// A projected session repeats only its source DM capability.
// The shell never synthesizes DM eligibility, for a session or for the Workspace.
function projectedSession(session, id, profile) {
  const projected = {...session, id};
  // Display only. Session routing always uses the inventory's opaque identifier.
  if (profile && session.state === 'ready') projected.profile_name = profile.name;
  else delete projected.profile_name;
  if (session.dm_index === true) projected.dm_index = true;
  else delete projected.dm_index;
  return projected;
}
function discard(response) {
  try { void response?.body?.cancel().catch(() => {}); } catch { /* Already consumed or locked. */ }
}
function bounded(promise, signal, late = () => {}) {
  return new Promise((resolve, reject) => {
    let done = false;
    const finish = () => signal.removeEventListener('abort', abort);
    const abort = () => { if (!done) { done = true; finish(); reject(signal.reason); } };
    if (signal.aborted) abort();
    else signal.addEventListener('abort', abort, {once:true});
    Promise.resolve(promise).then(value => {
      if (done) { late(value); return; }
      done = true; finish(); resolve(value);
    }, error => {
      if (!done) { done = true; finish(); reject(error); }
    });
  });
}

const ambiguousMembership = Symbol('ambiguous membership');
function membershipKey(entry, member) {
  const effectiveMember = entry?.member_id ?? member ?? null;
  return entry ? JSON.stringify([typeof effectiveMember === 'string' ? effectiveMember.toLowerCase() : effectiveMember, entry.membership_id ?? null,
    entry.current ?? null, entry.acknowledged ?? null]) : null;
}
function indexMemberships(snapshot) {
  const rooms = new Map();
  for (const room of snapshot.rooms ?? []) {
    if (rooms.has(room.id)) { rooms.get(room.id).duplicate = true; continue; }
    const entries = new Map();
    for (const entry of room.memberships ?? []) {
      entries.set(entry.session, entries.has(entry.session) ? ambiguousMembership : entry);
    }
    rooms.set(room.id, {duplicate:false, entries});
  }
  return rooms;
}
function roomMembership(index, local, member, roomId) {
  const room = index.get(roomId);
  if (!room) return null;
  if (room.duplicate) return ambiguousMembership;
  const entry = room.entries.get(local);
  if (!entry) return null;
  if (entry === ambiguousMembership) return ambiguousMembership;
  const explicit = entry.member_id;
  if (explicit != null && (typeof explicit !== 'string' || typeof member !== 'string' ||
      explicit.toLowerCase() !== member.toLowerCase())) return ambiguousMembership;
  return membershipKey(entry, member);
}
function uniqueById(entries, id) {
  const matches = (entries ?? []).filter(entry => entry.id === id);
  return matches.length === 1 ? matches[0] : null;
}
function leadershipEpoch(value) {
  if (typeof value === 'number') return Number.isSafeInteger(value) && value > 0 ? BigInt(value) : 0n;
  if (typeof value === 'string' && /^[0-9]+$/.test(value)) return BigInt(value);
  return 0n;
}
function leadershipVersion(room) {
  const top = leadershipEpoch(room.leadership_epoch);
  const nested = leadershipEpoch(room.leadership?.leadership_epoch);
  return top > nested ? top : nested;
}
function mergeLeadership(target, source) {
  const top = leadershipEpoch(source.leadership_epoch);
  const nested = leadershipEpoch(source.leadership?.leadership_epoch);
  const incoming = top > nested ? top : nested;
  const current = leadershipVersion(target);
  if (incoming < current) return;
  const fields = {};
  if (nested === incoming && source.leadership != null) fields.leadership = source.leadership;
  if (top === incoming) {
    if ('leadership_epoch' in source) fields.leadership_epoch = source.leadership_epoch;
    if ('leader_member_id' in source) fields.leader_member_id = source.leader_member_id;
  }
  const identities = value => {
    const result = [];
    if ('leader_member_id' in value) result.push(value.leader_member_id);
    if (value.leadership?.leader && 'member_id' in value.leadership.leader) result.push(value.leadership.leader.member_id);
    return result.map(id => typeof id === 'string' ? id.toLowerCase() : id);
  };
  if (incoming > current) {
    delete target.leadership;
    delete target.leadership_epoch;
    delete target.leader_member_id;
  }
  const ids = [...identities(target), ...identities(fields)];
  if (new Set(ids).size > 1) {
    if (incoming > current) target.leadership_epoch = top === incoming ? source.leadership_epoch : source.leadership.leadership_epoch;
    return;
  }
  for (const [key, value] of Object.entries(fields)) if (!(key in target)) target[key] = value;
}
function sameRoute(a, b, room) {
  return !!a && !!b && attachmentKey(a.profile) === attachmentKey(b.profile) &&
    a.local === b.local && a.member === b.member && a.epoch === b.epoch &&
    a.retired === b.retired &&
    (!room || (a.memberships.get(room) ?? null) === (b.memberships.get(room) ?? null));
}

class Workspaces {
  constructor(profiles, call, {readTimeout = 15000, scopedTimeout = 20000, slowScopedTimeout = 69000} = {}) {
    this.profiles = typeof profiles === 'function' ? profiles : async () => profiles;
    this.call = call;
    this.routes = new Map();
    this.refreshing = null;
    this.inventories = new Map();
    this.readTimeout = readTimeout;
    this.scopedTimeout = scopedTimeout;
    this.slowScopedTimeout = slowScopedTimeout;
  }

  async read(profile, path, signal) {
    if (signal?.aborted) throw signal.reason;
    const target = new URL('teamup://console' + path);
    const controller = new AbortController();
    let timer, onAbort;
    const timeout = new Promise((_, reject) => {
      timer = setTimeout(() => { controller.abort(); reject(new Error('unavailable')); }, this.readTimeout);
      if (signal) {
        onAbort = () => { controller.abort(); reject(signal.reason); };
        if (signal.aborted) onAbort();
        else signal.addEventListener('abort', onAbort, {once:true});
      }
    });
    try {
      return await Promise.race([timeout, (async () => {
        const response = await this.call(profile, new Request(target, {signal:controller.signal}), target);
        if (controller.signal.aborted) { discard(response); throw controller.signal.reason; }
        if (response.status === 409 && (await response.json().catch(() => null))?.reason === 'session_revoked') {
          throw new Error('session_revoked');
        }
        if (response.status !== 200) { await response.body?.cancel(); throw new Error('unavailable'); }
        const snapshot = await response.json();
        if (controller.signal.aborted) { discard(response); throw controller.signal.reason; }
        if (snapshot && typeof snapshot === 'object' && response[inventoryAttachment] !== undefined) {
          Object.defineProperty(snapshot, inventoryAttachment, {value:response[inventoryAttachment]});
        }
        return snapshot;
      })()]);
    } finally {
      clearTimeout(timer);
      if (onAbort) signal.removeEventListener('abort', onAbort);
    }
  }

  inventory(profile) {
    const key = attachmentKey(profile);
    if (!this.inventories.has(key)) {
      const pending = this.read(profile, '/api/workspace').finally(() => {
        if (this.inventories.get(key) === pending) this.inventories.delete(key);
      });
      this.inventories.set(key, pending);
    }
    return this.inventories.get(key);
  }

  workspace() {
    if (!this.refreshing) {
      this.refreshing = this.refreshWorkspace().finally(() => { this.refreshing = null; });
    }
    return this.refreshing;
  }

  async refreshWorkspace() {
    const profiles = [...await this.profiles()];
    const results = await Promise.allSettled(profiles.map(profile => this.inventory(profile)));
    const current = new Set((await this.profiles()).map(attachmentKey));
    const routes = new Map();
    const sessions = [];
    const retired = [];
    const rooms = new Map();
    const seenMemberships = new Map();
    let available = 0;
    let revoked = false;
    let directory = false;
    // What the page needs to know about each profile: only the one of a session says what happened to it.
    const standings = [];
    const historyScopes = [];
    for (let i = 0; i < results.length; i++) {
      const result = results[i];
      const profile = profiles[i];
      if (!current.has(attachmentKey(profile))) continue;
      const snapshot = result.status === 'fulfilled' ? result.value : null;
      if (!snapshot || !Array.isArray(snapshot.sessions) || !Array.isArray(snapshot.rooms)) {
        const ended = result.reason?.message === 'session_revoked';
        revoked ||= ended;
        standings.push({id:identifier(profile,'profile'),pending:!ended});
        historyScopes.push([attachmentKey(profile), 'unavailable']);
        sessions.push({id:identifier(profile,'unavailable'),label:profile.name,harness:'native',state:'unavailable',member_id:null});
        continue;
      }
      historyScopes.push([attachmentKey(profile), 'available', snapshot.room_history_epoch ?? null]);
      available++;
      directory ||= snapshot.directory_available === true;
      const standing = identifier(profile, 'profile');
      standings.push({
        id:standing,
        // A session that cannot be read has no member, so it is listed here under another ID.
        pending:snapshot.bindings_pending === true || snapshot.sessions.some(({state}) => state === 'unavailable'),
        history:identifier(profile, 'history', snapshot.room_history_epoch ?? ''),
      });
      const localIds = new Map();
      const activeCounts = new Map();
      for (const session of snapshot.sessions) activeCounts.set(session.id, (activeCounts.get(session.id) ?? 0) + 1);
      for (const session of snapshot.sessions) {
        if (typeof session.id !== 'string' || activeCounts.get(session.id) !== 1) continue;
        const id = identifier(profile, session.id, session.member_id ?? '');
        localIds.set(session.id, id);
        routes.set(id, {profile, local:session.id, member:session.member_id ?? null, epoch:snapshot.room_history_epoch, memberships:new Map(), retired:false});
        sessions.push({...projectedSession(session, id, profile),profile:standing});
      }
      const retiredCounts = new Map();
      for (const entry of snapshot.retired_sessions ?? []) retiredCounts.set(entry.id, (retiredCounts.get(entry.id) ?? 0) + 1);
      for (const entry of snapshot.retired_sessions ?? []) {
        if (typeof entry.id !== 'string' || retiredCounts.get(entry.id) !== 1) continue;
        const id = identifier(profile, entry.id, entry.member_id ?? '', true);
        routes.set(id, {profile,local:entry.id,member:entry.member_id ?? null,epoch:snapshot.room_history_epoch,memberships:new Map(),retired:true});
        retired.push(projectedSession(entry, id));
      }
      const membershipIndex = indexMemberships(snapshot);
      for (const room of snapshot.rooms) {
        if (typeof room.id !== 'string') continue;
        let merged = rooms.get(room.id);
        if (!merged) {
          const {leadership, leadership_epoch, leader_member_id, ...base} = room;
          merged = {...base,memberships:[]};
          rooms.set(room.id, merged);
          seenMemberships.set(room.id, new Set());
        } else if (number(room.latest_message_id) > number(merged.latest_message_id)) {
          merged.latest_message_id = room.latest_message_id;
        }
        mergeLeadership(merged, room);
        for (const membership of room.memberships ?? []) {
          const id = localIds.get(membership.session);
          if (!id) continue;
          const route = routes.get(id);
          const scope = roomMembership(membershipIndex, route.local, route.member, room.id);
          route.memberships.set(room.id, scope);
          if (scope !== ambiguousMembership && !seenMemberships.get(room.id).has(id)) {
            merged.memberships.push({...membership,session:id});
            seenMemberships.get(room.id).add(id);
          }
        }
      }
    }
    // A revoked profile answered: publish its empty Workspace so that its views clear.
    if (!available && !revoked && current.size) throw new Error('unavailable');
    this.routes = routes;
    historyScopes.sort((a,b)=>a[0].localeCompare(b[0]));
    const room_history_epoch = createHash('sha256').update(JSON.stringify(historyScopes)).digest('hex');
    return {sessions,rooms:[...rooms.values()],retired_sessions:retired,directory_available:directory,room_history_epoch,native_shell:true,
      profiles:standings};
  }

  async first(path) {
    const profiles = await this.profiles();
    if (!profiles.length) return {state:'unavailable'};
    return new Promise(resolve => {
      let remaining = profiles.length, fallback;
      for (const profile of profiles) this.read(profile,path).then(value => {
        fallback ??= value;
        if (value.server_state === 'ready' || value.state === 'ready') resolve(value);
      }).catch(() => {}).finally(() => {
        if (--remaining === 0) resolve(fallback ?? {state:'unavailable'});
      });
    });
  }

  // What the page showed in My sessions (joining.md). The IDs are the page's own and belong
  // to several Clients, so each Client is told only its own, under its own IDs. A Client
  // that doesn't answer keeps nobody else from being marked.
  async seen(request, target) {
    let body;
    try { body = await request.json(); } catch { return failure(400, 'invalid_request'); }
    const shown = body && typeof body === 'object' && !Array.isArray(body) &&
      Object.keys(body).length === 1 && Array.isArray(body.sessions) &&
      body.sessions.every((id) => typeof id === 'string') ? body.sessions : null;
    if (!shown) return failure(400, 'invalid_request');
    const current = new Set((await this.profiles()).map(attachmentKey));
    const byClient = new Map();
    for (const id of shown) {
      const route = this.routes.get(id);
      if (!route || route.retired) continue;
      const key = attachmentKey(route.profile);
      if (!current.has(key)) continue;
      if (!byClient.has(key)) byClient.set(key, {profile: route.profile, sessions: []});
      byClient.get(key).sessions.push(route.local);
    }
    const local = new URL(target);
    await Promise.allSettled([...byClient.values()].map(async ({profile, sessions}) => {
      discard(await this.call(profile, new Request(local, {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({sessions}), signal: request.signal,
      }), local, null));
    }));
    return reply({state: 'ready'});
  }

  // Remove reaches the Client of that chat under its own ID (joining.md). The member that
  // the page was shown is named; a chat without one is removed without naming a member.
  // A chat that is gone from the list was removed already, and the Client answers that.
  async remove(request, target, session, route, signal) {
    const latest = await this.read(route.profile, '/api/workspace', signal);
    const current = uniqueById(latest.sessions, route.local);
    if (current && (current.member_id ?? null) !== route.member) {
      // Not the chat the page was shown: it registered, or lost its member, since.
      if (this.routes.get(session) === route) this.routes.delete(session);
      return failure(409, 'membership_changed');
    }
    const local = new URL(target);
    local.searchParams.set('session', route.local);
    return bounded(this.call(route.profile, request, local, current ? route.member : null,
      latest[inventoryAttachment]), signal, discard);
  }

  async handle(request, target) {
    if (target.pathname === '/api/workspace' && request.method === 'GET') return reply(await this.workspace());
    // The owner union is sessionless and has no expected-actor guard.
    if (request.method === 'GET' && ['/api/tasks', '/api/task-count'].includes(target.pathname)) {
      return failure(503,'unavailable');
    }
    if (target.pathname === '/api/versions' && request.method === 'GET') return reply(await this.first('/api/versions'));
    if (target.pathname === '/api/login') return request.method === 'GET' ? reply({state:'ready'}) : failure(409,'invalid_request');
    if (target.pathname === '/api/wake-settings') return request.method==='GET' ? reply({state:'unavailable'}) : failure(409,'invalid_request');
    if (target.pathname === '/api/maintenance-notice' && request.method === 'GET') return reply(await this.first('/api/maintenance-notice'));
    const signal = request.method === 'GET'
      ? AbortSignal.any([request.signal, AbortSignal.timeout(slowScopedReads.has(target.pathname) ? this.slowScopedTimeout : this.scopedTimeout)])
      : request.signal;
    // The DM view has no composer, no conversation creation and no send.
    const dmRead = request.method === 'GET' && dmReads.has(target.pathname);
    if (dmReads.has(target.pathname) && !dmRead) return failure(404,'not_found');
    // Seen has no session of its own: the body names the rows that the page showed.
    if (target.pathname === '/api/sessions/seen') return this.seen(request, target);
    const scopedRequest = request.method === 'GET' ? new Request(request, {signal}) : request;
    const session = target.searchParams.get('session');
    if (invitationActions.has(target.pathname) &&
        target.searchParams.getAll('session').length !== 1) {
      return failure(409,'membership_changed');
    }
    const route = this.routes.get(session);
    if (!route) return failure(404,'not_found');
    if (target.pathname === '/api/room-share-tokens' || target.pathname.startsWith('/api/room-share-tokens/')) {
      if (target.searchParams.getAll('session').length !== 1 ||
          target.searchParams.getAll('expected_member').length !== 1 ||
          target.searchParams.get('expected_member') !== route.member) {
        return failure(409,'membership_changed');
      }
    }
    if (invitationActions.has(target.pathname) &&
        (target.searchParams.getAll('expected_member').length !== 1 ||
         target.searchParams.get('expected_member') !== route.member)) {
      return failure(409,'membership_changed');
    }
    const profiles = await bounded(this.profiles(), signal);
    if (!profiles.some(profile=>attachmentKey(profile)===attachmentKey(route.profile))) {
      if (this.routes.get(session) === route) this.routes.delete(session);
      return failure(404,'not_found');
    }
    if (route.retired && (request.method !== 'GET' || target.pathname !== '/api/retired')) return failure(404,'not_found');
    if (target.pathname === '/api/sessions/remove') return this.remove(request, target, session, route, signal);
    const latest = await this.read(route.profile, '/api/workspace', signal);
    if (latest.expected_actor_supported !== true || typeof latest.room_history_epoch !== 'string' || !latest.room_history_epoch || typeof route.member !== 'string' || !route.member) {
      return failure(503,'unavailable');
    }
    if (latest.room_history_epoch !== route.epoch) return failure(409,'membership_changed');
    const current = uniqueById(route.retired ? latest.retired_sessions : latest.sessions, route.local);
    if (!current || (!route.retired && current.state!=='ready') || (current.member_id??null)!==route.member) {
      if (this.routes.get(session) === route) this.routes.delete(session);
      return failure(409,'membership_changed');
    }
    // Only the exact source session that still serves the index can answer a DM read.
    if (dmRead && current.dm_index !== true) return failure(404,'not_found');
    const room = route.retired ? null : target.searchParams.get('room');
    const membership = snapshot => {
      if (!room) return null;
      return roomMembership(indexMemberships(snapshot), route.local, route.member, room);
    };
    const latestMembership = membership(latest);
    if (room && (latestMembership === ambiguousMembership ||
                 route.memberships.get(room) === ambiguousMembership ||
                 latestMembership !== (route.memberships.get(room) ?? null))) {
      return failure(409,'membership_changed');
    }
    const local = new URL(target);
    local.searchParams.set('session',route.local);
    if (invitationActions.has(target.pathname)) local.searchParams.delete('expected_member');
    const publish = async (response, expectedRoute) => {
      let current;
      try { current = await bounded(this.profiles(), signal); }
      catch (error) { discard(response); throw error; }
      if (signal.aborted || !sameRoute(this.routes.get(session), expectedRoute, room) ||
          (response[attachmentCurrent] && !response[attachmentCurrent]()) ||
          !current.some(profile => attachmentKey(profile) === attachmentKey(expectedRoute.profile))) {
        discard(response);
        return failure(409,'membership_changed');
      }
      return response;
    };
    const beforeDispatch = await bounded(this.profiles(), signal);
    if (signal.aborted || !sameRoute(this.routes.get(session), route, room) ||
        !beforeDispatch.some(profile => attachmentKey(profile) === attachmentKey(route.profile))) {
      return failure(409,'membership_changed');
    }
    try {
      const response = await bounded(this.call(route.profile,scopedRequest,local,route.member,latest[inventoryAttachment]), signal, discard);
      return await publish(response, route);
    } catch (error) {
      if (request.method !== 'GET' || signal.aborted || error.code !== 'CLIENT_TRANSPORT_CLOSED') throw error;
      // Do not reuse a pre-failure inventory or wait for unrelated Clients.
      const freshSnapshot = await this.read(route.profile, '/api/workspace', signal);
      const currentProfiles = await bounded(this.profiles(), signal);
      const freshRoute = this.routes.get(session);
      const actor = uniqueById(route.retired ? freshSnapshot.retired_sessions : freshSnapshot.sessions, route.local);
      const freshMembership = membership(freshSnapshot);
      if (!sameRoute(freshRoute, route, room) ||
          !currentProfiles.some(profile => attachmentKey(profile) === attachmentKey(route.profile)) ||
          freshSnapshot.expected_actor_supported !== true || typeof freshSnapshot.room_history_epoch !== 'string' ||
          !freshSnapshot.room_history_epoch || freshSnapshot.room_history_epoch !== route.epoch ||
          !actor || (!route.retired && actor.state !== 'ready') || actor.member_id !== route.member ||
          (dmRead && actor.dm_index !== true) ||
          (room && (freshMembership === ambiguousMembership ||
                    route.memberships.get(room) === ambiguousMembership ||
                    freshMembership !== (route.memberships.get(room) ?? null)))) {
        return failure(409,'membership_changed');
      }
      if (signal.aborted) throw signal.reason;
      if (!sameRoute(this.routes.get(session), freshRoute, room)) return failure(409,'membership_changed');
      const response = await bounded(this.call(route.profile,scopedRequest,local,route.member,freshSnapshot[inventoryAttachment]), signal, discard);
      return publish(response, freshRoute);
    }
  }
}
module.exports = {Workspaces,identifier};
