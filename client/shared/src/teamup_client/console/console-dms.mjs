// Read-only direct-message view (client-console.md#direct-messages-read-only).
// The Client authorizes every read for one selected session. This module holds
// no credential, offers no composer, creates no conversation and keeps DM data
// only inside the current read scope.

const get = (id) => document.getElementById(id);
const PAGE = 100;

// Definitive answers end this private read scope and clear the view.
const definitive = new Set([
  "not_found", "not_registered", "unauthorized", "forbidden", "invalid_request",
  "invalid_peer", "member_identity_changed", "member_retired", "binding_changed",
  "binding_displaced", "private_transport_unavailable",
]);

export function dmSupported(workspace) {
  return Array.isArray(workspace?.capabilities) && workspace.capabilities.includes("dm_index");
}

function element(tag, text, className) {
  const item = document.createElement(tag);
  if (text !== undefined) item.textContent = text;
  if (className) item.className = className;
  return item;
}

function shortMember(identifier) {
  return typeof identifier === "string" && identifier ? identifier.slice(0, 8) : "Unknown member";
}

// The peer, the retained message count, the latest retained activity and the
// legacy-expiry marker of one index entry (client-server-v1.md#participant-scoped-dm-index-34).
export function dmEntryLabels(entry) {
  const count = Number.isSafeInteger(entry?.retained_message_count) ? entry.retained_message_count : 0;
  const latest = entry?.latest_message_id == null ? null : "#" + entry.latest_message_id;
  const stamp = Date.parse(entry?.latest_message_at ?? "");
  const when = Number.isFinite(stamp) ? new Date(stamp).toLocaleString() : null;
  const activity = latest === null ? "No retained activity"
    : when === null ? "Latest " + latest + " · time unknown"
    : "Latest " + latest + " · " + when;
  return {
    peer: shortMember(entry?.peer_member_id),
    title: String(entry?.peer_member_id ?? ""),
    summary: count + (count === 1 ? " retained message · " : " retained messages · ") + activity,
    expired: entry?.expired_through_message_id == null ? null
      : "Expired through #" + entry.expired_through_message_id,
  };
}

// A DM Message projected for the shared transcript row. It carries no recipient.
export function dmMessage(message, self) {
  const sender = message?.sender_member_id;
  return {
    id: String(message?.message_id ?? ""),
    sender: typeof sender === "string" && sender === self ? "You" : shortMember(sender),
    text: typeof message?.text === "string" ? message.text : "",
    created_at: message?.created_at ?? null,
  };
}

export function directMessages({read, card, messageRow, reader}) {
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

  function subject() {
    const session = reader();
    return session && session.state === "ready" ? session : null;
  }

  function ticket() {
    const session = subject();
    return {
      request: ++sequence,
      session: session?.id ?? null,
      member: session?.member_id ?? null,
    };
  }

  // A late answer, a changed selection or a cleared view discards the response.
  function current(stamp) {
    const session = subject();
    return stamp.request === sequence && stamp.session === (session?.id ?? null) &&
      stamp.member === (session?.member_id ?? null);
  }

  function lost() {
    clear("Direct messages are no longer available for this session.");
  }

  function unavailable() {
    status.textContent = "Direct messages are temporarily unavailable.";
  }

  function failed(error) {
    if (error?.message === "connection") unavailable();
    else lost();
  }

  function renderList() {
    const rows = entries.map((entry) => {
      const labels = dmEntryLabels(entry);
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
    const rows = messages.map((message) => messageRow(element, dmMessage(message, scope?.member ?? null)));
    transcript.replaceChildren(...notes, ...rows);
    transcript.hidden = false;
  }

  async function loadList({append = false} = {}) {
    const session = subject();
    if (!session) {
      clear("Select an approved session to read its direct messages.");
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
    scope = {session: session.id, member: session.member_id ?? null};
    status.textContent = "Reading conversations…";
    const params = {session: session.id};
    if (append && nextAfter) params.after = nextAfter;
    let result;
    try {
      result = await read("/api/dms", params);
    } catch (error) {
      if (current(stamp)) failed(error);
      return;
    }
    if (!current(stamp)) return;
    if (result.state !== "ready") {
      if (definitive.has(result.state)) lost();
      else unavailable();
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
    const params = {session: session.id, dm: selected, limit: PAGE};
    if (append && messageCursor !== null) params.after = messageCursor;
    status.textContent = "Reading conversation…";
    let result;
    try {
      result = await read("/api/dm-messages", params);
    } catch (error) {
      if (current(stamp)) failed(error);
      return;
    }
    if (!current(stamp)) return;
    if (result.state !== "ready") {
      if (definitive.has(result.state)) lost();
      else unavailable();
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
      status.textContent = "Select an approved session to read its direct messages.";
      return;
    }
    void loadList();
  }

  // A session change, a release or a displacement clears the private view.
  function revalidate() {
    const session = subject();
    if (!session) {
      if (scope !== null || entries.length || messages.length || selected) {
        clear("Select an approved session to read its direct messages.");
      } else {
        status.textContent = "Select an approved session to read its direct messages.";
      }
      return;
    }
    if (scope !== null && (scope.session !== session.id || scope.member !== (session.member_id ?? null))) {
      clear("The selected session changed. Direct messages were cleared.");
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
