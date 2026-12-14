// Server IDs are decimal strings and can exceed Number.MAX_SAFE_INTEGER.
function compareIds(left, right) {
  return left.length - right.length || left.localeCompare(right);
}

export function sameBoard(left, right) {
  return left?.current === right?.current && left?.acknowledged === right?.acknowledged
    && left?.membership_id === right?.membership_id;
}

export async function readTranscript(previous, before, fetchPage) {
  let truncated = previous?.history_truncated === true;
  const latest = async () => {
    const page = await fetchPage({});
    if (page.state === "ready" && sameBoard(previous?.board, page.board)) {
      page.history_truncated ||= truncated;
    }
    return {page, reset: true};
  };
  // A cached cursor page cannot confirm a live delta or replace an expanded transcript.
  const keepSaved = (page) => sameBoard(previous.board, page.board)
    ? {page: {...previous, cached: true}, reset: false} : latest();
  const cached = previous?.messages;
  if (previous?.state !== "ready" || !cached.length) return latest();

  // Retention can leave holes below the expiry watermark. Above it, check one
  // cached page per poll to refresh sender labels without rereading the whole view.
  const newest = cached.at(-1).id;
  const all = new Map();
  const first = String(BigInt(cached[0].id) - 1n);
  const cycleEnd = previous.recheck?.through ?? newest;
  let after = before ? first : previous.recheck?.after ?? first;
  let probe = await fetchPage({after});
  const watermark = probe.expired_through_message_id;
  const rotate = !before && (!watermark || compareIds(cached[0].id, watermark) > 0);
  if (probe.state === "ready" && !rotate && after !== first) {
    after = first;
    probe = await fetchPage({after});
  }
  let recheck;
  while (true) {
    if (probe.state !== "ready") return {page: probe, reset: true};
    if (probe.cached) return keepSaved(probe);
    if (!sameBoard(previous.board, probe.board) || probe.expired_through_message_id !== watermark) return latest();
    truncated ||= probe.history_truncated === true;
    for (const item of probe.messages) all.set(item.id, item);
    const last = probe.messages.at(-1)?.id;
    if (probe.more_recent && (!last || compareIds(last, after) <= 0)) return latest();
    if (rotate) {
      const through = probe.more_recent ? last : newest;
      for (const item of cached) {
        if (compareIds(item.id, after) <= 0 || compareIds(item.id, through) > 0) {
          all.set(item.id, item);
        }
      }
      if (compareIds(through, cycleEnd) < 0) recheck = {after: through, through: cycleEnd};
      break;
    }
    if (!probe.more_recent || compareIds(last, newest) >= 0) break;
    after = last;
    probe = await fetchPage({after});
  }

  const page = await fetchPage(before ? {before} : {after: cached.at(-1).id});
  if (page.state !== "ready") return {page, reset: true};
  if (page.cached) return keepSaved(page);
  if (!sameBoard(probe.board, page.board) || page.expired_through_message_id !== watermark) return latest();

  for (const item of page.messages) all.set(item.id, item);
  page.messages = [...all.values()].sort((a, b) => compareIds(a.id, b.id));
  if (!before) page.older = previous.older;
  // Console page comparisons should only see data that affects the rendered chat.
  if (recheck) Object.defineProperty(page, "recheck", {value: recheck});
  page.history_truncated ||= truncated;
  return {page, reset: false};
}

export async function readSavedTranscript(previous, before, fetchPage) {
  if (!before && previous?.state === "ready") return {page: previous, reset: false};
  const page = await fetchPage(before ? {before} : {});
  if (!before || previous?.state !== "ready") return {page, reset: true};
  if (page.state === "unavailable") return {page: {...previous, older: null}, reset: false};
  if (page.state !== "ready") return {page, reset: true};
  if (!sameBoard(previous.board, page.board)) {
    return {page: {state: "membership_changed", messages: []}, reset: true};
  }
  const messages = new Map([...page.messages, ...previous.messages].map((item) => [item.id, item]));
  return {
    page: {...previous, older: page.older, messages: [...messages.values()].sort((a, b) => compareIds(a.id, b.id))},
    reset: false,
  };
}

