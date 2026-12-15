import assert from "node:assert/strict";
import test from "node:test";
import * as history from "../../../../../../client/shared/src/teamup_client/console/console-history.mjs";
import {readSavedTranscript, readTranscript} from "../../../../../../client/shared/src/teamup_client/console/console-history.mjs";

test("older pages and polls preserve survivors under a stable expiration watermark", async () => {
  const base = 90071992547409920n;
  const id = (n) => String(base + BigInt(n));
  const records = Array.from({length: 90}, (_, index) => ({id: id(index + 1), created_at: null}));
  records[40].created_at = "2026-11-25T12:00:00Z";
  const calls = [];
  async function fetchPage(cursor) {
    calls.push(cursor);
    const messages = cursor.after
      ? records.filter((row) => BigInt(row.id) > BigInt(cursor.after)).slice(0, 30)
      : records.filter((row) => !cursor.before || BigInt(row.id) < BigInt(cursor.before)).slice(-30);
    return {
      state: "ready", messages, board: {current: 1, acknowledged: 1},
      expired_through_message_id: id(91), history_truncated: true,
      older: !cursor.after && messages.length === 30 ? messages[0].id : null,
      more_recent: Boolean(cursor.after) && messages.length === 30,
    };
  }
  let {page} = await readTranscript(null, null, fetchPage);
  assert.deepEqual(page.messages, records.slice(60));
  ({page} = await readTranscript(page, page.older, fetchPage));
  assert.deepEqual(page.messages, records.slice(30));
  calls.length = 0;
  ({page} = await readTranscript(page, page.older, fetchPage));
  assert.deepEqual(page.messages, records);
  assert.deepEqual(calls, [{after: id(30)}, {after: id(60)}, {before: id(31)}]);

  // One timestamped row expires while the watermark and the legacy survivors remain.
  records.splice(40, 1);
  calls.length = 0;
  ({page} = await readTranscript(page, null, fetchPage));
  assert.deepEqual(page.messages, records);
  assert.equal(page.older, id(1));
  assert.equal(page.history_truncated, true);
  assert.deepEqual(calls, [{after: id(0)}, {after: id(30)}, {after: id(61)}, {after: id(90)}]);
});

test("polling rotates through loaded pages to update sender labels with two reads per poll", async () => {
  const messages = Array.from({length: 60}, (_, index) => ({
    id: String(index + 1),
    sender: index === 48 ? "Backend" : "Reviewer",
  }));
  const board = {current: 1, acknowledged: 1};
  const previous = {state: "ready", board, messages, older: "1"};
  const current = messages.map((message) => message.id === "49"
    ? {...message, sender: "Retired member (93e57f02)"}
    : message);
  const calls = [];
  async function fetchPage({after}) {
    calls.push(after);
    const messages = current.filter((message) => Number(message.id) > Number(after)).slice(0, 30);
    return {state: "ready", board, messages, more_recent: messages.length === 30};
  }

  const first = await readTranscript(previous, null, fetchPage);
  assert.equal(JSON.stringify(first.page).includes("recheck"), false);
  assert.deepEqual(first.page.messages, messages);
  assert.deepEqual(calls, ["0", "60"]);

  calls.length = 0;
  const {page, reset} = await readTranscript(first.page, null, fetchPage);
  assert.deepEqual(calls, ["30", "60"]);
  assert.equal(reset, false);
  assert.equal(page.older, "1");
  assert.deepEqual(page.messages, current);
});

test("a denied intermediate probe discards the cached transcript", async () => {
  const previous = {
    state: "ready", board: {current: 1, acknowledged: 1},
    messages: [{id: "8"}, {id: "10"}], expired_through_message_id: "12",
  };
  const denied = {state: "board_ack_required", messages: []};
  const calls = [];
  const result = await readTranscript(previous, "8", async (cursor) => {
    calls.push(cursor);
    return calls.length === 1 ? {...previous, messages: [{id: "8"}], more_recent: true} : denied;
  });
  assert.deepEqual(calls, [{after: "7"}, {after: "8"}]);
  assert.deepEqual(result, {page: denied, reset: true});
});

