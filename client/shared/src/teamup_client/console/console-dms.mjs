// Read-only direct-message view (client-console.md#direct-messages-read-only).
// The Client authorizes every read for one selected session. This module holds
// no credential, offers no composer, creates no conversation and keeps DM data
// only inside the current read scope.

// A session offers the DM entry only when its own transport has a secure
// private path and its Server confirmed the participant-scoped index.
export function dmSupported(session) {
  return Boolean(session) && session.dm_index === true && session.state === "ready";
}

export function dmAvailable(workspace) {
  return Array.isArray(workspace?.sessions) && workspace.sessions.some(dmSupported);
}

const get = (id) => document.getElementById(id);
const PAGE = 100;
const SELECT = "Select an approved session to read its direct messages.";
const DENIED = "Direct messages are no longer available for this session.";
const UNAVAILABLE = "Direct messages are unavailable. The private view was cleared.";
const CHANGED = "The selected session changed. Direct messages were cleared.";

function element(tag, text, className) {
  const item = document.createElement(tag);
  if (text !== undefined) item.textContent = text;
  if (className) item.className = className;
  return item;
}

// An authorized display name the Console already holds, or the stable member
// ID. A name is never synthesized for a member the Console cannot name.
function memberLabel(identifier, nameFor) {
  if (typeof identifier !== "string" || !identifier) return "Unknown member";
  const authorized = typeof nameFor === "function" ? nameFor(identifier) : null;
  return typeof authorized === "string" && authorized.trim() ? authorized : identifier;
}

// The peer, the retained message count, the latest retained activity and the
// legacy-expiry marker of one index entry (client-server-v1.md#participant-scoped-dm-index-34).
export function dmEntryLabels(entry, nameFor) {
  const count = Number.isSafeInteger(entry?.retained_message_count) ? entry.retained_message_count : 0;
  const latest = entry?.latest_message_id == null ? null : "#" + entry.latest_message_id;
  const stamp = Date.parse(entry?.latest_message_at ?? "");
  const when = Number.isFinite(stamp) ? new Date(stamp).toLocaleString() : null;
  const activity = latest === null ? "No retained activity"
    : when === null ? "Latest " + latest + " · time unknown"
    : "Latest " + latest + " · " + when;
  return {
    peer: memberLabel(entry?.peer_member_id, nameFor),
    title: String(entry?.peer_member_id ?? ""),
    summary: count + (count === 1 ? " retained message · " : " retained messages · ") + activity,
    expired: entry?.expired_through_message_id == null ? null
      : "Expired through #" + entry.expired_through_message_id,
  };
}

// A DM Message projected for the shared transcript row. It carries no recipient.
export function dmMessage(message, self, nameFor) {
  const sender = message?.sender_member_id;
  return {
    id: String(message?.message_id ?? ""),
    sender: typeof sender === "string" && sender === self ? "You" : memberLabel(sender, nameFor),
    text: typeof message?.text === "string" ? message.text : "",
    created_at: message?.created_at ?? null,
  };
}

