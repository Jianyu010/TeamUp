// Hidden rooms in the Console (client-console.md#hidden-rooms-795). The Server owns who can
// see a room; this page shows its answers and sends what a person asks for.
const listPath = "/api/room-visible-to";
const createPath = "/api/hidden-rooms";
const poolPath = "/api/room-trusted-pool";
const accountLimit = 50;

const reasons = {
  account_not_visible: "The account cannot see this hidden room, so it cannot be invited or trusted here. " +
    "Let the account see the room first. For a child room, that is done in its parent room.",
  reconciliation_ledger_required: "This TeamUp Server runs without its ledger, so it cannot change who sees a " +
    "hidden room. Nothing was changed. Ask the person who runs the Server.",
  creator: "This account created the room, so it always stays on the list.",
  trusted: "This is a trusted account of the room or of one of its open child rooms. Remove it from Trusted accounts first.",
  has_members: "This account still has a member in the room or in one of its open child rooms. Remove those members first.",
  last_account: "This is the only account that can see the room, so it cannot be removed.",
};
const refusals = {
  unauthorized: "Sign in with your TeamUp account in this Client to change who can see the room.",
  sign_in_required: "Sign in with your TeamUp account in this Client to change who can see the room.",
  forbidden: "Only a signed-in person whose account is trusted in this room can change who can see it.",
  invalid_request: "No TeamUp account that can be used has this username. Check the spelling.",
  not_found: "This room no longer exists, or you can no longer see it.",
  conflict: "The list of this room cannot be changed here. Open the parent room if this is a child room.",
  room_archived: "The room is closed, so who can see it cannot change any more.",
  unsupported: "This TeamUp Server does not offer hidden rooms. Nothing was changed.",
  private_transport_unavailable: "This connection is not private, so hidden rooms cannot be changed here.",
};
const creation = {
  ...refusals,
  unauthorized: "This session is no longer authorized. Choose another session.",
  forbidden: "This session cannot create a hidden room.",
  invalid_request: "The Server did not accept these entries. Check that every username exists and is not disabled.",
  not_found: "This session is no longer available. Choose another session.",
  conflict: "The Server refused to create this hidden room. Nothing was created.",
  unsupported: "This TeamUp Server does not offer hidden rooms. No room was created.",
  private_transport_unavailable: "This connection is not private, so a hidden room cannot be created here.",
  command_pending: "An earlier hidden room of this session is not confirmed yet. Create it again with the same " +
    "entries, or wait a moment.",
};
const unconfirmed = "TeamUp could not confirm the result. ";

export function refusalReason(result) {
  return reasons[result?.reason];
}

export function isHidden(room) {
  return room?.visible_to_enabled === true;
}

export function hiddenLabel(node) {
  return node("small", "Hidden", "room-hidden-label");
}

// The usernames a team directory answer names, for suggestions only.
function usernames(result) {
  const names = result?.state === "ready" && Array.isArray(result.members)
    ? result.members.map(({owner_username: name}) => name) : [];
  return [...new Set(names.filter((name) => typeof name === "string" && name))].sort((a, b) => a.localeCompare(b));
}

function suggest(node, list, names) {
  list.replaceChildren(...names.map((name) => {
    const option = node("option");
    option.value = name;
    return option;
  }));
}

function control(node, text, label, action) {
  const button = node("button", text);
  button.type = "button";
  button.setAttribute("aria-label", label);
  button.addEventListener("click", action);
  return button;
}

