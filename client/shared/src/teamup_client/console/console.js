import {roomShareDialog} from "/console-room-share.mjs";
import {hiddenLabel, hiddenRoomDialog, isHidden, roomHiding, roomVisibleTo} from "/console-hidden-rooms.mjs";
import {startSettings, startSetup, connectionAlternatives, selectConnection, cancelSelection} from "/console-settings.mjs";
import {directMessages, dmAvailable} from "/console-dms.mjs";
import {maintenanceNoticePanel} from "/console-maintenance-notice.mjs";
import {destinationPanel, signInProblem} from "/console-destination.mjs";
import {
  OlderTranscriptRead, RoomDenials, RoomViewCache, isStaleFallbackBoard, mergeRecentTranscript, messageRow,
  readSavedTranscript, readTranscript, reconcileRecentTranscript, roomViewKey, sameBoard,
  snapshotAuthority, transcriptAnchor, transcriptAnchorTop, roomViewBytes, trimTranscript,
} from "/console-history.mjs";
import {roomBoard} from "/console-board.js";
import {clearTeam, memberNames, roomMembers, renderSessionChoices, renderTeam, teamRendered,
  toggleInactiveTeam} from "/console-members.js";
import {roomCommandError, taskPanel} from "/console-tasks.js";
import {sessionControls} from "/console-sessions.js";
import {sessionPage} from "/console-sessions.mjs";
import {startDesktopUpdates} from "/console-updates.mjs";
import {
  creationRetentionDialog, deputyAppointmentBody, deputyAppointmentMessage, focusedRoomPanel, hasRoomAuthority, isRoomLeader,
  leadershipDialog, offersMakeDeputy, offersRemoval, privateAcceptParams, renderLeadershipHeader,
} from "/console-focused-rooms.mjs";

const get = (id) => document.getElementById(id);
const svg = (name) => document.createElementNS("http://www.w3.org/2000/svg", name);
const stage = get("stage");
const state = {
  workspace: {sessions: [], rooms: []},
  page: "workspace",
  focused: null,
  selectedRoom: null,
  sessionView: {all: false, query: ""},
  room: null,
  reader: null,
  teamReader: null,
  teamMember: null,
  teamPending: false,
  actor: null,
  focusActor: null,
  chat: null,
  chatRefreshDelayed: false,
  roomView: "chats",
  requestNumber: 0,
  roomRead: null,
  teamNumber: 0,
  connected: false,
};
// New chats (joining.md). The list counts as opened when the Workspace page comes up in a
// visible window; a refresh of the open page is not a new opening.
const markedNew = new Set();  // What an opening marked. The marks go when the person leaves the page.
const seenHere = new Set();   // What this page told the Client about. The number leaves these out.
let listOpening = true;
const refreshInterval = 5000;
const slowDesktopReads = new Set([
  "/api/room", "/api/room-members", "/api/room-board", "/api/tasks",
  "/api/task-events", "/api/room-archive", "/api/retired",
]);
function consoleReadTimeout(workspace, path, action) {
  return workspace?.native_shell === true && !action && slowDesktopReads.has(path) ? 70000 : 21000;
}
function shouldRefreshOnFocus(startupHidden, stageHidden, workspace) {
  return !startupHidden || (!stageHidden && (workspace?.native_shell === true || Boolean(workspace?.workspace_poll_supported)));
}
function sameWorkspaceHistory(previous, incoming) {
  return previous != null && incoming != null && previous.room_history_epoch === incoming.room_history_epoch;
}
function workspaceHistoryChanged(previous, incoming) {
  return previous != null && !sameWorkspaceHistory(previous, incoming) &&
    (previous.room_history_epoch != null || incoming?.room_history_epoch != null);
}
const transcriptCatchUpDelay = 250;
const noGrantMaxViewAgeMs = 15 * 60 * 1000;
const desktop = location.protocol === "teamup:";
const warmRooms = () => desktop && state.workspace?.room_previews_supported === true;
const roomViews = new RoomViewCache();
const deniedPreviews = new Map();
const olderTranscript = new OlderTranscriptRead((cursor) => readScopedHistory(cursor));
let previewRequest;
let historyReadDirection;
let roomViewGeneration = 0;
let expandedExpiry;
let expandedChat = false;
let recentNeedsRead = false;
let pendingRecentChat = null;
let activePreviewChat = false;
let activePreviewRoster = false;
let savedChatRequest;
let topScroll = 0;
let olderRetry = false;
let desktopPhase = null;
let managedConnection;
let connectionUnsupported = false;
let changingConnection = false;
let connectionRevision = 0;
let authorityEpoch = 0;
let deniedRoomReads = 0;  // The part of authorityEpoch that only says that a room read was refused.
const roomDenials = new RoomDenials();
let currentAuthority = null;
let lastAuthorizedAt = null;
let offlineExpiry;
let noGrantExpiry;
const readOnly = () => desktopPhase === "connecting" || desktopPhase === "updating";
let key;
if (!desktop) {
  key = window.location.hash.slice(1);
  try {
    if (key) sessionStorage.setItem("teamup-console", key);
    else key = sessionStorage.getItem("teamup-console");
  } catch {}
  if (window.location.hash) history.replaceState(null, "", window.location.pathname);
}

function node(tag, text, className) {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  if (className) element.className = className;
  return element;
}

async function read(path, params, action) {
  if (action && readOnly() && path !== "/api/login") return {state: "unavailable"};
  // A refused room read says nothing about a write whose answer holds no room content.
  const authority = () => action?.outlivesRoomDenial ? authorityEpoch - deniedRoomReads : authorityEpoch;
  const epoch = authority();
  const scope = action ? null : roomReadScope(path, params);
  const generation = roomViewGeneration;
  const scopedRoom = !action && warmRooms() && roomPaneRoutes.has(path);
  const previewKey = scopedRoom ? readViewKey(params?.room, params?.session) : null;
  const url = new URL(path, location.href);
  for (const [name, value] of Object.entries(params || {})) {
    if (value !== null && value !== undefined) url.searchParams.set(name, value);
  }
  let response;
  let result;
  try {
    response = await fetch(url, {
      method: action ? "POST" : "GET",
      headers: {
        ...(key ? {Authorization: "Bearer " + key} : {}),
        ...(action?.body ? {"Content-Type": "application/json"} : {}),
      },
      body: action?.body ? JSON.stringify(action.body) : undefined,
      cache: "no-store",
      signal: AbortSignal.timeout(action?.timeout ??
        consoleReadTimeout(state.workspace, path, action)),
    });
    result = await response.json();
  } catch {
    throw new Error("connection");
  }
  if (response.status === 409 && result.reason === "session_revoked"
      && path !== "/api/workspace" && path !== "/api/login") {
    // The Client ended this sign-in. Let Workspace clear every protected view now.
    scheduleWorkspacePoll(0);
  }
  const changedAuthority = epoch !== authority();
  const denied = response.ok && (lostRoomStates.has(result.state) || result.state === "board_ack_required");
  const deniedRoom = denied && generation === roomViewGeneration && scope !== null
    && scope === roomReadScope(path, params);
  if (denied && generation === roomViewGeneration && previewKey
      && previewKey === readViewKey(params.room, params.session)) {
    if (invalidatePreview(previewKey)) scheduleWorkspacePoll(0);
  }
  if (path !== "/api/workspace" && path !== "/api/login" && path !== "/api/versions" && changedAuthority && !deniedRoom) {
    throw new Error("authority_changed");
  }
  if (!response.ok && !action) {
    if (desktop && path === "/api/workspace" && response.status === 503 &&
        result.state === "client_startup_failed") {
      throw new Error(result.state);
    }
    if (response.status === 409 && result.state === "sign_in_required") {
      const cause = result.restore === "client_login"
        ? {reason: result.reason, restore: result.restore}
        : result.reason;
      throw new Error(result.state, {cause});
    }
    if (response.status === 401 || response.status === 403) throw new Error("access");
    throw new Error(response.status >= 500 ? "connection" : "request");
  }
  if (!action && result.cached === true && desktopPhase === "live") {
    showConnection({...state.workspace, connection: "connecting"});
    scheduleWorkspacePoll(1000);
  }
  if (deniedRoom) {
    // An unchanged denial on every poll must not keep cancelling other room reads.
    const repeated = roomDenials.repeated(path, scope, result.state);
    if (!repeated || changedAuthority) {
      clearDeniedRoom(path, result.state, changedAuthority || Boolean(previewKey));
    }
  } else if (result.state === "ready") {
    roomDenials.allowed(path, scope);
  }
  return result;
}

async function readScopedHistory(cursor, {forceLive = false} = {}) {
  const scope = {session: state.reader, room: state.room};
  const saved = warmRooms() && readOnly() && !forceLive;
  const limit = warmRooms() ? 20 : undefined;
  const result = await read("/api/room", {...scope, ...cursor, limit});
  // Previously saved pages used the unqualified 30-row query.
  if (saved && result.state === "unavailable" && scope.room === state.room && scope.session === state.reader) {
    return read("/api/room", {...scope, ...cursor});
  }
  return result;
}

const maintenanceNotice = maintenanceNoticePanel({
  read: () => read("/api/maintenance-notice"),
  interval: refreshInterval,
  banner: get("maintenance-notice-banner"),
  dialog: get("maintenance-notice-dialog"),
  dismiss: get("dismiss-maintenance-notice"),
});

// Connection details beside the Live status (#573). The read is a plain fetch:
// it must not change sign-in or connection state, whatever the answer is.
const destination = destinationPanel({
  read: async () => {
    const response = await fetch(new URL("/api/destination", location.href), {
      headers: key ? {Authorization: "Bearer " + key} : {},
      cache: "no-store",
      signal: AbortSignal.timeout(8000),
    });
    if (!response.ok) throw Object.assign(new Error("unavailable"), {status: response.status});
    return response.json();
  },
  root: document,
  group: get("connection-group"),
  button: get("connection-details"),
  panel: get("connection-destination"),
  status: get("connection"),
  create: (tag) => document.createElement(tag),
  observe: (node, changed) => new MutationObserver(changed)
    .observe(node, {childList: true, characterData: true, subtree: true}),
  // Connection problem notice (#572). Only a desktop with Settings can list
  // and open saved connections; elsewhere the notice has no actions.
  problem: {
    notice: get("connection-problem"),
    message: get("connection-problem-text"),
    actions: get("connection-problem-actions"),
    note: get("connection-problem-note"),
    result: get("connection-problem-result"),
    ...(desktop && location.hash !== "#no-host-settings" ? {
      alternatives: connectionAlternatives,
      select: selectConnection,
      cancel: cancelSelection,
      settings: () => get("open-settings").hidden ? null : () => get("open-settings").click(),
    } : {}),
  },
  changed: showPersonalServer,
});
get("app-settings").addEventListener("close", () => destination.refreshOffers());

function supports(capability) {
  return !state.workspace.capabilities || state.workspace.capabilities.includes(capability);
}

function renderCapabilities() {
  roomShare.observe();
  hiddenRooms.observe();
  visibleTo.observe();
  hideRoom.render();
  for (const [id, capability] of [
    ["tasks-tab", "tasks"], ["focus-tab", "focused_rooms"], ["room-settings-btn", "room_settings"],
    ["open-retention", "retention"], ["open-room-archive", "archive"], ["board-toggle", "board"],
  ]) get(id).hidden = !supports(capability);
  get("server-version").parentElement.hidden = !supports("server_version");
  // The read-only DM controls require a session that negotiated the index.
  get("dm-nav").hidden = readOnly() || !dmAvailable(state.workspace);
  const note = get("workspace-capabilities");
  note.textContent = state.workspace.capability_notice ?? "";
  note.hidden = !note.textContent;
}

function activeRoom() {
  return state.workspace.rooms.find((room) => room.id === state.room);
}

function sessionFor(id) {
  return state.workspace.sessions.find((session) => session.id === id);
}

function related(room) {
  return room.memberships.some((join) => join.session === state.focused);
}

function readyMemberships(room) {
  return room.memberships.filter((item) => sessionFor(item.session)?.state === "ready");
}

function roomScope(room, membership) {
  const session = sessionFor(membership?.session);
  if (session?.state !== "ready") return null;
  return roomViewKey({room: room.id, session: session.id, member_id: session.member_id,
    membership_id: membership.membership_id, current: membership.current, acknowledged: membership.acknowledged});
}

function readViewKey(roomId, sessionId) {
  const room = state.workspace.rooms.find(({id}) => id === roomId);
  return room ? roomScope(room, room.memberships.find(({session}) => session === sessionId)) : null;
}

function currentViewKey() {
  return state.page === "room" ? readViewKey(state.room, state.reader) : null;
}

function reconcileRoomViews() {
  const authorized = new Set();
  for (const room of state.workspace.rooms) {
    for (const membership of room.memberships) {
      const key = roomScope(room, membership);
      if (key) authorized.add(key);
    }
  }
  roomViews.reconcile(authorized);
  for (const key of deniedPreviews.keys()) if (!authorized.has(key)) deniedPreviews.delete(key);
  return authorized;
}

function invalidatePreview(key) {
  const newlyDenied = !deniedPreviews.has(key);
  roomViews.drop(key);
  deniedPreviews.set(key, performance.now());
  if (key === currentViewKey()) {
    expandedChat = false;
    recentNeedsRead = false;
    pendingRecentChat = null;
    activePreviewChat = false;
    activePreviewRoster = false;
    savedChatRequest = null;
  }
  return newlyDenied;
}

function clearRoomViews() {
  roomViewGeneration++;
  if (previewRequest) previewRequest.queued = true;
  deniedPreviews.clear();
  roomViews.clear();
  clearTimeout(expandedExpiry);
  expandedChat = false;
  recentNeedsRead = false;
  pendingRecentChat = null;
  activePreviewChat = false;
  activePreviewRoster = false;
  savedChatRequest = null;
  cancelOlderRead();
}

function currentChatAnchor() {
  return transcriptAnchor(get("messages").children, get("chat-scroll").scrollTop);
}

function expireExpandedViews() {
  clearTimeout(expandedExpiry);
  roomViews.expire();
  const delay = roomViews.nextExpiry();
  if (delay !== null) expandedExpiry = setTimeout(expireExpandedViews, Math.ceil(delay));
}

function leaveRoomChat() {
  const key = warmRooms() ? currentViewKey() : null;
  if (key && !deniedPreviews.has(key) && expandedChat && state.chat?.state === "ready") {
    roomViews.save(key, state.chat, currentChatAnchor());
    expireExpandedViews();
  }
  state.requestNumber++;
  state.roomRead = null;
  setChatRefreshDelayed(false);
  expandedChat = false;
  recentNeedsRead = false;
  pendingRecentChat = null;
  activePreviewChat = false;
  activePreviewRoster = false;
  savedChatRequest = null;
  cancelOlderRead();
}