const textEncoder = new TextEncoder();

function bytes(value) {
  return textEncoder.encode(JSON.stringify(value)).byteLength;
}

export function roomViewKey({room, session, member_id, membership_id, current, acknowledged}) {
  if (!room || !session || !member_id || !membership_id || !Number.isInteger(current)
      || !Number.isInteger(acknowledged)) return null;
  return JSON.stringify([room, session, member_id, membership_id, current, acknowledged]);
}

export class RoomViewCache {
  #previews = new Map();
  #expanded = new Map();

  constructor({budget = 8 * 1024 * 1024, now = () => performance.now()} = {}) {
    this.budget = budget;
    this.now = now;
    this.revision = null;
  }

  clear() {
    this.#previews.clear();
    this.#expanded.clear();
    this.revision = null;
  }

  drop(key) {
    this.#previews.delete(key);
    this.#expanded.delete(key);
  }

  reconcile(authorized) {
    for (const key of this.#previews.keys()) if (!authorized.has(key)) this.#previews.delete(key);
    for (const key of this.#expanded.keys()) if (!authorized.has(key)) this.#expanded.delete(key);
  }

  preview(key) {
    return this.#previews.get(key)?.view;
  }

  apply(result, authorized, started, active = null, activeBytes = 0) {
    if (result.state !== "ready") return;
    if (result.reset) {
      this.#previews.clear();
      if (this.revision !== null) this.#expanded.clear();
    }
    this.revision = result.revision;
    this.reconcile(authorized);
    const invalidated = new Set((result.invalidated ?? []).map(roomViewKey));
    for (const key of invalidated) this.drop(key);
    const retained = new Set(result.scopes.map(roomViewKey));
    for (const key of this.#previews.keys()) if (!retained.has(key)) this.#previews.delete(key);
    for (const item of result.previews) {
      const key = roomViewKey(item);
      if (!authorized.has(key) || !retained.has(key) || invalidated.has(key)) continue;
      const chat = item.chat?.state === "ready" && item.current === item.acknowledged ? item.chat : undefined;
      const members = item.members?.state === "ready" ? item.members : undefined;
      if (!chat && !members) continue;
      const view = {chat, members, started};
      this.#previews.delete(key);
      this.#previews.set(key, {view, size: bytes(view)});
    }
    const selected = this.preview(active);
    this.trim(active, activeBytes);
    return selected;
  }

  save(key, chat, anchor) {
    this.#expanded.delete(key);
    const view = {chat, anchor};
    this.#expanded.set(key, {view, size: bytes(view), expires: this.now() + 30_000});
    this.trim();
  }

  expanded(key) {
    this.expire();
    return this.#expanded.get(key)?.view;
  }

  take(key) {
    const view = this.expanded(key);
    this.#expanded.delete(key);
    return view;
  }

  expire() {
    const now = this.now();
    for (const [key, entry] of this.#expanded) if (entry.expires <= now) this.#expanded.delete(key);
  }

  nextExpiry() {
    const first = this.#expanded.values().next().value;
    return first ? Math.max(0, first.expires - this.now()) : null;
  }

  trim(active = null, activeBytes = 0) {
    this.expire();
    let total = activeBytes;
    for (const {size} of this.#expanded.values()) total += size;
    for (const {size} of this.#previews.values()) total += size;
    for (const [key, {size}] of this.#expanded) {
      if (total <= this.budget) break;
      this.#expanded.delete(key);
      total -= size;
    }
    for (const [key, entry] of this.#previews) {
      if (total <= this.budget) break;
      const chat = entry.view.chat;
      if (key === active || !chat || chat.messages.length <= 1) continue;
      const messages = chat.messages.slice(-1);
      const view = {...entry.view, chat: {...chat, messages, older: messages[0].id}};
      const size = bytes(view);
      this.#previews.set(key, {view, size});
      total += size - entry.size;
    }
    for (const [key, {size}] of this.#previews) {
      if (total <= this.budget) break;
      if (key === active) continue;
      this.#previews.delete(key);
      total -= size;
    }
    // The active render holds its own references once displayed.
    if (total > this.budget && activeBytes && active) this.#previews.delete(active);
  }
}

const roomViewSizes = new WeakMap();

export function roomViewBytes(page) {
  if (page?.state !== "ready") return 0;
  if (!roomViewSizes.has(page)) roomViewSizes.set(page, bytes(page));
  return roomViewSizes.get(page);
}

export function trimTranscript(page, visible, budget) {
  let size = roomViewBytes(page);
  if (size <= budget || page.messages.length < 2) return page;
  const {messages} = page;
  let right = messages.length - 1;
  let left = 0;
  const first = visible.length ? messages.findIndex(({id}) => compareIds(id, visible[0]) >= 0) : -1;
  const start = first === -1 ? right : first;
  let end = start;
  while (end < right && visible.length && compareIds(messages[end + 1].id, visible.at(-1)) <= 0) end++;
  // Reserve room for the cursor properties when clipping an edge.
  const limit = budget - 64;
  while (size > limit && (left < start || right > end)) {
    const discardFromStart = start - left > right - end;
    const row = discardFromStart ? messages[left++] : messages[right--];
    size -= bytes(row) + 1;
  }
  if (!left && right === messages.length - 1) return page;
  return {...page, messages: messages.slice(left, right + 1),
    older: left ? messages[left].id : page.older,
    newer: right < messages.length - 1 ? messages[right].id : page.newer};
}

export function mergeRecentTranscript(previous, recent) {
  if (previous?.state !== "ready" || !sameBoard(previous.board, recent.board) ||
      !previous.messages.length) return recent;
  const sameRetention = previous.expired_through_message_id === recent.expired_through_message_id;
  const last = recent.messages.at(-1)?.id;
  if (sameRetention && (!last || compareIds(previous.messages.at(-1).id, last) > 0)) return previous;
  if (!recent.older || !last) return recent;
  if (!sameRetention) return null;
  const first = recent.messages[0].id;
  if (compareIds(previous.messages.at(-1).id, first) < 0) return previous.newer ? previous : null;
  const prefix = previous.messages.filter(({id}) => compareIds(id, first) < 0);
  return {...recent, older: prefix.length ? previous.older : recent.older,
    messages: [...prefix, ...recent.messages],
    ...(previous.history_truncated ? {history_truncated: true} : {})};
}

export function reconcileRecentTranscript(page, recent, previous) {
  const merged = recent ? mergeRecentTranscript(page, recent) : page;
  const pending = merged === null ? recent : null;
  const latest = page?.messages?.at(-1)?.id;
  const prior = previous?.messages?.at(-1)?.id;
  return {page: merged ?? page, pending,
    advanced: Boolean(pending && latest && prior && compareIds(latest, prior) > 0)};
}

export class OlderTranscriptRead {
  #request = null;

  constructor(fetchPage) {
    this.fetchPage = fetchPage;
  }

  get pending() {
    return this.#request !== null;
  }

  cancel() {
    this.#request = null;
  }

  start(cursor, current, {saved = false, newer = false} = {}) {
    if (!cursor || this.pending || (saved && newer)) return;
    const ticket = {};
    this.#request = ticket;
    return this.#read(cursor, current, {saved, newer}, ticket);
  }

  async #read(cursor, current, {saved, newer}, ticket) {
    try {
      const page = await this.fetchPage({[newer ? "after" : "before"]: cursor, limit: 20});
      if (this.#request !== ticket) return;
      const previous = current();
      if (previous?.state !== "ready") return;
      if (page.state === "unavailable") {
        return saved ? {page: {...previous, older: null}} : {page: previous, retry: true};
      }
      if (page.state !== "ready") return {page, reset: true};
      if (!sameBoard(previous.board, page.board)) {
        return {page: {state: "membership_changed", messages: []}, reset: true};
      }
      if (previous.expired_through_message_id !== page.expired_through_message_id) {
        return {page: previous, retry: true, refresh: !saved};
      }
      if (previous[newer ? "newer" : "older"] !== cursor) return;
      const direction = newer ? 1 : -1;
      const loaded = page.messages.filter(({id}) => direction * compareIds(id, cursor) > 0);
      const continuation = newer
        ? {newer: page.more_recent && loaded.length ? loaded.at(-1).id : null}
        : {older: page.older && loaded.length ? loaded[0].id : null};
      const messages = new Map([...loaded, ...previous.messages].map((item) => [item.id, item]));
      return {
        page: {
          ...previous,
          ...continuation,
          messages: [...messages.values()].sort((a, b) => compareIds(a.id, b.id)),
          ...(page.history_truncated ? {history_truncated: true} : {}),
        },
        reset: false,
      };
    } catch (error) {
      if (this.#request !== ticket) return;
      if (error.message === "access" || error.message === "sign_in_required") {
        return {page: {state: "unauthorized", messages: []}, reset: true};
      }
      return {page: current(), retry: true};
    } finally {
      if (this.#request === ticket) this.#request = null;
    }
  }
}

export function transcriptAnchor(rows, top) {
  for (const row of rows) {
    if (row.offsetTop + row.offsetHeight > top) {
      return {id: row.dataset.message, offset: row.offsetTop - top};
    }
  }
  return null;
}

export function transcriptAnchorTop(rows, anchor) {
  let previous;
  for (const row of rows) {
    if (compareIds(row.dataset.message, anchor.id) >= 0) return row.offsetTop - anchor.offset;
    previous = row;
  }
  return previous ? previous.offsetTop - anchor.offset : null;
}

export function messageRow(node, message, {expanded = false, dismissHover = false, dismissFocus = false} = {}) {
  const date = message.created_at ? new Date(message.created_at) : null;
  const knownTime = date && !Number.isNaN(date.getTime());
  const time = node("time", knownTime
    ? date.toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"}) : "—");
  if (knownTime) {
    time.dateTime = message.created_at;
    time.title = date.toLocaleString();
  }

  if (message.system && typeof message.system === "object") {
    // TeamUp system lines render as a compact centered note attributed to TeamUp.
    const note = node("article", undefined, "message system-line");
    const content = node("p", undefined, "system-line-text");
    content.append(node("strong", "TeamUp", "system-line-sender"), node("span", " · " + String(message.text ?? "").replace(/^TeamUp:\s*/, "")));
    note.dataset.message = message.id;
    note.append(content, time);
    return note;
  }
  const recipients = message.mentioned_recipients ?? (message.mentioned ? [message.mentioned] : []);
  const sender = message.routing?.sender ?? message.sender;
  const labels = (message.routing?.recipients ?? recipients.slice(0, 2)).join(", ");
  const routing = node("div", undefined, "message-routing");
  routing.append(node("span", labels ? sender + " → " + labels : sender));
  if (recipients.length > 2) {
    const more = node("details", undefined, "mention-overflow");
    more.dataset.id = message.id;
    more.open = expanded;
    const summary = node("summary", "…");
    const allRecipients = recipients.join(", ");
    const list = node("span", allRecipients, "mention-recipients");
    list.id = "message-recipients-" + message.id;
    summary.setAttribute("aria-label", "All recipients — " + allRecipients);
    summary.setAttribute("aria-controls", list.id);
    more.append(summary);
    const disclosure = node("div", undefined, "mention-disclosure");
    if (dismissHover) disclosure.dataset.dismissHover = "";
    if (dismissFocus) disclosure.dataset.dismissFocus = "";
    // Closing the native disclosure also ends the current passive previews.
    summary.addEventListener("click", () => {
      if (!more.open) return;
      if (disclosure.matches(":hover")) disclosure.dataset.dismissHover = "";
      if (disclosure.matches(":focus-within")) disclosure.dataset.dismissFocus = "";
    });
    disclosure.addEventListener("pointerleave", () => delete disclosure.dataset.dismissHover);
    summary.addEventListener("blur", () => delete disclosure.dataset.dismissFocus);
    disclosure.append(more, list);
    routing.append(disclosure);
  }

  const heading = /^#[\t ]+([^\r\n]+)\r?\n[\t ]*\r?\n/.exec(message.text);
  const hasTitle = heading && heading[1].trim() && heading[0].length < message.text.length;
  const reference = "msg-" + message.id;
  const legacyTitles = message.routing?.legacy_titles.join(" · ");
  const title = hasTitle ? heading[1].trim() : legacyTitles;
  const body = hasTitle ? message.text.slice(heading[0].length) : message.text;
  const content = node("div", undefined, "message-content");
  content.append(routing, node("strong", title ? reference + " · " + title : reference, "message-title"));
  if (hasTitle && legacyTitles) content.append(node("div", legacyTitles, "message-legacy-details"));
  content.append(node("p", body));
  const row = node("article", undefined, "message");
  row.dataset.message = message.id;
  row.append(time, content);
  return row;
}

// Room reads denied for a Board acknowledgment keep answering the same denial on every
// poll until the reader acknowledges. Only a new denial changes what the reader may see, so
// only a new denial should invalidate other room reads in flight.
export class RoomDenials {
  #last = new Map();

  // Records a denied read and reports whether it repeats the last denial for this route and
  // read scope, so interleaved reads of two scopes never count as new denials.
  repeated(path, scope, stateCode) {
    const key = JSON.stringify([path, scope]);
    const repeat = stateCode === "board_ack_required" && this.#last.get(key) === stateCode;
    this.#last.set(key, stateCode);
    return repeat;
  }

  // A ready read ends the run of denials for its own route and scope only.
  allowed(path, scope) {
    this.#last.delete(JSON.stringify([path, scope]));
  }

  clear() {
    this.#last.clear();
  }
}

export function snapshotAuthority(snapshot, now = Date.now()) {
  if (!snapshot) return "denied";
  if (typeof snapshot.authority === "string") return snapshot.authority;
  if (!snapshot.connection || snapshot.connection === "live") return "authorized";
  if (snapshot.offline_expires_at * 1000 > now) return "authorized";
  return "denied";
}

export function isStaleFallbackBoard(previousWorkspace, incomingWorkspace, roomId, readerSession) {
  if (!previousWorkspace || !incomingWorkspace || !roomId || !readerSession) return false;
  if (incomingWorkspace.connection !== "connecting" && incomingWorkspace.connection !== "updating") return false;
  if (previousWorkspace.room_history_epoch && incomingWorkspace.room_history_epoch
      && previousWorkspace.room_history_epoch !== incomingWorkspace.room_history_epoch) {
    return false;
  }
  const prevRoom = previousWorkspace.rooms?.find((room) => room.id === roomId);
  const nextRoom = incomingWorkspace.rooms?.find((room) => room.id === roomId);
  if (!prevRoom || !nextRoom) return false;
  const prevJoin = prevRoom.memberships?.find((item) => item.session === readerSession);
  const nextJoin = nextRoom.memberships?.find((item) => item.session === readerSession);
  if (!prevJoin || !nextJoin) return false;
  const prevSession = previousWorkspace.sessions?.find((item) => item.id === readerSession);
  const nextSession = incomingWorkspace.sessions?.find((item) => item.id === readerSession);
  if (prevSession?.member_id !== nextSession?.member_id) return false;
  if (prevJoin.membership_id !== nextJoin.membership_id) return false;
  if (typeof prevJoin.current === "number" && typeof nextJoin.current === "number"
      && nextJoin.current < prevJoin.current) {
    return true;
  }
  if (typeof prevJoin.acknowledged === "number" && typeof nextJoin.acknowledged === "number"
      && nextJoin.acknowledged < prevJoin.acknowledged) {
    return true;
  }
  return false;
}
