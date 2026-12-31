import {hiddenLabel, isHidden, refusalReason} from "./console-hidden-rooms.mjs";

const leadershipPath = "/api/room-leadership";
const childPath = "/api/child-rooms";
const invitationPath = "/api/room-invitations";
const invitationRevokePath = "/api/room-invitations/revoke";
const leasePath = "/api/room-lease";
const teamPath = "/api/team";
const trustedPoolPath = "/api/room-trusted-pool";
const trustedPoolUpdatePath = "/api/room-trusted-pool/update";
const trustedPoolConfirmPath = "/api/room-trusted-pool/confirm";
const trustedPoolRejectPath = "/api/room-trusted-pool/reject";
const roomVisibilityPath = "/api/room-visibility";
const retentionPolicyPath = "/api/private-retention-policy";
const retentionApprovePath = "/api/private-retention-approvals";
const recoverLeadershipPath = "/api/room-recover-leadership";
const sharePath = "/api/room-share-tokens";
const noticeWindow = 15 * 60_000;
const reasons = {
  leader_profile: "Leadership role",
  same_owner: "Same account",
  recent_activity: "Recent room activity",
};
const retry = "A retry repeats the same request.";
const failures = {
  forbidden: "This session no longer leads the room.",
  not_found: "The room or member is unavailable to the selected session.",
  conflict: "The room, lease or request changed. Review the current state and try again.",
  membership_changed: "This session rejoined the room. Check its membership before trying again.",
  room_archived: "This room is archived.",
  member_retired: "This session is no longer available.",
  not_registered: "Register the selected session first.",
  unauthorized: "This session is no longer authorized.",
  invalid_request: "Check the entries and try again.",
  unsupported: "This connection does not support focused room actions.",
  unavailable: "TeamUp could not confirm the request. " + retry,
};
const changed = ["conflict", "forbidden", "not_found", "membership_changed", "room_archived",
  "member_retired", "not_registered", "unauthorized"];
// What the page says about an invitation whose answer was not a success (client-console.md).
const invitationSent = "The invitation was sent, but its result can't be shown. Do not send it again.";
const invitationNotSent = "The invitation was not sent.";
const invitationRefused = "The invitation was refused.";

// The outcomes the queue publishes (ipc.command_disposition); anything else is no word at all.
const invitationOutcomes = new Set(["temporary", "never_sent", "refused", "unknown", "confirmed"]);
// The codes of an older Client that prove a final outcome without a disposition.
const invitationFinal = new Set(["command_result_unavailable", "command_blocked",
  "private_transport_unavailable", "invalid_request", "unsupported", ...changed]);

// What an answer proves about an invitation: "sent", "refused", "not sent" or "unproven".
function invitationProof(result) {
  const outcome = invitationOutcomes.has(result?.disposition?.state) ? result.disposition : null;
  if (outcome) {
    if (outcome.state === "confirmed") return "sent";
    if (outcome.state === "refused") return "refused";
    if (outcome.state === "temporary" || outcome.state === "never_sent") return "not sent";
    return "unproven";
  }
  // An older Client names no disposition: only a code that proves an outcome counts.
  const state = result?.state;
  if (state === "command_result_unavailable") return "sent";
  if (state === "command_blocked" || state === "private_transport_unavailable") return "not sent";
  if (changed.includes(state) || state === "invalid_request" || state === "unsupported") return "refused";
  if (state === "command_pending" || state === "command_not_sent") return "not sent";
  return "unproven";
}

// Invitation accept and revoke carry expected_member only under the native
// Windows shell. Browser and macOS requests keep their existing exact shape.
export function invitationActionParams(params, memberId, nativeShell) {
  return nativeShell === true ? {...params, expected_member: memberId} : params;
}

export function privateAcceptParams(pending, workspace) {
  return invitationActionParams(
    {session: pending.sessionId, room: pending.roomId},
    pending.memberId,
    workspace?.native_shell === true,
  );
}

function localDate(value) {
  const date = new Date(value);
  return Number.isNaN(date.valueOf()) ? value : date.toLocaleString();
}

function recentWork(candidate) {
  const work = candidate.recent_work;
  if (work?.kind === "task") {
    return `Task #${work.task_number} ${work.title} ${work.event} · ${localDate(work.created_at)}`;
  }
  if (work?.kind === "message") {
    return `Message msg-${work.message_id} · ${localDate(work.created_at)}`;
  }
  return candidate.last_active_at && "Last active " + localDate(candidate.last_active_at);
}

function duration(milliseconds) {
  const seconds = Math.max(1, Math.ceil(milliseconds / 1000));
  if (seconds < 60) return seconds + "s";
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return minutes + "m " + seconds % 60 + "s";
  const hours = Math.floor(minutes / 60);
  return hours < 24 ? hours + "h " + minutes % 60 + "m" : Math.floor(hours / 24) + "d " + hours % 24 + "h";
}

function leaseText(room) {
  if (room.archived_at) {
    return "Closed " + localDate(room.archived_at) +
      (room.archive_reason === "lease_expired" ? " · lease expired" : "");
  }
  const renewal = leaseWindow(room.expires_at);
  return renewal === "expired" || renewal === "unknown" ? "Lease expired"
    : "Closes in " + duration(Date.parse(room.expires_at) - Date.now()) + " · " + localDate(room.expires_at);
}

export function isRoomLeader(room, session, membership) {
  if (!session || !membership) return false;
  if (room.leadership && typeof room.leadership === "object") {
    return room.leadership.leader?.member_id === session.member_id;
  }
  return Number.isInteger(room.leadership_epoch)
    ? room.leader_member_id === session.member_id
    : membership.can_remove_members === true;
}

// The leadership role a member holds in the Server's projection, or null.
export function leadershipRole(room, memberId) {
  const lead = room?.leadership;
  if (!lead || typeof lead !== "object" || !memberId) return null;
  if (lead.leader?.member_id === memberId) return "leader";
  if (lead.deputy?.member_id === memberId) return "deputy";
  if (lead.emergency_deputy?.member_id === memberId) return "emergency_deputy";
  return null;
}

// Whether this session currently holds acting privileged authority (leadership.md#authority):
// trusted leader while available, else trusted deputy while available, else trusted leader
// nominally. An emergency deputy never holds privileged authority.
export function hasRoomAuthority(room, session, membership) {
  if (!session || !membership) return false;
  const lead = room?.leadership;
  if (!lead || typeof lead !== "object") return isRoomLeader(room, session, membership);
  const leaderId = lead.leader?.member_id;
  const deputyId = lead.deputy?.member_id;
  const privileged = lead.leader?.available
    ? leaderId
    : lead.deputy?.available
      ? deputyId
      : leaderId;
  return Boolean(privileged) && privileged === session.member_id;
}

// Whether this session may send invitations (leadership.md#authority): either the current
// trusted leader or the current trusted deputy concurrently, never an emergency deputy.
export function canInviteToRoom(room, session, membership) {
  if (!session || !membership) return false;
  if (membership.can_invite === true) return true;
  const lead = room?.leadership;
  if (!lead || typeof lead !== "object") return hasRoomAuthority(room, session, membership);
  return (
    (Boolean(lead.leader?.member_id) && lead.leader.member_id === session.member_id) ||
    (Boolean(lead.deputy?.member_id) && lead.deputy.member_id === session.member_id)
  );
}

// Console roster rows identify a member by `id` (the Client's /api/room-members shape:
// _console_data._member_with_presence and the Windows bridge's memberView).
// Whether the leader's local session should offer "Make deputy" on this roster row.
export function offersMakeDeputy(room, leaderMemberId, member) {
  if (!room?.leadership || !leaderMemberId || !member?.id || !member.membership_id) return false;
  if (member.id === leaderMemberId) return false;
  return !["leader", "deputy"].includes(leadershipRole(room, member.id));
}

// The POST /api/room-deputy body for a roster row.
export function deputyAppointmentBody(room, member) {
  return {
    leadership_epoch: room.leadership.leadership_epoch,
    member_id: member.id,
    membership_id: member.membership_id,
  };
}

// Whether a session holding authority may be offered removal of this roster row: acting
// roles cannot remove the leader or the deputy (leadership.md#authority).
export function offersRemoval(room, actorIsLeader, member) {
  return actorIsLeader || !["leader", "deputy"].includes(leadershipRole(room, member.id));
}