test("a nonadvancing intermediate cursor rebases once", async () => {
  const previous = {
    state: "ready", board: {current: 1, acknowledged: 1},
    messages: [{id: "8"}, {id: "10"}], expired_through_message_id: "12",
  };
  const calls = [];
  const result = await readTranscript(previous, "8", async (cursor) => {
    calls.push(cursor);
    assert.ok(calls.length <= 3);
    return cursor.after ? {...previous, messages: [{id: "8"}], more_recent: true} : previous;
  });
  assert.deepEqual(calls, [{after: "7"}, {after: "8"}, {}]);
  assert.equal(result.reset, true);
  assert.deepEqual(result.page.messages, previous.messages);
});

test("a rejoin between transcript pages discards the previous membership's rows", async () => {
  const board = {current: 1, acknowledged: 1, membership_id: "old"};
  const previous = {state: "ready", board, messages: [{id: "5"}]};
  const current = {
    state: "ready", board: {...board, membership_id: "new"}, messages: [{id: "7"}],
  };
  const {page, reset} = await readTranscript(previous, null, async ({after}) =>
    after === "4" ? previous : current);
  assert.equal(reset, true);
  assert.deepEqual(page.messages, [{id: "7"}]);
});

test("continuous traffic does not prevent an older page from being checked again", async () => {
  const board = {current: 1, acknowledged: 1};
  const messages = Array.from({length: 60}, (_, index) => ({id: String(index + 1), sender: "Member"}));
  const stored = [...messages];
  const fetchPage = async ({after}) => {
    const messages = stored.slice(Number(after), Number(after) + 30);
    return {state: "ready", board, messages, more_recent: messages.length === 30};
  };
  function append() {
    for (let index = 0; index < 30; index++) {
      stored.push({id: String(stored.length + 1), sender: "Member"});
    }
  }

  let page = {state: "ready", board, messages};
  append();
  ({page} = await readTranscript(page, null, fetchPage));
  stored[0] = {...stored[0], sender: "Renamed"};
  append();
  ({page} = await readTranscript(page, null, fetchPage));
  append();
  ({page} = await readTranscript(page, null, fetchPage));
  assert.equal(page.messages[0].sender, "Renamed");
});

test("saved chats never use live revalidation and retain pages when the cache ends", async () => {
  const board = {current: 1, acknowledged: 1};
  const page = {state: "ready", messages: [{id: "30"}], older: "30", board};
  const saved = await readSavedTranscript(null, undefined, async (cursor) => {
    assert.deepEqual(cursor, {});
    return page;
  });
  await readSavedTranscript(saved.page, undefined, () => assert.fail("No live probe offline"));
  const older = await readSavedTranscript(saved.page, "30", async (cursor) => {
    assert.deepEqual(cursor, {before: "30"});
    return {state: "ready", messages: [{id: "20"}], older: "20", board};
  });
  const missing = await readSavedTranscript(older.page, "20", async () => ({state: "unavailable"}));
  assert.deepEqual(missing.page.messages.map(({id}) => id), ["20", "30"]);
  assert.equal(missing.page.older, null);
});


test("a denied older chat read clears the displayed transcript", async () => {
  const previous = {state: "ready", board: {membership_id: "join"}, messages: [{id: "30"}], older: "30"};
  const denied = {state: "membership_changed", messages: []};
  const page = await readSavedTranscript(previous, "30", async () => denied);
  assert.deepEqual(page, {page: denied, reset: true});
});

const {roomViewKey, RoomViewCache, OlderTranscriptRead, mergeRecentTranscript, transcriptAnchor,
  transcriptAnchorTop} = history;

const roomScope = {room: "room", session: "session", member_id: "member",
  membership_id: "join", current: 1, acknowledged: 1};
