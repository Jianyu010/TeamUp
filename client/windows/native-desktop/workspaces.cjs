const { createHash } = require('node:crypto');
const { failure, headers } = require('./console-protocol.cjs');

function identifier(profile, local, member = '', retired = false) {
  return createHash('sha256').update(JSON.stringify([profile.key, local, member, retired])).digest('hex');
}
function reply(value, status = 200) { return Response.json(value, { status, headers }); }
function number(value) { try { return BigInt(value ?? 0); } catch { return 0n; } }

class Workspaces {
  constructor(profiles, call, {readTimeout = 15000} = {}) {
    this.profiles = typeof profiles === 'function' ? profiles : async () => profiles;
    this.call = call;
    this.routes = new Map();
    this.refreshing = null;
    this.inventories = new Map();
    this.readTimeout = readTimeout;
  }

  async read(profile, path) {
    const target = new URL('teamup://console' + path);
    const controller = new AbortController();
    let timer;
    const timeout = new Promise((_, reject) => {
      timer = setTimeout(() => { controller.abort(); reject(new Error('unavailable')); }, this.readTimeout);
    });
    try {
      return await Promise.race([timeout, (async () => {
        const response = await this.call(profile, new Request(target, {signal:controller.signal}), target);
        if (response.status !== 200) { await response.body?.cancel(); throw new Error('unavailable'); }
        return response.json();
      })()]);
    } finally { clearTimeout(timer); }
  }

  inventory(profile) {
    if (!this.inventories.has(profile.key)) {
      const pending = this.read(profile, '/api/workspace').finally(() => {
        if (this.inventories.get(profile.key) === pending) this.inventories.delete(profile.key);
      });
      this.inventories.set(profile.key, pending);
    }
    return this.inventories.get(profile.key);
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
    const current = new Set((await this.profiles()).map(profile => profile.key));
    const routes = new Map();
    const sessions = [];
    const retired = [];
    const rooms = new Map();
    let available = 0;
    let directory = false;
    const historyScopes = [];
    for (let i = 0; i < results.length; i++) {
      const result = results[i];
      const profile = profiles[i];
      if (!current.has(profile.key)) continue;
      const snapshot = result.status === 'fulfilled' ? result.value : null;
      if (!snapshot || !Array.isArray(snapshot.sessions) || !Array.isArray(snapshot.rooms)) {
        historyScopes.push([profile.key, 'unavailable']);
        sessions.push({id:identifier(profile,'unavailable'),label:profile.name,harness:'native',state:'unavailable',member_id:null});
        continue;
      }
      historyScopes.push([profile.key, 'available', snapshot.room_history_epoch ?? null]);
      available++;
      directory ||= snapshot.directory_available === true;
      const localIds = new Map();
      for (const session of snapshot.sessions) {
        if (typeof session.id !== 'string') continue;
        const id = identifier(profile, session.id, session.member_id ?? '');
        localIds.set(session.id, id);
        routes.set(id, {profile, local:session.id, member:session.member_id ?? null, epoch:snapshot.room_history_epoch, supported:snapshot.expected_actor_supported === true, ready:session.state === 'ready', retired:false});
        sessions.push({...session,id});
      }
      for (const entry of snapshot.retired_sessions ?? []) {
        if (typeof entry.id !== 'string') continue;
        const id = identifier(profile, entry.id, entry.member_id ?? '', true);
        routes.set(id, {profile,local:entry.id,member:entry.member_id ?? null,epoch:snapshot.room_history_epoch,supported:snapshot.expected_actor_supported === true,ready:true,retired:true});
        retired.push({...entry,id});
      }
      for (const room of snapshot.rooms) {
        if (typeof room.id !== 'string') continue;
        let merged = rooms.get(room.id);
        if (!merged) {
          merged = {...room,memberships:[]};
          rooms.set(room.id, merged);
        } else {
          if (number(room.latest_message_id) > number(merged.latest_message_id)) merged.latest_message_id = room.latest_message_id;
          const epoch = room.leadership?.leadership_epoch ?? room.leadership_epoch ?? 0;
          const prior = merged.leadership?.leadership_epoch ?? merged.leadership_epoch ?? 0;
          if (epoch > prior) {
            for (const field of ['leadership','leadership_epoch','leader_member_id']) {
              if (field in room) merged[field] = room[field];
            }
          }
        }
        for (const membership of room.memberships ?? []) {
          const id = localIds.get(membership.session);
          if (id && !merged.memberships.some(item => item.session === id)) {
            merged.memberships.push({...membership,session:id});
          }
        }
      }
    }
    this.routes = routes;
    if (!available) throw new Error('unavailable');
    historyScopes.sort((a,b)=>a[0].localeCompare(b[0]));
    const room_history_epoch = createHash('sha256').update(JSON.stringify(historyScopes)).digest('hex');
    return {sessions,rooms:[...rooms.values()],retired_sessions:retired,directory_available:directory,room_history_epoch};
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
    const session = target.searchParams.get('session');
    const route = this.routes.get(session);
    if (!route) return failure(404,'not_found');
    const profiles = await this.profiles();
    if (!profiles.some(profile=>profile.key===route.profile.key)) {
      this.routes.delete(session);
      return failure(404,'not_found');
    }
    if (route.retired && request.method==='POST') return failure(404,'not_found');
    const latest = await this.inventory(route.profile);
    if (latest.expected_actor_supported !== true || typeof latest.room_history_epoch !== 'string' || !latest.room_history_epoch || typeof route.member !== 'string' || !route.member) {
      return failure(503,'unavailable');
    }
    if (latest.room_history_epoch !== route.epoch) return failure(409,'membership_changed');
    const current = (route.retired ? latest.retired_sessions : latest.sessions)?.find(item=>item.id===route.local);
    if (!current || (!route.retired && current.state!=='ready') || (current.member_id??null)!==route.member) {
      this.routes.delete(session);
      return failure(409,'membership_changed');
    }
    const local = new URL(target);
    local.searchParams.set('session',route.local);
    try {
      return await this.call(route.profile,request,local,route.member);
    } catch (error) {
      if (request.method !== 'GET' || request.signal.aborted || error.code !== 'CLIENT_TRANSPORT_CLOSED') throw error;
      // Wait out any older inventory, then force a new full inventory of all profiles.
      if (this.refreshing) await this.refreshing.catch(() => {});
      await Promise.allSettled([...this.inventories.values()]);
      await this.workspace();
      const fresh = this.routes.get(session);
      const currentProfiles = await this.profiles();
      if (!fresh || !fresh.supported || !fresh.ready || typeof fresh.epoch !== 'string' || !fresh.epoch ||
          !currentProfiles.some(profile => profile.key === fresh.profile.key) ||
          fresh.profile.key !== route.profile.key || fresh.local !== route.local ||
          fresh.member !== route.member || fresh.retired !== route.retired || fresh.epoch !== route.epoch) {
        return failure(409,'membership_changed');
      }
      return this.call(fresh.profile,request,local,fresh.member);
    }
  }
}
module.exports = {Workspaces,identifier};
