// What the task page does after a room command did not simply succeed (#1001,
// docs/modules/room-sync.md, "Durable room command outcomes").
import assert from "node:assert/strict";
import test from "node:test";
import {taskPanel} from "../../../../../../client/shared/src/teamup_client/console/console-tasks.js";

const room = "room-1";
const actor = {id: "session-1", member_id: "member-1", label: "Alpha"};
const task = {
  room_id: room, task_id: "task-1", task_number: 7, title: "Survey", description: null, version: 3, status: "open",
  creator_member_id: "member-2", addressed_member_ids: [], participant_member_ids: [actor.member_id],
  visible_to: [actor.id], assignment: null, stalled_since: null, started_at: null, last_progress_at: null,
  finished_at: null, created_at: "2026-12-01T00:00:00Z", last_activity_at: "2026-12-01T00:00:00Z",
  outcome: null, outcome_reason: null, finished_by_member_id: null,
};
const outcome = (state, reason, can_retry) => ({state, reason, holds_slot: false, can_retry});

// Just enough of a page for the task panel.
class Element {
  constructor(tag) {
    Object.assign(this, {tagName: tag.toUpperCase(), children: [], dataset: {}, className: "", value: "", own: "",
      hidden: false, isConnected: true, parentElement: null, listeners: {}});
  }
  set textContent(value) { this.children = []; this.own = String(value); }
  get textContent() { return this.own + this.children.map((child) => child.textContent ?? child).join(""); }
  get childElementCount() { return this.children.filter((child) => child instanceof Element).length; }
  append(...nodes) {
    for (const node of nodes) {
      if (node instanceof Element) node.parentElement = this;
      this.children.push(node);
    }
  }
  before() {}
  replaceChildren(...nodes) { this.children = []; this.own = ""; this.append(...nodes); }
  remove() {
    if (this.parentElement) this.parentElement.children = this.parentElement.children.filter((child) => child !== this);
  }
  setAttribute() {}
  removeAttribute() {}
  focus() {}
  addEventListener(type, run) { (this.listeners[type] ??= []).push(run); }
  async fire(type) { for (const run of this.listeners[type] ?? []) await run({currentTarget: this}); }
  all(match) {
    return this.children.filter((child) => child instanceof Element)
      .flatMap((child) => [...(match(child) ? [child] : []), ...child.all(match)]);
  }
  querySelectorAll(selector) {
    if (selector === "[data-task-key]") return this.all((node) => "taskKey" in node.dataset);
    if (selector === "[data-task-member]") return this.all((node) => "taskMember" in node.dataset);
    if (selector.startsWith(".task-lane[")) return [];
    return this.all((node) => selector.startsWith(".") ? node.className.split(" ").includes(selector.slice(1))
      : node.tagName === selector.toUpperCase());
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] ?? null; }
}

// The task page of a participant. Each write gets the next answer; `sent` keeps the bodies.
async function withTaskPage(answers, run) {
  const elements = new Map([["task-lanes", "div"], ["task-status", "p"], ["finished-tasks", "button"],
    ["task-lane-nav", "nav"]].map(([id, tag]) => [id, new Element(tag)]));
  const sent = [];
  const previous = globalThis.document;
  globalThis.document = {getElementById: (id) => elements.get(id), createElement: (tag) => new Element(tag),
    activeElement: null};
  try {
    const panel = taskPanel({
      active: () => true, room: () => room, actor: () => actor, sessions: () => [actor],
      leadership: () => null, readOnly: () => false,
      request: async (path, params, action) => {
        if (!action) return {state: "ready", tasks: [task], next_after: null};
        sent.push(action.body);
        return answers[sent.length - 1];
      },
    });
    await panel.refresh({force: true});
    const lanes = elements.get("task-lanes");
    const field = () => {
      const found = lanes.querySelector("textarea");
      assert.ok(found, "the task page has no progress field: " + lanes.textContent);
      return found;
    };
    const press = async (name) => {
      const found = lanes.querySelectorAll("button").find((item) => item.textContent === name);
      assert.ok(found, "no button " + name + ": " + lanes.textContent);
      await found.fire("click");
      // The button starts the write without handing it back.
      for (let turn = 0; turn < 20; turn++) await new Promise((resolve) => setImmediate(resolve));
      return elements.get("task-status").textContent;
    };
    await run({sent, field, press, write: async (note) => {
      field().value = note;
      await field().fire("input");
    }});
  } finally {
    globalThis.document = previous;
  }
}

test("a command that has ended is never offered again because the Board changed", async () => {
  await withTaskPage([
    {state: "command_result_unavailable", disposition: outcome("confirmed", "board_changed", false)},
    {state: "command_outcome_unknown", disposition: outcome("unknown", "board_changed", false)},
    {state: "command_outcome_unknown", disposition: outcome("unknown", "board_changed", true)},
  ], async ({press}) => {
    const confirmed = await press("Finish task");
    assert.match(confirmed, /committed/i);
    assert.doesNotMatch(confirmed, /did not commit|acknowledge|retry|repeat/i);

    const ended = await press("Finish task");
    assert.match(ended, /unknown|could not determine/i);
    assert.doesNotMatch(ended, /acknowledge|retry|repeat/i);

    // While recovery is still possible, the Board advice stays.
    assert.match(await press("Finish task"), /acknowledge the (?:current )?Board/i);
  });
});

for (const state of ["not_found", "conflict"]) {
  test(`after a final refusal (${state}) the same note goes out as a new one`, async () => {
    await withTaskPage([
      {state, disposition: outcome("refused", state === "conflict" ? "server_conflict" : "access_lost", false)},
      {state: "ready"},
    ], async ({sent, field, press, write}) => {
      await write("Half done");
      await press("Report progress");
      assert.equal(field().value, "Half done", "the person has to type the note again");
      assert.equal(await press("Report progress"), "Progress recorded.");
      assert.deepEqual(sent.map(({note}) => note), ["Half done", "Half done"]);
      assert.ok(sent[1].client_progress_id);
      assert.notEqual(sent[1].client_progress_id, sent[0].client_progress_id, "the used key was sent again");
    });
  });
}

// Guards what already works: a new key here could record the note twice.
for (const [name, answer] of Object.entries({
  "an unknown delivery": {state: "command_outcome_unknown", disposition: outcome("unknown", "outcome_unknown", true)},
  "an unknown delivery whose recovery ended": {
    state: "command_outcome_unknown", disposition: outcome("unknown", "server_conflict", false)},
  "a temporary failure": {state: "unavailable", disposition: outcome("temporary", "unavailable", true)},
  "a Board review": {state: "conflict", disposition: outcome("refused", "stale_board_version", true)},
  "an answer without details": {state: "unavailable"},
})) {
  test(`after ${name} the note keeps its key`, async () => {
    await withTaskPage([answer, answer], async ({sent, field, press, write}) => {
      await write("Half done");
      await press("Report progress");
      assert.equal(field().value, "Half done");
      await press("Report progress");
      assert.equal(sent.length, 2);
      assert.deepEqual(sent[1], sent[0]);
    });
  });
}