function applyRoomPreview(preview, {paint = true} = {}) {
  activePreviewChat = Boolean(preview?.chat);
  activePreviewRoster = Boolean(preview?.members);
  if (!preview) return;
  if (preview.chat) {
    const previous = state.chat;
    const {page, pending} = reconcileRecentTranscript(previous, preview.chat);
    pendingRecentChat = pending;
    recentNeedsRead = Boolean(pending);
    if (page !== previous) {
      state.chat = page;
      if (paint && JSON.stringify(page) !== JSON.stringify(previous)) renderChat({reset: !previous});
    }
  }
  if (preview.members) members.publish(preview.members, preview.started, {lastLoaded: readOnly()});
}

function refreshRoomRoster({revalidate = false} = {}) {
  if (readOnly()) return;
  if (revalidate || !warmRooms() || !activePreviewRoster) {
    void members.refresh({preservePresence: warmRooms()});
  }
}

async function refreshRoomPreviews() {
  if (!warmRooms() || readOnly()) return;
  const active = currentViewKey();
  if (previewRequest) {
    if (previewRequest.active !== active) previewRequest.queued = true;
    return;
  }
  const request = {active, queued: false};
  previewRequest = request;
  const started = performance.now();
  const after = roomViews.revision;
  const generation = roomViewGeneration;
  try {
    const result = await read("/api/room-previews", {
      after, ...(active ? {room: state.room, session: state.reader} : {}),
    });
    if (generation !== roomViewGeneration || !warmRooms() || readOnly() || result.state !== "ready") return;
    const key = currentViewKey();
    const oldPreview = roomViews.preview(key);
    const invalidated = new Set((result.invalidated ?? []).map(roomViewKey));
    const reset = Boolean(after && result.reset);
    if (reset) {
      roomViewGeneration++;
      deniedPreviews.clear();
    }
    const authorized = reconcileRoomViews();
    const newlyInvalidated = invalidated.has(key) && !deniedPreviews.has(key);
    for (const denied of invalidated) {
      if (authorized.has(denied) && !deniedPreviews.has(denied)) deniedPreviews.set(denied, started);
    }
    let reauthorized = false;
    for (const preview of result.previews) {
      const scope = roomViewKey(preview);
      if (!invalidated.has(scope) && (preview.chat?.state === "ready" || preview.members?.state === "ready")
          && started >= deniedPreviews.get(scope)) {
        deniedPreviews.delete(scope);
        reauthorized ||= scope === key;
      }
    }
    for (const denied of deniedPreviews.keys()) authorized.delete(denied);
    if ((reset && key) || newlyInvalidated) {
      leaveRoomChat();
      state.chat = invalidated.has(key) ? {state: "unauthorized", messages: []} : null;
      members.reset();
      boardPanel.setRoom(null, [], null);
      tasks.reset();
      focused.reset();
      renderChat();
    }
    const incoming = roomViews.apply(result, authorized, started, key,
      roomViewBytes(state.chat) + roomViewBytes(members.current()));
    if (incoming !== oldPreview) applyRoomPreview(incoming);
    if (key && !result.scopes.some((scope) => roomViewKey(scope) === key)) applyRoomPreview(null);
    if (newlyInvalidated) {
      void refresh();
    } else if (state.page === "room" && !invalidated.has(key)) {
      if (reset || reauthorized) renderRoomHeader();
      refreshRoomRoster();
      if (!state.roomRead && (reset || (incoming !== oldPreview && recentNeedsRead))) void refreshRoomView();
    }
  } catch (error) {
    if (error.message === "sign_in_required" || error.message === "access") scheduleWorkspacePoll(0);
  } finally {
    previewRequest = null;
    if (request.queued) void refreshRoomPreviews();
  }
}

function acknowledged(item) {
  return item.current === item.acknowledged;
}

function taskReadScope(room) {
  if (!room) return "";
  return JSON.stringify(readyMemberships(room).filter(acknowledged).map((join) =>
    [join.session, sessionFor(join.session).member_id, join.membership_id, join.current]));
}

function preferredSession(memberships, preferred) {
  return (memberships.find((item) => item.session === preferred) || memberships[0])?.session ?? null;
}

function selectRoomSubjects(room, preferred = state.focused) {
  const joined = readyMemberships(room);
  const eligible = joined.filter(acknowledged);
  if (!joined.some((item) => item.session === state.reader)) {
    state.reader = preferredSession(eligible.length ? eligible : joined, preferred);
  }
  if (!eligible.some((item) => item.session === state.actor)) state.actor = preferredSession(eligible, preferred);
  if (!joined.some((item) => item.session === state.focusActor)) {
    const authority = roomAuthority(room)?.session ?? roomLeader(room)?.session;
    state.focusActor = authority ?? preferredSession(eligible.length ? eligible : joined, preferred);
  }
}

function roomLeader(room) {
  return (room && readyMemberships(room).find((item) =>
    isRoomLeader(room, sessionFor(item.session), item))) ?? null;
}

// The local session that currently holds leader authority: only the acting leader.
function roomAuthority(room) {
  return (room && readyMemberships(room).find((item) =>
    hasRoomAuthority(room, sessionFor(item.session), item))) ?? null;
}

const boardPanel = roomBoard({
  get, request: read, roomCommandError, readOnly,
  onEditorClosed: () => closeRoomSettingsDrawer(),
  onPublished: () => closeRoomSettingsDrawer(),
});

const tasks = taskPanel({
  request: read,
  readOnly,
  room: () => state.room,
  actor: () => sessionFor(state.actor),
  sessions: () => state.workspace.sessions,
  leadership: () => activeRoom()?.leadership ?? null,
  active: () => state.page === "room" && Boolean(state.reader) && state.roomView === "tasks",
});

function withoutSession(snapshot, session, room, membershipId) {
  const sessions = room ? snapshot.sessions : snapshot.sessions.filter((item) => item.id !== session.id);
  const directory = snapshot.directory_available && sessions.some((item) => item.state === "ready");
  const rooms = snapshot.rooms.flatMap((item) => {
    if (room && item.id !== room.id) return [item];
    const memberships = item.memberships.filter((link) => link.session !== session.id ||
      (membershipId && link.membership_id !== membershipId));
    if (memberships.length) return [{...item, memberships}];
    if (directory && item.history_policy) return [{...item, memberships, latest_message_id: null}];
    return [];
  });
  return {sessions, rooms, directory_available: directory};
}

function membershipEnded(session, room, result, membershipId) {
  if (room?.id === state.room) members.reset({preserveNames: true});
  const snapshot = state.workspace;
  const retired = snapshot.retired_sessions ?? [];
  applyWorkspace({
    ...snapshot,
    ...withoutSession(snapshot, session, room, membershipId),
    retired_sessions: room || retired.some((item) => item.id === session.id) ? retired
      : [...retired, {...session, role_description: result.role_description}],
  });
  return refresh();
}

function sessionRemoved(session) {
  applyWorkspace({...state.workspace, ...withoutSession(state.workspace, session)});
  return refresh();
}

const lifecycle = sessionControls({
  request: read, changed: membershipEnded, removed: sessionRemoved, roomCommandError, sessionFor, restoreSessionFocus,
});
const sessionMenu = get("session-menu");
const retireIdentity = get("retire-identity");
let sessionMenuTarget = null;

const leadership = leadershipDialog({
  get, node, request: read, departed: membershipEnded, refresh,
});

const creationRetention = creationRetentionDialog({
  get, node, request: read, sessions: () => state.workspace.sessions,
});
get("open-retention").addEventListener("click", creationRetention.open);

const focused = focusedRoomPanel({
  get, node, request: read,
  room: activeRoom,
  actor: () => sessionFor(state.focusActor),
  sessions: () => state.workspace.sessions,
  rooms: () => state.workspace.rooms,
  active: () => state.page === "room" && state.roomView === "focus",
  nativeShell: () => state.workspace?.native_shell === true,
  openRoom,
  changed: refresh,
  policyRead: (policy) => hideRoom.show(policy),
});

const members = roomMembers({
  read,
  subject: () => state.page === "room" && state.reader ? {room: state.room, session: state.reader} : null,
  chat: () => state.chat,
  policyChanged: renderHistoryBoundary,
  namesChanged: tasks.updateMemberNames,
  actionFor: rosterAction,
  detailActionFor: deputyAction,
});

// An authorized display name the Console already holds for a member, or null.
// A DM view never synthesizes a name for a peer it cannot name.
function authorizedMemberName(memberId) {
  if (typeof memberId !== "string" || !memberId) return null;
  const session = state.workspace.sessions.find(
    (item) => item.member_id === memberId && item.state === "ready",
  );
  const label = session?.label;
  return typeof label === "string" && label.trim() ? label : null;
}

// The DM view reads through the session selected with the existing session cards.
// A read-only or offline view offers no private read and clears the panel.
const dms = directMessages({
  read,
  card,
  messageRow,
  reader: () => state.page === "dms" && !readOnly() ? sessionFor(state.focused) ?? null : null,
  nameFor: authorizedMemberName,
});

// The leader's local session can appoint another member as deputy (leadership.md#deputy).
function deputyAction(member) {
  const room = activeRoom();
  const leader = roomLeader(room);
  if (!leader || !offersMakeDeputy(room, sessionFor(leader.session)?.member_id, member)) return null;
  return {label: "Make deputy", run: () => appointDeputy(room, leader.session, member)};
}

async function appointDeputy(room, session, member) {
  const status = get("leadership-action-status");
  try {
    const result = await read(
      "/api/room-deputy", {room: room.id, session}, {body: deputyAppointmentBody(room, member)},
    );
    status.textContent = deputyAppointmentMessage(result.state, member.role)
      ?? roomCommandError(result.state) ?? "TeamUp could not appoint the deputy.";
  } catch {
    status.textContent = "TeamUp could not confirm the deputy appointment.";
  }
  await refresh();
  if (state.page === "room" && state.room === room.id) members.refresh();
}

function rosterAction(member) {
  const room = activeRoom();
  if (!room) return;
  const local = readyMemberships(room)
    .find(({session}) => sessionFor(session)?.member_id === member.id);
  if (local?.membership_id && (!member.membership_id || member.membership_id === local.membership_id)) {
    const session = sessionFor(local.session);
    return {kind: "leave", run: () => isRoomLeader(room, session, local)
      ? leadership.open(session, room, local.membership_id)
      : lifecycle.leave(session, room, local.membership_id)};
  }
  const authority = roomAuthority(room);
  if (authority && !local && member.membership_id) {
    // An acting deputy or emergency deputy cannot remove the leader or the deputy.
    if (!offersRemoval(room, isRoomLeader(room, sessionFor(authority.session), authority), member)) return;
    return {kind: "remove", run: () => removeRoomMember(room, authority.session, member)};
  }
}

async function removeRoomMember(room, session, member) {
  if (!window.confirm("Remove " + member.role + " from this room?")) return;
  const status = get("session-action-status");
  try {
    const result = await read(
      "/api/room-members/remove", {room: room.id, session, member: member.id},
      {body: {membership_id: member.membership_id}},
    );
    if (result.state === "ready") {
      status.textContent = member.role + (result.departure_event_id === null
        ? " had already left the room." : " was removed from the room.");
      if (state.page === "room" && state.room === room.id) {
        members.reset({preserveNames: true});
        members.refresh();
      }
    } else {
      status.textContent = roomCommandError(result.state) ?? (result.state === "membership_changed"
        ? "The member rejoined. Check the roster before trying again."
        : "TeamUp could not remove this member.");
    }
  } catch {
    status.textContent = "TeamUp could not confirm the removal.";
  }
  await refresh();
}

const roomShare = roomShareDialog({
  get, renderSessionChoices, request: read, refresh,
  workspace: () => state.workspace,
  focused: () => state.focused,
  available: () => !readOnly() && supports("room_settings"),
  connectionName: async () => {
    if (!desktop) return location.host;
    if (state.workspace.native_shell) return "Current session connection";
    const data = await read("/api/settings", {}, {body: {op: "list"}});
    return data.profiles?.find(profile => profile.id === data.active)?.name;
  },
});

const hiddenRooms = hiddenRoomDialog({
  get, node, renderSessionChoices, request: read, refresh, openRoom,
  workspace: () => state.workspace,
  focused: () => state.focused,
  available: () => !readOnly() && supports("room_settings"),
});

const visibleTo = roomVisibleTo({
  get, node, request: read, changed: refresh,
  available: () => !readOnly(),
  openParent: (id) => {
    openRoom(id);
    openRoomSettingsDrawer("visible-to");
  },
  subject: () => {
    const room = activeRoom();
    const session = sessionFor(state.focusActor);
    return state.page === "room" && isHidden(room) && session
      ? {room, session: session.id, member: session.member_id} : null;
  },
  nativeShell: () => state.workspace?.native_shell === true,
  canOpen: (id) => state.workspace.rooms.some((room) => room.id === id),
});

const hideRoom = roomHiding({
  get, request: read, changed: refresh,
  available: () => !readOnly(),
  nativeShell: () => state.workspace?.native_shell === true,
  subject: () => {
    const room = activeRoom();
    const session = sessionFor(state.focusActor);
    return state.page === "room" && room && session
      ? {room, session, history: room.history_policy ?? members.historyPolicy()} : null;
  },
});

const archiveDialog = get("room-archive-dialog");
const archiveSession = get("room-archive-session");
const archiveRoom = get("room-archive-room");
const archiveRevivePanel = get("room-archive-revive-panel");
const archiveReviveInfo = get("room-archive-revive-info");
const archiveReviveMember = get("room-archive-revive-member");
const archiveReviveBtn = get("room-archive-revive-btn");
const archiveReviveStatus = get("room-archive-revive-status");
const archiveRoomsById = new Map();
let archiveListRequest = 0;
let archiveDetailRequest = 0;
let archiveAfter = null;
let archiveBefore = null;

async function markGoalReached() {
  const room = activeRoom();
  const leader = roomAuthority(room);
  if (!leader || !window.confirm("Mark the goal reached and archive this room?")) return;
  const button = get("archive-room");
  const status = get("session-action-status");
  button.disabled = true;
  try {
    const receipt = await read("/api/room-archive", {session: leader.session, room: room.id}, {});
    if (receipt.state === "ready") {
      status.textContent = room.name + " was archived.";
      show("workspace");
      await refresh();
    } else {
      status.textContent = receipt.state === "room_has_live_children"
        ? "Close the active child rooms before archiving " + room.name + "."
        : "TeamUp could not archive this room.";
    }
  } catch {
    status.textContent = "TeamUp could not confirm that the room was archived.";
  } finally {
    button.disabled = false;
  }
}

function openRoomArchive() {
  const sessions = state.workspace.sessions.filter((session) => session.state === "ready");
  const session = sessions.find((candidate) => candidate.id === state.focused) ?? sessions[0];
  renderSessionChoices(archiveSession, sessions, session?.id, "No available sessions");
  archiveDialog.showModal();
  loadArchiveRooms();
}