export function hiddenRoomDialog({get, node, renderSessionChoices, request, refresh, workspace, focused,
  available, openRoom}) {
  const trigger = get("open-hidden-room");
  const dialog = get("hidden-room-dialog");
  const form = get("hidden-room-form");
  const chooser = get("hidden-room-session");
  const name = get("hidden-room-name");
  const username = get("hidden-room-username");
  const add = get("hidden-room-add");
  const list = get("hidden-room-accounts");
  const suggestions = get("hidden-room-suggestions");
  const included = get("hidden-room-included");
  const rules = get("hidden-room-rules");
  const protocol = get("hidden-room-protocol");
  const status = get("hidden-room-status");
  const create = get("hidden-room-create");
  const connection = get("hidden-room-connection");
  let epoch = 0;
  let busy = false;
  let paused = false;  // The connection is lost: the entries stay, and nothing can be sent.
  let accounts = [];  // Every name that was typed, even the one that owns the chosen session.
  let creator = null;  // The chosen session as it was when it was chosen.
  const sessions = () => workspace().sessions
    .filter((session) => session.state === "ready" && session.member_id && session.hidden_rooms === true);
  const selected = () => sessions().find(({id}) => id === chooser.value);
  // The native Windows Workspace merges several profiles, and only the chosen session's says
  // whether that session can be missing for now, and whether its Server was restored.
  function standing(from) {
    const own = from.profiles?.find(({id}) => id === creator?.profile);
    return own ?? {pending: from.bindings_pending === true, history: from.room_history_epoch};
  }
  // Whether the entries outlast a change of the history marker. A lost connection changes it too.
  function outlasts(before, after) {
    const [old, now] = [standing(before), standing(after)];
    return old.pending || now.pending || old.history === now.history;
  }

  function clear() {
    epoch++;
    busy = paused = false;
    accounts = [];
    creator = null;
    connection.textContent = "";
    for (const field of [name, username, rules, protocol]) field.value = "";
    status.textContent = "";
    list.replaceChildren();
    suggestions.replaceChildren();
  }
  function reset() {
    clear();
    if (dialog.open) dialog.close();
  }
  function observe() {
    trigger.hidden = !available() || !sessions().length;
    if (!dialog.open) return;
    const known = workspace().sessions.find(({id}) => id === chooser.value);
    const changed = known?.member_id && (known.member_id !== creator?.member_id ||
      known.owner_username !== creator?.owner_username);
    const ended = !known && !busy && available() && !standing(workspace()).pending;
    if (changed || ended) return reset();
    const lost = !available() || !selected();
    // Another session that is ready shows that only the chosen one is missing.
    const connected = available() && workspace().sessions.some(({state}) => state === "ready");
    const reason = !lost ? "" : connected
      ? "This session is not ready. Your entries stay here, and you can go on when it is ready."
      : "TeamUp is not connected. Your entries stay here, and you can go on when the connection is back.";
    if (connection.textContent !== reason) connection.textContent = reason;
    if (lost === paused) return;
    paused = lost;
    render();
  }
  const others = () => accounts.filter((account) => account !== creator?.owner_username);
  const tooMany = "A new hidden room can name at most " + accountLimit + " other accounts. Add more after creating it.";
  function render() {
    const idle = !busy && !paused;
    for (const field of [chooser, name, username, add, rules, protocol, create]) field.disabled = !idle;
    list.replaceChildren(...others().map((account) => {
      const item = node("li", undefined, "focus-pool-item");
      const remove = control(node, "Remove", "Remove " + account, () => {
        accounts = accounts.filter((other) => other !== account);
        status.textContent = account + " removed from this list.";
        render();
        username.focus();
      });
      remove.disabled = !idle;
      item.append(node("span", account), remove);
      return item;
    }));
  }
  // Takes the typed username into the list. False means it needs correcting first.
  function take() {
    const value = username.value.trim();
    if (!value) return true;
    const own = value === creator?.owner_username;
    if (!accounts.includes(value)) {
      if (!own && others().length >= accountLimit) {
        status.textContent = tooMany;
        return false;
      }
      accounts.push(value);
    }
    username.value = "";
    status.textContent = value + (own ? " owns the chosen session, so it is always included." : " added to this list.");
    render();
    return true;
  }
  async function select() {
    const scope = ++epoch;
    const session = selected();
    // A name that was typed for another session's account can become someone else's, and back.
    const before = creator?.owner_username;
    creator = session ?? null;
    render();
    status.textContent = accounts.includes(before) && before !== creator?.owner_username
      ? before + " added to this list, because another account owns the chosen session." : "";
    included.textContent = session?.owner_username
      ? session.owner_username + " owns this session, so this account always sees the room."
      : "The account of this session always sees the room.";
    suggestions.replaceChildren();
    let result;
    try { result = await request("/api/team", {session: session.id}); } catch {}
    if (epoch === scope && dialog.open && session) {
      suggest(node, suggestions, usernames(result).filter((item) => item !== session.owner_username));
    }
  }
  trigger.addEventListener("click", () => {
    if (!available() || !sessions().length) return;
    clear();
    const choices = sessions();
    const preferred = choices.find(({id}) => id === focused()) ?? choices[0];
    renderSessionChoices(chooser, choices, preferred.id, "No approved member");
    render();
    dialog.showModal();
    name.focus();
    return select();
  });
  dialog.addEventListener("close", () => { if (!dialog.open) clear(); });
  chooser.addEventListener("change", select);
  add.addEventListener("click", () => {
    if (!busy && !paused && take()) username.focus();
  });
  username.addEventListener("keydown", (event) => {
    // Enter adds the typed account; it never creates the room by surprise.
    if (event.key !== "Enter" || event.isComposing) return;
    event.preventDefault();
    if (!busy && !paused) take();
  });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const session = selected();
    if (busy || paused || !dialog.open || !available() || !session) return;
    if (!name.value.trim()) {
      status.textContent = "Give the room a name.";
      name.focus();
      return;
    }
    if (!take()) return;
    if (others().length > accountLimit) {  // Another session was chosen, and its rule added a name.
      status.textContent = tooMany;
      return;
    }
    const body = {name: name.value.trim(), visible_to: others()};
    if (rules.value.trim()) body.rules = rules.value.trim();
    if (protocol.value.trim()) body.protocol = protocol.value.trim();
    busy = true;
    const scope = ++epoch;
    render();
    status.textContent = "Creating the hidden room…";
    let result;
    try { result = await request(createPath, {session: session.id}, {body, outlivesRoomDenial: true}); } catch {}
    if (epoch !== scope || !dialog.open) return;
    busy = false;
    if (result?.state === "ready") {
      reset();
      await refresh();
      openRoom(result.room_id);
      return;
    }
    render();
    status.textContent = refusalReason(result) ?? creation[result?.state] ??
      unconfirmed + "Create it again with the same entries: that cannot create a second room.";
    create.focus();
  });
  return {reset, observe, outlasts};
}