// The status line after "Make deputy". The Server answers 409 for a stale epoch as well as
// for an ineligible candidate, so a conflict names neither and the room is reloaded.
export function deputyAppointmentMessage(state, name) {
  if (state === "ready") return name + " is now the deputy.";
  if (state === "conflict") {
    return "Leadership changed or " + name + " can no longer be deputy. The room was reloaded; try again.";
  }
  return null;
}

const leadershipTitles = [
  ["leader", "Leader"], ["deputy", "Deputy"], ["emergency_deputy", "Emergency deputy"],
];

// The leadership header at the top of the room view (leadership.md#display): leader,
// deputy and, when present, emergency deputy, each with a presence dot. Older Servers
// project no leadership; the header then names only the leader when known.
export function renderLeadershipHeader(container, room, nameFor = () => null) {
  const make = (tag, text, css) => {
    const item = document.createElement(tag);
    if (text !== undefined) item.textContent = text;
    if (css) item.className = css;
    return item;
  };
  const lead = room?.leadership;
  const entries = [];
  if (lead && typeof lead === "object") {
    for (const [key, title] of leadershipTitles) {
      const holder = lead[key];
      if (!holder && key === "emergency_deputy") continue;
      const entry = make("span", undefined, "leadership-entry");
      entry.dataset.role = key;
      entry.append(make("span", title + ":", "leadership-title"));
      if (holder) {
        const dot = make("span", undefined, "presence-dot");
        dot.dataset.presence = holder.available ? "online" : "offline";
        dot.title = holder.available ? "Available" : "Unavailable";
        const name = holder.role_description ?? nameFor(holder.member_id) ?? holder.member_id;
        const label = make("span", name, "leadership-name");
        if (holder.description) label.title = holder.description;
        entry.append(dot, label);
        if (lead.acting_member_id === holder.member_id && key !== "leader") {
          entry.append(make("small", "acting", "leadership-acting"));
        }
      } else entry.append(make("span", key === "leader" ? "Vacant" : "None", "leadership-name"));
      entries.push(entry);
    }
  } else if (room?.leader_member_id) {
    const entry = make("span", undefined, "leadership-entry");
    entry.dataset.role = "leader";
    entry.append(make("span", "Leader:", "leadership-title"),
      make("span", nameFor(room.leader_member_id) ?? room.leader_member_id, "leadership-name"));
    entries.push(entry);
  }
  container.replaceChildren(...entries);
  container.hidden = entries.length === 0;
}

export function leadershipKnown(room) {
  return Number.isInteger(room?.leadership_epoch) ||
    room?.memberships.some(({can_remove_members}) => can_remove_members === true) === true;
}

export function leaseWindow(expiresAt, now = Date.now()) {
  const remaining = Date.parse(expiresAt) - now;
  if (Number.isNaN(remaining)) return "unknown";
  if (remaining <= 0) return "expired";
  return remaining <= noticeWindow ? "due" : "open";
}

export function leadershipDialog({get, node, request, departed, refresh}) {
  const dialog = get("leadership-dialog");
  const select = get("leadership-candidate");
  const detail = get("leadership-detail");
  const status = get("leadership-status");
  const dismiss = get("leadership-dismiss");
  const choose = get("leadership-choose");
  const auto = get("leadership-auto");
  const defer = get("leadership-defer");
  const retry = get("leadership-retry");
  const footer = get("session-action-status");
  let subject;
  let pending;

  function updateActions() {
    const candidate = subject?.candidates.find((entry) => entry.member_id === select.value);
    const available = Number.isInteger(subject?.epoch) && !subject.busy;
    select.disabled = !available;
    choose.disabled = !available || !candidate;
    auto.disabled = defer.disabled = !available;
    dismiss.disabled = subject?.busy === true;
    detail.textContent = candidate
      ? [reasons[candidate.reason], candidate.owner_username, candidate.description, recentWork(candidate)]
        .filter(Boolean).join(" · ")
      : "";
  }

  async function load(current, message = "") {
    current.epoch = null;
    current.candidates = [];
    select.replaceChildren();
    select.value = "";
    retry.hidden = true;
    status.textContent = "Reading eligible successors…";
    updateActions();
    let result;
    try {
      result = await request(leadershipPath, current.scope);
    } catch {
      result = {state: "unavailable"};
    }
    if (subject !== current || !dialog.open) return;
    if (result.state !== "ready") {
      retry.hidden = false;
      status.textContent = result.state === "forbidden"
        ? "This session no longer leads the room."
        : "TeamUp could not read eligible successors.";
      return;
    }
    current.epoch = result.leadership_epoch;
    current.candidates = result.candidates;
    const placeholder = node("option", "Choose a successor");
    placeholder.value = "";
    select.replaceChildren(placeholder, ...result.candidates.map((candidate, index) => {
      const name = candidate.name || candidate.role_description || candidate.member_id;
      const label = (index + 1) + ". " + name;
      const option = node("option", label);
      option.value = candidate.member_id;
      return option;
    }));
    select.value = "";
    status.textContent = message || (result.candidates.length ? "" : "No eligible successors are currently available.");
    updateActions();
  }

  async function submit(mode) {
    const current = subject;
    if (!current || current.busy || !Number.isInteger(current.epoch)) return;
    const body = {leadership_epoch: current.epoch, mode, leave: true};
    if (mode === "choose") {
      const candidate = current.candidates.find((item) => item.member_id === select.value);
      if (!candidate) return;
      body.member_id = candidate.member_id;
      body.membership_id = candidate.membership_id;
    }
    current.busy = true;
    status.textContent = mode === "defer" ? "Recording the deferred decision…" : "Updating room leadership…";
    updateActions();
    let result;
    try {
      result = await request(leadershipPath, current.scope, {body});
    } catch {
      result = {state: "unavailable"};
    }
    if (subject !== current || !dialog.open) return;
    current.busy = false;
    if (result.state === "ready") {
      const {session, room, membershipId} = current;
      close();
      if (result.left === true) {
        pending = null;
        footer.textContent = session.label + " left " + room.name + ".";
        await departed(session, room, result, membershipId);
      } else {
        pending = result.pending ? current : null;
        footer.textContent = result.pending
          ? "Leadership decision pending. " + session.label + " is still in the room."
          : session.label + " is still in the room.";
        await refresh();
      }
      return;
    }
    if (["conflict", "membership_changed", "forbidden", "room_archived", "not_found"].includes(result.state)) {
      await load(current, "The room or its candidates changed. Review the refreshed choices.");
      await refresh();
      return;
    }
    status.textContent = "TeamUp could not confirm the handoff. Try again.";
    updateActions();
  }

  function close() {
    subject = null;
    dialog.close();
  }

  dismiss.addEventListener("click", close);
  dialog.addEventListener("cancel", (event) => {
    event.preventDefault();
    if (!subject?.busy) close();
  });
  select.addEventListener("change", updateActions);
  choose.addEventListener("click", () => submit("choose"));
  auto.addEventListener("click", () => submit("auto"));
  defer.addEventListener("click", () => submit("defer"));
  retry.addEventListener("click", () => subject && load(subject));

  return {
    async open(session, room, membershipId) {
      if (dialog.open) return;
      subject = {
        session, room, membershipId, scope: {session: session.id, room: room.id},
        candidates: [], epoch: null, busy: false,
      };
      get("leadership-session").textContent = session.label;
      get("leadership-room-name").textContent = room.name;
      dialog.showModal();
      await load(subject);
    },
    observe(workspace) {
      if (!pending) return;
      const {session, room} = pending;
      const sessions = workspace.sessions.filter(({id}) => id === session.id);
      const member = workspace.rooms.find(({id}) => id === room.id)
        ?.memberships.some(({session: id}) => id === session.id);
      if (member ? sessions.length > 0 : !sessions.some(({state}) => state === "ready")) return;
      footer.textContent = session.label + (member
        ? " is no longer available. Check its membership in " + room.name + "."
        : " is no longer in " + room.name + ".");
      pending = null;
    },
  };
}