async function loadArchiveRooms(after = null) {
  const request = ++archiveListRequest;
  const status = get("room-archive-status");
  const more = get("room-archive-more");
  if (!after) {
    archiveDetailRequest += 1;
    archiveRoomsById.clear();
    archiveRoom.replaceChildren();
    get("room-archive-details").hidden = true;
    if (archiveRevivePanel) archiveRevivePanel.hidden = true;
  }
  more.hidden = true;
  if (!archiveSession.value) {
    status.textContent = "Select an available session to read its archived rooms.";
    return;
  }
  status.textContent = "Reading archived rooms…";
  try {
    const result = await read("/api/room-archive", {session: archiveSession.value, after});
    if (request !== archiveListRequest || !archiveDialog.open) return;
    if (result.state !== "ready") throw new Error();
    for (const room of result.rooms) {
      archiveRoomsById.set(room.room_id, room);
      const reason = room.archive_reason === "goal_reached"
        ? "Goal reached"
        : room.archive_reason === "trusted_leadership_lost"
          ? "Leadership lost"
          : room.archive_reason === "trusted_pool_lost"
            ? "Trusted pool lost"
            : "Inactive";
      const date = new Date(room.archived_at).toLocaleString();
      const option = node("option", room.name + (isHidden(room) ? " · Hidden" : "") + " · " + reason + " · " + date);
      option.value = room.room_id;
      archiveRoom.append(option);
    }
    archiveAfter = result.next_after;
    more.hidden = !archiveAfter;
    status.textContent = archiveRoom.options.length ? "" : "No archived rooms for this session.";
    if (!after && archiveRoom.value) await loadArchivedRoom();
  } catch {
    if (request !== archiveListRequest || !archiveDialog.open) return;
    status.textContent = "TeamUp could not load archived rooms.";
    more.hidden = !after;
  }
}

async function loadArchivedRoom(before = null) {
  const request = ++archiveDetailRequest;
  const status = get("room-archive-status");
  const details = get("room-archive-details");
  const older = get("room-archive-older");
  if (!before) details.hidden = true;
  older.hidden = true;
  if (!archiveRoom.value) return;
  status.textContent = "Reading archived room…";
  try {
    const result = await read("/api/room-archive", {
      session: archiveSession.value, room: archiveRoom.value, before,
    });
    if (request !== archiveDetailRequest || !archiveDialog.open) return;
    if (result.state !== "ready") throw new Error();
    get("room-archive-members").replaceChildren(...result.members.map((member) => {
      const name = member.name ?? member.role_description ?? member.member_id;
      const description = member.description ? " — " + member.description : "";
      return node("li", name + description + " (" + member.member_id + ")");
    }));
    const history = get("room-archive-messages");
    const rows = result.messages.map((message) => messageRow(node, message));
    if (before) history.prepend(...rows);
    else history.replaceChildren(...rows);
    get("room-archive-history-status").textContent = result.history_state === "board_ack_required"
      ? "This session did not acknowledge the final Board version."
      : result.history_truncated ? "Some earlier messages expired before archiving."
        : !before && !rows.length ? "No messages in this session’s history." : "";
    archiveBefore = result.older;
    older.hidden = !archiveBefore;
    details.hidden = false;
    status.textContent = "";
    renderArchiveRevive(archiveRoomsById.get(archiveRoom.value));
  } catch {
    if (request !== archiveDetailRequest || !archiveDialog.open) return;
    status.textContent = "TeamUp could not load this archived room.";
    older.hidden = !before;
  }
}

function renderRoomView() {
  const joined = Boolean(state.reader);
  const view = state.roomView;
  get("detail").toggleAttribute("data-preview", !joined);
  get("room-preview").hidden = joined;
  get("chat-heading").hidden = !joined;
  get("member-rail").hidden = !joined;
  get("settings-open-board").hidden = !joined || !supports("board");
  get("settings-open-pool").hidden = !joined || !supports("focused_rooms");
  get("settings-open-invite").hidden = !joined;
  // A hidden room cannot be public, so its list replaces the public/private switch.
  const hidden = isHidden(activeRoom());
  get("settings-open-visibility").hidden = !joined || hidden;
  get("settings-open-visible-to").hidden = !joined || !hidden || !supports("focused_rooms");
  get("settings-menu-divider").hidden = !joined;
  get("tasks-tab").setAttribute("aria-pressed", String(view === "tasks"));
  get("focus-tab").setAttribute("aria-pressed", String(view === "focus"));
  get("chats-tab").setAttribute("aria-pressed", String(view === "chats"));
  get("chat-refresh-status").hidden = view !== "chats";
  get("task-board").hidden = !joined || view !== "tasks";
  get("focus-board").hidden = !joined || view !== "focus";
  get("chat-scroll").hidden = !joined || view !== "chats";
}

const roomSettingsBtn = get("room-settings-btn");
const roomSettingsMenu = get("room-settings-menu");
const roomSettingsBackdrop = get("room-settings-backdrop");
const roomSettingsDrawer = get("room-settings-drawer");
const roomSettingsTitles = {
  board: "Edit board",
  pool: "Trusted accounts",
  invite: "Invite members",
  visibility: "Room visibility",
  "visible-to": "Who can see this room",
};
let activeSettingsPane = null;

function closeRoomSettingsMenu() {
  if (!roomSettingsMenu || roomSettingsMenu.hidden) return;
  roomSettingsMenu.hidden = true;
  roomSettingsBtn?.setAttribute("aria-expanded", "false");
}

function toggleRoomSettingsMenu() {
  if (!roomSettingsMenu) return;
  const opening = roomSettingsMenu.hidden;
  roomSettingsMenu.hidden = !opening;
  roomSettingsBtn?.setAttribute("aria-expanded", String(opening));
}

function closeRoomSettingsDrawer() {
  if (!roomSettingsDrawer) return;
  if (activeSettingsPane === "visible-to") {
    visibleTo.reset();
    if (roomSettingsDrawer.contains(document.activeElement)) roomSettingsBtn.focus();
  }
  hideRoom.reset();
  activeSettingsPane = null;
  roomSettingsDrawer.hidden = true;
  roomSettingsBackdrop.hidden = true;
  boardPanel.closeEditor();
  focused.closePoolContextMenu();
  focused.clearOneTimeToken?.();
}

function openRoomSettingsDrawer(pane) {
  if (!roomSettingsDrawer || get("settings-open-" + pane).hidden) return;
  closeRoomSettingsMenu();
  activeSettingsPane = pane;
  get("room-settings-drawer-title").textContent = roomSettingsTitles[pane] ?? "Room settings";
  for (const name of ["board", "pool", "invite", "visibility", "visible-to"]) {
    get("settings-pane-" + name).hidden = name !== pane;
  }
  roomSettingsBackdrop.hidden = false;
  roomSettingsDrawer.hidden = false;
  if (pane === "visible-to") {
    get("room-settings-close").focus();
    void visibleTo.refresh();
    void focused.refresh({forceSettings: true});  // Who may stop hiding the room.
  } else if (pane === "board") {
    void boardPanel.openEditor();
  } else {
    void focused.refresh({forceSettings: true});
  }
}

async function saveViewedChat() {
  if (savedChatRequest || state.workspace.offline_expires_at * 1000 <= Date.now()
      || !state.workspace.offline_expires_at) return;
  const ticket = {};
  savedChatRequest = ticket;
  let ready = false;
  try {
    ready = (await readScopedHistory({})).state === "ready";
  } catch {
    // A failed save can retry on the next Workspace refresh.
  } finally {
    if (!ready && savedChatRequest === ticket) savedChatRequest = null;
  }
}

function refreshRoomView({revalidate = false, entering = false, background = false} = {}) {
  if (state.roomView === "tasks") {
    return tasks.refresh({force: revalidate || entering, revalidate, background});
  }
  if (state.roomView === "focus") return focused.refresh();
  const join = activeRoom()?.memberships.find(({session}) => session === state.reader);
  if (warmRooms() && join && !acknowledged(join)) {
    state.chat = {state: "board_ack_required", messages: []};
    renderChat();
    return true;
  }
  if (!revalidate && warmRooms() && !readOnly() && !recentNeedsRead && activePreviewChat && !state.chatRefreshDelayed) {
    if (!state.roomRead) void saveViewedChat();
    return;
  }
  if (!state.roomRead || revalidate) return refreshRoom(undefined, {revalidate});
}

function setRoomView(view) {
  state.roomView = view;
  renderRoomView();
  refreshRoomView({entering: true});
}

function card(label, description) {
  const button = node("button", undefined, "node");
  button.type = "button";
  const text = node("span");
  text.append(typeof label === "string" ? node("strong", label) : label, node("small", description));
  button.append(text);
  return button;
}

function restoreSessionFocus(sessionId) {
  if (state.page !== "workspace" || stage.hidden) return;
  const cards = get("sessions").querySelectorAll("button[data-session]");
  const card = Array.from(cards).find((button) => button.dataset.session === sessionId);
  (card ?? get("session-search")).focus({preventScroll:true});
}

function closeSessionMenu(restoreFocus = false) {
  if (!sessionMenuTarget) return;
  const {trigger} = sessionMenuTarget;
  sessionMenuTarget = null;
  sessionMenu.hidden = true;
  trigger.setAttribute("aria-expanded", "false");
  wireLayout.unobserve(trigger);
  if (restoreFocus) trigger.focus({preventScroll:true});
}

function closeMovedSessionMenu() {
  if (!sessionMenuTarget) return;
  // A scroll event may arrive after its new position was measured at opening.
  const {trigger, bounds} = sessionMenuTarget;
  const {left, top, width, height} = trigger.getBoundingClientRect();
  if (left !== bounds.left || top !== bounds.top || width !== bounds.width || height !== bounds.height) {
    closeSessionMenu(true);
  }
}

function openSessionMenu(event) {
  if (!supports("retirement")) return;
  const trigger = event.target.closest("button[data-session]");
  if (!trigger || state.page !== "workspace" || stage.hidden) return;
  const session = sessionFor(trigger.dataset.session);
  if (!lifecycle.canRetire(session)) return;
  event.preventDefault();
  closeSessionMenu();
  trigger.setAttribute("aria-expanded", "true");
  sessionMenu.hidden = false;
  retireIdentity.focus({preventScroll:true});
  const bounds = trigger.getBoundingClientRect();
  const atPointer = event.type === "contextmenu" && (event.clientX !== 0 || event.clientY !== 0);
  const x = atPointer ? event.clientX : bounds.left;
  const y = atPointer ? event.clientY : bounds.bottom;
  const {clientWidth, clientHeight} = document.documentElement;
  const inset = 6;
  sessionMenu.style.left = Math.max(inset, Math.min(x, clientWidth - sessionMenu.offsetWidth - inset)) + "px";
  sessionMenu.style.top = Math.max(inset, Math.min(y, clientHeight - sessionMenu.offsetHeight - inset)) + "px";
  sessionMenuTarget = {trigger, session, bounds};
  wireLayout.observe(trigger);
}

function renderWorkspaceSelection() {
  const workspace = state.page === "workspace";
  const room = workspace ? state.workspace.rooms.find(({id}) => id === state.selectedRoom) : null;
  const relatedSessions = new Set(room?.memberships.map(({session}) => session));
  const sessionFocused = workspace && Boolean(state.focused);
  const relatedRooms = new Set(sessionFocused ? state.workspace.rooms.filter(related).map(({id}) => id) : []);

  for (const button of get("sessions").querySelectorAll("button[data-session]")) {
    const id = button.dataset.session;
    const joined = relatedSessions.has(id);
    button.setAttribute("aria-pressed", String(state.focused === id));
    button.classList.toggle("related", joined);
    button.classList.toggle("dimmed", Boolean((state.focused && state.focused !== id) || (room && !joined)));
  }
  for (const button of get("rooms").querySelectorAll("button[data-room]")) {
    const id = button.dataset.room;
    const joined = relatedRooms.has(id);
    if (workspace) button.setAttribute("aria-pressed", String(room?.id === id));
    button.classList.toggle("related", joined);
    button.classList.toggle("dimmed", (sessionFocused && !joined) || Boolean(room && room.id !== id));
  }
}

function openList() {
  if (!listOpening || state.page !== "workspace" || document.hidden || stage.hidden ||
      readOnly() || currentAuthority !== "authorized") return;
  listOpening = false;
  // Only what the list really showed: a search or the filter can leave a new chat out.
  const shown = sessionPage(state.workspace, state.sessionView).sessions
    .filter((session) => session.new === true && !seenHere.has(session.id))
    .map((session) => session.id);
  if (!shown.length) return;
  read("/api/sessions/seen", null, {body: {sessions: shown}}).then((result) => {
    if (result.state !== "ready") return;
    for (const id of shown) {
      seenHere.add(id);
      markedNew.add(id);
    }
    renderWorkspace();
  }).catch(() => {});
}

function renderNewCount() {
  const fresh = new Set(state.workspace.sessions
    .filter((session) => session.new === true).map((session) => session.id));
  // A chat that was removed and joined again is new once more.
  for (const id of seenHere) if (!fresh.has(id)) seenHere.delete(id);
  const count = [...fresh].filter((id) => !seenHere.has(id)).length;
  const number = get("new-sessions");
  number.textContent = count ? String(count) : "";
  number.hidden = count === 0;
}