const keyOf = (scope = roomScope) => roomViewKey(scope);
const readyPage = (ids, older = null) => ({
  state: "ready", messages: ids.map((id) => ({id: String(id)})), older,
  board: {current: 1, acknowledged: 1, membership_id: "join"},
});
const previewBatch = (scopes, previews, fields = {}) => ({
  state: "ready", revision: "epoch:1", scopes, previews, ...fields,
});

test("warm previews require the exact authorized reader and Board scope", () => {
  const views = new RoomViewCache();
  const otherMember = {...roomScope, member_id: "other"};
  const otherBoard = {...roomScope, current: 2};
  const chat = readyPage([1]);
  views.apply(previewBatch([roomScope, otherMember, otherBoard], [
    {...roomScope, chat}, {...otherMember, chat}, {...otherBoard, chat},
  ]), new Set([keyOf()]), 42);
  assert.equal(views.preview(keyOf()).chat, chat);
  assert.equal(views.preview(keyOf()).started, 42);
  assert.equal(views.preview(keyOf(otherMember)), undefined);
  assert.equal(views.preview(keyOf(otherBoard)), undefined);
});

test("preview deltas retain unchanged entries through transport delays and retire omitted entries", () => {
  const views = new RoomViewCache();
  const authorized = new Set([keyOf()]);
  const chat = readyPage([1]);
  const members = {state: "ready", members: []};
  views.apply(previewBatch([roomScope], [{...roomScope, chat, members}]), authorized, 100);
  views.apply({state: "unavailable"}, authorized, 300);
  views.apply(previewBatch([roomScope], [], {revision: "epoch:2"}), authorized, 500);
  assert.deepEqual(views.preview(keyOf()), {chat, members, started: 100});
  views.apply(previewBatch([roomScope], [{...roomScope, members}], {revision: "epoch:3"}), authorized, 600);
  assert.deepEqual(views.preview(keyOf()), {chat: undefined, members, started: 600});
  views.apply(previewBatch([], []), authorized, 700);
  assert.equal(views.preview(keyOf()), undefined);
});

test("expanded history survives preview eviction but expires thirty seconds after leaving", () => {
  let now = 0;
  const views = new RoomViewCache({now: () => now});
  const authorized = new Set([keyOf()]);
  const chat = readyPage([1, 2]);
  views.save(keyOf(), chat, {id: "1", offset: 12});
  views.apply(previewBatch([], []), authorized, 0);
  now = 29_999;
  assert.deepEqual(views.expanded(keyOf()), {chat, anchor: {id: "1", offset: 12}});
  now = 30_000;
  assert.equal(views.expanded(keyOf()), undefined);
});

test("an exact hard invalidation and an epoch reset retire expanded history", () => {
  const views = new RoomViewCache();
  const authorized = new Set([keyOf()]);
  const chat = readyPage([1]);
  views.save(keyOf(), chat);
  views.apply(previewBatch([roomScope], [{...roomScope, chat}], {invalidated: [roomScope]}), authorized, 0);
  assert.equal(views.preview(keyOf()), undefined);
  assert.equal(views.expanded(keyOf()), undefined);

  views.save(keyOf(), chat);
  views.apply(previewBatch([roomScope], [{...roomScope, chat}], {revision: "next:1", reset: true}), authorized, 0);
  assert.equal(views.expanded(keyOf()), undefined);
  assert.equal(views.preview(keyOf()).chat, chat);
});

test("the shared budget evicts LRU inactive expanded transcripts before warm views", () => {
  let now = 0;
  const other = {...roomScope, room: "other"};
  const chat = readyPage([1, 2]);
  const large = {...chat, messages: [{id: "1", text: "x".repeat(700)}]};
  const views = new RoomViewCache({budget: 1300, now: () => now});
  const authorized = new Set([keyOf(), keyOf(other)]);
  views.apply(previewBatch([roomScope], [{...roomScope, chat}]), authorized, 0);
  views.save(keyOf(), large);
  now = 1;
  views.save(keyOf(other), large);
  assert.equal(views.expanded(keyOf()), undefined);
  assert.equal(views.expanded(keyOf(other)).chat, large);
  assert.equal(views.preview(keyOf()).chat, chat);
});