export function focusedRoomPanel(context) {
  const {get, node, request} = context;
  const status = get("focus-status");
  const leaseSection = get("focus-lease-section");
  const lease = get("focus-lease");
  const leaseHint = get("focus-lease-hint");
  const extendForm = get("focus-extend-form");
  const extendSeconds = get("focus-extend-seconds");
  const extend = get("focus-extend");
  const childrenSection = get("focus-children-section");
  const children = get("focus-children");
  const childrenStatus = get("focus-children-status");
  const childrenMore = get("focus-children-more");
  const inviteForm = get("focus-invite-form");
  const inviteMember = get("focus-invite-member");
  const invite = get("focus-invite");
  const inviteHint = get("focus-invite-hint");
  const inviteStatus = get("focus-invite-status");
  const shareSection = get("focus-share-section");
  const shareForm = get("focus-share-form");
  const shareAudience = get("focus-share-audience");
  const shareAccount = get("focus-share-account");
  const shareUsername = get("focus-share-username");
  const shareCreate = get("focus-share-create");
  const shareStatus = get("focus-share-status");
  const sharePending = get("focus-share-pending");
  const shareList = get("focus-share-list");
  const inviteTokenBox = get("focus-invite-token-box");
  const inviteTokenValue = get("focus-invite-token-value");
  const inviteCopyToken = get("focus-invite-copy-token");
  const invitePendingWrap = get("focus-invite-pending-wrap");
  const invitePendingList = get("focus-invite-pending-list");
  const visibilityRetentionBox = get("visibility-retention-box");
  const visibilityRetentionOrdinary = get("visibility-retention-ordinary");
  const visibilityRetentionDefault = get("visibility-retention-default");
  const visibilityRetentionIndefinite = get("visibility-retention-indefinite");
  const visibilityRetentionIndefiniteLabel = get("visibility-retention-indefinite-label");
  const visibilityRetentionPolicyText = get("visibility-retention-policy");
  const poolSection = get("focus-pool-section");
  const poolStatus = get("focus-pool-status");
  const poolList = get("focus-pool-list");
  const poolEditControls = get("pool-edit-controls");
  const poolEditToggle = get("pool-edit-toggle");
  const poolChecklistForm = get("pool-checklist-form");
  const poolChecklist = get("pool-checklist");
  const poolChecklistSave = get("pool-checklist-save");
  const poolChecklistCancel = get("pool-checklist-cancel");
  const poolProposalsWrap = get("focus-pool-proposals-wrap");
  const poolProposals = get("focus-pool-proposals");
  const poolHint = get("focus-pool-hint");
  const poolContextMenu = get("pool-context-menu");
  const poolContextRemove = get("pool-context-remove");
  const visibilityStatus = get("visibility-status");
  const visibilityCurrent = get("visibility-current");
  const visibilityWarning = get("visibility-warning");
  const visibilityForm = get("visibility-form");
  const visibilityHistoryLabel = get("visibility-history-label");
  const visibilityHistoryPolicy = get("visibility-history-policy");
  const visibilitySubmit = get("visibility-submit");
  const visibilitySub = get("settings-visibility-sub");
  const recoverSection = get("focus-recover-section");
  const recoverMember = get("focus-recover-member");
  const recoverBtn = get("focus-recover-btn");
  const createSection = get("focus-create-section");
  const createForm = get("focus-create-form");
  const createName = get("focus-create-name");
  const createRules = get("focus-create-rules");
  const createProtocol = get("focus-create-protocol");
  const createHistory = get("focus-create-history");
  const create = get("focus-create");
  const createPrivate = get("focus-private");
  const createIndefinite = get("focus-indefinite");
  const childApprovals = new Map();
  const regions = [lease, children, inviteMember];
  const drawn = new WeakMap();
  const requestIds = new Map();
  const proposalChecks = new Map();
  let scope = null;
  let leadState = "unknown";
  let rows = null;
  let nextAfter = null;
  let reading = false;
  let read = 0;
  let team;
  let teamRead = 0;
  let teamLoading = false;
  let extension = null;
  let busy = false;
  let checklistOpen = false;
  let checklistSelected = new Set();
  let contextTargetOwnerId = null;

  function closePoolContextMenu() {
    contextTargetOwnerId = null;
    if (poolContextMenu) poolContextMenu.hidden = true;
  }

  function canManagePool() {
    return Boolean(pool?.can_manage_pool || pool?.can_propose || pool?.trusted_authority);
  }

  function openPoolContextMenu(event, ownerId) {
    if (!poolContextMenu || !canManagePool()) return;
    event.preventDefault();
    contextTargetOwnerId = ownerId;
    poolContextMenu.hidden = false;
    const x = event.clientX || 0;
    const y = event.clientY || 0;
    if (typeof document !== "undefined" && document.documentElement && poolContextMenu.style) {
      const {clientWidth, clientHeight} = document.documentElement;
      const inset = 6;
      const width = poolContextMenu.offsetWidth || 200;
      const height = poolContextMenu.offsetHeight || 40;
      poolContextMenu.style.left = Math.max(inset, Math.min(x, clientWidth - width - inset)) + "px";
      poolContextMenu.style.top = Math.max(inset, Math.min(y, clientHeight - height - inset)) + "px";
    }
    poolContextRemove?.focus?.({preventScroll: true});
  }

  function setStatus(message, secondaryEl) {
    status.textContent = message;
    if (secondaryEl && secondaryEl !== status) secondaryEl.textContent = message;
  }

  function clear() {
    read++;
    teamRead++;
    scope = null;
    resetShares();
    retentionPolicy = null;
    retentionLoading = false;
    childApprovals.clear();
    createPrivate.checked = createIndefinite.checked = false;
    visibilityRetentionIndefinite.checked = false;
    visibilityRetentionDefault.checked = true;
    rows = null;
    nextAfter = null;
    reading = false;
    team = undefined;
    teamLoading = false;
    extension = null;
    leadState = "unknown";
    checklistOpen = false;
    checklistSelected = new Set();
    proposalChecks.clear();
    closePoolContextMenu();
    regions.forEach((region) => drawn.delete(region));
    if (poolList) drawn.delete(poolList);
    if (poolProposals) drawn.delete(poolProposals);
    children.replaceChildren();
    childrenStatus.textContent = "";
    inviteMember.replaceChildren();
    inviteMember.value = "";
  }

  function enter(room, actor) {
    reset();
    // Hiding a room or opening it moves its policy revision, so what was read before does not hold.
    scope = {room: room.id, actor: actor.id, member: actor.member_id, visibility: room.visibility, hidden: isHidden(room)};
  }

  function leader(room, actor) {
    if (!room || !actor) return false;
    const membership = room.memberships.find((join) => join.session === actor.id);
    return hasRoomAuthority(room, actor, membership) ||
      (scope?.room === room.id && leadState === "leader");
  }

  function button(key, text, action, className) {
    const control = node("button", text, className);
    control.type = "button";
    control.dataset.focusKey = key;
    control.addEventListener("click", action);
    return control;
  }

  function draw(region, key, rows) {
    if (drawn.get(region) === key) return;
    const active = globalThis.document?.activeElement;
    const focus = active?.dataset?.focusKey;
    const restore = focus && region.contains(active);
    drawn.set(region, key);
    region.replaceChildren(...rows());
    if (restore) {
      Array.from(region.children).flatMap((item) => item.children ?? [])
        .find(({dataset}) => dataset?.focusKey === focus)?.focus({preventScroll: true});
    }
  }

  let pool = null;
  let poolLoading = false;
  let poolRead = 0;
  let pendingInvites = null;
  let invitesLoading = false;
  let invitesRead = 0;
  let retentionPolicy = null;
  let retentionLoading = false;
  let shares = null;
  let shareRead = 0;
  let tokenEpoch = 0;
  let visibleShare = null;

  function clearOneTimeToken() {
    tokenEpoch++;
    visibleShare = null;
    inviteTokenValue.textContent = "";
    inviteTokenBox.hidden = true;
    shareStatus.textContent = "";
    shareCreate.disabled = busy;
  }

  function resetShares() {
    clearOneTimeToken();
    shareRead++;
    shares = null;
    shareSection.hidden = true;
    shareAudience.value = "any";
    shareUsername.value = "";
    shareUsername.disabled = true;
    shareAccount.hidden = true;
    shareList.replaceChildren();
    drawn.delete(shareList);
  }

  function shareEligible() {
    const room = context.room();
    const actor = context.actor();
    return scope?.visibility === "private" && room?.visibility === "private" && !isHidden(room) &&
      room.id === scope.room && actor?.id === scope.actor && scope.member &&
      actor.member_id === scope.member && inviter(room, actor);
  }

  function shareQuery() {
    return {room: scope.room, session: scope.actor, expected_member: scope.member};
  }

  function renderShares() {
    if (!shareEligible()) {
      if (shares) resetShares();
      return;
    }
    shareSection.hidden = shares === null;
    if (!shares) return;
    shareCreate.disabled = busy || visibleShare !== null;
    shareAudience.disabled = busy || visibleShare !== null;
    shareAccount.hidden = shareAudience.value !== "account";
    shareUsername.disabled = shareAccount.hidden || shareAudience.disabled;
    sharePending.hidden = !shares.length;
    draw(shareList, JSON.stringify([shares, busy]), () => shares.map((share) => {
      const item = node("li", undefined, "focus-pool-item");
      const info = node("span", (share.username ?? "Any account") + " · " +
        share.share_id.slice(0, 8) + " · expires " + localDate(share.expires_at));
      const revoke = button("share-" + share.share_id, "Revoke",
        () => revokeShare(share.share_id), "focus-pool-reject");
      revoke.disabled = busy;
      item.append(info, revoke);
      return item;
    }));
  }

  async function loadShares() {
    if (!shareEligible()) return;
    const readId = ++shareRead;
    let result;
    try {
      result = await request(sharePath, shareQuery());
    } catch {
      result = {state: "unavailable"};
    }
    if (readId !== shareRead) return;
    if (!shareEligible() || result.state !== "ready" || !Array.isArray(result.shares)) {
      resetShares();
      return;
    }
    shares = result.shares;
    if (visibleShare && !shares.some((share) => share.share_id === visibleShare)) clearOneTimeToken();
    renderShares();
  }

  async function revokeShare(id) {
    if (busy || !shareEligible() || !shares?.some((share) => share.share_id === id)) return;
    await write({
      working: "Revoking token…",
      statusTarget: shareStatus,
      run: () => request(sharePath + "/revoke", shareQuery(), {body: {share_id: id}}),
      done: async () => {
        if (visibleShare === id) clearOneTimeToken();
        shareStatus.textContent = "Token revoked.";
        await loadShares();
      },
    });
  }

  shareAudience.addEventListener("change", () => {
    shareUsername.value = "";
    renderShares();
  });

  shareForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (busy || !shares || !shareEligible() || visibleShare) return;
    const username = shareAudience.value === "any" ? null : shareUsername.value.trim();
    if (username === "") {
      shareStatus.textContent = "Enter an account username.";
      return;
    }
    const key = JSON.stringify(["share", scope.room, scope.actor, scope.member, username]);
    const body = {client_request_id: retryId(key)};
    if (username !== null) body.username = username;
    const epoch = tokenEpoch;
    await write({
      working: "Creating token…",
      statusTarget: shareStatus,
      run: () => request(sharePath, shareQuery(), {body}),
      settled: () => requestIds.delete(key),
      done: async (result) => {
        if (epoch !== tokenEpoch || !shareEligible()) return;
        shareRead++;
        const {share_id, username, expires_at} = result;
        if (!result.share_token) {
          shareStatus.textContent = "Token already issued. Revoke the unused token and create another.";
          await loadShares();
          return;
        }
        shares = [{share_id, username, expires_at}, ...shares.filter((s) => s.share_id !== share_id)];
        visibleShare = share_id;
        inviteTokenValue.textContent = result.share_token;
        inviteTokenBox.hidden = false;
        shareStatus.textContent = "Token " + share_id.slice(0, 8) + " created. No message was sent.";
      },
    });
  });

  inviteCopyToken.addEventListener("click", async () => {
    if (!visibleShare || !shareEligible()) return;
    const epoch = tokenEpoch;
    try {
      await navigator.clipboard.writeText(inviteTokenValue.textContent);
    } catch {
      if (epoch === tokenEpoch) shareStatus.textContent = "Select and copy the token manually.";
      return;
    }
    if (epoch !== tokenEpoch) return;
    clearOneTimeToken();
    shareStatus.textContent = "Token copied.";
    renderShares();
  });

  function inviter(room, actor) {
    const membership = room.memberships.find(({session}) => session === actor.id);
    return canInviteToRoom(room, actor, membership) || (pool?.can_invite === true) || leadState === "leader";
  }

  function render() {
    if (!scope) return;
    const room = context.room();
    const actor = context.actor();
    if (room?.id !== scope.room || actor?.id !== scope.actor || actor.member_id !== scope.member) {
      resetShares();
      return;
    }
    const leads = leader(room, actor);
    const canInvite = inviter(room, actor);
    const child = Boolean(room.parent_room_id);
    leaseSection.hidden = !child;
    childrenSection.hidden = child;
    createSection.hidden = child;
    if (child) renderLease(room, leads);
    if (room.visibility === "private") createPrivate.checked = true;
    createPrivate.disabled = busy || room.visibility === "private";
    get("focus-retention").hidden = !createPrivate.checked;
    get("focus-disclosure").textContent = retentionLoading ? "Loading retention policy…" : disclosure(retentionPolicy);
    createIndefinite.disabled = busy || !createPrivate.checked || !archiveAvailable(retentionPolicy);
    create.disabled = busy || (createPrivate.checked && retentionLoading);
    inviteForm.hidden = !canInvite;
    inviteHint.textContent = canInvite ? "" : "Only the current trusted leader or trusted deputy can send invitations.";
    if (canInvite) renderInvite(room);
    renderPendingInvitations(canInvite);
    renderShares();
    invite.disabled = busy || !canInvite || !inviteMember.value;
    if (poolSection) renderPool(room);
    if (rows) renderChildren();
  }

  function allPoolAccounts() {
    if (!pool) return [];
    const seen = new Map();
    for (const acct of pool.accounts || []) {
      seen.set(acct.owner_id, {...acct, trusted: true});
    }
    for (const acct of pool.candidate_accounts || []) {
      if (!seen.has(acct.owner_id)) seen.set(acct.owner_id, {...acct, trusted: false});
    }
    return Array.from(seen.values()).sort((a, b) => a.username.localeCompare(b.username));
  }

  function checklistDiff() {
    const current = new Set((pool?.accounts || []).map((a) => a.owner_id));
    const addOwnerIds = [];
    const removeOwnerIds = [];
    for (const ownerId of checklistSelected) {
      if (!current.has(ownerId)) addOwnerIds.push(ownerId);
    }
    for (const ownerId of current) {
      if (!checklistSelected.has(ownerId)) removeOwnerIds.push(ownerId);
    }
    return {addOwnerIds, removeOwnerIds};
  }

  function updateChecklistSaveButton() {
    if (!poolChecklistSave) return;
    const {addOwnerIds, removeOwnerIds} = checklistDiff();
    const total = addOwnerIds.length + removeOwnerIds.length;
    poolChecklistSave.disabled = busy || total === 0;
    const parts = [];
    if (addOwnerIds.length) parts.push("+" + addOwnerIds.length);
    if (removeOwnerIds.length) parts.push("-" + removeOwnerIds.length);
    poolChecklistSave.textContent = parts.length ? "Save changes (" + parts.join(", ") + ")" : "Save changes";
  }

  function renderChecklist() {
    if (!poolChecklist || !poolChecklistForm) return;
    const manageable = canManagePool();
    poolChecklistForm.hidden = !checklistOpen || !manageable;
    if (poolEditToggle) poolEditToggle.hidden = checklistOpen || !manageable;
    if (poolChecklistForm.hidden) return;
    const accounts = allPoolAccounts();
    const rows = accounts.map((acct) => {
      const item = node("li", undefined, "pool-checklist-item");
      const label = node("label", undefined, "pool-checklist-label");
      const checkbox = node("input");
      checkbox.type = "checkbox";
      checkbox.value = acct.owner_id;
      checkbox.checked = checklistSelected.has(acct.owner_id);
      checkbox.disabled = busy;
      checkbox.addEventListener("change", () => {
        if (checkbox.checked) checklistSelected.add(acct.owner_id);
        else checklistSelected.delete(acct.owner_id);
        updateChecklistSaveButton();
      });
      const name = node("span", acct.username + (acct.enabled === false ? " (disabled)" : ""), "pool-checklist-name");
      label.append(checkbox, name);
      if (acct.trusted) label.append(node("small", "Trusted", "pool-checklist-badge"));
      item.append(label);
      return item;
    });
    poolChecklist.replaceChildren(...(rows.length ? rows : [node("li", "No team accounts available.", "muted")]));
    updateChecklistSaveButton();
  }

  function openChecklist() {
    if (!canManagePool()) return;
    checklistSelected = new Set((pool.accounts || []).map((a) => a.owner_id));
    checklistOpen = true;
    renderChecklist();
  }

  function closeChecklist() {
    checklistOpen = false;
    checklistSelected = new Set();
    renderChecklist();
  }

  function renderPool(room) {
    if (!poolSection) return;
    if (!pool) {
      poolSection.hidden = true;
      context.policyRead?.(null);
      return;
    }
    poolSection.hidden = false;
    const accounts = Array.isArray(pool.accounts) ? pool.accounts : [];
    const proposals = Array.isArray(pool.pending_proposals) ? pool.pending_proposals : [];
    const activeIds = new Set(proposals.map((p) => p.proposal_id));
    for (const id of proposalChecks.keys()) {
      if (!activeIds.has(id)) proposalChecks.delete(id);
    }
    const manageable = canManagePool();
    context.policyRead?.({
      manageable, revision: pool.policy_revision,
      visibility: (pool.visibility ?? room?.visibility) === "private" ? "private" : "public",
    });
    if (poolList) {
      draw(poolList, JSON.stringify([pool.policy_revision, accounts, manageable]), () =>
        accounts.length ? accounts.map((acct) => {
          const item = node("li", undefined, "focus-pool-item");
          const label = acct.username + (acct.enabled ? "" : " (disabled)");
          item.append(node("span", label));
          if (manageable) {
            item.dataset.ownerId = acct.owner_id;
            item.tabIndex = 0;
            item.title = "Right-click to remove from trusted accounts";
            item.addEventListener("contextmenu", (event) => openPoolContextMenu(event, acct.owner_id));
            item.addEventListener("keydown", (event) => {
              if (event.key === "ContextMenu" || (event.shiftKey && event.key === "F10")) {
                openPoolContextMenu(event, acct.owner_id);
              }
            });
          }
          return item;
        }) : [node("li", "No trusted human accounts (privileged roles vacant).", "muted")]
      );
    }
    if (poolEditControls) {
      poolEditControls.hidden = !manageable;
      renderChecklist();
    }
    if (poolProposalsWrap) {
      poolProposalsWrap.hidden = proposals.length === 0;
    }
    if (poolProposals) {
      draw(poolProposals, JSON.stringify([proposals, busy]), () => proposals.map((prop) => {
        const item = node("li", undefined, "focus-pool-proposal");
        const addAccounts = prop.add_accounts || [];
        const removeAccounts = prop.remove_accounts || [];
        const hasRemovals = removeAccounts.length > 0;
        const selected = proposalChecks.get(prop.proposal_id) ?? new Set();
        proposalChecks.set(prop.proposal_id, selected);

        if (prop.consequences?.length) {
          const warnings = node("div", undefined, "pool-proposal-warnings");
          for (const line of prop.consequences) {
            warnings.append(node("p", line, "pool-proposal-warning"));
          }
          item.append(warnings);
        }

        const list = node("ul", undefined, "pool-proposal-checklist");
        const addBtn = button(
          "confirm-selected-" + prop.proposal_id,
          hasRemovals ? "Apply selected" : "Add selected",
          () => {
            const addIds = addAccounts.filter((a) => selected.has("add:" + a.owner_id)).map((a) => a.owner_id);
            const removeIds = removeAccounts.filter((a) => selected.has("remove:" + a.owner_id)).map((a) => a.owner_id);
            return confirmPoolProposal(prop, addIds, removeIds);
          },
          "focus-pool-confirm settings-primary-btn",
        );
        const allBtn = button(
          "confirm-all-" + prop.proposal_id,
          hasRemovals ? "Apply all" : "Add all",
          () => confirmPoolProposal(prop, prop.add_owner_ids || [], prop.remove_owner_ids || []),
          "focus-pool-confirm settings-primary-btn",
        );
        const rejectBtn = button(
          "reject-" + prop.proposal_id,
          "Disapprove",
          () => rejectPoolProposal(prop),
          "focus-pool-reject",
        );

        const syncProposalButtons = () => {
          const count = selected.size;
          addBtn.hidden = count === 0;
          allBtn.hidden = count > 0;
          addBtn.disabled = busy;
          allBtn.disabled = busy;
          rejectBtn.disabled = busy;
        };

        const addChoiceRow = (kind, acct) => {
          const entry = node("li", undefined, "pool-checklist-item");
          const label = node("label", undefined, "pool-checklist-label");
          const key = kind + ":" + acct.owner_id;
          const checkbox = node("input");
          checkbox.type = "checkbox";
          checkbox.value = key;
          checkbox.checked = selected.has(key);
          checkbox.disabled = busy;
          checkbox.addEventListener("change", () => {
            if (checkbox.checked) selected.add(key);
            else selected.delete(key);
            syncProposalButtons();
          });
          const badge = node("small", kind === "add" ? "Add" : "Remove",
            kind === "add" ? "pool-change-badge pool-change-add" : "pool-change-badge pool-change-remove");
          label.append(checkbox, node("span", acct.username, "pool-checklist-name"), badge);
          entry.append(label);
          return entry;
        };

        for (const acct of addAccounts) list.append(addChoiceRow("add", acct));
        for (const acct of removeAccounts) list.append(addChoiceRow("remove", acct));
        item.append(list);

        item.append(node("small", "Expires " + localDate(prop.expires_at), "muted"));
        const actions = node("div", undefined, "pool-proposal-actions");
        actions.append(addBtn, allBtn, rejectBtn);
        syncProposalButtons();
        item.append(actions);
        return item;
      }));
    }
    if (poolHint) {
      poolHint.textContent = "Policy revision " + String(pool.policy_revision) +
        (manageable ? " · Right-click a trusted account to remove it." : "") +
        (isHidden(room) && !room.parent_room_id ? " · A trusted account can always see this hidden room." : "");
    }
    renderVisibility(room, manageable);
    if (recoverSection && recoverMember && recoverBtn) {
      const lead = room?.leadership;
      const recoverable = Boolean(lead) && !lead.leader?.available && !lead.deputy?.available;
      const readySessions = context.sessions().filter((s) => s.state === "ready" && s.member_id);
      recoverSection.hidden = !recoverable || readySessions.length === 0;
      if (!recoverSection.hidden) {
        const selected = recoverMember.value;
        draw(recoverMember, JSON.stringify(readySessions.map((s) => [s.member_id, s.label])), () =>
          readySessions.map((s) => {
            const opt = node("option", s.label);
            opt.value = s.member_id;
            return opt;
          })
        );
        recoverMember.value = readySessions.some((s) => s.member_id === selected) ? selected : readySessions[0]?.member_id ?? "";
        recoverBtn.disabled = busy || !recoverMember.value;
      }
    }
  }

  function renderVisibility(room, manageable) {
    if (!visibilityCurrent || !visibilityForm) return;
    const isPrivate = (pool?.visibility ?? room?.visibility) === "private";
    if (visibilitySub) {
      visibilitySub.textContent = isPrivate ? "Currently private (invite-only)" : "Currently public";
    }
    visibilityCurrent.textContent = isPrivate
      ? "This room is currently private (invite-only). Policy revision " + String(pool.policy_revision) + "."
      : "This room is currently public (team self-service join). Policy revision " + String(pool.policy_revision) + ".";
    if (visibilityWarning) {
      visibilityWarning.textContent = isPrivate
        ? "Switching to public allows any team member to join without an invitation and revokes all pending private invitations. Existing members stay in the room."
        : "Switching to private requires invitations for future joiners and applies the 24-hour trusted-leadership grace and production-expiry policies. Existing members keep access, and copies already received cannot be retrieved.";
    }
    if (visibilityForm) visibilityForm.hidden = !manageable;
    if (visibilityHistoryLabel) visibilityHistoryLabel.hidden = !isPrivate;
    if (visibilityRetentionBox) {
      visibilityRetentionBox.hidden = isPrivate || !manageable;
      if (!visibilityRetentionBox.hidden) {
        const policy = retentionPolicy ?? {};
        if (visibilityRetentionOrdinary) {
          visibilityRetentionOrdinary.textContent = policy.ordinary_backup_summary || "";
        }
        const avail = archiveAvailable(policy);
        if (visibilityRetentionIndefinite) {
          visibilityRetentionIndefinite.disabled = !avail || busy || retentionLoading;
          if (!avail) {
            visibilityRetentionIndefinite.checked = false;
            if (visibilityRetentionDefault) visibilityRetentionDefault.checked = true;
          }
        }
        if (visibilityRetentionIndefiniteLabel) {
          visibilityRetentionIndefiniteLabel.title = avail
            ? "Destination: " + (retentionPolicy.destination || "")
            : "Indefinite archival is not configured on this Server.";
        }
        if (visibilityRetentionPolicyText) {
          visibilityRetentionPolicyText.textContent = avail
            ? (retentionPolicy.policy_summary || "") +
              (retentionPolicy.destination ? " Destination: " + retentionPolicy.destination + "." : "")
            : "Indefinite archival is unavailable on this deployment; ordinary backups apply.";
        }
      }
    }
    if (visibilitySubmit) {
      visibilitySubmit.textContent = isPrivate ? "Switch to public" : "Switch to private";
      visibilitySubmit.disabled = busy || !manageable || (!isPrivate && retentionLoading);
    }
  }

  async function loadRetentionPolicy() {
    if (!scope || !visibilityRetentionBox) return;
    const current = scope;
    retentionLoading = true;
    render();
    let result;
    try {
      result = await request(retentionPolicyPath, {session: current.actor});
    } catch {
      result = {state: "unavailable"};
    }
    if (scope !== current) return;
    retentionLoading = false;
    const previousDigest = retentionPolicy?.policy_digest;
    retentionPolicy = result.state === "ready" ? result : null;
    if (!archiveAvailable(retentionPolicy) || previousDigest !== retentionPolicy.policy_digest) {
      visibilityRetentionIndefinite.checked = createIndefinite.checked = false;
      visibilityRetentionDefault.checked = true;
      childApprovals.clear();
    }
    render();
  }

  function renderPendingInvitations(canInvite) {
    if (!invitePendingWrap || !invitePendingList) return;
    const list = Array.isArray(pendingInvites)
      ? pendingInvites.filter((inv) => inv.status === "pending")
      : [];
    invitePendingWrap.hidden = !canInvite || list.length === 0;
    if (invitePendingWrap.hidden) return;
    draw(invitePendingList, JSON.stringify([list, busy]), () => list.map((inv) => {
      const item = node("li", undefined, "focus-pool-item");
      const info = node("span", (inv.invitee_name || inv.invitee_member_id) + " · expires " + localDate(inv.expires_at));
      const revokeBtn = button(
        "revoke-" + inv.invitation_id,
        "Revoke",
        () => revokeInvitation(inv.invitation_id),
        "focus-pool-reject",
      );
      revokeBtn.disabled = busy;
      item.append(info, revokeBtn);
      return item;
    }));
  }

  async function loadPendingInvitations() {
    if (!scope || !invitePendingList) return;
    const current = scope;
    const requestNo = ++invitesRead;
    invitesLoading = true;
    let result;
    try {
      result = await request(invitationPath, {room: current.room, session: current.actor});
    } catch {
      result = {state: "unavailable"};
    }
    if (scope !== current || requestNo !== invitesRead) return;
    invitesLoading = false;
    pendingInvites = result.state === "ready" && Array.isArray(result.invitations)
      ? result.invitations : null;
    render();
  }

  async function revokeInvitation(invitationId) {
    const room = context.room();
    const actor = context.actor();
    if (busy || !scope || !room || !actor) return;
    const scopeActor = scope.actor;
    const scopeMember = scope.member;
    const nativeShell = context.nativeShell?.() === true;
    await write({
      working: "Revoking invitation…",
      statusTarget: inviteStatus,
      run: () => request(invitationRevokePath,
        invitationActionParams({room: room.id, session: scopeActor}, scopeMember, nativeShell), {
          body: {invitation_id: invitationId},
        }),
      done: async () => {
        setStatus("Invitation revoked.", inviteStatus);
        await loadPendingInvitations();
      },
    });
  }

  async function switchRoomVisibility() {
    const room = context.room();
    const actor = context.actor();
    if (busy || !scope || !room || !pool || !canManagePool()) return;
    const isPrivate = (pool.visibility ?? room.visibility) === "private";
    const targetVisibility = isPrivate ? "public" : "private";
    const wantsIndefinite = !isPrivate && Boolean(visibilityRetentionIndefinite?.checked);
    await write({
      working: "Updating room visibility…",
      statusTarget: visibilityStatus,
      run: async () => {
        let approvalId = null;
        if (wantsIndefinite) {
          if (!retentionPolicy?.policy_digest || !actor?.member_id) return {state: "conflict"};
          const approval = await request(retentionApprovePath, {}, {
            body: {member_id: actor.member_id, policy_digest: retentionPolicy.policy_digest},
          });
          if (approval.state !== "ready") return approval;
          approvalId = approval.approval_id;
        }
        const body = {
          policy_revision: pool.policy_revision,
          visibility: targetVisibility,
          ...(targetVisibility === "public"
            ? {history_policy: visibilityHistoryPolicy?.value || "since_joining"}
            : wantsIndefinite
              ? {retention_choice: "indefinite_archive", retention_approval_id: approvalId}
              : {retention_choice: "ordinary_backups"}),
        };
        return request(roomVisibilityPath, {room: room.id}, {body});
      },
      done: async () => {
        setStatus("Room is now " + targetVisibility + ".", visibilityStatus);
        await context.changed?.();
        await loadPool();
      },
    });
  }

  async function loadPool() {
    if (!scope || !poolSection) return;
    const current = scope;
    const requestNo = ++poolRead;
    poolLoading = true;
    let result;
    try {
      result = await request(trustedPoolPath, {room: current.room, session: current.actor});
    } catch {
      result = {state: "unavailable"};
    }
    if (scope !== current || requestNo !== poolRead) return;
    poolLoading = false;
    pool = result.state === "ready" ? result : null;
    if (checklistOpen && pool) {
      // Keep checklist synced with any valid owners after refresh.
      const valid = new Set(allPoolAccounts().map((a) => a.owner_id));
      for (const id of Array.from(checklistSelected)) {
        if (!valid.has(id)) checklistSelected.delete(id);
      }
    }
    render();
  }

  async function updatePoolDirectly(addOwnerIds, removeOwnerIds) {
    const room = context.room();
    if (busy || !scope || !room || !pool) return;
    if (!addOwnerIds.length && !removeOwnerIds.length) return;
    await write({
      working: "Updating trusted accounts…",
      statusTarget: poolStatus,
      run: () => request(trustedPoolUpdatePath, {room: room.id}, {
        body: {
          policy_revision: pool.policy_revision,
          add_owner_ids: addOwnerIds,
          remove_owner_ids: removeOwnerIds,
        },
      }),
      done: async () => {
        checklistOpen = false;
        checklistSelected = new Set();
        setStatus("Trusted accounts updated.", poolStatus);
        await context.changed?.();
        await loadPool();
      },
    });
  }

  async function confirmPoolProposal(prop, addOwnerIds = prop.add_owner_ids || [], removeOwnerIds = prop.remove_owner_ids || []) {
    const room = context.room();
    if (busy || !scope || !room) return;
    await write({
      working: "Confirming trusted-pool change…",
      statusTarget: poolStatus,
      run: () => request(trustedPoolConfirmPath, {room: room.id}, {
        body: {
          proposal_id: prop.proposal_id,
          policy_revision: prop.policy_revision,
          add_owner_ids: addOwnerIds,
          remove_owner_ids: removeOwnerIds,
        },
      }),
      done: async () => {
        proposalChecks.delete(prop.proposal_id);
        setStatus("Trusted accounts updated.", poolStatus);
        await context.changed?.();
        await loadPool();
      },
    });
  }

  async function rejectPoolProposal(prop) {
    const room = context.room();
    if (busy || !scope || !room) return;
    await write({
      working: "Disapproving proposal…",
      statusTarget: poolStatus,
      run: () => request(trustedPoolRejectPath, {room: room.id}, {
        body: {proposal_id: prop.proposal_id},
      }),
      done: async () => {
        proposalChecks.delete(prop.proposal_id);
        setStatus("Proposal disapproved.", poolStatus);
        await loadPool();
      },
    });
  }

  async function recoverLeadership() {
    const room = context.room();
    const memberId = recoverMember?.value;
    if (busy || !scope || !room || !memberId) return;
    await write({
      working: "Recovering room leadership…",
      statusTarget: poolStatus,
      run: () => request(recoverLeadershipPath, {room: room.id}, {body: {member_id: memberId}}),
      done: async () => {
        setStatus("Room leadership recovered.", poolStatus);
        await context.changed?.();
        await loadPool();
      },
    });
  }

  function renderLease(room, leads) {
    const parentRoom = context.rooms().find(({id}) => id === room.parent_room_id);
    const text = leaseText(room);
    const renewal = leaseWindow(room.expires_at);
    const retrying = extension !== null;
    draw(lease, JSON.stringify([parentRoom?.id, parentRoom?.name, text]), () => {
      const parent = node("p");
      parent.append("Part of ", parentRoom
        ? button(parentRoom.id, parentRoom.name, () => context.openRoom(parentRoom.id), "focus-link")
        : node("code", room.parent_room_id));
      return [parent, node("p", text)];
    });
    extendForm.hidden = !leads;
    extendSeconds.disabled = retrying;
    extend.disabled = busy || !(retrying || renewal === "due");
    leaseHint.textContent = retrying
      ? "An earlier extension is unconfirmed. Retry repeats the same request."
      : !leads
        ? "The current acting leader can renew the lease in the last 15 minutes."
        : renewal === "due"
          ? "Renewal is open until the lease expires."
          : renewal === "expired"
            ? "An expired lease cannot be renewed."
            : "Renewal opens 15 minutes before the lease expires.";
  }

  function renderChildren() {
    const available = new Set(context.rooms().map(({id}) => id));
    const entries = rows.map((child) => [child, leaseText(child), available.has(child.room_id)]);
    draw(children, JSON.stringify(entries), () => entries.length ? entries.map(([child, text, open]) => {
      const item = node("li", undefined, "focus-child");
      const summary = node("div");
      summary.append(node("strong", child.name), ...(isHidden(child) ? [hiddenLabel(node)] : []), node("small", text));
      item.append(summary, open
        ? button(child.room_id, "Open", () => context.openRoom(child.room_id), "focus-open")
        : node("small", child.room_id));
      return item;
    }) : [node("li", "No child rooms yet.", "muted")]);
    childrenMore.hidden = nextAfter === null;
    childrenStatus.textContent = "";
  }

  function memberLabel(member, members) {
    const name = member.name || member.role;
    return members.some((other) => other !== member && (other.name || other.role) === name)
      ? name + " (" + member.id.slice(0, 8) + ")" : name;
  }

  function renderInvite(room) {
    const local = new Set(room.memberships.flatMap(({session}) => context.sessions()
      .filter(({id}) => id === session).map(({member_id}) => member_id)));
    const eligible = (team || []).filter(({id}) => !local.has(id));
    const selected = inviteMember.value;
    const phase = team === undefined ? "reading" : team ? "ready" : "failed";
    draw(inviteMember, JSON.stringify([phase, eligible]), () => eligible.length ? eligible.map((member) => {
      const option = node("option", memberLabel(member, eligible));
      option.value = member.id;
      return option;
    }) : [node("option", {reading: "Reading team members…", ready: "No other team members",
      failed: "Team members are unavailable."}[phase])]);
    inviteMember.value = eligible.some(({id}) => id === selected) ? selected : eligible[0]?.id ?? "";
  }

  async function probe() {
    const current = scope;
    leadState = "checking";
    let result;
    try {
      result = await request(leadershipPath, {room: current.room, session: current.actor});
    } catch {
      result = {state: "unavailable"};
    }
    if (scope !== current) return;
    leadState = result.state === "ready" ? "leader" : result.state === "forbidden" ? "member" : "unknown";
    render();
    if (leadState === "leader" && team == null && !teamLoading) await loadTeam();
  }

  async function loadTeam() {
    const current = scope;
    const requestNo = ++teamRead;
    teamLoading = true;
    let result;
    try {
      result = await request(teamPath, {session: current.actor});
    } catch {
      result = {state: "unavailable"};
    }
    if (scope !== current || requestNo !== teamRead) return;
    teamLoading = false;
    team = result.state === "ready" && Array.isArray(result.members) ? result.members : null;
    render();
  }

  async function loadChildren(more) {
    const current = scope;
    const requestNo = ++read;
    reading = true;
    if (!more && !rows) childrenStatus.textContent = "Reading child rooms…";
    let result;
    try {
      result = await request(childPath, {room: current.room, session: current.actor, after: more ? nextAfter : null});
    } catch {
      result = {state: "unavailable"};
    }
    if (scope !== current || requestNo !== read) return;
    reading = false;
    if (result.state !== "ready" || !Array.isArray(result.rooms)) {
      if (!more) {
        rows = null;
        drawn.delete(children);
        children.replaceChildren();
        childrenStatus.textContent = result.state === "unsupported"
          ? "This connection does not list child rooms."
          : ["forbidden", "not_found"].includes(result.state)
            ? "Child rooms are unavailable to the selected session."
            : "TeamUp could not load the child rooms.";
      }
      childrenMore.hidden = true;
      return;
    }
    rows = more ? [...rows, ...result.rooms] : result.rooms;
    nextAfter = result.next_after ?? null;
    render();
  }

  function loadList() {
    return scope && rows === null && !reading && !context.room()?.parent_room_id
      ? loadChildren(false) : null;
  }

  async function write({working, run, settled, done, statusTarget, undecided, pendingMessage, finalMessage}) {
    const current = scope;
    busy = true;
    render();
    setStatus(working, statusTarget);
    try {
      let result;
      try {
        result = await run();
      } catch {
        result = {state: "unavailable"};
      }
      if (scope !== current) return;
      if (result.state === "ready") {
        settled?.(result);
        await done(result);
      } else {
        // `undecided` says whether this caller's request key stays. A caller without one
        // keeps it only while the answer is unavailable.
        const kept = undecided ? undecided(result) === true : result.state === "unavailable";
        if (!kept) settled?.(result);
        if (statusTarget === shareStatus && changed.includes(result.state)) clearOneTimeToken();
        // The promise of a repeated request belongs to a kept key alone.
        setStatus(undecided ? (kept ? pendingMessage(result) : finalMessage(result))
          : refusalReason(result) ?? failures[result.state] ?? failures.unavailable, statusTarget);
        if (changed.includes(result.state)) {
          rows = null;
          leadState = "unknown";
          await context.changed?.();
          await loadList();
        }
      }
    } finally {
      busy = false;
      render();
    }
  }

  function retryId(key) {
    if (!requestIds.has(key)) requestIds.set(key, crypto.randomUUID());
    return requestIds.get(key);
  }

  async function createChild() {
    const room = context.room();
    const actor = context.actor();
    if (busy || !scope || !actor || room.parent_room_id || create.disabled ||
        scope.actor !== actor.id || scope.member !== actor.member_id || scope.room !== room.id) return;
    const draft = {name: createName.value.trim(), history_policy: createHistory.value};
    for (const [field, key] of [[createRules, "rules"], [createProtocol, "protocol"]]) {
      if (field.value.trim()) draft[key] = field.value.trim();
    }
    if (!draft.name) {
      status.textContent = "Enter a name for the child room.";
      createName.focus();
      return;
    }
    const current = scope;
    const archive = createPrivate.checked && createIndefinite.checked;
    if (createPrivate.checked) {
      draft.visibility = "private";
      draft.retention_choice = archive ? "indefinite_archive" : "ordinary_backups";
    }
    const key = JSON.stringify([actor.id, actor.member_id, room.id, draft]);
    const body = {...draft, client_request_id: retryId(key)};
    await write({
      working: "Creating child room…",
      run: async () => {
        if (archive) {
          if (!archiveAvailable(retentionPolicy) || !actor.member_id) return {state: "conflict"};
          if (!childApprovals.has(key)) {
            const approval = await request(retentionApprovePath, {}, {
              body: {member_id: actor.member_id, policy_digest: retentionPolicy.policy_digest},
            });
            if (scope !== current || approval.state !== "ready") return approval;
            if (!approval.approval_id) return {state: "conflict"};
            childApprovals.set(key, approval.approval_id);
          }
          body.retention_approval_id = childApprovals.get(key);
        }
        return request(childPath, {room: room.id, session: actor.id}, {body});
      },
      settled: () => {
        requestIds.delete(key);
        childApprovals.delete(key);
        createIndefinite.checked = false;
        if (archive) void loadRetentionPolicy();
      },
      done: async (result) => {
        createName.value = createRules.value = createProtocol.value = "";
        createHistory.value = "since_joining";
        rows = null;
        status.textContent = result.name + " was created. Its lease ends " + localDate(result.expires_at) + ".";
        await context.changed?.();
        await loadList();
      },
    });
  }

  async function sendInvitation() {
    const room = context.room();
    const actor = context.actor();
    const member = inviteMember.value;
    if (busy || !scope || !actor || !member || !inviter(room, actor)) return;
    const key = JSON.stringify([actor.id, room.id, member]);
    const body = {
      member_id: member,
      client_request_id: retryId(key),
    };
    const name = (team || []).find(({id}) => id === member);
    await write({
      working: "Sending invitation…",
      statusTarget: inviteStatus,
      run: () => request(invitationPath, {room: room.id, session: actor.id}, {body}),
      undecided: (result) => {
        // The key stays as long as nobody knows whether the invitation arrived. The
        // queue's own word decides; every final answer discards it (client-console.md).
        const outcome = invitationOutcomes.has(result?.disposition?.state) ? result.disposition : null;
        if (outcome?.state === "never_sent") return outcome.holds_slot === true;
        if (outcome) return outcome.state === "unknown" || outcome.state === "temporary";
        // Without the queue's word, only a code that proves a final outcome ends the request.
        return !invitationFinal.has(result?.state);
      },
      pendingMessage: (result) => invitationProof(result) === "not sent"
        ? invitationNotSent + " " + retry : failures.unavailable,
      finalMessage: (result) => {
        const proof = invitationProof(result);
        if (proof === "sent") return invitationSent;
        if (proof === "not sent") return invitationNotSent;
        if (proof === "refused") {
          // The Server's own reason for a refusal stays on the page beside it.
          const why = refusalReason(result);
          return why ? invitationRefused + " " + why : invitationRefused;
        }
        // A final answer without a proof of its own says only that nobody knows.
        return "TeamUp could not confirm the request.";
      },
      settled: () => requestIds.delete(key),
      done: async () => {
        setStatus("Invitation sent to " + (name ? memberLabel(name, team) : member) + ".", inviteStatus);
        await Promise.all([loadTeam(), loadPendingInvitations()]);
      },
    });
  }

  async function extendLease() {
    const room = context.room();
    const actor = context.actor();
    if (busy || !scope || !actor || !room.expires_at) return;
    if (!extension && !leader(room, actor)) return;
    extension ??= {seconds: Number(extendSeconds.value), expected_expires_at: room.expires_at};
    const body = extension;
    await write({
      working: "Extending the lease…",
      run: () => request(leasePath, {room: room.id, session: actor.id}, {body}),
      settled: () => {
        extension = null;
      },
      done: async (result) => {
        status.textContent = "Lease extended. " + room.name + " now closes " + localDate(result.expires_at) + ".";
        await context.changed?.();
      },
    });
  }

  async function refresh({forceSettings = false} = {}) {
    if (!forceSettings && !context.active()) return;
    const room = context.room();
    const actor = context.actor();
    if (!room || !actor) {
      if (scope) clear();
      return;
    }
    if (scope?.room !== room.id || scope.actor !== actor.id ||
        scope.member !== actor.member_id || scope.visibility !== room.visibility || scope.hidden !== isHidden(room)) {
      enter(room, actor);
    }
    render();
    const leads = leader(room, actor);
    const canInvite = inviter(room, actor);
    const current = scope;
    const readShares = forceSettings && shareEligible();
    await Promise.all([
      !leads && !leadershipKnown(room) && leadState === "unknown" ? probe() : null,
      !forceSettings ? loadList() : null,
      canInvite && team == null && !teamLoading ? loadTeam() : null,
      readShares ? loadShares() : null,
      canInvite && forceSettings && !invitesLoading ? loadPendingInvitations() : null,
      poolSection && (forceSettings || pool === null) && !poolLoading ? loadPool() : null,
      (forceSettings || createPrivate.checked) && retentionPolicy === null && !retentionLoading ? loadRetentionPolicy() : null,
    ]);
    // A deputy can learn their authority from the pool read on first open.
    if (forceSettings && scope === current && !readShares && shareEligible()) await loadShares();
  }

  function reset() {
    clear();
    pool = null;
    poolLoading = false;
    pendingInvites = null;
    invitesLoading = false;
    status.textContent = "";
    if (poolStatus) poolStatus.textContent = "";
    if (inviteStatus) inviteStatus.textContent = "";
    if (visibilityStatus) visibilityStatus.textContent = "";
  }

  extendForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    await extendLease();
  });
  childrenMore.addEventListener("click", () => loadChildren(true));
  inviteForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    await sendInvitation();
  });
  poolEditToggle?.addEventListener("click", () => openChecklist());
  poolChecklistCancel?.addEventListener("click", () => closeChecklist());
  poolChecklistForm?.addEventListener("submit", async (event) => {
    event.preventDefault();
    const {addOwnerIds, removeOwnerIds} = checklistDiff();
    await updatePoolDirectly(addOwnerIds, removeOwnerIds);
  });
  poolContextRemove?.addEventListener("click", async () => {
    const ownerId = contextTargetOwnerId;
    closePoolContextMenu();
    if (ownerId) await updatePoolDirectly([], [ownerId]);
  });
  recoverBtn?.addEventListener("click", () => recoverLeadership());
  visibilityForm?.addEventListener("submit", async (event) => {
    event.preventDefault();
    await switchRoomVisibility();
  });
  createPrivate.addEventListener("change", () => {
    createIndefinite.checked = false;
    if (createPrivate.checked && !retentionPolicy && !retentionLoading) return loadRetentionPolicy();
    render();
  });
  createForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    await createChild();
  });

  return {refresh, reset, closePoolContextMenu, clearOneTimeToken};
}

