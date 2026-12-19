import assert from "node:assert/strict";
import {test} from "node:test";
import {roomShareDialog} from "../../../../../../client/shared/src/teamup_client/console/console-room-share.mjs";

const room = "ff79d551-8077-4c65-b72c-4d74db4aa71d";
const secret = "tu1." + room + "." + "a".repeat(43);
const member = {id: "a", state: "ready", label: "Reviewer", profile_name: "Work",
  member_id: "ce7532a2-3727-4b75-a4ff-20d4ae2b6357", owner_username: "alex"};

function harness(sessions = [member], redeem = async () => ({state: "ready"})) {
  const elements = new Map();
  const get = (id) => {
    if (!elements.has(id)) elements.set(id, {
      addEventListener(event, handler) { this[event] = handler; },
      focus() {}, showModal() { this.open = true; }, replaceChildren() {},
    });
    return elements.get(id);
  };
  const el = name => get("room-share-" + name);
  const calls = [];
  let refreshed = 0;
  let active = true;
  const api = roomShareDialog({
    get, available: () => active, workspace: () => ({sessions}), focused: () => "a",
    connectionName: async () => "Pilot", refresh: () => refreshed++,
    request: (...args) => { calls.push(structuredClone(args)); return redeem(); },
    renderSessionChoices: (chooser, choices, id) => { chooser.value = id; },
  });
  const dialog = el("dialog");
  const close = dialog.close;
  dialog.close = () => { dialog.open = false; close(); };
  get("open-room-share").click();
  return {
    api, el, calls, refreshed: () => refreshed, offline: () => { active = false; api.observe(); },
    paste(value = secret) { el("input").value = value; el("input").input(); },
  };
}

test("only an explicit confirmation sends the token and only in the body", async () => {
  const h = harness();
  h.paste("not a room token");
  assert.equal(h.el("confirm").disabled, true);
  h.paste();
  assert.deepEqual(h.calls, []);
  const label = h.el("preview").textContent;
  for (const part of ["Work", member.label, room, member.owner_username]) assert.ok(label.includes(part));
  assert.ok(!label.includes(secret));
  await h.el("confirm").click();
  await h.el("confirm").click();
  assert.deepEqual(h.calls, [["/api/room-share-tokens/redeem",
    {session: "a", room, expected_member: member.member_id}, {body: {share_token: secret}}]]);
  assert.equal(h.el("input").value, "");
  assert.equal(h.refreshed(), 1);
});

test("no eligible session explains registration, with no redemption", () => {
  const h = harness([{...member, state: "not_registered"}]);
  assert.match(h.el("status").textContent, /teamup_register/);
  assert.equal(h.el("input").disabled, true);
  assert.deepEqual(h.calls, []);
});

test("switching member discards the token, closing and losing authority clear it", async () => {
  const h = harness([member, {...member, id: "b", member_id: room, profile_name: undefined}]);
  h.paste();
  h.el("session").value = "b";
  await h.el("session").change();
  assert.equal(h.el("input").value, "");
  h.paste();
  assert.match(h.el("preview").textContent, /Pilot/);
  h.offline();
  assert.equal(h.el("input").value, "");
  assert.equal(h.el("dialog").open, false);
  assert.equal(h.el("preview").textContent, "");
});

test("late success after a rebind is ignored", async () => {
  let finish;
  const sessions = [member];
  const h = harness(sessions, () => new Promise(resolve => { finish = resolve; }));
  h.paste();
  const pending = h.el("confirm").click();
  sessions[0] = {...member, member_id: room};
  h.api.observe();
  finish({state: "ready"});
  await pending;
  assert.equal(h.refreshed(), 0);
  assert.equal(h.el("status").textContent, "");
  assert.equal(h.el("dialog").open, false);
});

test("failed redemption clears the secret and allows another paste", async () => {
  const h = harness([member], async () => ({state: "forbidden"}));
  h.paste();
  await h.el("confirm").click();
  assert.equal(h.el("input").value, "");
  assert.equal(h.el("input").disabled, false);
  assert.match(h.el("status").textContent, /another account/);
  assert.equal(h.refreshed(), 0);
});