function renderWorkspace() {
  const selected = sessionMenuTarget?.trigger ?? document.activeElement;
  closeSessionMenu();
  const oldSession = selected?.dataset.session;
  const oldRoom = selected?.dataset.room;
  const sessionScroller = get("session-scroll");
  const sessionScrollTop = sessionScroller.scrollTop;
  const focusedButton = Array.from(get("sessions").querySelectorAll("button[data-session]"))
    .find((button) => button.dataset.session === state.focused);
  const scrollerBounds = sessionScroller.getBoundingClientRect();
  const focusedBounds = focusedButton?.getBoundingClientRect();
  const focusedVisible = focusedBounds && focusedBounds.top < scrollerBounds.bottom &&
    focusedBounds.bottom > scrollerBounds.top;
  const animate = state.page === "workspace" && !matchMedia("(prefers-reduced-motion: reduce)").matches;
  const positions = animate ? new Map(Array.from(get("rooms").querySelectorAll("button"), (button) =>
    [button.dataset.room, button.getBoundingClientRect().top])) : new Map();
  const sessions = state.workspace.sessions;
  const view = sessionPage(state.workspace, {...state.sessionView, marked: markedNew});
  if (!view.sessions.some((session) => session.id === state.focused)) state.focused = null;
  // A session search or filter that drops the focus clears the private view at once.
  if (state.page === "dms") dms.revalidate();
  const rooms = [...state.workspace.rooms];
  if (!rooms.some(({id}) => id === state.selectedRoom)) state.selectedRoom = null;
  if (state.focused && state.page === "workspace") {
    rooms.sort((a, b) => Number(related(b)) - Number(related(a)));
  }
  const number = count => personalServerDown ? "" : " (" + count + ")";
  get("sessions-title").textContent = (state.sessionView.all ? "All sessions" : "My sessions") + number(view.count);
  get("all-sessions").textContent = state.sessionView.all ? "My sessions" + number(view.registered)
    : "All sessions" + number(view.total);
  get("all-sessions").hidden = view.registered === view.total;
  get("all-sessions").setAttribute("aria-pressed", String(state.sessionView.all));
  get("rooms-title").textContent = "Rooms" + number(rooms.length);
  const names = memberNames(sessions.map(({id, member_id, label}) => ({
    id: member_id ?? id, name: label,
  })), "strong");
  const namesBySession = new Map(sessions.map((session, index) => [session.id, names[index]]));
  const sessionButtons = view.sessions.map((session) => {
    const label = session.state === "ready" ? session.harness
      : session.harness + " · " + (session.state === "not_registered" ? "Unregistered" : "Unavailable");
    const name = namesBySession.get(session.id);
    name.view.title = name.label;
    const button = card(name.view, label);
    if (session.new === true || markedNew.has(session.id)) {
      button.firstElementChild.append(node("small", "New", "new-mark"));
    }
    if (session.state === "ready" && supports("retirement")) {
      button.classList.add("session-ready");
      button.dataset.label = name.label;
      button.setAttribute("aria-controls", sessionMenu.id);
      button.setAttribute("aria-expanded", "false");
      button.setAttribute("aria-keyshortcuts", "Shift+F10 ContextMenu");
    }
    if (session.owner_username) {
      const owner = "by " + session.owner_username;
      const detail = button.firstElementChild.lastElementChild;
      if (session.state === "ready") detail.textContent = owner + " · " + label;
      else button.firstElementChild.insertBefore(node("small", owner, "member-owner"), detail);
    }
    if (session.earlier_chat_blocked) {
      button.firstElementChild.append(node("small",
        "The previous chat may remain blocked. Use this chat and contact support.",
        "wake-unconfirmed wake-guidance"));
    }
    if (session.wake_delivery?.action) {
      const warning = node("small", session.wake_delivery.action, "wake-unconfirmed wake-guidance");
      if (session.wake_delivery.reason && session.wake_delivery.reason !== "earlier_binding") {
        if (session.wake_delivery.reason === "queue_pending") {
          warning.append(" Remove only a queued item you recognize and want to cancel. If unsure, contact support.");
        }
        warning.append(" Moving this member may leave this chat blocked.");
      }
      button.firstElementChild.append(warning);
    } else if (session.wake_unconfirmed === true) {
      const warning = node("small", "Wake unconfirmed", "wake-unconfirmed");
      warning.title = "TeamUp is waiting for confirmation of a previous wake.";
      button.firstElementChild.append(warning);
    }
    if (session.joined_by_itself) {
      // How it joined, and what is known about it (joining.md).
      const details = button.firstElementChild;
      details.append(node("small", "Joined by itself" +
        (session.joined_at ? " · " + new Date(session.joined_at).toLocaleString() : ""), "join-detail"));
      if (session.member_description) details.append(node("small", session.member_description, "join-detail"));
      const folder = node("small", session.folder ? "Folder: " + session.folder : "Folder not known", "join-detail");
      if (session.folder) folder.title = session.folder;
      details.append(folder);
    }
    button.dataset.session = session.id;
    return button;
  });
  const roomButtons = rooms.map((room) => {
    const isPrivate = room.visibility === "private";
    const title = isPrivate ? room.name + " 🔒" : room.name;
    const noun = room.memberships.length === 1 ? "session" : "sessions";
    const description = room.memberships.length
      ? room.memberships.length + " of your " + noun
      : isHidden(room) ? "Visible to your account"
      : (isPrivate ? "Invitation required" : "No local sessions joined");
    const button = card(title, description);
    if (isHidden(room)) button.firstElementChild.append(hiddenLabel(node));
    button.dataset.room = room.id;
    if (state.page === "room" && state.room === room.id) button.setAttribute("aria-current", "page");
    if (state.page === "workspace") button.title = "Double-click or press Enter to open";
    return button;
  });
  const empty = personalServerDown ? personalServerText("sessions")
    : state.sessionView.query.trim() ? "No matching sessions"
    : state.sessionView.all ? "No approved sessions" : "No registered sessions";
  if (releaseView && (readOnly() ||
      sessionFor(releaseView.session.id)?.member_id !== releaseView.session.member_id)) {
    releaseDialog.close();
  }
  const rows = sessionButtons.flatMap((button, index) => {
    const session = view.sessions[index];
    const reason = session.wake_delivery?.reason;
    const name = namesBySession.get(session.id);
    const remove = node("button", "Remove", "remove-session");
    remove.type = "button";
    remove.setAttribute("aria-haspopup", "dialog");
    remove.setAttribute("aria-label", "Remove " + name.label);
    remove.addEventListener("click", () => lifecycle.confirmRemoval(session, name.label));
    if (!releaseOption.checked || readOnly() || !["turn_uncertain", "handling_pending"].includes(reason)) {
      return [button, remove];
    }
    const review = node("button", "Review blocked mentions", "review-wake");
    review.setAttribute("aria-haspopup", "dialog");
    review.addEventListener("click", () => reviewWake(session));
    return [button, review, remove];
  });
  get("sessions").replaceChildren(...(rows.length ? rows : [node("p", empty, "empty")]));
  sessionScroller.scrollTop = sessionScrollTop;
  if (focusedVisible) {
    sessionButtons.find((button) => button.dataset.session === state.focused)
      ?.scrollIntoView({block: "nearest"});
  }
  const roomRows = [...roomButtons];
  if (!state.workspace.directory_available && sessions.some((session) => session.state === "ready")) {
    const status = node("p", "Room directory unavailable", "empty");
    status.setAttribute("role", "status");
    roomRows.unshift(status);
  }
  if (!roomRows.length) {
    roomRows.push(node("p", personalServerDown ? personalServerText("rooms")
      : state.workspace.directory_available ? "No team rooms" : "No rooms available", "empty"));
  }
  get("rooms").replaceChildren(...roomRows);
  renderWorkspaceSelection();
  lifecycle.workspace(state.workspace.retired_sessions ?? [], !personalServerDown);
  const focus = sessionButtons.find((button) => button.dataset.session === oldSession) ||
    roomButtons.find((button) => button.dataset.room === oldRoom);
  focus?.focus({preventScroll:true});
  const moved = roomButtons.filter((button) => {
    const before = positions.get(button.dataset.room);
    if (before === undefined) return false;
    const delta = before - button.getBoundingClientRect().top;
    if (Math.abs(delta) < 1) return false;
    button.animate([{transform:"translateY(" + delta + "px)"}, {transform:"translateY(0)"}],
      {duration:320, easing:"cubic-bezier(.22,.74,.21,1)"});
    return true;
  });
  if (moved.length) {
    const until = performance.now() + 335;
    const paint = (now) => {
      drawWires();
      if (now < until) requestAnimationFrame(paint);
    };
    requestAnimationFrame(paint);
  } else drawWires();
  renderNewCount();
  openList();
}

function drawWires() {
  const layer = get("links");
  layer.replaceChildren();
  if (state.page !== "workspace") return;
  const from = new Map(Array.from(get("sessions").querySelectorAll("button"), (button) =>
    [button.dataset.session, button.getBoundingClientRect()]));
  const to = new Map(Array.from(get("rooms").querySelectorAll("button"), (button) =>
    [button.dataset.room, button.getBoundingClientRect()]));
  const origin = stage.getBoundingClientRect();
  const [sessions, rooms] = ["session-scroll", "room-scroll"].map((id) => {
    const panel = get(id);
    const top = panel.getBoundingClientRect().top + panel.clientTop;
    return {top, bottom: top + panel.clientHeight};
  });
  for (const room of state.workspace.rooms) {
    const end = to.get(room.id);
    if (!end) continue;
    const endY = end.top + end.height / 2;
    if (endY < rooms.top || endY >= rooms.bottom) continue;
    for (const membership of room.memberships) {
      if ((state.focused && membership.session !== state.focused) ||
          (state.selectedRoom && room.id !== state.selectedRoom)) continue;
      const start = from.get(membership.session);
      if (!start) continue;
      const startY = start.top + start.height / 2;
      if (startY < sessions.top || startY >= sessions.bottom) continue;
      const x1 = start.right - origin.left;
      const x2 = end.left - origin.left;
      const y1 = startY - origin.top;
      const y2 = endY - origin.top;
      const bend = Math.max(6, (x2 - x1) * .46);
      const path = svg("path");
      path.dataset.focused = String(Boolean(state.focused || state.selectedRoom));
      path.dataset.active = String(membership.active_task === true);
      path.setAttribute("d", "M " + x1 + " " + y1 + " C " + (x1 + bend) + " " + y1 +
        " " + (x2 - bend) + " " + y2 + " " + x2 + " " + y2);
      layer.append(path);
    }
  }
}

function show(page) {
  // The New marks go when the person leaves the page; coming back opens the list again.
  if (page !== "workspace") markedNew.clear();
  else if (state.page !== "workspace") listOpening = true;
  if (page !== "workspace") {
    roomShare.reset();
    hiddenRooms.reset();
  }
  if (page !== "room") {
    leaveRoomChat();
    state.chat = null;
    state.reader = null;
    state.room = null;
    boardPanel.setRoom(null, [], null);
    members.reset();
    renderChat();
    clearRoomHeader();
  }
  if (page !== "team") {
    state.teamNumber++;
    state.teamPending = false;
    clearTeam();
  }
  if (page !== "dms") dms.reset();
  state.page = page;
  stage.dataset.page = page;
  get("workspace-nav").setAttribute("aria-pressed", String(page !== "team" && page !== "dms"));
  get("team-nav").setAttribute("aria-pressed", String(page === "team"));
  get("dm-nav").setAttribute("aria-pressed", String(page === "dms"));
  get("detail").inert = page !== "room";
  get("sessions-title").closest("section").inert = page !== "workspace" && page !== "dms";
  get("room-scroll").inert = page === "team";
  get("rooms-title").hidden = page === "room";
  get("back").hidden = page !== "room";
  get("team-panel").hidden = page !== "team";
  get("dm-panel").hidden = page !== "dms";
  renderWorkspace();
  if (page !== "room") {
    closeRoomSettingsMenu();
    closeRoomSettingsDrawer();
    tasks.reset();
    focused.reset();
  }
  if (page === "team") refreshTeam();
  if (page === "dms") dms.enter();
  if (page === "workspace") setTimeout(drawWires, 450);
}

// A room that was left can be one this account no longer sees: its name and ID go at once.
function clearRoomHeader() {
  for (const id of ["compact-room", "room-heading", "room-preview"]) get(id).replaceChildren();
  get("room-id").value = "";
  get("detail").setAttribute("aria-label", "Room details");
}

function renderRoomHeader() {
  const room = activeRoom();
  if (!room) return;
  const isPrivate = room.visibility === "private";
  const displayName = isPrivate ? room.name + " 🔒" : room.name;
  get("compact-room").replaceChildren(node("span", displayName), ...(isHidden(room) ? [hiddenLabel(node)] : []));
  get("room-id").value = room.id;
  get("detail").setAttribute("aria-label", room.name);
  const chooser = get("task-actor");
  const actors = readyMemberships(room).filter(acknowledged).map(({session}) => sessionFor(session));
  chooser.disabled = actors.length === 0;
  renderSessionChoices(chooser, actors, state.actor, "No acknowledged session");
  const joined = readyMemberships(room).map(({session}) => sessionFor(session));
  const focusChooser = get("focus-actor");
  focusChooser.disabled = joined.length === 0;
  renderSessionChoices(focusChooser, joined, state.focusActor, "No available session");
  const membership = room.memberships.find((item) => item.session === state.reader);
  get("room-heading").textContent = displayName;
  if (isHidden(room)) get("room-heading").append(hiddenLabel(node));
  get("room-heading").hidden = Boolean(membership) && supports("board");
  // Keyed to current authority: the leader, or an acting deputy while the leader is away.
  get("archive-room").hidden = !roomAuthority(room);
  renderLeadershipHeader(get("room-leadership"), room, (id) =>
    state.workspace.sessions.find((item) => item.member_id === id)?.label ?? null);
  const boardSessions = readyMemberships(room).map((entry) => ({
    ...sessionFor(entry.session),
    current: entry.current,
    acknowledged: entry.acknowledged,
    membership_id: entry.membership_id,
  }));
  const preferredBoardSession = roomAuthority(room)?.session ?? roomLeader(room)?.session ?? state.reader;
  if (supports("board")) boardPanel.setRoom(room.id, boardSessions, preferredBoardSession);
  const history = room.history_policy === "retained"
    ? "Retained messages can be read after joining and acknowledging the board."
    : "Room history starts when you join.";
  get("room-preview").textContent = membership ? "" : !supports("board") ? "Register a session through TeamUp MCP to read this room." : (
    isHidden(room)
      ? "Your account can see this hidden room. Copy the room ID to join through your agent. " +
        "If your agent was removed from this room, it needs an invitation. " + history
      : isPrivate
      ? "Invitation required. " + history
      : "Copy the room ID to join through your agent. " + history
  );
  if (!membership && isPrivate && !readOnly()) {
    void loadPrivateInvitationForRoom(room.id);
  } else {
    hidePrivateAcceptPanel();
  }
  renderRoomView();
}

let privateAcceptRequest = 0;
let pendingPrivateAccept = null;

function hidePrivateAcceptPanel() {
  privateAcceptRequest += 1;
  pendingPrivateAccept = null;
  const panel = get("private-accept-panel");
  if (panel) panel.hidden = true;
  const status = get("private-accept-status");
  if (status) status.textContent = "";
}

async function loadPrivateInvitationForRoom(roomId) {
  const panel = get("private-accept-panel");
  const summary = get("private-accept-summary");
  const btn = get("private-accept-btn");
  if (!panel || !summary || !btn) return;
  const req = ++privateAcceptRequest;
  const readySessions = state.workspace.sessions.filter((s) => s.state === "ready" && s.member_id);
  for (const session of readySessions) {
    try {
      const res = await read("/api/my-invitations", {session: session.id});
      if (req !== privateAcceptRequest || state.room !== roomId) return;
      const match = (res.invitations || []).find(
        (inv) => inv.room_id === roomId && inv.status === "pending",
      );
      if (match) {
        pendingPrivateAccept = {roomId, sessionId: session.id, memberId: session.member_id, invitationId: match.invitation_id};
        summary.textContent = "Pending invitation for " + session.label +
          " (expires " + new Date(match.expires_at).toLocaleString() + ").";
        btn.disabled = false;
        panel.hidden = false;
        return;
      }
    } catch {}
  }
  if (req === privateAcceptRequest) hidePrivateAcceptPanel();
}

get("private-accept-btn")?.addEventListener("click", async () => {
  const current = pendingPrivateAccept;
  const btn = get("private-accept-btn");
  const status = get("private-accept-status");
  if (!current || btn.disabled) return;
  btn.disabled = true;
  status.textContent = "Accepting invitation…";
  try {
    const res = await read(
      "/api/room-invitations/accept",
      privateAcceptParams(current, state.workspace),
      {body: {invitation_id: current.invitationId}},
    );
    if (res.state === "ready") {
      hidePrivateAcceptPanel();
      await refresh();
    } else if (res.state === "forbidden") {
      status.textContent = "This invitation is no longer valid (expired or revoked).";
    } else {
      status.textContent = "TeamUp could not accept the invitation.";
    }
  } catch {
    status.textContent = "TeamUp could not confirm invitation acceptance.";
  } finally {
    btn.disabled = false;
  }
});