function archiveAvailable(policy) {
  return policy?.indefinite_archive_available === true && Boolean(
    policy.destination && policy.policy_summary && policy.policy_digest && policy.ordinary_backup_summary);
}

function disclosure(policy) {
  const ordinary = "Ordinary backups apply by default. The production copy expires 24 hours after closure. ";
  if (!policy) return ordinary + "Backup policy details are unavailable.";
  return ordinary + policy.ordinary_backup_summary + (archiveAvailable(policy)
    ? " Indefinite archive: " + policy.policy_summary + " Destination: " + policy.destination
    : " Indefinite archive is unavailable.");
}

export function creationRetentionDialog({get, node, request, sessions}) {
  const dialog = get("creation-retention");
  const picker = get("retention-session");
  const approve = get("retention-approve");
  const details = get("retention-disclosure");
  const status = get("retention-status");
  const result = get("retention-result");
  const id = get("retention-id");
  let selected = null;

  function clear() {
    selected = null;
    approve.disabled = true;
    result.hidden = true;
    details.textContent = status.textContent = id.value = "";
  }

  function close() {
    clear();
    if (dialog.open) dialog.close();
  }

  function ready() {
    return sessions().filter((s) => s.state === "ready" && s.member_id);
  }

  function observe() {
    if (selected && !ready().some((s) => s.id === selected.session && s.member_id === selected.member)) close();
  }

  function open() {
    if (dialog.open) return;
    clear();
    const options = ready().map((s) => {
      const option = node("option", s.label + " · " + s.member_id);
      option.value = s.id;
      return option;
    });
    const prompt = node("option", "Choose a session");
    prompt.value = "";
    picker.replaceChildren(prompt, ...options);
    picker.value = "";
    if (!options.length) status.textContent = "Register a session first.";
    dialog.showModal();
  }

  picker.addEventListener("change", async () => {
    clear();
    const actor = ready().find((s) => s.id === picker.value);
    if (!actor) return;
    const current = {session: actor.id, member: actor.member_id};
    selected = current;
    status.textContent = "Loading retention policy…";
    const policy = await request(retentionPolicyPath, {session: actor.id}).catch(() => ({state: "unavailable"}));
    if (current !== selected) return;
    status.textContent = "";
    details.textContent = disclosure(policy.state === "ready" ? policy : null);
    if (policy.state === "ready" && archiveAvailable(policy)) {
      current.digest = policy.policy_digest;
      approve.disabled = false;
    }
  });
  approve.addEventListener("click", async () => {
    observe();
    const current = selected;
    if (approve.disabled || !current?.digest) return;
    approve.disabled = true;
    status.textContent = "Requesting approval…";
    const response = await request(retentionApprovePath, {}, {
      body: {member_id: current.member, policy_digest: current.digest},
    }).catch(() => ({state: "unavailable"}));
    if (current !== selected) return;
    if (response.state !== "ready" || !response.approval_id) {
      status.textContent = "Approval unavailable. Check your sign-in and reselect the session to review the current policy.";
      return;
    }
    result.hidden = false;
    id.value = response.approval_id;
    status.textContent = "Copy this ID only to the selected agent before " + localDate(response.expires_at) + ".";
    id.select();
  });
  dialog.addEventListener("close", clear);
  return {open, close, observe};
}
