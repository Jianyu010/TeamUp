const leadershipPath = "/api/room-leadership";
const childPath = "/api/child-rooms";
const invitationPath = "/api/room-invitations";
const leasePath = "/api/room-lease";
const teamPath = "/api/team";
const trustedPoolPath = "/api/room-trusted-pool";
const trustedPoolProposalPath = "/api/room-trusted-pool/proposals";
const trustedPoolConfirmPath = "/api/room-trusted-pool/confirm";
const recoverLeadershipPath = "/api/room-recover-leadership";
const noticeWindow = 15 * 60_000;
const reasons = {
  leader_profile: "Leadership role",
  same_owner: "Same account",
  recent_activity: "Recent room activity",
};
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
  unavailable: "TeamUp could not confirm the request. A retry repeats the same request.",
};
const changed = ["conflict", "forbidden", "not_found", "membership_changed", "room_archived",
  "member_retired", "not_registered", "unauthorized"];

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
  const poolSection = get("focus-pool-section");
  const poolList = get("focus-pool-list");
  const poolForm = get("focus-pool-form");
  const poolAddSelect = get("focus-pool-add");
  const poolProposeBtn = get("focus-pool-propose");
  const poolProposals = get("focus-pool-proposals");
  const poolHint = get("focus-pool-hint");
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
  const regions = [lease, children, inviteMember];
  const drawn = new WeakMap();
  const requestIds = new Map();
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

  function clear() {
    read++;
    teamRead++;
    scope = null;
    rows = null;
    nextAfter = null;
    reading = false;
    team = undefined;
    teamLoading = false;
    extension = null;
    leadState = "unknown";
    regions.forEach((region) => drawn.delete(region));
    children.replaceChildren();
    childrenStatus.textContent = "";
    inviteMember.replaceChildren();
    inviteMember.value = "";
  }

  function enter(room, actor) {
    clear();
    scope = {room: room.id, actor: actor.id};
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

  function inviter(room, actor) {
    const membership = room.memberships.find(({session}) => session === actor.id);
    return canInviteToRoom(room, actor, membership) || (pool?.can_invite === true) || leadState === "leader";
  }

  function render() {
    if (!scope) return;
    const room = context.room();
    const actor = context.actor();
    if (room?.id !== scope.room || actor?.id !== scope.actor) return;
    const leads = leader(room, actor);
    const canInvite = inviter(room, actor);
    const child = Boolean(room.parent_room_id);
    leaseSection.hidden = !child;
    childrenSection.hidden = child;
    createSection.hidden = child;
    if (child) renderLease(room, leads);
    create.disabled = busy;
    inviteForm.hidden = !canInvite;
    inviteHint.textContent = canInvite ? "" : "Only the current trusted leader or trusted deputy can send invitations.";
    if (canInvite) renderInvite(room);
    invite.disabled = busy || !canInvite || !inviteMember.value;
    if (poolSection) renderPool(room);
    if (rows) renderChildren();
  }

  function renderPool(room) {
    if (!poolSection) return;
    if (!pool) {
      poolSection.hidden = true;
      return;
    }
    poolSection.hidden = false;
    const accounts = Array.isArray(pool.accounts) ? pool.accounts : [];
    const candidates = Array.isArray(pool.candidate_accounts) ? pool.candidate_accounts : [];
    const proposals = Array.isArray(pool.pending_proposals) ? pool.pending_proposals : [];
    if (poolList) {
      draw(poolList, JSON.stringify([pool.policy_revision, accounts, pool.can_propose]), () =>
        accounts.length ? accounts.map((acct) => {
          const item = node("li", undefined, "focus-pool-item");
          const label = acct.username + (acct.enabled ? "" : " (disabled)");
          item.append(node("span", label));
          if (pool.can_propose) {
            item.append(button("rm-" + acct.owner_id, "Propose remove", () => proposePoolChange([], [acct.owner_id]), "focus-pool-remove"));
          }
          return item;
        }) : [node("li", "No trusted human accounts (privileged roles vacant).", "muted")]
      );
    }
    if (poolForm) {
      poolForm.hidden = !pool.can_propose || candidates.length === 0;
      if (poolAddSelect && !poolForm.hidden) {
        const selected = poolAddSelect.value;
        draw(poolAddSelect, JSON.stringify(candidates), () => candidates.map((acct) => {
          const option = node("option", acct.username);
          option.value = acct.owner_id;
          return option;
        }));
        poolAddSelect.value = candidates.some(({owner_id}) => owner_id === selected) ? selected : candidates[0]?.owner_id ?? "";
      }
      if (poolProposeBtn) poolProposeBtn.disabled = busy || !poolAddSelect?.value;
    }
    if (poolProposals) {
      draw(poolProposals, JSON.stringify(proposals), () => proposals.map((prop) => {
        const item = node("li", undefined, "focus-pool-proposal");
        const changes = [];
        if (prop.add_accounts?.length) changes.push("Add: " + prop.add_accounts.map((a) => a.username).join(", "));
        if (prop.remove_accounts?.length) changes.push("Remove: " + prop.remove_accounts.map((a) => a.username).join(", "));
        item.append(node("strong", changes.join(" · ") || "Trusted pool change"));
        for (const line of prop.consequences || []) {
          item.append(node("p", line, "muted"));
        }
        item.append(node("small", "Expires " + localDate(prop.expires_at)));
        item.append(button("confirm-" + prop.proposal_id, "Confirm pool change", () => confirmPoolProposal(prop), "focus-pool-confirm"));
        return item;
      }));
    }
    if (poolHint) {
      poolHint.textContent = "Policy revision " + String(pool.policy_revision) +
        (pool.can_propose ? " · Proposals require your human account confirmation." : "");
    }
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
    render();
  }

  async function proposePoolChange(addOwnerIds, removeOwnerIds) {
    const room = context.room();
    const actor = context.actor();
    if (busy || !scope || !actor || !pool) return;
    await write({
      working: "Creating trusted-pool proposal…",
      run: () => request(trustedPoolProposalPath, {room: room.id, session: actor.id}, {
        body: {
          policy_revision: pool.policy_revision,
          add_owner_ids: addOwnerIds,
          remove_owner_ids: removeOwnerIds,
        },
      }),
      done: async () => {
        status.textContent = "Pool change proposed. Confirm below as the lead's signed-in human.";
        await loadPool();
      },
    });
  }

  async function confirmPoolProposal(prop) {
    const room = context.room();
    if (busy || !scope || !room) return;
    await write({
      working: "Confirming trusted-pool change…",
      run: () => request(trustedPoolConfirmPath, {room: room.id}, {
        body: {
          proposal_id: prop.proposal_id,
          policy_revision: prop.policy_revision,
          add_owner_ids: prop.add_owner_ids || [],
          remove_owner_ids: prop.remove_owner_ids || [],
        },
      }),
      done: async () => {
        status.textContent = "Trusted pool updated.";
        await loadPool();
        await context.changed?.();
      },
    });
  }

  async function recoverLeadership() {
    const room = context.room();
    const memberId = recoverMember?.value;
    if (busy || !scope || !room || !memberId) return;
    await write({
      working: "Recovering room leadership…",
      run: () => request(recoverLeadershipPath, {room: room.id}, {body: {member_id: memberId}}),
      done: async () => {
        status.textContent = "Room leadership recovered.";
        await loadPool();
        await context.changed?.();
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
      summary.append(node("strong", child.name), node("small", text));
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

  async function write({working, run, settled, done}) {
    const current = scope;
    busy = true;
    render();
    status.textContent = working;
    try {
      let result;
      try {
        result = await run();
      } catch {
        result = {state: "unavailable"};
      }
      if (scope !== current) return;
      if (result.state === "ready") {
        settled();
        await done(result);
      } else {
        if (result.state !== "unavailable") settled();
        status.textContent = failures[result.state] ?? failures.unavailable;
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
    if (busy || !scope || !actor || room.parent_room_id) return;
    const draft = {name: createName.value.trim(), history_policy: createHistory.value};
    for (const [field, key] of [[createRules, "rules"], [createProtocol, "protocol"]]) {
      if (field.value.trim()) draft[key] = field.value.trim();
    }
    if (!draft.name) {
      status.textContent = "Enter a name for the child room.";
      createName.focus();
      return;
    }
    const key = JSON.stringify([actor.id, room.id, draft]);
    const body = {...draft, client_request_id: retryId(key)};
    await write({
      working: "Creating child room…",
      run: () => request(childPath, {room: room.id, session: actor.id}, {body}),
      settled: () => requestIds.delete(key),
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
    const body = {member_id: member, client_request_id: retryId(key)};
    const name = (team || []).find(({id}) => id === member);
    await write({
      working: "Sending invitation…",
      run: () => request(invitationPath, {room: room.id, session: actor.id}, {body}),
      settled: () => requestIds.delete(key),
      done: async () => {
        status.textContent = "Invitation sent to " + (name ? memberLabel(name, team) : member) + ".";
        await loadTeam();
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

  async function refresh() {
    if (!context.active()) return;
    const room = context.room();
    const actor = context.actor();
    if (!room || !actor) {
      if (scope) clear();
      return;
    }
    if (scope?.room !== room.id || scope.actor !== actor.id) enter(room, actor);
    render();
    const leads = leader(room, actor);
    const canInvite = inviter(room, actor);
    await Promise.all([
      !leads && !leadershipKnown(room) && leadState === "unknown" ? probe() : null,
      loadList(),
      canInvite && team == null && !teamLoading ? loadTeam() : null,
      poolSection && pool === null && !poolLoading ? loadPool() : null,
    ]);
  }

  function reset() {
    clear();
    pool = null;
    poolLoading = false;
    status.textContent = "";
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
  poolForm?.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (poolAddSelect?.value) await proposePoolChange([poolAddSelect.value], []);
  });
  recoverBtn?.addEventListener("click", () => recoverLeadership());
  createForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    await createChild();
  });

  return {refresh, reset};
}