function openRoom(id, preferred = state.focused) {
  if (state.room === id && state.page === "room") return;
  const room = state.workspace.rooms.find((item) => item.id === id);
  if (!room) return;
  tasks.reset();
  closeRoomSettingsMenu();
  closeRoomSettingsDrawer();
  leaveRoomChat();
  state.room = id;
  // Opening a room starts its reads afresh, so its first denial is never a repeat.
  roomDenials.clear();
  // A deputy appointment result belongs to the room it was made in.
  get("leadership-action-status").textContent = "";
  state.reader = null;
  state.actor = null;
  selectRoomSubjects(room, preferred);
  state.chat = null;
  members.reset();
  show("room");
  renderRoomHeader();
  const key = warmRooms() && !readOnly() ? currentViewKey() : null;
  const expanded = roomViews.take(key);
  if (expanded) {
    expandedChat = true;
    state.chat = expanded.chat;
  }
  const cached = roomViews.preview(key);
  applyRoomPreview(cached, {paint: false});
  renderChat({reset: !expanded, anchor: expanded?.anchor});
  refreshRoomView();
  get("back").focus({preventScroll:true});
  refreshRoomRoster();
  void refreshRoomPreviews();
}

const messagesForState = {
  board_ack_required: "This session must read and acknowledge the room board before its chat is available.",
  not_registered: "This session needs to register before it can read chat.",
  not_found: "This room is unavailable to the selected session.",
  membership_changed: "Room membership changed. Refreshing history…",
  unauthorized: "The selected session no longer has access.",
  unavailable: "Chat is temporarily unavailable.",
};

function renderHistoryBoundary() {
  const chat = state.chat;
  const policy = members.historyPolicy() || chat?.history_policy;
  const boundary = policy === "retained" ? "Includes retained messages from before joining."
    : policy === "since_joining" ? "History starts when this member joined the room."
    : "Room history follows this member’s access and the room’s history policy.";
  get("history-boundary").textContent = chat?.state === "ready"
    ? boundary + (chat.history_truncated ? " Some earlier messages have expired." : "") : "";
}

function renderChatStatus() {
  const chat = state.chat;
  if (chat?.state !== "ready") setChatRefreshDelayed(false);
  get("chat-status").textContent = !chat ? "Reading room messages…"
    : messagesForState[chat.state] || (chat.messages?.length ? "" : "No messages in this session’s history.");
}

function setChatRefreshDelayed(delayed) {
  if (state.chatRefreshDelayed === delayed) return;
  state.chatRefreshDelayed = delayed;
  const status = get("chat-refresh-status");
  status.firstElementChild.textContent = delayed ? status.dataset.message : "";
}

function renderOlderControl() {
  const button = get("older");
  const pending = olderTranscript.pending;
  button.hidden = !state.chat?.older && !pending;
  button.setAttribute("aria-disabled", String(pending));
  get("older-progress").hidden = !pending || historyReadDirection !== "older";
  const newer = get("newer");
  newer.hidden = !state.chat?.newer || readOnly();
  newer.setAttribute("aria-disabled", String(pending));
}

function cancelOlderRead() {
  olderTranscript.cancel();
  historyReadDirection = null;
  olderRetry = false;
  get("older-error").textContent = "";
  renderOlderControl();
}

function renderChat(options = {}) {
  const page = get("chat-scroll");
  let anchor = options.anchor ?? (olderTranscript.pending ? currentChatAnchor() : null);
  const prior = page.scrollTop;
  const priorHeight = page.scrollHeight;
  const nearEnd = priorHeight - prior - page.clientHeight < 30;
  const otherBytes = warmRooms() ? roomViewBytes(members.current()) + roomViewBytes(pendingRecentChat) : 0;
  const chatBudget = Math.max(0, roomViews.budget - otherBytes);
  if (warmRooms() && roomViewBytes(state.chat) > chatBudget) {
    const visible = Array.from(get("messages").children)
      .filter((row) => row.offsetTop < prior + page.clientHeight && row.offsetTop + row.offsetHeight > prior)
      .map((row) => row.dataset.message);
    if (!nearEnd) anchor ??= currentChatAnchor();
    state.chat = trimTranscript(state.chat, visible, chatBudget);
    if (state.chat.newer && pendingRecentChat) {
      pendingRecentChat = null;
      recentNeedsRead = false;
    }
  }
  const chat = state.chat;
  renderOlderControl();
  renderChatStatus();
  renderHistoryBoundary();
  members.chatChanged();
  const list = get("messages");
  const focused = document.activeElement?.closest(".mention-overflow")?.dataset.id;
  const disclosureStates = new Map(Array.from(list.querySelectorAll(".mention-disclosure"), (wrapper) => {
    const details = wrapper.firstElementChild;
    return [details.dataset.id, {
      expanded: details.open,
      dismissHover: wrapper.matches("[data-dismiss-hover]:hover"),
      dismissFocus: wrapper.matches("[data-dismiss-focus]:focus-within"),
    }];
  }));
  const rows = (chat?.messages || []).map((message) => messageRow(node, message, disclosureStates.get(message.id)));
  list.replaceChildren(...rows);
  if (focused) {
    const details = Array.from(list.querySelectorAll(".mention-overflow")).find((item) => item.dataset.id === focused);
    details?.querySelector("summary").focus({preventScroll: true});
  }
  if (anchor) page.scrollTop = transcriptAnchorTop(list.children, anchor) ?? prior;
  else if (options.prepend) page.scrollTop = prior + (page.scrollHeight - priorHeight);
  else if (options.reset || nearEnd) page.scrollTop = page.scrollHeight;
  else page.scrollTop = prior;
  // A preview can render after a scroll to the top but before its scroll event.
  // Preserve the previous position until that event observes the transition.
  const queuedTop = !options.reset && !options.prepend && !anchor &&
    prior <= 8 && prior < topScroll && page.scrollTop === prior;
  if (!queuedTop) topScroll = page.scrollTop;
  if (warmRooms()) roomViews.trim(currentViewKey(), roomViewBytes(chat) + otherBytes);
}

async function loadRoomHistory({newer = false} = {}) {
  const cursor = state.chat?.[newer ? "newer" : "older"];
  if (!cursor || state.roomView !== "chats") return;
  if (!warmRooms()) return refreshRoom(cursor);
  const pending = olderTranscript.start(cursor, () => state.chat, {saved: readOnly(), newer});
  if (!pending) return;
  historyReadDirection = newer ? "newer" : "older";
  const scroller = get("chat-scroll");
  const anchor = currentChatAnchor();
  olderRetry = false;
  get("older-error").textContent = "";
  renderOlderControl();
  if (anchor) scroller.scrollTop = transcriptAnchorTop(get("messages").children, anchor) ?? scroller.scrollTop;
  topScroll = scroller.scrollTop;
  const result = await pending;
  if (!result) {
    if (!olderTranscript.pending) renderOlderControl();
    return;
  }
  const current = currentChatAnchor();
  if (result.retry) {
    olderRetry = true;
    renderOlderControl();
    const label = newer ? "Newer messages" : "Older messages";
    get("older-error").textContent = label + " are temporarily unavailable. Use " + label + " to retry.";
    if (current) scroller.scrollTop = transcriptAnchorTop(get("messages").children, current) ?? scroller.scrollTop;
    topScroll = scroller.scrollTop;
    if (result.refresh && !readOnly()) {
      recentNeedsRead = true;
      void refreshRoomView();
    }
    return;
  }
  if (result.reset) {
    const key = currentViewKey();
    if (key) invalidatePreview(key);
    clearDeniedRoom("/api/room", result.page.state, true);
    void refresh();
    return;
  }
  expandedChat ||= result.page.messages.length > (state.chat?.messages.length ?? 0);
  state.chat = result.page;
  renderChat({anchor: current, prepend: true});
}

const roomPaneRoutes = new Set(["/api/room", "/api/room-members", "/api/room-board"]);
const lostRoomStates = new Set([
  "not_found", "unauthorized", "forbidden", "not_registered", "membership_changed",
  "member_identity_changed", "member_retired", "room_archived",
]);

function roomReadScope(path, params) {
  if (!state.room || params?.room !== state.room) return null;
  const room = activeRoom();
  if (!room) return null;
  if (path === "/api/tasks") return taskReadScope(room);
  if (!roomPaneRoutes.has(path) || params.session !== state.reader) return null;
  const membership = room.memberships.find((item) => item.session === params.session);
  return JSON.stringify([state.room, params.session, sessionFor(params.session)?.member_id,
    membership?.membership_id, membership?.current, membership?.acknowledged]);
}

function clearDeniedRoom(path, stateCode, changedAuthority) {
  authorityEpoch++;
  deniedRoomReads++;
  if (path === "/api/tasks") {
    if (changedAuthority) tasks.reset();
    return;
  }
  if (warmRooms()) cancelOlderRead();
  if (path !== "/api/room" || changedAuthority) {
    state.requestNumber++;
    state.roomRead = null;
    state.chat = {state: stateCode, messages: []};
    renderChat();
  }
  tasks.reset();
  if (stateCode === "board_ack_required") {
    if (warmRooms()) members.reset();
    return;
  }
  if (path !== "/api/room-members" || changedAuthority) members.reset();
  if (path !== "/api/room-board") boardPanel.setRoom(null, [], null);
  focused.reset();
}

async function refreshRoom(before, {revalidate = false} = {}) {
  if (state.page !== "room" || !state.reader) return;
  const request = ++state.requestNumber;
  const session = state.reader;
  const room = state.room;
  const previous = state.chat;
  const valid = () => request === state.requestNumber && room === state.room &&
    session === state.reader && state.page === "room";
  function unavailable() {
    if (state.chat?.state === "ready") {
      setChatRefreshDelayed(true);
    } else {
      state.chat = {state: "unavailable", messages: []};
      renderChat();
    }
    return false;
  }
  state.roomRead = {request};
  try {
    const loadTranscript = readOnly() && !revalidate ? readSavedTranscript : readTranscript;
    const {page, reset} = await loadTranscript(previous, before, async (cursor) => {
      const result = await readScopedHistory(cursor, {forceLive: revalidate});
      if (!valid()) throw new Error("Room read superseded");
      return result;
    });
    if (!valid()) return false;
    if (page.state === "unavailable") return unavailable();
    if (page.state === "ready" && !before && !page.cached && (!readOnly() || revalidate)) {
      setChatRefreshDelayed(false);
    }
    const current = state.chat;
    const key = warmRooms() ? currentViewKey() : null;
    if (key && page.state !== "ready") invalidatePreview(key);
    if (key && page.state === "ready" && deniedPreviews.delete(key)) renderRoomHeader();
    const loaded = key && current !== previous && page.state === "ready"
      ? mergeRecentTranscript(current, page) ?? current : page;
    const recent = key && loaded.state === "ready" && sameBoard(loaded.board, pendingRecentChat?.board)
      ? pendingRecentChat : null;
    const {page: next, pending, advanced} = readOnly()
      ? {page: loaded, pending: recent, advanced: false}
      : reconcileRecentTranscript(loaded, recent, previous);
    pendingRecentChat = pending;
    recentNeedsRead = Boolean(pending);
    state.chat = next;
    if (JSON.stringify(current) !== JSON.stringify(next)) {
      renderChat({prepend: Boolean(before) && !reset, reset});
    } else {
      renderChatStatus();
    }
    if (advanced && !state.chat.newer) {
      setTimeout(() => {
        if (valid() && state.roomView === "chats" && !readOnly() && recentNeedsRead &&
            !state.roomRead && !state.chat?.newer) {
          void refreshRoomView();
        }
      }, transcriptCatchUpDelay);
    }
    return !page.cached;
  } catch (error) {
    if (!valid()) return false;
    if (error.message === "connection" || error.message === "authority_changed") return unavailable();
    const key = warmRooms() ? currentViewKey() : null;
    if (key) {
      invalidatePreview(key);
      clearDeniedRoom("/api/room", "unauthorized", true);
    } else {
      state.chat = {state: "unauthorized", messages: []};
      renderChat();
    }
    return false;
  } finally {
    if (state.roomRead?.request === request) state.roomRead = null;
  }
}

async function refreshTeam() {
  const preferred = sessionFor(state.focused);
  const current = sessionFor(state.teamReader);
  const actor = current?.state === "ready" ? current : preferred?.state === "ready" ? preferred
    : state.workspace.sessions.find((item) => item.state === "ready");
  const changed = actor?.id !== state.teamReader || actor?.member_id !== state.teamMember;
  if (!changed && state.teamPending) return;
  const request = ++state.teamNumber;
  if (changed) clearTeam();
  state.teamReader = actor?.id;
  state.teamMember = actor?.member_id;
  state.teamPending = Boolean(actor);
  if (!actor) {
    clearTeam();
    get("team-status").textContent = "An approved, registered session can view the team.";
    return;
  }
  if (!teamRendered()) get("team-status").textContent = "Reading team members…";
  try {
    const started = performance.now();
    const result = await read("/api/team", {session: actor.id});
    if (request !== state.teamNumber || state.page !== "team") return;
    get("team-status").textContent = result.state === "ready"
      ? ""
      : "Team is unavailable for this session.";
    renderTeam(result, started);
  } catch {
    if (request === state.teamNumber) {
      clearTeam();
      get("team-status").textContent = "Team is temporarily unavailable.";
    }
  } finally {
    if (request === state.teamNumber) state.teamPending = false;
  }
}

function setConnection(message, live) {
  get("connection").textContent = message;
  get("connection").dataset.live = String(live);
}

// A lost connection is not another account: what was typed for a hidden room stays, disabled.
const connectionLost = (snapshot) => !snapshot || (snapshot.authority === undefined &&
  snapshotAuthority(snapshot) !== "authorized");

function changeAuthority({keepEntries = false} = {}) {
  releaseDialog.close();
  roomShare.reset();
  if (!keepEntries) hiddenRooms.reset();
  creationRetention.close();
  roomDenials.clear();
  authorityEpoch++;
  dms.reset();
}

function clearCachedViews({keepEntries = false} = {}) {
  changeAuthority({keepEntries});
  visibleTo.reset();
  hideRoom.reset();
  clearRoomViews();
  state.requestNumber++;
  state.roomRead = null;
  state.chat = null;
  state.teamNumber++;
  clearTeam();
  get("retired-history").close();
  get("room-archive-dialog").close();
  boardPanel.setRoom(null, [], null);
  members.reset();
  tasks.reset();
  focused.reset();
  renderChat();
}