test("an older page requests one exclusive 20-row page and keeps a live arrival", async () => {
  let current = readyPage([21, 22], "21");
  const calls = [];
  let complete;
  const older = new OlderTranscriptRead(({before, limit}) => {
    calls.push({before, limit});
    return new Promise((resolve) => { complete = resolve; });
  });
  const pending = older.start(current.older, () => current);
  assert.equal(older.start(current.older, () => current), undefined);
  current = readyPage([21, 22, 23], "21");
  complete(readyPage([19, 20, 21], "19"));
  const {page, reset} = await pending;
  assert.deepEqual(calls, [{before: "21", limit: 20}]);
  assert.deepEqual(page, readyPage([19, 20, 21, 22, 23], "19"));
  assert.equal(reset, false);
});

test("older history can retry its cursor after a transient failure and ignores a canceled read", async () => {
  const current = readyPage([21, 22], "21");
  const calls = [];
  const older = new OlderTranscriptRead((cursor) => new Promise((resolve) => calls.push({cursor, resolve})));
  const first = older.start(current.older, () => current);
  calls[0].resolve({state: "unavailable"});
  assert.deepEqual(await first, {page: current, retry: true});
  const second = older.start(current.older, () => current);
  assert.deepEqual(calls[1].cursor, calls[0].cursor);
  older.cancel();
  calls[1].resolve(readyPage([19, 20]));
  assert.equal(await second, undefined);
});

test("warm recent updates do not skip an uncovered gap or lose expanded rows", () => {
  const current = readyPage([1, 2, 3], "1");
  assert.equal(mergeRecentTranscript(current, readyPage([5, 6], "5")), null);
  assert.deepEqual(mergeRecentTranscript(current, readyPage([3, 4], "3")), readyPage([1, 2, 3, 4], "1"));
  assert.deepEqual(mergeRecentTranscript(readyPage([]), readyPage([3, 4], "3")), readyPage([3, 4], "3"));
});

test("prepend restores a surviving message anchor or the closest next row", () => {
  const anchor = transcriptAnchor([
    {dataset: {message: "90071992547409931"}, offsetTop: 80, offsetHeight: 25},
    {dataset: {message: "90071992547409933"}, offsetTop: 105, offsetHeight: 20},
  ], 84);
  assert.deepEqual(anchor, {id: "90071992547409931", offset: -4});
  assert.equal(transcriptAnchorTop([
    {dataset: {message: "90071992547409930"}, offsetTop: 110},
    {dataset: {message: "90071992547409933"}, offsetTop: 140},
  ], anchor), 144);
});

test("active pressure keeps the visible rows and exposes cursors for both clipped edges", () => {
  const page = readyPage([1, 2, 3, 4, 5, 6, 7, 8, 9]);
  page.messages = page.messages.map((row) => ({...row, text: "x".repeat(100)}));
  const trimmed = history.trimTranscript(page, ["4", "5"], 540);
  assert.ok(history.roomViewBytes(trimmed) <= 540);
  const ids = trimmed.messages.map(({id}) => id);
  assert.ok(ids.includes("4") && ids.includes("5"));
  assert.equal(trimmed.older, ids[0]);
  assert.equal(trimmed.newer, ids.at(-1));
  const recent = readyPage([9, 10], "9");
  assert.equal(history.mergeRecentTranscript(trimmed, recent), trimmed);
  assert.deepEqual(history.reconcileRecentTranscript(trimmed, recent, readyPage([1, 2, 3])),
    {page: trimmed, pending: null, advanced: false});
});

test("the same history flight can restore a clipped newer edge", async () => {
  const current = {...readyPage([20, 21], "20"), newer: "21"};
  const older = new OlderTranscriptRead(async (cursor) => {
    assert.deepEqual(cursor, {after: "21", limit: 20});
    return {...readyPage([22, 23]), more_recent: false};
  });
  const {page} = await older.start(current.newer, () => current, {newer: true});
  assert.deepEqual(page, {...readyPage([20, 21, 22, 23], "20"), newer: null});
});

