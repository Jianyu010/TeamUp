import assert from "node:assert/strict";
import test from "node:test";
import {checkInLabel, livenessFlag} from "../../../../../../client/shared/src/teamup_client/console/console-members.js";

globalThis.document = {
  createElement: () => ({
    dataset: {},
    setAttribute(name, value) { this[name] = value; },
  }),
};

const now = Date.parse("2026-11-28T16:00:00Z");

test("a reply flag names the message and the waiting time", () => {
  const marker = livenessFlag({
    stage: "flagged", cause: "no_reply", message_id: 6918,
    since: "2026-11-28T15:58:00Z", quiet_since: "2026-11-28T15:43:00Z",
  }, now);
  assert.equal(marker.title, "No reply to msg-6918 for 17 min");
  assert.equal(marker["aria-label"], marker.title);
  assert.equal(marker.className, "liveness-flag");
});

test("an idle flag reports the quiet time", () => {
  const marker = livenessFlag({
    stage: "flagged", cause: "idle", message_id: null, quiet_since: "2026-11-28T14:45:00Z",
  }, now);
  assert.equal(marker.title, "No activity for 75 min");
});

test("members that are not flagged carry no marker", () => {
  for (const stage of ["clear", "waiting", "checked"]) assert.equal(livenessFlag({stage}, now), null);
  assert.equal(livenessFlag(undefined, now), null);
});

test("the last check-in is shown when one exists", () => {
  assert.equal(checkInLabel(null), null);
  const label = checkInLabel({status: "Parsing logs", eta: null, at: "2026-11-28T15:42:00Z"});
  assert.match(label, /^Checked in .+: Parsing logs$/);
  assert.match(checkInLabel({status: "ok", eta: "2026-11-28T17:00:00Z", at: "bad"}), /^Checked in: ok \(ETA /);
});

test("the cause, not the message, decides the tooltip", () => {
  const idleOverMessage = livenessFlag({
    stage: "flagged", cause: "idle", message_id: 6918, quiet_since: "2026-11-28T14:45:00Z",
  }, now);
  assert.equal(idleOverMessage.title, "No activity for 75 min");
  const replyWithoutMessage = livenessFlag({
    stage: "flagged", cause: "no_reply", message_id: null, quiet_since: "2026-11-28T15:43:00Z",
  }, now);
  assert.equal(replyWithoutMessage.title, "No reply for 17 min");
  const offline = livenessFlag({
    stage: "flagged", cause: "offline", message_id: 7, quiet_since: "2026-11-28T15:50:00Z",
  }, now);
  assert.equal(offline.title, "No reply to msg-7 for 10 min");
});