function showConnection(snapshot, {clear = true} = {}) {
  clearTimeout(offlineExpiry);
  clearTimeout(noGrantExpiry);
  const disconnected = managedConnection?.state === "disconnected";
  const phase = disconnected ? "connecting" : snapshot?.connection ?? null;
  const authority = snapshot ? snapshotAuthority(snapshot) : "denied";
  const wasReadOnly = readOnly();
  if (currentAuthority !== null && currentAuthority !== authority) {
    changeAuthority({keepEntries: authority === "authorized" || connectionLost(snapshot)});
    visibleTo.reset();
    hideRoom.reset();
  }
  currentAuthority = snapshot ? authority : null;
  if (authority === "authorized" && (phase === "live" || lastAuthorizedAt === null)) {
    lastAuthorizedAt = Date.now();
  } else if (authority !== "authorized") {
    lastAuthorizedAt = null;
  }
  if (desktopPhase !== phase) {
    connectionRevision++;
  }
  desktopPhase = phase;
  renderOlderControl();
  document.documentElement.dataset.connection = phase ?? "";
  const hint = get("cached-view-status");
  get("cached-view").hidden = !readOnly() || choosingSignIn;
  get("offline-sign-in").hidden = !readOnly() || disconnected || snapshot?.reauthenticate !== true;
  get("connection").dataset.phase = disconnected ? "disconnected" : phase ?? "";
  if (phase) {
    setConnection(disconnected ? "Disconnected" :
      {connecting: "Connecting", updating: "Updating", live: "Live"}[phase], phase === "live");
  }
  if (readOnly()) {
    closeSessionMenu();
    showAdminEntry();
    const updated = snapshot?.last_synced_at;
    hint.textContent = updated
      ? "Read-only · Last synced " + new Date(updated * 1000).toLocaleString()
      : disconnected ? "Read-only · Disconnected" : "Waiting for the server…";
    const expires = snapshot?.offline_expires_at;
    if (expires) {
      offlineExpiry = setTimeout(() => {
        currentAuthority = "denied";
        clearCachedViews();
        state.workspace = {sessions: [], rooms: []};
        show("workspace");
        hint.textContent = "Saved access expired. Waiting for the server…";
        void refresh();
      }, Math.max(0, expires * 1000 - Date.now()));
    } else if (authority === "authorized") {
      const deadline = (lastAuthorizedAt ?? Date.now()) + noGrantMaxViewAgeMs;
      noGrantExpiry = setTimeout(() => {
        currentAuthority = "reauth_required";
        clearCachedViews();
        state.workspace = {sessions: [], rooms: []};
        show("workspace");
        hint.textContent = "Session verification expired. Waiting for the server…";
        void refresh();
      }, Math.max(0, deadline - Date.now()));
    }
  }
  if (clear) {
    if (authority !== "authorized") {
      clearCachedViews({keepEntries: connectionLost(snapshot)});
    } else if (readOnly() && !wasReadOnly) {
      members.markStale({preservePresence: warmRooms()});
      state.teamNumber++;
      state.teamPending = false;
      clearTeam();
      // A read-only or offline transition ends the private read scope.
      if (state.page === "dms") show("workspace");
    }
  }
  renderCapabilities();
}

let versionsTimer;
let browserServerUnavailable = false;
let browserWorkspaceAvailable = false;
let lastClientVersion = null;
let lastServerVersion = null;
// True once a /api/versions answer has set the Server version text in this sign-in.
let serverVersionAnswered = false;

function forgetServerVersion() {
  lastServerVersion = null;
  serverVersionAnswered = false;
  // Clear the rendered text too, so the previous build is never visible before the next answer.
  get("server-version").textContent = "";
}

// Without its personal Server the Workspace is out of reach, not empty (#574).
let personalServerDown = "";  // "starting" or "unavailable"
const personalServerText = what => personalServerDown === "starting" ? "Your " + what + " appear when the Server has started."
  : "Your " + what + " cannot be shown while the Server is unavailable.";
function showPersonalServer() {
  if (destination.personalProblem === personalServerDown) return;
  personalServerDown = destination.personalProblem;
  if (stage.hidden || !state.workspace) return;
  renderWorkspace();
  if (browserWorkspaceAvailable) updateBrowserConnection();
}

function updateBrowserConnection() {
  const live = !personalServerDown && state.workspace.sessions.some((session) => session.state === "ready");
  setConnection(personalServerDown === "starting" ? "Server starting…" : personalServerDown ? "Server unavailable" : live ? "Live" : browserServerUnavailable ? "Reconnecting…" : "Client ready", live);
}

async function refreshVersions() {
  clearTimeout(versionsTimer);
  try {
    const result = await read("/api/versions");
    if (stage.hidden) return;
    if (!desktop) {
      browserServerUnavailable = result.server_state === "unavailable" || result.server_state === "cached";
      if (browserWorkspaceAvailable) updateBrowserConnection();
    }
    if (typeof result.client_version === "string" && result.client_version) {
      lastClientVersion = result.client_version;
    }
    get("client-version").textContent = lastClientVersion ?? "Unknown";
    serverVersionAnswered = true;

    if (result.server_state === "ready" && typeof result.server_version === "string" && result.server_version) {
      lastServerVersion = result.server_version;
      get("server-version").textContent = lastServerVersion;
    } else if (result.server_state === "unknown") {
      lastServerVersion = null;
      get("server-version").textContent = "Unknown";
    } else if (result.server_state === "cached" && typeof result.server_version === "string" && result.server_version) {
      lastServerVersion = result.server_version;
      get("server-version").textContent = lastServerVersion;
    } else {
      // The Client answered without a version: it already applied the server-profile and
      // generation scope, so never mask that answer with a value from another scope.
      lastServerVersion = null;
      get("server-version").textContent = result.server_state === "unavailable" ? "Unavailable" : "Unknown";
    }
  } catch (error) {
    if (lastClientVersion === null) get("client-version").textContent = "Unknown";
    // A failed read keeps whatever the last answer showed (a version, Unknown or Unavailable).
    if (!serverVersionAnswered) get("server-version").textContent = "Unavailable";
    if (error.message === "access") return;
  }
  if (!stage.hidden) versionsTimer = setTimeout(refreshVersions, refreshInterval);
}

function applyWorkspace(snapshot, {revalidate = false, background = false} = {}) {
  const previousWorkspace = state.workspace;
  state.workspace ??= {sessions: [], rooms: []};
  let taskRead;
  if (snapshotAuthority(snapshot) !== "authorized") {
    clearCachedViews({keepEntries: connectionLost(snapshot)});
    state.workspace = {sessions: [], rooms: [], bindings_pending: connectionLost(snapshot)};
    if (state.page === "room") show("workspace");
    else renderWorkspace();
    return;
  }
  if (state.page === "room" && sameWorkspaceHistory(previousWorkspace, snapshot) &&
      isStaleFallbackBoard(state.workspace, snapshot, state.room, state.reader)) {
    const previousJoin = activeRoom()?.memberships.find((item) => item.session === state.reader);
    if (previousJoin) {
      snapshot = {
        ...snapshot,
        rooms: snapshot.rooms.map((room) => room.id !== state.room ? room : {
          ...room,
          memberships: room.memberships.map((join) => join.session !== state.reader ? join : {
            ...join,
            current: previousJoin.current,
            acknowledged: previousJoin.acknowledged,
          }),
        }),
      };
    }
  }
  const changed = JSON.stringify(snapshot) !== JSON.stringify(state.workspace);
  const oldReader = state.reader;
  const oldMember = sessionFor(oldReader)?.member_id;
  const previousRoom = activeRoom();
  const oldBoard = previousRoom?.memberships.find((item) => item.session === oldReader);
  const previousTaskScope = taskReadScope(previousRoom);
  const usedWarmRooms = warmRooms();
  if (workspaceHistoryChanged(previousWorkspace, snapshot)) {
    clearCachedViews({keepEntries: hiddenRooms.outlasts(previousWorkspace, snapshot)});
  }
  state.workspace = snapshot;
  renderCapabilities();
  if (warmRooms()) reconcileRoomViews();
  else if (usedWarmRooms) clearRoomViews();
  leadership.observe(snapshot);
  creationRetention.observe();
  if (!sessionFor(state.focused)) state.focused = null;
  if (state.page === "dms") {
    if (readOnly() || !dmAvailable(state.workspace)) show("workspace");
    else dms.revalidate();
  }
  const active = activeRoom();
  if (!snapshot.connection) {
    browserWorkspaceAvailable = true;
    updateBrowserConnection();
  }
  if (state.page === "room" && !active) {
    show("workspace");
  } else if (state.page === "room") {
    const oldActor = state.actor;
    selectRoomSubjects(active);
    const board = active.memberships.find((item) => item.session === state.reader);
    const scopeChanged = state.reader !== oldReader || sessionFor(state.reader)?.member_id !== oldMember ||
      board?.membership_id !== oldBoard?.membership_id;
    if (scopeChanged || !sameBoard(board, oldBoard)) {
      changeAuthority();
      state.requestNumber++;
      state.chat = null;
      state.roomRead = null;
      setChatRefreshDelayed(false);
      expandedChat = false;
      recentNeedsRead = false;
      pendingRecentChat = null;
      activePreviewChat = false;
      activePreviewRoster = false;
      savedChatRequest = null;
      cancelOlderRead();
      tasks.reset();
      members.reset({preserveNames: !scopeChanged && !warmRooms()});
      if (warmRooms() && !readOnly()) applyRoomPreview(roomViews.preview(currentViewKey()), {paint: false});
      renderChat({reset: true});
    } else if (previousTaskScope !== taskReadScope(active)) {
      tasks.reset();
    } else if (state.actor !== oldActor) {
      taskRead = tasks.changeActor({revalidate});
    }
  }
  if (changed) {
    renderWorkspace();
    if (state.page === "room") renderRoomHeader();
  }
  if (state.page === "team" && !readOnly()) refreshTeam();
  if (state.page === "room") {
    if (!readOnly()) {
      refreshRoomRoster();
      boardPanel.refresh();
      if (activeSettingsPane === "visibility" && isHidden(active)) {
        // Somebody hid this room, so it has a list instead of the public/private switch.
        renderRoomView();
        hideRoom.reset();
        visibleTo.announce(active.id, "This room is now hidden. Only these accounts can find it.");
        openRoomSettingsDrawer("visible-to");
      } else if (activeSettingsPane === "visible-to" && !isHidden(active)) {
        // Somebody opened this room again, so it has the switch instead of a list.
        renderRoomView();
        visibleTo.reset();
        hideRoom.announce(active.id, "This room is no longer hidden. Everyone on this Server can find it by name.");
        openRoomSettingsDrawer("visibility");
        get("room-settings-close").focus();
      } else if (activeSettingsPane === "pool" || activeSettingsPane === "invite" || activeSettingsPane === "visibility") {
        void focused.refresh({forceSettings: true});
      } else if (activeSettingsPane === "visible-to") {
        void visibleTo.refresh();
        void focused.refresh({forceSettings: true});
      }
    }
    return taskRead ?? refreshRoomView({revalidate, background});
  }
}

const signIn = get("sign-in");
const signInPassword = get("sign-in-password");
const rememberLogin = get("remember-login");
const wakeSettings = get("wake-settings");
const wakeOnMention = get("wake-on-mention");
const preferenceStatus = get("login-preference-status");
const rememberLoginLabel = get("remember-login-label");

const savedSignInHints = {
  locked: "Unlock your login Keychain, then close and reopen this window, or sign in here.",
  denied: "Keychain access was denied. Check access for TeamUp, then close and reopen this window, or sign in here.",
  timeout: "Keychain did not respond in time. Check macOS prompts, then close and reopen this window, or sign in here.",
  unavailable: "Saved sign-in is unavailable. Check Keychain, then close and reopen this window, or sign in here.",
  scope_changed: "The saved sign-in is from an earlier connection setup. Check the Server before signing in.",
};

async function loadRememberOption() {
  rememberLogin.checked = false;
  rememberLoginLabel.hidden = true;
  if (!desktop) return;
  try {
    const result = await read("/api/login");
    rememberLoginLabel.hidden = signIn.hidden || result.remember_available !== true;
    const status = get("sign-in-status");
    if (!signIn.hidden && !status.textContent && Object.hasOwn(savedSignInHints, result.remember_issue)) {
      status.textContent = savedSignInHints[result.remember_issue];
    }
  } catch {
    // Interactive sign-in is available while the preference check is retried.
  }
}

function showPreferenceStatus(text) {
  preferenceStatus.textContent = text;
  preferenceStatus.hidden = !text;
}

const releaseOption = get("codex-owner-release");
const releaseDialog = get("release-review");
const releaseConfirm = get("release-confirm");
const releaseStatus = get("release-status");
let releaseView = null;

async function loadReleaseOption() {
  get("release-option").hidden = true;
  releaseOption.checked = false;
  try {
    const result = await read("/api/codex-owner-release");
    if (result.state === "ready" && typeof result.enabled === "boolean" && !stage.hidden) {
      releaseOption.checked = result.enabled;
      get("release-option").hidden = false;
      renderWorkspace();
    }
  } catch {
    // Older Clients do not offer owner release.
  }
}

releaseOption.addEventListener("change", async () => {
  const enabled = releaseOption.checked;
  releaseOption.disabled = true;
  showPreferenceStatus("");
  try {
    const result = await read("/api/codex-owner-release", null, {body: {enabled}});
    if (result.state !== "ready") {
      releaseOption.checked = !enabled;
      showPreferenceStatus("TeamUp could not save the release setting.");
    } else if (typeof result.enabled === "boolean") {
      releaseOption.checked = result.enabled;
    } else {
      throw new Error("setting");
    }
  } catch {
    await loadReleaseOption();
    showPreferenceStatus(get("release-option").hidden
      ? "Could not verify the release setting. Refresh Workspace to check it."
      : "The change was not confirmed. The checkbox shows the saved setting.");
  } finally {
    releaseOption.disabled = false;
    scheduleWorkspacePoll(0);
  }
});

function releaseRow(session, mention) {
  const row = node("li");
  const room = state.workspace.rooms.find(item => item.id === mention.room_id);
  const link = node("button", (room?.name ?? "Room") + " · msg-" + mention.message_id);
  const preview = node("p");
  preview.hidden = true;
  link.setAttribute("aria-expanded", "false");
  link.addEventListener("click", async () => {
    preview.hidden = !preview.hidden;
    link.setAttribute("aria-expanded", String(!preview.hidden));
    if (preview.hidden) return;
    preview.textContent = "Reading message…";
    try {
      const page = await read("/api/room", {session: session.id, room: mention.room_id,
        before: String(BigInt(mention.message_id) + 1n)});
      const message = page.state === "ready" && !page.cached &&
        page.messages.find(item => item.id === String(mention.message_id));
      preview.textContent = message ? message.text : "Message unavailable.";
    } catch {
      preview.textContent = "Message unavailable.";
    }
  });
  row.append(link, node("span", mention.handled ? "Handled" : "Needs attention",
    mention.handled ? "muted" : "outstanding"), preview);
  return row;
}

function updateReleaseConfirm() {
  releaseConfirm.disabled = !releaseView?.token || !get("release-idle").checked ||
    (!get("release-take").hidden && !get("release-responsibility").checked);
}

function releaseBlocked(queue, review = false) {
  get("release-checks").hidden = true;
  releaseConfirm.hidden = true;
  get("release-refresh").hidden = false;
  releaseStatus.textContent = queue === "pending"
    ? "Inspect the queue in the original chat. Wait for intended work to finish or remove only an item you recognize and want to cancel. If unsure, contact support."
    : queue === "unknown" ? "Check the harness connection and wait for all work to stop before reviewing again."
    : review ? "This chat can't be released right now. Check that the harness can be reached and that no turn is running, then refresh."
    : "Release could not be confirmed. Check access and connection, then review again. Completed mentions stay handled.";
}