test("a joined reader awaiting Board acknowledgment can warm Members without Chat", () => {
  const views = new RoomViewCache();
  const pending = {...roomScope, current: 2};
  const members = {state: "ready", members: []};
  views.apply(previewBatch([pending], [{...pending, members, chat: readyPage([1])}]),
    new Set([keyOf(pending)]), 0);
  assert.deepEqual(views.preview(keyOf(pending)), {members, chat: undefined, started: 0});
});

test("a cached empty preview cannot replace a more recent scoped transcript", () => {
  const current = readyPage([20, 21]);
  assert.equal(mergeRecentTranscript(current, readyPage([])), current);
});

test("older rows from a different expiration watermark cannot join the visible transcript", async () => {
  const current = {...readyPage([31, 34], "31"), expired_through_message_id: "30"};
  const historyRead = new OlderTranscriptRead(async () => ({
    ...readyPage([20, 24, 28], "20"), expired_through_message_id: "32",
  }));
  assert.deepEqual(await historyRead.start("31", () => current), {page: current, retry: true, refresh: true});
});

test("catch-up keeps an unchanged recent preview pending until bounded pages overlap it", async () => {
  const ids = (first, last) => Array.from({length: last - first + 1}, (_, index) => first + index);
  const recent = readyPage(ids(61, 80), "61");
  const calls = [];
  async function fetchPage({after}) {
    calls.push(after);
    const start = Number(after) + 1;
    const end = Math.min(Number(after) + 20, 80);
    return {...readyPage(ids(start, end)), more_recent: end < 80};
  }

  let current = readyPage(ids(1, 20));
  let {pending} = history.reconcileRecentTranscript(current, recent);
  assert.equal(pending, recent);
  for (const end of [40, 60, 80]) {
    const {page: next} = await readTranscript(current, undefined, fetchPage);
    const outcome = history.reconcileRecentTranscript(next, pending, current);
    assert.deepEqual(outcome.page.messages.map(({id}) => id), ids(1, end).map(String));
    assert.equal(outcome.pending, end === 80 ? null : recent);
    assert.equal(outcome.advanced, end < 80);
    ({page: current, pending} = outcome);
  }
  assert.deepEqual(calls, ["0", "20", "0", "40", "20", "60"]);
});

test("catch-up leaves the gap pending without requesting an immediate retry if the latest ID did not advance", () => {
  const current = readyPage([1, 2, 3]);
  const read = readyPage([1, 2, 3]);
  const recent = readyPage([10, 11], "10");
  const result = history.reconcileRecentTranscript(read, recent, current);
  assert.deepEqual(result, {page: read, pending: recent, advanced: false});
});

test("a saved page can open a cold chat but cannot advance a live poll", async () => {
  const board = {current: 1, acknowledged: 1, membership_id: "join"};
  const previous = {state: "ready", board, messages: [{id: "4"}, {id: "5"}]};
  const saved = {state: "ready", board, messages: [{id: "3"}], cached: true};
  assert.deepEqual((await readTranscript(null, null, async () => saved)).page, saved);
  for (const cachedRead of [1, 2]) {
    let calls = 0;
    const result = await readTranscript(previous, null, async () => {
      calls++;
      return calls === cachedRead ? saved : {...previous, messages: []};
    });
    assert.deepEqual(result.page, {...previous, cached: true});
    assert.equal(calls, cachedRead);
  }
});

test("snapshotAuthority reads explicit authority and preserves backward compatibility when omitted", () => {
  const now = 10_000;
  assert.equal(history.snapshotAuthority({connection: "connecting", authority: "authorized"}, now), "authorized");
  assert.equal(history.snapshotAuthority({connection: "connecting", authority: "reauth_required"}, now), "reauth_required");
  assert.equal(history.snapshotAuthority({connection: "live", authority: "denied"}, now), "denied");
  assert.equal(history.snapshotAuthority(null, now), "denied");
  // Older Clients omitting authority: live or unexpired offline_expires_at is authorized; connecting without grant is denied.
  assert.equal(history.snapshotAuthority({connection: "live"}, now), "authorized");
  assert.equal(history.snapshotAuthority({connection: "connecting", offline_expires_at: 20}, now), "authorized");
  assert.equal(history.snapshotAuthority({connection: "connecting", offline_expires_at: 5}, now), "denied");
  assert.equal(history.snapshotAuthority({connection: "connecting"}, now), "denied");
});