export function directMessages({read, card, messageRow, reader, nameFor}) {
  const panel = get("dm-panel");
  const list = get("dm-list");
  const transcript = get("dm-transcript");
  const status = get("dm-status");
  const back = get("dm-back");
  const moreConversations = get("dm-list-more");
  const moreMessages = get("dm-transcript-more");

  let sequence = 0;
  let scope = null;
  let entries = [];
  let nextAfter = null;
  let selected = null;
  let messages = [];
  let messageCursor = null;
  let boundary = null;
  let truncated = false;

  function clear(text = "") {
    sequence++;
    scope = null;
    entries = [];
    nextAfter = null;
    selected = null;
    messages = [];
    messageCursor = null;
    boundary = null;
    truncated = false;
    list.replaceChildren();
    list.hidden = false;
    transcript.replaceChildren();
    transcript.hidden = true;
    back.hidden = true;
    moreConversations.hidden = true;
    moreMessages.hidden = true;
    delete panel.dataset.transcript;
    status.textContent = text;
  }

  function loaded() {
    return scope !== null || entries.length > 0 || messages.length > 0 || selected !== null;
  }

  function subject() {
    const session = reader();
    return dmSupported(session) ? session : null;
  }

  // The member of the session card this request was rendered for.
  function ticket() {
    const session = subject();
    return {
      request: ++sequence,
      session: session?.id ?? null,
      member: session?.member_id ?? null,
    };
  }

  // A late answer, a changed selection, a rebound member or a cleared view
  // discards the response.
  function current(stamp, params) {
    const session = subject();
    return stamp.request === sequence && stamp.session === (session?.id ?? null) &&
      stamp.member === (session?.member_id ?? null) &&
      params.expected_member === (session?.member_id ?? null);
  }

  function renderList() {
    const rows = entries.map((entry) => {
      const labels = dmEntryLabels(entry, nameFor);
      const button = card(labels.peer, labels.summary);
      button.dataset.dm = entry.dm_id;
      button.title = labels.title;
      button.setAttribute("aria-pressed", String(entry.dm_id === selected));
      if (labels.expired) button.firstElementChild.append(element("small", labels.expired, "dm-expiry"));
      return button;
    });
    list.replaceChildren(...(rows.length ? rows : [element("p", "No conversations for this session.", "empty")]));
  }

  function renderTranscript() {
    const notes = [];
    if (boundary !== null) {
      notes.push(element("p", "Messages through #" + boundary + " have expired.", "dm-expiry"));
    }
    if (truncated) notes.push(element("p", "Earlier history is no longer available.", "dm-expiry"));
    const rows = messages.map((message) => messageRow(element, dmMessage(message, scope?.member ?? null, nameFor)));
    transcript.replaceChildren(...notes, ...rows);
    transcript.hidden = false;
  }

  // Every answer that is not an authorized read ends this private scope and
  // clears the visible data: a definitive denial, a failed revalidation, an
  // authority loss and a transport error alike.
  function refused(state) {
    clear(state === "unavailable" ? UNAVAILABLE : DENIED);
  }

  function failed(error) {
    clear(error?.message === "connection" ? UNAVAILABLE : DENIED);
  }

  async function loadList({append = false} = {}) {
    const session = subject();
    if (!session) {
      clear(SELECT);
      return;
    }
    const stamp = ticket();
    if (!append) {
      selected = null;
      messages = [];
      messageCursor = null;
      boundary = null;
      truncated = false;
      entries = [];
      nextAfter = null;
      list.hidden = false;
      transcript.replaceChildren();
      transcript.hidden = true;
      back.hidden = true;
      moreMessages.hidden = true;
      delete panel.dataset.transcript;
      renderList();
    }
    scope = {session: stamp.session, member: stamp.member};
    status.textContent = "Reading conversations…";
    const params = {session: stamp.session, expected_member: stamp.member};
    if (append && nextAfter) params.after = nextAfter;
    let result;
    try {
      result = await read("/api/dms", params);
    } catch (error) {
      if (current(stamp, params)) failed(error);
      return;
    }
    if (!current(stamp, params)) return;
    if (result?.state !== "ready") {
      refused(result?.state);
      return;
    }
    const page = Array.isArray(result.dms)
      ? result.dms.filter((entry) => entry && typeof entry.dm_id === "string") : [];
    entries = append ? [...entries, ...page] : page;
    nextAfter = typeof result.next_after === "string" ? result.next_after : null;
    status.textContent = "";
    renderList();
    moreConversations.hidden = nextAfter === null;
  }

  async function loadMessages({append = false} = {}) {
    const session = subject();
    if (!session || !selected) return;
    const stamp = ticket();
    const params = {session: stamp.session, expected_member: stamp.member, dm: selected, limit: PAGE};
    if (append && messageCursor !== null) params.after = messageCursor;
    status.textContent = "Reading conversation…";
    let result;
    try {
      result = await read("/api/dm-messages", params);
    } catch (error) {
      if (current(stamp, params)) failed(error);
      return;
    }
    if (!current(stamp, params)) return;
    if (result?.state !== "ready") {
      refused(result?.state);
      return;
    }
    const page = Array.isArray(result.messages) ? result.messages : [];
    messages = append ? [...messages, ...page] : page;
    const last = page[page.length - 1];
    messageCursor = last && Number.isSafeInteger(last.message_id) ? last.message_id : null;
    boundary = result.expired_through_message_id ?? null;
    truncated = result.history_truncated === true;
    status.textContent = "";
    renderTranscript();
    moreMessages.hidden = !(page.length === PAGE && messageCursor !== null);
  }

  async function openConversation(dmId) {
    if (!subject() || typeof dmId !== "string") return;
    selected = dmId;
    messages = [];
    messageCursor = null;
    boundary = null;
    truncated = false;
    list.hidden = true;
    transcript.replaceChildren();
    back.hidden = false;
    moreConversations.hidden = true;
    moreMessages.hidden = true;
    panel.dataset.transcript = "true";
    await loadMessages();
  }

  function closeConversation() {
    sequence++;
    selected = null;
    messages = [];
    messageCursor = null;
    boundary = null;
    truncated = false;
    transcript.replaceChildren();
    transcript.hidden = true;
    list.hidden = false;
    back.hidden = true;
    moreMessages.hidden = true;
    moreConversations.hidden = nextAfter === null;
    delete panel.dataset.transcript;
    status.textContent = "";
    renderList();
  }

  function enter() {
    clear("");
    if (!subject()) {
      status.textContent = SELECT;
      return;
    }
    void loadList();
  }

  // A session change, a release, a displacement, a lost capability or a
  // cleared focus clears the private view.
  function revalidate() {
    const session = subject();
    if (!session) {
      if (loaded()) clear(SELECT);
      else status.textContent = SELECT;
      return;
    }
    if (scope !== null && (scope.session !== session.id || scope.member !== (session.member_id ?? null))) {
      clear(CHANGED);
    }
  }

  list.addEventListener("click", (event) => {
    const button = event.target.closest("[data-dm]");
    if (button) void openConversation(button.dataset.dm);
  });
  back.addEventListener("click", closeConversation);
  moreConversations.addEventListener("click", () => void loadList({append: true}));
  moreMessages.addEventListener("click", () => void loadMessages({append: true}));

  return {enter, refresh: enter, reset: () => clear(""), revalidate};
}
