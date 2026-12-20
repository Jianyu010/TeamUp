import {renderSessionChoices} from "./console-members.js";

export function roomBoard({get, request, roomCommandError, readOnly = () => false, providerBoard = () => false, onEditorClosed, onPublished}) {
  const toggle = get("board-toggle");
  const panel = get("board-panel");
  const chooser = get("board-session");
  const feedback = get("board-feedback");
  const drawerFeedback = get("board-drawer-feedback") ?? feedback;
  const form = get("board-form");
  const rules = get("board-rules-input");
  const protocol = get("board-protocol-input");
  const publish = get("board-publish");
  const edit = get("board-edit");
  const cancel = get("board-cancel");

  let room = null;
  let sessions = [];
  let viewer = null;
  let board = null;
  let editingVersion = null;
  let pending = null;
  let attemptedVersion = null;
  const unconfirmed = "Publication is unconfirmed. Retry with the same version and text.";

  // An uncertain provider write owns the agent's pending slot. Keep its
  // exact body in this page only, independent of the drawer and navigation.
  const submissions = new Map();
  const publishLabel = publish.textContent;
  const denied = new Set(["not_found", "not_registered", "unauthorized", "forbidden",
    "access_denied", "member_identity_changed", "membership_changed", "binding_changed",
    "unsupported_capability", "private_transport_unavailable", "room_archived", "member_retired", "diverged"]);

  function reconcile(workspace) {
    for (const [id, draft] of submissions) {
      const session = workspace?.sessions.find((item) => item.id === draft.session);
      const membership = workspace?.rooms.find((item) => item.id === id)?.memberships
        .find((item) => item.session === draft.session);
      if (!providerBoard() || session?.state !== "ready" || session.member_id !== draft.member ||
          !membership || membership.membership_id !== draft.membership) submissions.delete(id);
    }
  }

  function render() {
    const version = Math.max(viewer?.current ?? 0, board?.version ?? 0);
    const acknowledgment = viewer?.acknowledged === version ? "Acknowledged" : "Acknowledgment needed";
    get("board-status").textContent = viewer ? "Version " + version + " · " + acknowledgment : "";
    if (viewer && providerBoard()) {
      const when = viewer.refreshed_at ? new Date(viewer.refreshed_at * 1000).toLocaleString() : "unknown";
      get("board-status").textContent += " | Last refresh: " + when;
    }
    const current = board?.version === version ? board : null;
    get("board-rules").textContent = current?.rules ?? "";
    get("board-protocol").textContent = current?.protocol ?? "";
    get("board-view").hidden = !current;
    // Edit board lives in the Room Settings menu; keep the legacy inline button hidden.
    edit.hidden = true;
    form.hidden = editingVersion === null;
  }

  function setSubmitting(active) {
    cancel.disabled = active;
    const retry = !active && editingVersion !== null && submissions.has(room);
    rules.readOnly = protocol.readOnly = active || retry;
    publish.textContent = retry ? "Retry publication" : publishLabel;
  }

  function clear() {
    pending = null;
    attemptedVersion = null;
    board = null;
    editingVersion = null;
    edit.disabled = false;
    publish.disabled = false;
    setSubmitting(false);
    form.reset();
    feedback.textContent = "";
    if (drawerFeedback !== feedback) drawerFeedback.textContent = "";
  }

  function expand(open) {
    panel.hidden = !open;
    toggle.setAttribute("aria-expanded", String(open));
  }

  function unavailable(target = feedback) {
    clear();
    attemptedVersion = viewer?.current;
    target.textContent = "The room board is unavailable for this session.";
    render();
  }

  async function loadBoard({force = false} = {}) {
    if (readOnly() || !viewer || (!force && panel.hidden) || editingVersion !== null ||
        (pending && !(force && providerBoard()))) return providerBoard() ? null : board;
    attemptedVersion = viewer.current;
    const read = pending = Symbol();
    edit.disabled = true;
    const target = force ? drawerFeedback : feedback;
    if (!board || board.version < viewer.current) target.textContent = "Loading board…";
    try {
      const result = await request("/api/room-board", {room, session: viewer.id});
      if (read !== pending) return null;
      if (result.state !== "ready") {
        if (denied.has(result.state)) submissions.delete(room);
        unavailable(target);
        if (providerBoard() && result.state === "catching_up") {
          target.textContent = "Still catching up. Reopen the board to try again.";
        }
        return null;
      }
      if (result.board.version < Math.max(viewer.current, board?.version ?? 0)) {
        if (providerBoard()) {
          unavailable(target);
          return null;
        }
        return board;
      }
      if (!board || board.version !== result.board.version) target.textContent = "";
      board = result.board;
      render();
      return board;
    } catch (error) {
      if (read === pending) {
        if (error.message === "access") submissions.delete(room);
        unavailable(target);
      }
      return null;
    } finally {
      if (read === pending) {
        pending = null;
        edit.disabled = false;
      }
    }
  }

  function refresh() {
    if (providerBoard() && viewer && viewer.current <= Math.max(attemptedVersion ?? 0, board?.version ?? 0)) return;
    return loadBoard({force: false});
  }

  async function openEditor() {
    if (readOnly() || !viewer) {
      drawerFeedback.textContent = "Board editing is unavailable right now.";
      form.hidden = true;
      return false;
    }
    const loaded = !providerBoard() && board && board.version >= viewer.current ? board : await loadBoard({force: true});
    if (!loaded) return false;
    if (loaded.can_edit !== true) {
      submissions.delete(room);
      editingVersion = null;
      form.hidden = true;
      drawerFeedback.textContent = "Only the current trusted leader or acting trusted deputy can edit the board.";
      return false;
    }
    const saved = submissions.get(room);
    const draft = saved?.body ?? loaded;
    editingVersion = draft.version;
    get("board-edit-version").textContent = "Editing version " + editingVersion;
    rules.value = draft.rules;
    protocol.value = draft.protocol;
    publish.disabled = Boolean(saved?.sending);
    setSubmitting(publish.disabled);
    drawerFeedback.textContent = saved ? (saved.sending ? "Publishing..." : unconfirmed) : "";
    render();
    rules.focus();
    return true;
  }

  function closeEditor() {
    if (providerBoard() && editingVersion === null && pending) {
      pending = null;
      edit.disabled = false;
    }
    if (editingVersion === null && drawerFeedback.textContent === "") return;
    editingVersion = null;
    publish.disabled = false;
    setSubmitting(false);
    form.reset();
    if (drawerFeedback !== feedback) drawerFeedback.textContent = "";
    render();
  }

  function select(next) {
    const saved = submissions.get(room);
    if (saved && (!next || saved.session !== next.id || saved.member !== next.member_id ||
        saved.membership !== next.membership_id)) submissions.delete(room);
    if (viewer?.id !== next?.id || viewer?.member_id !== next?.member_id ||
        viewer?.membership_id !== next?.membership_id) {
      clear();
    } else if (viewer && next.current > viewer.current && editingVersion === null) {
      pending = null;
    }
    viewer = next;
    render();
    refresh();
  }

  function setRoom(identifier, available, preferred) {
    if (room !== identifier) {
      room = identifier;
      viewer = null;
      clear();
      expand(false);
    }
    sessions = available;
    const retained = !providerBoard() && sessions.find(({id}) => id === viewer?.id);
    const next = retained || sessions.find(({id}) => id === preferred) || sessions[0] || null;
    renderSessionChoices(chooser, sessions, next?.id);
    get("board-session-label").hidden = true;
    get("board-title").hidden = !next;
    if (!next) expand(false);
    select(next);
  }

  toggle.addEventListener("click", () => {
    expand(panel.hidden);
    if (providerBoard()) void loadBoard();
    else refresh();
  });
  chooser.addEventListener("change", () => {
    select(sessions.find(({id}) => id === chooser.value) ?? null);
  });
  edit.addEventListener("click", () => {
    void openEditor();
  });
  cancel.addEventListener("click", () => {
    closeEditor();
    onEditorClosed?.();
    refresh();
  });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!viewer || editingVersion === null || publish.disabled || pending) return;
    const id = room;
    const previous = submissions.get(id);
    if (previous?.sending) return;
    const body = previous?.body ?? Object.freeze({version: editingVersion, rules: rules.value, protocol: protocol.value});
    const submitted = providerBoard() ? {
      session: viewer.id, member: viewer.member_id, membership: viewer.membership_id, body, sending: true,
    } : null;
    if (submitted) submissions.set(id, submitted);
    const write = pending = Symbol();
    publish.disabled = true;
    setSubmitting(true);
    drawerFeedback.textContent = "Publishing…";
    try {
      const action = submitted ? {body, timeout: 65000} : {body};
      const result = await request("/api/room-board", {room, session: viewer.id}, action)
        .catch(() => ({state: submitted ? "outcome_unknown" : "connection_failed"}));
      if (submitted) {
        if (submissions.get(id) !== submitted) return;
        submitted.sending = false;
        if (result.state !== "outcome_unknown" &&
            (!previous || denied.has(result.state) || ["ready", "conflict"].includes(result.state))) {
          submissions.delete(id);
        }
        if (room !== id) return;
        if (editingVersion === null) {
          if (denied.has(result.state)) unavailable();
          return;
        }
      } else if (write !== pending) return;
      if (result.state === "ready") {
        clear();
        board = result.board;
        feedback.textContent = "Board published. Members need to acknowledge the new version.";
        render();
        onPublished?.(result.board);
      } else if (result.state === "connection_failed") {
        publish.disabled = false;
        drawerFeedback.textContent = "Publishing is temporarily unavailable.";
      } else if (result.state === "conflict") {
        drawerFeedback.textContent = "A newer version was published. Close the editor to load it.";
      } else if (providerBoard() && ["outcome_unknown", "pending", "too_large"].includes(result.state)) {
        publish.disabled = false;
        drawerFeedback.textContent = {
          outcome_unknown: unconfirmed,
          pending: "Resolve the earlier operation for this session before publishing.",
          too_large: "Shorten the rules or protocol to fit the provider message limit.",
        }[result.state];
      } else if (["not_found", "not_registered", "unauthorized", "forbidden"].includes(result.state) ||
          (submitted && denied.has(result.state))) {
        unavailable(drawerFeedback);
      } else {
        publish.disabled = false;
        drawerFeedback.textContent = roomCommandError(result.state) ?? (result.state === "invalid_request"
          ? "Rules and Protocol must each contain text and be at most 8,000 characters."
          : "Publishing is temporarily unavailable.");
      }
    } finally {
      if (write === pending) pending = null;
      if (room === id && editingVersion !== null && !pending) setSubmitting(false);
    }
  });

  return {setRoom, refresh, openEditor, closeEditor, reconcile};
}