async function reviewWake(session) {
  if (readOnly() || sessionFor(session.id)?.member_id !== session.member_id) return;
  const view = {session};
  releaseView = view;
  get("release-chat-name").textContent = session.label;
  get("release-mentions").replaceChildren();
  get("release-checks").hidden = releaseConfirm.hidden = get("release-refresh").hidden = true;
  get("release-idle").checked = get("release-responsibility").checked = false;
  get("release-cancel").textContent = "Cancel";
  releaseStatus.textContent = "Checking the queue and mention receipts…";
  if (!releaseDialog.open) releaseDialog.showModal();
  try {
    const result = await read("/api/sessions/release-review",
      {session: session.id, expected_member: session.member_id}, {body: {}, timeout: 30000});
    if (releaseView !== view) return;
    if (result.state !== "ready" || !result.eligible) return releaseBlocked(result.queue, result.state === "blocked");
    view.token = result.token;
    get("release-mentions").replaceChildren(...result.mentions.map(item => releaseRow(session, item)));
    get("release-take").hidden = result.mentions.every(item => item.handled);
    get("release-checks").hidden = releaseConfirm.hidden = false;
    releaseStatus.textContent = "Check every copy of this chat. Stop or wait for running work before continuing.";
    updateReleaseConfirm();
  } catch {
    if (releaseView === view) releaseBlocked();
  }
}

releaseConfirm.addEventListener("click", async () => {
  const view = releaseView;
  if (!view?.token || releaseConfirm.disabled) return;
  const token = view.token;
  delete view.token;
  get("release-checks").hidden = releaseConfirm.hidden = true;
  get("release-cancel").textContent = "Close";
  releaseStatus.textContent = "Verifying completions and checking the queue…";
  try {
    const result = await read("/api/sessions/release-chat",
      {session: view.session.id, expected_member: view.session.member_id},
      {timeout: 60000, body: {token,
        no_turn_running: get("release-idle").checked, responsibility: get("release-responsibility").checked}});
    if (releaseView !== view) return;
    if (!result.released) return releaseBlocked(result.queue);
    releaseStatus.textContent = "Chat released. No input was resent. Later mentions follow your wake permissions.";
    for (const label of get("release-mentions").querySelectorAll(".outstanding")) {
      label.className = "muted";
      label.textContent = "Taken by you";
    }
  } catch {
    if (releaseView === view) releaseBlocked();
  } finally {
    scheduleWorkspacePoll(0);
  }
});
get("release-checks").addEventListener("change", updateReleaseConfirm);
get("release-refresh").addEventListener("click", () => reviewWake(releaseView.session));
get("release-cancel").addEventListener("click", () => releaseDialog.close());
releaseDialog.addEventListener("close", () => {
  releaseView = null;
  get("release-mentions").replaceChildren();
  get("release-chat-name").textContent = "";
});

async function loadWakeSettings() {
  wakeSettings.hidden = true;
  try {
    const result = await read("/api/wake-settings");
    if (result.state === "ready" && !stage.hidden) {
      wakeOnMention.checked = result.enabled;
      wakeSettings.hidden = false;
    }
  } catch {
    // The Workspace can open with an older or temporarily disconnected Client.
  }
}

wakeOnMention.addEventListener("change", async () => {
  const enabled = wakeOnMention.checked;
  wakeOnMention.disabled = true;
  showPreferenceStatus("");
  try {
    const result = await read("/api/wake-settings", null, {body: {enabled}});
    if (result.state !== "ready") throw new Error("wake_settings");
    wakeOnMention.checked = result.enabled;
  } catch {
    wakeOnMention.checked = !enabled;
    showPreferenceStatus("TeamUp could not save the wake setting.");
  } finally {
    wakeOnMention.disabled = false;
  }
});
const loginMessages = {
  wrong_credentials: "Wrong username or password.",
  rate_limited: "Too many sign-in attempts. Try again later.",
  profile_unavailable: "TeamUp could not save the Client profile. Check the profile and try again.",
  unavailable: "TeamUp could not complete sign-in. Check the Server connection and try again.",
};

const signOutMessages = {
  offline_expired: {
    title: "Offline access expired",
    message: "TeamUp signed you out after 72 hours without a successful server check. Reconnect and sign in again.",
  },
  session_revoked: {
    title: "Session revoked",
    message: "The TeamUp Server revoked your session and signed you out. Sign in again to continue.",
  },
};
let choosingSignIn = false;
let signOutReason;
// A headless-attached Console cannot sign in here; its signed-out page shows
// the two restore steps instead of the form (#675).
let restoreStepsOnly = false;

function applyRestoreMode() {
  restoreStepsOnly = true;
  get("sign-in-form").hidden = true;
  get("restore-steps").hidden = false;
}

function clearRestoreMode() {
  restoreStepsOnly = false;
  get("sign-in-form").hidden = false;
  get("restore-steps").hidden = true;
}

function displaySignIn(reason, restore) {
  if (restore === "client_login") applyRestoreMode();
  browserWorkspaceAvailable = false;
  maintenanceNotice.stop();
  closeSessionMenu();
  const opening = signIn.hidden;
  signIn.hidden = false;
  stage.hidden = true;
  get("client-nav").hidden = true;
  get("versions").hidden = !desktop;
  get("cached-view").hidden = true;
  get("back-to-workspace").hidden = !choosingSignIn;
  if (!choosingSignIn) forgetServerVersion();
  clearTimeout(versionsTimer);
  if (!choosingSignIn && managedConnection?.state !== "disconnected") {
    setConnection("Sign-in required", false);
  }
  if (opening) {
    loadRememberOption();
    get("retire-dialog").close();
    if (!restoreStepsOnly) get("sign-in-username").focus();
  }
  if (Object.hasOwn(signOutMessages, reason) && signOutReason !== reason) {
    signOutReason = reason;
    const {title, message} = signOutMessages[reason];
    get("sign-out-title").textContent = title;
    get("sign-out-message").textContent = message;
    get("sign-out-dialog").showModal();
  }
}

function displayWorkspace() {
  if (!stage.hidden || choosingSignIn) return;
  signIn.hidden = true;
  signInPassword.value = "";
  get("sign-in-status").textContent = "";
  clearRestoreMode();
  stage.hidden = false;
  get("client-nav").hidden = false;
  get("versions").hidden = false;
  loadWakeSettings();
  loadReleaseOption();
  refreshVersions();
  maintenanceNotice.start();
}

get("offline-sign-in").addEventListener("click", () => {
  choosingSignIn = true;
  displaySignIn();
});
get("back-to-workspace").addEventListener("click", () => {
  choosingSignIn = false;
  get("cached-view").hidden = !readOnly();
  displayWorkspace();
});

get("sign-in-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const submit = get("sign-in-submit");
  const status = get("sign-in-status");
  if (submit.disabled) return;
  submit.disabled = true;
  status.textContent = "Signing in…";
  const pending = read("/api/login", null, {
    body: {
      username: get("sign-in-username").value,
      password: signInPassword.value,
      ...(desktop ? {remember: rememberLogin.checked} : {}),
    },
    timeout: 35000,
  });
  signInPassword.value = "";
  try {
    const result = await pending;
    if (result.state === "ready") {
      const keychainMessage = {
        save_failed: "TeamUp could not save credentials in Keychain.",
        forget_failed: "TeamUp could not remove saved credentials from Keychain.",
      };
      showPreferenceStatus(keychainMessage[result.keychain] ?? "");
      rememberLogin.checked = false;
      choosingSignIn = false;
      // A new sign-in may target another Server profile: never carry the old build over.
      forgetServerVersion();
      signOutReason = undefined;
      clearCachedViews();
      await refresh();
    } else if (Object.hasOwn(loginMessages, result.state)) {
      const problem = result.state === "unavailable" ? signInProblem(result.failure) : "";
      if (problem) await destination.recheck();
      status.textContent = problem ? signInProblem(result.failure, destination.problemShown) : loginMessages[result.state];
    } else {
      status.textContent = loginMessages.unavailable;
    }
  } catch {
    status.textContent = loginMessages.unavailable;
  } finally {
    // The answer may have changed why the Server cannot be reached (#572).
    void destination.recheck();
    submit.disabled = false;
    if (!signIn.hidden) signInPassword.focus();
  }
});

const clientStartup = get("client-startup");
get("client-startup-retry").addEventListener("click", () => void refresh());

let workspaceRequest = 0;
let workspaceTimer;
// A failed launch is repeated quickly a few times, then slowly: what the
// profile needs, such as an SSH forward, may come up later.
const quickStartupRetries = 3;
const slowStartupInterval = 60000;
let startupRetries = quickStartupRetries;

function scheduleWorkspacePoll(delay) {
  clearTimeout(workspaceTimer);
  workspaceTimer = setTimeout(() => refresh({poll: true}), delay);
}

const adminEntry = get("admin-entry");

function showAdminEntry(url) {
  adminEntry.hidden = !url;
  if (url) adminEntry.href = url;
  else adminEntry.removeAttribute("href");
}

async function refreshAdminEntry(request) {
  let url;
  try {
    ({admin_url: url} = await read("/api/access"));
  } catch {}
  if (request === workspaceRequest) showAdminEntry(url);
}

adminEntry.addEventListener("click", async (event) => {
  if (!desktop) return;
  event.preventDefault();
  try {
    if ((await read("/api/open-admin", null, {})).state === "forbidden") showAdminEntry();
  } catch {}
});

function visiblePane() {
  return JSON.stringify([state.page, state.room, state.roomView, state.reader, state.actor, state.focusActor]);
}

// First-run connection screen (#571). Once a connection is saved the host
// starts its Client, and the next refresh shows sign-in.
const connectionSetup = startSetup({onConnected: () => refresh()});

const connectionMessages = {
  host_verification_failed: "OpenSSH could not verify the host key. Check the verified host key with your team operator.",
  authentication_failed: "OpenSSH could not sign in. Check the SSH user and available key or SSH agent.",
  ssh_unavailable: "OpenSSH could not reach the host. Check the SSH host or alias and try again.",
  server_unavailable: "SSH connected, but TeamUp Server did not respond. Check the Server port with your team operator.",
  socket_conflict: "The private TeamUp forward is already in use. Check the local Client and try again.",
  transport_unavailable: "TeamUp could not start the private SSH forward. Check the Client runtime and try again.",
};

// An error with `answered` means that the host replied, and could not start or reach the Client.
async function connectionRequest(path, body, readTimeout = 6500) {
  const response = await fetch(new URL(path, location.href), {
    method: body ? "POST" : "GET",
    headers: body ? {"Content-Type": "application/json"} : undefined,
    body: body ? JSON.stringify(body) : undefined,
    signal: AbortSignal.timeout(body ? 45000 : readTimeout),
  });
  if (response.status === 404 && !body) return {state: "unmanaged"};
  if (!response.ok) throw Object.assign(new Error("connection"), {answered: true});
  return response.json();
}

function showStartupFailure() {
  showConnection({...state.workspace, connection: "connecting"});
  get("cached-view").hidden = true;
  setConnection("Client unavailable", false);
  clientStartup.hidden = false;
}

// A profile is there now but its Client could not be started (#831).
function leaveSetup() {
  const focused = document.activeElement;
  const moveFocus = !focused || focused === document.body || get("connection-setup").contains(focused);
  managedConnection = undefined;
  connectionSetup.hide();
  showStartupFailure();
  if (moveFocus) get("client-startup-retry").focus();
}

function renderManagedConnection(snapshot) {
  managedConnection = snapshot;
  connectionUnsupported = snapshot.state === "unmanaged";
  const needsSetup = snapshot.state === "setup_required";
  const managed = ["ready", "connecting", "disconnected"].includes(snapshot.state);
  get("connection-disconnect").hidden = !managed || snapshot.intent !== "connected";
  get("connection-reconnect").hidden = !managed || snapshot.intent !== "disconnected";
  const message = connectionMessages[snapshot.error] ?? "";
  if (needsSetup) {
    clientStartup.hidden = true;
    signIn.hidden = true;
    get("cached-view").hidden = true;
    setConnection("Setup required", false);
    connectionSetup.show();
  } else {
    connectionSetup.hide();
  }
  const error = get("connection-error");
  error.textContent = needsSetup ? "" : message;
  error.hidden = !error.textContent;
  if (snapshot.state === "disconnected") {
    showConnection({...state.workspace, connection: "connecting"});
  }
}

async function changeConnection(intent) {
  if (changingConnection) return;
  changingConnection = true;
  workspaceRequest++;
  clearTimeout(workspaceTimer);
  const button = get(intent === "connected" ? "connection-reconnect" : "connection-disconnect");
  button.disabled = true;
  try {
    renderManagedConnection(await connectionRequest("/api/connection", {intent}));
  } catch {
    const error = get("connection-error");
    error.textContent = "TeamUp could not change the connection. Try again.";
    error.hidden = false;
  } finally {
    button.disabled = false;
    changingConnection = false;
    await refresh();
  }
}

get("connection-disconnect").addEventListener("click", () => changeConnection("disconnected"));
get("connection-reconnect").addEventListener("click", () => changeConnection("connected"));

