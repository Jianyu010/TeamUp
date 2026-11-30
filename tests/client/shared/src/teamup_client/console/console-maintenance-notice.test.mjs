import assert from "node:assert/strict";
import {test} from "node:test";
import {
  maintenanceNoticeState,
} from "../../../../../../client/shared/src/teamup_client/console/console-maintenance-notice.mjs";

const expires = Date.parse("2026-11-30T12:05:00Z");
const now = expires - 1;
const notice = {
  id: "job-1",
  starts_at: "2026-11-30T12:01:00Z",
  ends_at: "2026-11-30T12:05:00Z",
  expires_at: "2026-11-30T12:05:00Z",
  message: "Sends and task updates may be interrupted.",
  outcome: null,
  finished_at: null,
};
const pending = {state: "ready", notice};

test("dismissing a pending notice keeps its banner and prevents repeat popups", () => {
  const display = maintenanceNoticeState();
  assert.deepEqual(display.observe(pending, now), {...notice, popup: true});
  display.dismiss();
  assert.deepEqual(display.observe(pending, now), {...notice, popup: false});
  assert.equal(display.observe({state: "ready", notice: {...notice, id: "job-2"}}, now).popup, true);
});

test("transient disconnect preserves the current notice through its expiration", () => {
  const display = maintenanceNoticeState();
  assert.equal(display.observe({state: "unavailable"}, now), null);
  display.observe(pending, now);
  assert.equal(display.observe({state: "unavailable"}, now).id, notice.id);
  assert.equal(display.current(expires), null);
});

test("a late reader displays a finished outcome without opening the pending dialog", () => {
  const display = maintenanceNoticeState();
  const outcome = {...notice, outcome: "rolled_back", finished_at: "2026-11-30T12:03:00Z"};
  assert.deepEqual(display.observe({state: "ready", notice: outcome}, now), {...outcome, popup: false});
  assert.equal(display.observe({state: "ready", notice: null}, now), null);
});

test("unsupported and unauthorized reads clear the projected notice", () => {
  for (const state of ["unsupported", "unauthorized", "sign_in_required"]) {
    const display = maintenanceNoticeState();
    display.observe(pending, now);
    assert.equal(display.observe({state}, now), null);
  }
});


test("a rollback to an older Server retains only previously observed unexpired state", () => {
  const display = maintenanceNoticeState();
  const older = {state: "unsupported", reason: "server_route_missing"};
  assert.equal(display.observe(older, now), null);
  display.observe(pending, now);
  display.dismiss();
  assert.deepEqual(display.observe(older, now), {...notice, popup: false});
  assert.equal(display.observe(older, expires), null);
  const outcome = {...notice, outcome: "completed", finished_at: "2026-11-30T12:03:00Z"};
  display.observe({state: "ready", notice: outcome}, now);
  assert.deepEqual(display.observe(older, now), {...outcome, popup: false});
  assert.equal(display.observe({state: "unauthorized"}, now), null);
});