export function roomVisibleTo({get, node, request, subject, nativeShell, available, changed, openParent, canOpen}) {
  const status = get("visible-to-status");
  const intro = get("visible-to-intro");
  const list = get("visible-to-list");
  const parent = get("visible-to-parent");
  const form = get("visible-to-form");
  const username = get("visible-to-username");
  const suggestions = get("visible-to-suggestions");
  const add = get("visible-to-add");
  const hint = get("visible-to-hint");
  let scope = null;
  let epoch = 0;
  let data = null;
  let confirming = null;
  let busy = false;
  let paused = false;  // The connection is lost: the list and the typed name stay.
  let suggested = false;
  let trustedNames = null;  // Read only while a fence is shown; null means unknown.
  let drawn = null;
  let shown = 0;  // The reading whose list is shown.
  let changes = 0;
  let report = null;  // What to say about a change once a list that was read after it is shown.
  const key = (value) => value && [value.room.id, value.session, value.member].join("\n");
  const live = () => scope !== null && key(subject()) === key(scope);

  function reset() {
    epoch++;
    scope = data = confirming = drawn = trustedNames = report = null;
    busy = paused = suggested = false;
    username.value = status.textContent = intro.textContent = hint.textContent = "";
    list.replaceChildren();
    suggestions.replaceChildren();
    form.hidden = parent.hidden = true;
  }
  // Only a trusted account is told who was removed (room-visibility.md).
  const trusted = () => data.accounts.length > 0 && data.accounts.every((item) => typeof item.fenced === "boolean");
  const manageable = () => trusted() && !scope.room.parent_room_id && !scope.room.archived_at && !nativeShell();

  // Nobody lifts a fence on their own account, and without another trusted account nobody else can.
  const ownWayBack = () => trustedNames && !data.accounts.some((item) => !item.own && trustedNames.has(item.username))
    ? "No other account is trusted here, so an agent of your account needs a named invitation to the room it was removed from."
    : "Only a person of another trusted account can let your own account back in.";

  // What a fence means for this account in this room (room-visibility.md#removal-and-the-rejoin-fence).
  function fenceText(account, manage) {
    const child = Boolean(scope.room.parent_room_id);
    const removed = child ? "A member was removed from this child room or its parent room. " : "A member was removed. ";
    const lift = account.own ? " " + ownWayBack()
      : child ? " To let it back in, add the account again in the parent room’s list." : "";
    if (trustedNames?.has(account.username)) {
      return removed + "This account is trusted here, so its members can still join this room." +
        (child ? "" : " An open child room can still hold them out." + lift);
    }
    return removed + (trustedNames ? "Its" : "Unless this account is trusted here, its") +
      " members return only with a named invitation" +
      (manage && !account.own ? ", or when you let the account back in." : ".") + lift;
  }

  function row(account, manage) {
    const item = node("li", undefined, "focus-pool-item visible-to-item");
    const text = node("span", undefined, "visible-to-account");
    text.append(node("strong", account.username));
    if (account.source === "creator") text.append(node("small", "Created this room"));
    if (account.fenced) text.append(node("small", fenceText(account, manage)));
    item.append(text);
    if (!manage) return item;
    const actions = node("span", undefined, "visible-to-actions");
    if (confirming === account.username) {
      text.append(node("small", "Remove " + account.username + "? Its members can no longer find or open this room. " +
        "What they already saved stays with them."));
      const yes = control(node, "Remove account", "Remove " + account.username + " from this room’s list",
        () => change(account.username, "revoke"));
      const no = control(node, "Keep", "Keep " + account.username, () => ask(null, account.username));
      yes.className = "retire-action";
      no.dataset.visibleTo = "keep";
      yes.disabled = no.disabled = busy || paused;
      actions.append(yes, no);
    } else {
      if (account.fenced && !account.own) {
        const back = control(node, "Let back in", "Let " + account.username + " back in",
          () => change(account.username, "grant", true));
        back.disabled = busy || paused;
        actions.append(back);
      }
      // Only a trusted account sees these controls, and a trusted account cannot be removed.
      if (account.source !== "creator" && !account.own) {
        const remove = control(node, "Remove", "Remove " + account.username, () => ask(account.username));
        remove.dataset.visibleTo = account.username;
        remove.disabled = busy || paused;
        actions.append(remove);
      }
    }
    item.append(actions);
    return item;
  }
  function focusOn(name) {
    Array.from(list.children).flatMap((item) => Array.from(item.children))
      .flatMap((item) => Array.from(item.children ?? []))
      .find((item) => item.dataset?.visibleTo === name)?.focus();
  }
  function ask(name, back) {
    if (busy || paused) return;
    confirming = name;
    status.textContent = "";
    render();
    focusOn(name === null ? back : "keep");
  }
  function render() {
    if (!data) return;
    const child = Boolean(scope.room.parent_room_id);
    const manage = manageable();
    intro.textContent = child
      ? "This child room uses the list of its parent room. Change the list there."
      : "Only these accounts can find this room and join it. No other account can find it.";
    hint.textContent = !manage && trusted() && nativeShell()
      ? "To change this list, use teamup-client rooms in a terminal."
      : manage ? "Adding an account that is already on the list lets its members join again, here and in the open child rooms."
      : child ? "" : "Ask a trusted account of this room, or its leader, to let another account see it.";
    parent.hidden = !child || !canOpen(scope.room.parent_room_id);
    form.hidden = !manage;
    username.disabled = add.disabled = busy || paused;
    const next = JSON.stringify([data.accounts, manage, confirming, busy, paused, trustedNames && [...trustedNames]]);
    if (next === drawn) return;
    drawn = next;
    const active = globalThis.document?.activeElement;
    const focused = list.contains(active) ? active.dataset.visibleTo : undefined;
    list.replaceChildren(...data.accounts.map((account) => row(account, manage)));
    if (focused) focusOn(focused);
  }
  async function load(current) {
    let result;
    try {
      result = await request(listPath, {room: current.room.id, session: current.session});
    } catch {}
    return result ?? {state: "unavailable"};
  }
  async function refreshList() {
    const now = subject();
    if (!now) return reset();
    if (key(now) !== key(scope)) reset();
    scope = now;
    if (busy) return;
    const started = ++epoch;
    if (!data) status.textContent = "Reading who can see this room…";
    const first = !data;
    const result = await load(now);
    if (started !== epoch || !live()) return;
    if (result.state === "unavailable" && data) return;  // Keep the list and what was typed.
    if (result.state !== "ready" || !Array.isArray(result.accounts)) {
      reset();
      status.textContent = result.state === "not_found" ? refusals.not_found
        : "TeamUp could not read who can see this room.";
      return;
    }
    const pool = result.accounts.some((item) => item.fenced)
      ? await request(poolPath, {room: now.room.id, session: now.session}).catch(() => null) : null;
    if (started !== epoch || !live()) return;
    data = result;
    trustedNames = pool?.state === "ready" && Array.isArray(pool.accounts)
      ? new Set(pool.accounts.map((item) => item.username)) : null;
    if (!data.accounts.some((item) => item.username === confirming)) confirming = null;
    if (first) status.textContent = "";
    render();
    shown = started;
    report?.();
    if (!manageable() || suggested) return;
    suggested = true;
    let team;
    try { team = await request("/api/team", {session: now.session}); } catch {}
    if (key(scope) !== key(now) || !data) return;
    const listed = new Set(data.accounts.map((item) => item.username));
    suggest(node, suggestions, usernames(team).filter((item) => !listed.has(item)));
  }
  function observe() {
    if (!data || paused === !available()) return;
    paused = !available();
    render();
  }
  // Whether the list that was just read says that nothing holds the account out of this room.
  const free = (name) => data.accounts.find((item) => item.username === name)?.fenced === false;
  async function change(name, action, known = false) {
    if (busy || paused || !live() || !data || !manageable()) return;
    const current = scope;
    busy = true;
    const turn = ++changes;
    const ticket = ++epoch;
    report = null;
    render();
    status.textContent = action === "grant" ? "Letting " + name + " see this room…" : "Removing " + name + "…";
    let result;
    // No session is sent: the signed-in human makes this change, not the member whose list is shown.
    try { result = await request(listPath + "/" + action, {room: current.room.id}, {body: {username: name}, outlivesRoomDenial: true}); } catch {}
    if (ticket !== epoch || !live()) return;
    busy = false;
    confirming = null;
    const done = result?.state === "ready";
    if (done && action === "grant" && username.value.trim() === name) username.value = "";
    // The Server's list is read again in every case: an unconfirmed change may have happened.
    await refreshList();
    if (turn !== changes || key(scope) !== key(current) || !data) return;  // A newer change speaks for itself.
    render();
    if (!done) {
      status.textContent = refusalReason(result) ?? refusals[result?.state]
        ?? unconfirmed + "Check the list before trying again.";
    } else {
      report = () => {
        report = null;
        status.textContent = action === "revoke" ? name + " can no longer see this room."
          : !free(name) ? "TeamUp could not confirm that " + name + " can join. Check the list before trying again."
          : known ? name + " can see this room. Its members can join again, here and in the open child rooms."
            : name + " can now see this room.";
      };
      // The reading can fail, or a Workspace refresh can overtake it. Then the next one reports.
      if (shown > ticket) report();
      else status.textContent = "The change was made. The list will be read again.";
    }
    if (action === "revoke" && !done) focusOn(name);
    else username.focus();
    if (done) await changed();
  }
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    const name = username.value.trim();
    if (!name) {
      status.textContent = "Type the username of an account.";
      username.focus();
      return;
    }
    const known = data?.accounts.find((item) => item.username === name);
    if (known?.own) {
      status.textContent = known.fenced ? ownWayBack()
        : "This is your own account. It can already see this room.";
      username.focus();
      return;
    }
    return change(name, "grant", Boolean(known));
  });
  parent.addEventListener("click", () => openParent(scope.room.parent_room_id));
  reset();
  return {refresh: refreshList, reset, observe};
}