async function refresh({poll = false} = {}) {
  clearTimeout(workspaceTimer);
  if (changingConnection) return;
  if (!clientStartup.hidden && document.hidden) {
    scheduleWorkspacePoll(slowStartupInterval);
    return;
  }
  // The person came back or chose Try again after the quick repeats.
  if (!poll && startupRetries === 0) startupRetries = quickStartupRetries;
  const request = ++workspaceRequest;
  let expire = false;
  try {
    if (desktop && !connectionUnsupported) {
      const inSetup = managedConnection?.state === "setup_required";
      let status = await connectionRequest("/api/connection").catch(error => error.answered ? "failed" : null);
      if (request !== workspaceRequest) return;
      if (inSetup && !status) {
        // The launcher is slow. One longer read joins the launch that is under way.
        connectionSetup.checking();
        status = await connectionRequest("/api/connection", undefined, 60000).catch(() => "failed");
        if (request !== workspaceRequest) return;
      }
      if (inSetup && status === "failed") {
        leaveSetup();
        return;
      }
      if (status && status !== "failed") renderManagedConnection(status);
      if (managedConnection?.state === "setup_required") return;
    }
    if (signOutReason) return;
    const params = poll && state.workspace?.workspace_poll_supported ? {poll: "1"} : undefined;
    const snapshot = await read("/api/workspace", params);
    if (request === workspaceRequest) {
      void destination.recheck();
      clientStartup.hidden = true;
      const finishingUpdate = readOnly() && snapshot.connection === "live";
      if (snapshot.connection === "live") choosingSignIn = false;
      showConnection(finishingUpdate ? {...snapshot, connection: "updating"} : snapshot);
      displayWorkspace();
      const visibleRead = applyWorkspace(snapshot, {revalidate: finishingUpdate, background: poll});
      if (finishingUpdate) {
        const pane = visiblePane();
        const requiresFreshRead = state.page === "room" && state.reader && state.roomView !== "focus";
        const current = await visibleRead;
        if (request !== workspaceRequest) return;
        if (visiblePane() !== pane || current === false || (requiresFreshRead && current !== true)) {
          showConnection({...snapshot, connection: "connecting"});
          return;
        }
        showConnection(snapshot, {clear: false});
        if (state.page === "room") {
          refreshRoomRoster({revalidate: true});
          boardPanel.refresh();
        } else if (state.page === "team") {
          refreshTeam();
        }
      }
      if (!readOnly()) {
        void refreshRoomPreviews();
        void refreshAdminEntry(request);
      }
    }
  } catch (error) {
    if (request !== workspaceRequest) return;
    void destination.recheck();
    browserWorkspaceAvailable = false;
    showAdminEntry();
    if (error.message === "client_startup_failed") {
      showStartupFailure();
      return;
    }
    if (error.message === "sign_in_required") {
      clientStartup.hidden = true;
      if (!error.cause && ["connecting", "disconnected"].includes(managedConnection?.state)) {
        signIn.hidden = true;
        showConnection({connection: "connecting"});
        return;
      }

      showConnection(null);
      clearCachedViews();
      state.workspace = {sessions: [], rooms: []};
      state.chat = null;
      state.room = null;
      state.focused = null;
      show("workspace");
      choosingSignIn = false;
      {
        const cause = error.cause;
        const reason = typeof cause === "object" && cause !== null ? cause.reason : cause;
        const restore = typeof cause === "object" && cause !== null ? cause.restore : undefined;
        displaySignIn(reason, restore);
      }
      return;
    }
    expire = error.message === "access";
    if (expire) maintenanceNotice.stop();
    if (desktop && !expire) {
      if (error.message === "connection" && readOnly()) return;
      const withinNoGrantWindow = currentAuthority === "authorized" && lastAuthorizedAt !== null
        && Date.now() - lastAuthorizedAt < noGrantMaxViewAgeMs;
      if (error.message === "connection" && (
        state.workspace.offline_expires_at * 1000 > Date.now() || withinNoGrantWindow
      )) {
        showConnection({...state.workspace, connection: "connecting"});
        return;
      }
      showConnection({connection: "connecting", authority: "reauth_required"});
      displayWorkspace();
    } else {
      showConnection(null);
      setConnection(expire ? "Open a fresh console link" : "Reconnecting…", false);
    }
    clearCachedViews({keepEntries: !expire && !desktop});
    // Nothing was read, so no session is known to have ended.
    state.workspace = {sessions: [], rooms: [], bindings_pending: true};
    state.chat = null;
    state.room = null;
    show("workspace");
    hiddenRooms.observe();
  } finally {
    if (!expire && !signOutReason && request === workspaceRequest) {
      if (clientStartup.hidden) startupRetries = quickStartupRetries;
      // The setup screen is not polled: each read there can start the launcher.
      if (managedConnection?.state === "setup_required") clearTimeout(workspaceTimer);
      else if (clientStartup.hidden) scheduleWorkspacePoll(readOnly() ? 1000 : refreshInterval);
      else if (startupRetries > 0) {
        startupRetries--;
        scheduleWorkspacePoll(refreshInterval);
      } else scheduleWorkspacePoll(slowStartupInterval);
    }
  }
}

let copyFeedback;
async function copyId() {
  const field = get("room-id");
  const tip = get("copy-tip");
  const control = get("copy-room").parentElement;
  window.clearTimeout(copyFeedback);
  control.dataset.feedback = "";
  tip.textContent = "Copying…";
  let copied = false;
  try {
    await navigator.clipboard.writeText(field.value);
    copied = true;
  } catch {
    field.focus({preventScroll:true});
    field.select();
    try { copied = document.execCommand("copy"); } catch {}
  }
  tip.textContent = copied ? "Copied" : "ID selected";
  get("copy-status").textContent = copied ? "Room ID copied" : "Room ID selected. Use your copy shortcut.";
  copyFeedback = setTimeout(() => {
    delete control.dataset.feedback;
    tip.textContent = "Copy room ID";
  }, 1450);
}

get("workspace-nav").addEventListener("click", () => show("workspace"));
get("team-nav").addEventListener("click", () => show("team"));
get("dm-nav").addEventListener("click", () => {
  if (!readOnly() && dmAvailable(state.workspace)) show("dms");
});
get("team-inactive-toggle").addEventListener("click", toggleInactiveTeam);
get("archive-room").addEventListener("click", markGoalReached);
get("open-room-archive").addEventListener("click", openRoomArchive);
archiveSession.addEventListener("change", () => loadArchiveRooms());
archiveRoom.addEventListener("change", () => loadArchivedRoom());
get("room-archive-more").addEventListener("click", () => loadArchiveRooms(archiveAfter));
get("room-archive-older").addEventListener("click", () => loadArchivedRoom(archiveBefore));
archiveDialog.addEventListener("close", () => {
  archiveListRequest += 1;
  archiveDetailRequest += 1;
  if (archiveRevivePanel) archiveRevivePanel.hidden = true;
  if (archiveReviveStatus) archiveReviveStatus.textContent = "";
});

function renderArchiveRevive(meta) {
  if (!archiveRevivePanel || !archiveReviveMember || !archiveReviveBtn) return;
  const ready = state.workspace.sessions.filter((s) => s.state === "ready" && s.member_id);
  const canRevive = Boolean(meta?.revivable === true && ready.length > 0 && !readOnly());
  archiveRevivePanel.hidden = !canRevive;
  if (archiveReviveStatus) archiveReviveStatus.textContent = "";
  if (!canRevive) return;
  const expText = meta.production_expires_at
    ? new Date(meta.production_expires_at).toLocaleString()
    : "within 24 hours of closure";
  if (archiveReviveInfo) {
    archiveReviveInfo.textContent = "Eligible for trusted-human revival before " + expText + ".";
  }
  archiveReviveMember.replaceChildren(...ready.map((s) => {
    const opt = node("option", s.label);
    opt.value = s.member_id;
    return opt;
  }));
  archiveReviveBtn.disabled = false;
}

archiveReviveBtn?.addEventListener("click", async () => {
  const roomId = archiveRoom.value;
  const memberId = archiveReviveMember?.value;
  if (!roomId || !memberId || archiveReviveBtn.disabled) return;
  archiveReviveBtn.disabled = true;
  if (archiveReviveStatus) archiveReviveStatus.textContent = "Reviving private room…";
  try {
    const res = await read("/api/room-revive", {room: roomId}, {body: {member_id: memberId}});
    if (res.state === "ready") {
      if (archiveReviveStatus) archiveReviveStatus.textContent = "Room revived.";
      archiveDialog.close();
      await refresh();
      if (res.successor_room_id) openRoom(res.successor_room_id);
    } else if (res.state === "forbidden") {
      if (archiveReviveStatus) archiveReviveStatus.textContent = "Only an enabled human from the frozen trusted pool can revive this room.";
    } else if (res.state === "not_found" || res.state === "conflict") {
      if (archiveReviveStatus) archiveReviveStatus.textContent = "This room can no longer be revived (expired or already revived).";
    } else {
      if (archiveReviveStatus) archiveReviveStatus.textContent = "TeamUp could not revive this room.";
    }
  } catch {
    if (archiveReviveStatus) archiveReviveStatus.textContent = "TeamUp could not confirm room revival.";
  } finally {
    archiveReviveBtn.disabled = false;
  }
});
get("back").addEventListener("click", () => show("workspace"));
function changeSessionView(update) {
  Object.assign(state.sessionView, update);
  state.focused = null;
  get("session-scroll").scrollTop = 0;
  // Clearing the session focus clears the private view immediately.
  if (state.page === "dms") dms.revalidate();
  renderWorkspace();
}

get("all-sessions").addEventListener("click", () =>
  changeSessionView({all: !state.sessionView.all}));
get("session-search").addEventListener("input", (event) =>
  changeSessionView({query: event.target.value}));
get("sessions").addEventListener("contextmenu", openSessionMenu);
get("sessions").addEventListener("keydown", (event) => {
  if (event.key === "ContextMenu" || (event.shiftKey && event.key === "F10")) openSessionMenu(event);
});
get("sessions").addEventListener("click", (event) => {
  const clicked = event.target.closest("[data-session]");
  if (!clicked) return;
  state.focused = state.focused === clicked.dataset.session ? null : clicked.dataset.session;
  state.selectedRoom = null;
  renderWorkspace();
  if (state.page === "dms") dms.refresh();
});
retireIdentity.addEventListener("click", () => {
  if (!sessionMenuTarget) return;
  const {session, trigger} = sessionMenuTarget;
  closeSessionMenu(true);
  lifecycle.confirmRetirement(session, trigger.dataset.label);
});
for (const type of ["pointerdown", "click", "focusin"]) {
  document.addEventListener(type, (event) => {
    if (!sessionMenu.contains(event.target)) closeSessionMenu();
    const poolMenu = get("pool-context-menu");
    if (poolMenu && !poolMenu.hidden && !poolMenu.contains(event.target)) {
      focused.closePoolContextMenu();
    }
    if (type !== "focusin" && roomSettingsMenu && !roomSettingsMenu.hidden &&
        !roomSettingsMenu.contains(event.target) && !roomSettingsBtn.contains(event.target)) {
      closeRoomSettingsMenu();
    }
  }, true);
}
roomSettingsBtn?.addEventListener("click", () => toggleRoomSettingsMenu());
get("settings-open-board")?.addEventListener("click", () => openRoomSettingsDrawer("board"));
get("settings-open-pool")?.addEventListener("click", () => openRoomSettingsDrawer("pool"));
get("settings-open-invite")?.addEventListener("click", () => openRoomSettingsDrawer("invite"));
get("settings-open-visibility")?.addEventListener("click", () => openRoomSettingsDrawer("visibility"));
get("settings-open-visible-to")?.addEventListener("click", () => openRoomSettingsDrawer("visible-to"));
get("room-settings-close")?.addEventListener("click", () => closeRoomSettingsDrawer());
roomSettingsBackdrop?.addEventListener("click", () => closeRoomSettingsDrawer());
document.addEventListener("scroll", closeMovedSessionMenu, {capture:true, passive:true});
window.addEventListener("focus", () => {
  // A profile may have been created elsewhere while the setup screen is shown (#831).
  if (managedConnection?.state === "setup_required" ||
      shouldRefreshOnFocus(clientStartup.hidden, stage.hidden, state.workspace)) refresh();
});
document.addEventListener("visibilitychange", () => {
  if (document.hidden) return;
  // The page comes up in a visible window again: that opens the list.
  listOpening = true;
  openList();
});
window.addEventListener("blur", () => closeSessionMenu());
let firstRoomClick = null;
get("rooms").addEventListener("click", (event) => {
  if (event.detail <= 1) firstRoomClick = null;
  const clicked = event.target.closest("[data-room]");
  if (!clicked) return;
  const room = clicked.dataset.room;
  if (state.page === "room") {
    openRoom(room);
  } else if (state.page === "workspace" && event.detail <= 1) {
    if (event.detail === 1) firstRoomClick = {room, session: state.focused};
    state.focused = null;
    state.selectedRoom = state.selectedRoom === room ? null : room;
    // Keep the card in place so the second click can reach the same button.
    renderWorkspaceSelection();
    drawWires();
  }
});
get("rooms").addEventListener("dblclick", (event) => {
  const clicked = event.target.closest("[data-room]");
  const first = firstRoomClick;
  firstRoomClick = null;
  // A refresh can move a different room under the pointer between clicks.
  if (first && state.page === "workspace" && first.room === clicked?.dataset.room) {
    openRoom(first.room, first.session);
  }
});
get("rooms").addEventListener("keydown", (event) => {
  const clicked = event.target.closest("[data-room]");
  if (!clicked || event.key !== "Enter" || state.page !== "workspace") return;
  event.preventDefault();
  openRoom(clicked.dataset.room);
});
get("tasks-tab").addEventListener("click", () => setRoomView("tasks"));
get("focus-tab").addEventListener("click", () => setRoomView("focus"));
get("chats-tab").addEventListener("click", () => setRoomView("chats"));
get("task-actor").addEventListener("change", (event) => {
  const room = activeRoom();
  if (state.roomView !== "tasks" || !room || !readyMemberships(room).some((item) =>
    item.session === event.target.value && acknowledged(item))) return;
  state.actor = event.target.value;
  tasks.changeActor();
});
get("focus-actor").addEventListener("change", (event) => {
  const room = activeRoom();
  if (state.roomView !== "focus" || !room || !readyMemberships(room).some((item) =>
    item.session === event.target.value)) return;
  state.focusActor = event.target.value;
  focused.refresh();
});
get("copy-room").addEventListener("click", copyId);
get("older").addEventListener("click", () => loadRoomHistory());
get("newer").addEventListener("click", () => loadRoomHistory({newer: true}));
get("chat-scroll").addEventListener("scroll", (event) => {
  const top = event.currentTarget.scrollTop;
  const reachedTop = top <= 8 && top < topScroll;
  topScroll = top;
  if (reachedTop && warmRooms() && !olderRetry) void loadRoomHistory();
}, {passive: true});
get("chat-scroll").addEventListener("wheel", (event) => {
  if (event.deltaY < 0 && event.currentTarget.scrollTop <= 8 && warmRooms() && !olderRetry) {
    void loadRoomHistory();
  }
}, {passive: true});
const wireLayout = new ResizeObserver(() => {
  closeMovedSessionMenu();
  drawWires();
});
for (const area of ["session-scroll", "room-scroll"]) {
  const panel = get(area);
  panel.addEventListener("scroll", drawWires, {passive:true});
  wireLayout.observe(panel);
}
wireLayout.observe(get("sessions"));
get("retired-sessions").addEventListener("toggle", drawWires);
window.addEventListener("resize", () => {
  closeSessionMenu(true);
  drawWires();
});
window.addEventListener("keydown", (event) => {
  if (sessionMenuTarget && event.key === "Tab") closeSessionMenu(true);
  if (event.key !== "Escape" || get("app-settings").open || get("maintenance-notice-dialog").open) return;
  if (sessionMenuTarget) {
    event.preventDefault();
    closeSessionMenu(true);
  } else if (get("pool-context-menu") && !get("pool-context-menu").hidden) {
    event.preventDefault();
    focused.closePoolContextMenu();
  } else if (activeSettingsPane) {
    event.preventDefault();
    closeRoomSettingsDrawer();
  } else if (roomSettingsMenu && !roomSettingsMenu.hidden) {
    event.preventDefault();
    closeRoomSettingsMenu();
  } else if (state.page !== "workspace" && !get("leadership-dialog").open) {
    show("workspace");
  }
});
if (desktop) startDesktopUpdates();

if (desktop || key) {
  if (desktop) {
    showConnection({connection: "connecting"});
    if (location.hash === "#no-host-settings") get("versions").hidden = false;
    else startSettings();
    refresh();
  } else refresh();
} else {
  setConnection("Open the URL printed by TeamUp Client", false);
  renderWorkspace();
}