test("isStaleFallbackBoard blocks monotonic downgrades within a scope but allows new epoch or membership", () => {
  const previous = {
    connection: "live",
    room_history_epoch: "epoch-1",
    sessions: [{id: "s1", member_id: "m1"}],
    rooms: [{id: "r1", memberships: [{session: "s1", membership_id: "mem1", current: 5, acknowledged: 5}]}],
  };
  const staleFallback = {
    ...previous,
    connection: "updating",
    rooms: [{id: "r1", memberships: [{session: "s1", membership_id: "mem1", current: 3, acknowledged: 3}]}],
  };
  assert.equal(history.isStaleFallbackBoard(previous, staleFallback, "r1", "s1"), true);
  // New room_history_epoch (Server restore) is allowed to present lower board values.
  const restored = {...staleFallback, room_history_epoch: "epoch-2"};
  assert.equal(history.isStaleFallbackBoard(previous, restored, "r1", "s1"), false);
  // New membership_id starts a new scope.
  const rejoined = {
    ...staleFallback,
    rooms: [{id: "r1", memberships: [{session: "s1", membership_id: "mem2", current: 3, acknowledged: 3}]}],
  };
  assert.equal(history.isStaleFallbackBoard(previous, rejoined, "r1", "s1"), false);
  // Live responses are never treated as stale fallbacks.
  assert.equal(history.isStaleFallbackBoard(previous, {...staleFallback, connection: "live"}, "r1", "s1"), false);
});

test("only a new Board acknowledgment denial invalidates in-flight room reads", () => {
  const denials = new history.RoomDenials();
  const scope = JSON.stringify(["room-1", "session-a", "member-a", "membership-1", 2, 1]);
  assert.equal(denials.repeated("/api/room", scope, "board_ack_required"), false);
  // Each later poll returns the same denial for the same scope.
  assert.equal(denials.repeated("/api/room", scope, "board_ack_required"), true);
  assert.equal(denials.repeated("/api/room", scope, "board_ack_required"), true);
  // Another route keeps its own denial history.
  assert.equal(denials.repeated("/api/tasks", scope, "board_ack_required"), false);
  // Reads of another scope interleaving on the same route keep their own history.
  const other = JSON.stringify(["room-1", "session-b", "member-b", "membership-2", 2, 1]);
  assert.equal(denials.repeated("/api/room", other, "board_ack_required"), false);
  assert.equal(denials.repeated("/api/room", scope, "board_ack_required"), true);
  assert.equal(denials.repeated("/api/room", other, "board_ack_required"), true);
  // A new Board version changes the scope.
  const next = JSON.stringify(["room-1", "session-a", "member-a", "membership-1", 3, 1]);
  assert.equal(denials.repeated("/api/room", next, "board_ack_required"), false);
  // A loss of access is never treated as a repeat.
  assert.equal(denials.repeated("/api/room", next, "not_found"), false);
  assert.equal(denials.repeated("/api/room", next, "not_found"), false);
  // A ready read or a changed authority ends the run of denials.
  denials.repeated("/api/room", next, "board_ack_required");
  // A ready read of another scope leaves this scope's denial in place.
  denials.allowed("/api/room", other);
  assert.equal(denials.repeated("/api/room", next, "board_ack_required"), true);
  denials.allowed("/api/room", next);
  assert.equal(denials.repeated("/api/room", next, "board_ack_required"), false);
  denials.clear();
  assert.equal(denials.repeated("/api/room", next, "board_ack_required"), false);
});
