import assert from "node:assert/strict";
import test from "node:test";
import {
  EXACT_COUNT_TTL_MS,
  closingLeader,
  finishBody,
  conflictRefusal,
  finishError,
  finishRefusal,
  finishRole,
  recordsOutcome,
  hasUnexplainedFinishedChange,
  openTaskLanes,
  roomCommandError,
  quietTasks,
  shouldReloadFinished,
  taskLastActivity,
  taskOutcome,
  taskPanel,
} from "../../../../../../client/shared/src/teamup_client/console/console-tasks.js";

const first = {id: "first-session", member_id: "first"};
const second = {id: "second-session", member_id: "second"};

function task(task_id, participants, addressed = [], visible_to = [first.id, second.id]) {
  return {task_id, participant_member_ids: participants, addressed_member_ids: addressed, visible_to};
}

function laneIds(tasks, actor) {
  return Object.fromEntries(openTaskLanes(tasks, actor)
    .map(([name, items]) => [name, items.map(({task_id}) => task_id)]));
}

test("Available includes unjoined tasks visible only through their creator", () => {
  const tasks = [
    task("unassigned", []),
    task("assigned-local", [], ["second"]),
    task("assigned-remote", [], ["remote"], [first.id]),
  ];

  assert.deepEqual(laneIds(tasks, first), {
    Available: ["unassigned", "assigned-local", "assigned-remote"],
    Taken: [],
    Ongoing: [],
  });
});

test("durable command feedback distinguishes dispatch, commitment, and uncertainty", () => {
  assert.match(roomCommandError("command_blocked"), /before sending/);
  assert.match(roomCommandError("command_not_sent"), /could not connect before sending/);
  assert.match(roomCommandError("command_outcome_unknown"), /could not determine whether/);
  assert.match(roomCommandError("command_result_unavailable"), /operation committed/);
  assert.match(roomCommandError("command_pending"), /earlier operation/);
  assert.equal(roomCommandError("conflict"), undefined);
});

test("first join moves a task from Available to Ongoing and Taken", () => {
  const open = task("unassigned", []);
  assert.deepEqual(laneIds([open], first), {
    Available: ["unassigned"],
    Taken: [],
    Ongoing: [],
  });

  const joined = {...open, participant_member_ids: ["first"]};
  assert.deepEqual(laneIds([joined], first), {
    Available: [],
    Taken: ["unassigned"],
    Ongoing: ["unassigned"],
  });
});

test("Taken follows the authorized acting session while Ongoing includes remote participants", () => {
  const tasks = [
    task("first-task", ["first"]),
    task("second-task", ["second"]),
    task("remote-task", ["remote"]),
    task("shared", ["first", "second", "remote"]),
    task("scope-missing", ["first"], [], [second.id]),
  ];

  for (const [actor, taken] of [
    [first, ["first-task", "shared"]],
    [second, ["second-task", "shared"]],
    [null, []],
  ]) {
    assert.deepEqual(laneIds(tasks, actor), {
      Available: [],
      Taken: taken,
      Ongoing: tasks.map(({task_id}) => task_id),
    });
  }
});

test("shouldReloadFinished detects late-finished older tasks and fully-loaded count drift", () => {
  // Steady state: no reload needed
  assert.equal(shouldReloadFinished({
    previousTotal: 120, nextTotal: 120, totalExact: true,
    loadedCount: 100, freshCount: 0, fullyLoaded: false,
  }), false);

  // Newest task finished in page 1: incremental prepend suffices
  assert.equal(shouldReloadFinished({
    previousTotal: 120, nextTotal: 121, totalExact: true,
    loadedCount: 100, freshCount: 1, fullyLoaded: false,
  }), false);

  // Older task finished below page 1: total_count increased without fresh items in page 1
  assert.equal(shouldReloadFinished({
    previousTotal: 120, nextTotal: 121, totalExact: true,
    loadedCount: 100, freshCount: 0, fullyLoaded: false,
  }), true);

  // Fully loaded exact list with count mismatch triggers reload even if previousTotal matched
  assert.equal(shouldReloadFinished({
    previousTotal: 76, nextTotal: 76, totalExact: true,
    loadedCount: 75, freshCount: 0, fullyLoaded: true,
  }), true);

  // Fully loaded exact list with matching count does not reload
  assert.equal(shouldReloadFinished({
    previousTotal: 75, nextTotal: 75, totalExact: true,
    loadedCount: 75, freshCount: 0, fullyLoaded: true,
  }), false);

  // Inexact total with no change does not trigger spurious reloads
  assert.equal(shouldReloadFinished({
    previousTotal: 80, nextTotal: 80, totalExact: false,
    loadedCount: 75, freshCount: 0, fullyLoaded: true, page1Count: 50,
  }), false);
  // F14: an inexact (lower-bound) total that moves triggers reload when loaded below page 1
  assert.equal(shouldReloadFinished({
    previousTotal: 80, nextTotal: 83, totalExact: false,
    loadedCount: 75, freshCount: 0, fullyLoaded: false, page1Count: 50,
  }), true);
  // F2: an inexact total change fully explained by page-1 freshCount does not reload or mark stale
  assert.equal(hasUnexplainedFinishedChange({
    previousTotal: 80, nextTotal: 82, totalExact: false,
    loadedCount: 75, freshCount: 2, fullyLoaded: false, page1Count: 50,
  }), false);
  assert.equal(shouldReloadFinished({
    previousTotal: 80, nextTotal: 82, totalExact: false,
    loadedCount: 75, freshCount: 2, fullyLoaded: false, page1Count: 50,
  }), false);
  assert.equal(hasUnexplainedFinishedChange({
    previousTotal: 200, nextTotal: 201, totalExact: false,
    loadedCount: 150, freshCount: 1, fullyLoaded: false, page1Count: 50,
  }), false);
  // F2: an inexact total change NOT explained by page-1 freshCount reloads within limit or marks stale above limit
  assert.equal(hasUnexplainedFinishedChange({
    previousTotal: 80, nextTotal: 83, totalExact: false,
    loadedCount: 75, freshCount: 1, fullyLoaded: false, page1Count: 50,
  }), true);
  assert.equal(shouldReloadFinished({
    previousTotal: 80, nextTotal: 83, totalExact: false,
    loadedCount: 75, freshCount: 1, fullyLoaded: false, page1Count: 50,
  }), true);
  assert.equal(hasUnexplainedFinishedChange({
    previousTotal: 200, nextTotal: 203, totalExact: false,
    loadedCount: 150, freshCount: 1, fullyLoaded: false, page1Count: 50,
  }), true);
  assert.equal(shouldReloadFinished({
    previousTotal: 200, nextTotal: 203, totalExact: false,
    loadedCount: 150, freshCount: 1, fullyLoaded: false, page1Count: 50,
  }), false);
  // F14: inexact total drift does not reload when only page 1 is loaded
  assert.equal(shouldReloadFinished({
    previousTotal: 50, nextTotal: 53, totalExact: false,
    loadedCount: 50, freshCount: 0, fullyLoaded: false, page1Count: 50,
  }), false);
  // F3: an inexact server lower bound below loaded rows matches the clamped previousTotal
  assert.equal(hasUnexplainedFinishedChange({
    previousTotal: 70, nextTotal: 60, totalExact: false,
    loadedCount: 70, freshCount: 0, fullyLoaded: false, page1Count: 50,
  }), false);
  assert.equal(shouldReloadFinished({
    previousTotal: 70, nextTotal: 60, totalExact: false,
    loadedCount: 70, freshCount: 0, fullyLoaded: false, page1Count: 50,
  }), false);
  // F14: explicit force refresh reloads loaded prefix within limit when extended below page 1
  assert.equal(shouldReloadFinished({
    previousTotal: 75, nextTotal: 75, totalExact: true,
    loadedCount: 75, freshCount: 0, fullyLoaded: true, page1Count: 50, force: true,
  }), true);
  assert.equal(shouldReloadFinished({
    previousTotal: 50, nextTotal: 50, totalExact: true,
    loadedCount: 50, freshCount: 0, fullyLoaded: false, page1Count: 50, force: true,
  }), false);

  // A deep list beyond the local window keeps its rows instead of refetching every page,
  // even on force refresh, while hasUnexplainedFinishedChange flags stale drift (F17).
  assert.equal(shouldReloadFinished({
    previousTotal: 400, nextTotal: 401, totalExact: true,
    loadedCount: 300, freshCount: 0, fullyLoaded: false, page1Count: 50, force: true,
  }), false);
  assert.equal(shouldReloadFinished({
    previousTotal: 400, nextTotal: 401, totalExact: true,
    loadedCount: 400, freshCount: 0, fullyLoaded: true, page1Count: 50,
  }), false);
  assert.equal(hasUnexplainedFinishedChange({
    previousTotal: 400, nextTotal: 401, totalExact: true,
    loadedCount: 300, freshCount: 0, fullyLoaded: false, page1Count: 50,
  }), true);
  assert.equal(hasUnexplainedFinishedChange({
    previousTotal: 400, nextTotal: 400, totalExact: true,
    loadedCount: 300, freshCount: 0, fullyLoaded: false, page1Count: 50,
  }), false);
});

test("refreshFinished reloads so a late-finished older task inside the loaded range appears without re-entry", async () => {
  class FakeElement {
    // The panel places its quiet filter beside the Finished button.
    before(...nodes) {
      this.precedingSiblings = [...(this.precedingSiblings ?? []), ...nodes];
    }

    constructor(tag) {
      this.tagName = tag.toUpperCase();
      this.children = [];
      this.parentElement = null;
      this.dataset = {};
      this.className = "";
      this.textContent = "";
      this.attributes = new Map();
      this.listeners = new Map();
      this.hidden = false;
      this.scrollTop = 0;
      this.scrollHeight = 1000;
      this.clientHeight = 900;
      this.isConnected = true;
    }

    append(...nodes) {
      for (const node of nodes) {
        if (typeof node === "object" && node !== null) node.parentElement = this;
        this.children.push(node);
      }
    }

    prepend(...nodes) {
      for (const node of nodes) {
        if (typeof node === "object" && node !== null) node.parentElement = this;
      }
      this.children.unshift(...nodes);
    }

    replaceChildren(...nodes) {
      this.children = [];
      this.append(...nodes);
    }

    setAttribute(name, value) {
      this.attributes.set(name, String(value));
    }

    removeAttribute(name) {
      this.attributes.delete(name);
    }

    addEventListener(type, fn) {
      const list = this.listeners.get(type) ?? [];
      list.push(fn);
      this.listeners.set(type, list);
    }

    dispatch(type) {
      for (const fn of this.listeners.get(type) ?? []) fn();
    }

    querySelectorAll(selector) {
      const matches = [];
      const visit = (node) => {
        for (const child of node.children) {
          if (typeof child !== "object" || child === null) continue;
          const hit = (selector === ".task-list" && child.className.includes("task-list"))
            || (selector === "[data-task-key]" && "taskKey" in child.dataset)
            || (selector === "h3" && child.tagName === "H3")
            || (selector === ".task-card" && child.className.includes("task-card"));
          if (hit) matches.push(child);
          visit(child);
        }
      };
      visit(this);
      return matches;
    }

    querySelector(selector) {
      if (selector === '.task-lane[data-lane="Finished"] .task-list') {
        const lane = this.children.find(
          (child) => child.className.includes("task-lane") && child.dataset.lane === "Finished",
        );
        return lane?.querySelector(".task-list") ?? null;
      }
      return this.querySelectorAll(selector)[0] ?? null;
    }
  }

  const elements = new Map([
    ["task-lanes", new FakeElement("div")],
    ["task-status", new FakeElement("div")],
    ["finished-tasks", new FakeElement("button")],
    ["task-lane-nav", new FakeElement("nav")],
  ]);
  const prevDocument = globalThis.document;
  globalThis.document = {
    getElementById: (id) => elements.get(id),
    createElement: (tag) => new FakeElement(tag),
    activeElement: null,
  };

  try {
    const titles = new Map();
    let exact = true;
    const makeFinished = (num) => ({
      task_id: `task-${num}`,
      task_number: String(num),
      title: titles.get(num) ?? `Task ${num}`,
      description: null,
      status: "finished",
      version: 2,
      creator_member_id: "m1",
      addressed_member_ids: [],
      participant_member_ids: ["m1"],
      visible_to: ["s1"],
      created_at: "2026-12-01T00:00:00Z",
      finished_at: "2026-12-02T00:00:00Z",
    });

    // Start with 60 finished tasks (#70..#11) except #15 is still open.
    const finishedNums = [];
    for (let n = 70; n >= 11; n--) {
      if (n !== 15) finishedNums.push(n);
    }

    const panel = taskPanel({
      active: () => true,
      room: () => "room-1",
      actor: () => ({id: "s1", member_id: "m1", label: "Alpha"}),
      sessions: () => [{id: "s1", member_id: "m1", label: "Alpha"}],
      readOnly: () => false,
      request: async (path, params) => {
        if (path === "/api/task-count") return {state: "unsupported"};
        assert.equal(path, "/api/tasks");
        assert.equal(params.status, "finished");
        const ordered = [...finishedNums].sort((a, b) => b - a);
        const filtered = params.before
          ? ordered.filter((n) => n < Number(params.before))
          : ordered;
        const limit = params.limit ?? 50;
        const slice = filtered.slice(0, limit);
        const hasMore = filtered.length > limit;
        const isContinuation = Boolean(params.before || params.after);
        return {
          state: "ready",
          tasks: slice.map(makeFinished),
          next_after: null,
          next_before: hasMore ? String(slice[slice.length - 1]) : null,
          // Continuations skip count queries (include_counts=false), so the client
          // returns an inexact page-local count while page 1 provides the exact total.
          total_count: isContinuation ? slice.length : ordered.length,
          total_count_exact: isContinuation ? false : exact,
        };
      },
    });

    // Enter Finished view -> loads page 1 (50 items: #70..#21)
    elements.get("finished-tasks").dispatch("click");
    await new Promise((resolve) => setTimeout(resolve, 10));

    // Scroll to bottom -> loads page 2 (#20..#11 excluding #15)
    const list = elements.get("task-lanes").querySelector(".task-list");
    assert.ok(list);
    list.scrollTop = 420;
    list.dispatch("scroll");
    await new Promise((resolve) => setTimeout(resolve, 10));
    assert.equal(list.querySelectorAll(".task-card").length, 59);
    // Page 1's exact total (59) is preserved across the flagged continuation
    assert.equal(list.parentElement.querySelector("h3").textContent, "Finished (59)");

    // Now older task #15 (inside the already-loaded #70..#11 range) finishes!
    finishedNums.push(15);

    // Next refresh without re-entering Finished view reloads, includes #15, and preserves scrollTop
    await panel.refresh({force: true});
    const updatedList = elements.get("task-lanes").querySelector(".task-list");
    const keys = updatedList.querySelectorAll("[data-task-key]").map((el) => el.dataset.taskKey);
    assert.equal(updatedList.querySelectorAll(".task-card").length, 60);
    assert.equal(updatedList.scrollTop, 420);
    assert.ok(
      keys.includes("Finished:task-15"),
      "expected late-finished task #15 to appear after refresh without re-entry",
    );

    // A task that finishes inside page 1's range (#65 below the top #70) is placed in
    // number order rather than prepended above newer tasks.
    finishedNums.splice(finishedNums.indexOf(65), 1);
    await panel.refresh({force: true});
    finishedNums.push(65);
    await panel.refresh({force: true});
    const ordered = elements.get("task-lanes").querySelector(".task-list")
      .querySelectorAll("[data-task-key]").map((el) => Number(el.dataset.taskKey.split("-")[1]));
    assert.ok(ordered.includes(65), "expected #65 to appear after it finished");
    assert.deepEqual(ordered, [...ordered].sort((a, b) => b - a), "Finished stays newest-first");

    // F9: a loaded task inside page 1's range that leaves Finished disappears even when the
    // total is an inexact lower bound, and another task finishing keeps the total unchanged.
    exact = false;
    finishedNums.splice(finishedNums.indexOf(60), 1);
    await panel.refresh({force: true});
    const afterRemoval = elements.get("task-lanes").querySelector(".task-list")
      .querySelectorAll("[data-task-key]").map((el) => el.dataset.taskKey);
    assert.ok(!afterRemoval.includes("Finished:task-60"), "expected reopened #60 to be removed");
    exact = true;

    // F11: an edited task already shown in page 1 is re-rendered in place.
    const before = elements.get("task-lanes").querySelector(".task-list");
    const untouched = before.children.find(
      (node) => node.querySelector("[data-task-key]")?.dataset.taskKey === "Finished:task-69",
    );
    titles.set(70, "Renamed 70");
    await panel.refresh({force: true});
    const after = elements.get("task-lanes").querySelector(".task-list");
    const renamed = after.querySelectorAll("[data-task-key]")
      .find((el) => el.dataset.taskKey === "Finished:task-70");
    assert.equal(renamed.textContent, "Renamed 70");
    assert.ok(after.children.includes(untouched), "unchanged cards are reused, not rebuilt");

    // F15: when fresh is empty and an existing card's fields change (increasing scrollHeight),
    // scrollTop must NOT be shifted by the height delta.
    const listF15 = elements.get("task-lanes").querySelector(".task-list");
    listF15.scrollTop = 300;
    listF15.scrollHeight = 1000;
    const origReplace = listF15.replaceChildren.bind(listF15);
    listF15.replaceChildren = (...nodes) => {
      origReplace(...nodes);
      listF15.scrollHeight = 1120;
    };
    titles.set(70, "Renamed 70 with much longer wrapped title");
    await panel.refresh();
    assert.equal(listF15.scrollTop, 300, "field-only rebuild must not shift scrollTop");
    listF15.replaceChildren = origReplace;

    // F14: deeper row below page 1 (within 100) reconciles on force refresh and on
    // inexact lower-bound total drift, without extra queries on idle background polls.
    titles.set(15, "Edited deeper #15");
    await panel.refresh();
    const beforeForce = elements.get("task-lanes").querySelector(".task-list")
      .querySelectorAll("[data-task-key]").find((el) => el.dataset.taskKey === "Finished:task-15");
    assert.equal(beforeForce.textContent, "Task 15", "idle poll does not refetch page 2");
    await panel.refresh({force: true});
    const afterForce = elements.get("task-lanes").querySelector(".task-list")
      .querySelectorAll("[data-task-key]").find((el) => el.dataset.taskKey === "Finished:task-15");
    assert.equal(afterForce.textContent, "Edited deeper #15", "force refresh reconciles page 2");

    // F14 inexact lower-bound drift: when total_count_exact is false and total moves,
    // deeper rows within 100 reconcile automatically.
    exact = false;
    await panel.refresh();
    titles.set(14, "Edited deeper #14 under inexact drift");
    finishedNums.push(10); // below page 1, bumps lower-bound total
    await panel.refresh();
    const afterDrift = elements.get("task-lanes").querySelector(".task-list")
      .querySelectorAll("[data-task-key]").find((el) => el.dataset.taskKey === "Finished:task-14");
    assert.equal(afterDrift.textContent, "Edited deeper #14 under inexact drift");
    exact = true;
  } finally {
    globalThis.document = prevDocument;
  }
});

test("refreshFinished marks deep list (>100) stale instead of silently dropping unexplained count changes (F17)", async () => {
  class FakeElement {
    // The panel places its quiet filter beside the Finished button.
    before(...nodes) {
      this.precedingSiblings = [...(this.precedingSiblings ?? []), ...nodes];
    }

    constructor(tag) {
      this.tagName = tag.toUpperCase();
      this.children = [];
      this.parentElement = null;
      this.dataset = {};
      this.className = "";
      this.textContent = "";
      this.attributes = new Map();
      this.listeners = new Map();
      this.hidden = false;
      this.scrollTop = 0;
      this.scrollHeight = 1000;
      this.clientHeight = 900;
      this.isConnected = true;
    }

    append(...nodes) {
      for (const node of nodes) {
        if (typeof node === "object" && node !== null) node.parentElement = this;
        this.children.push(node);
      }
    }

    replaceChildren(...nodes) {
      this.children = [];
      this.append(...nodes);
    }

    setAttribute(name, value) {
      this.attributes.set(name, String(value));
    }

    removeAttribute(name) {
      this.attributes.delete(name);
    }

    addEventListener(type, fn) {
      const list = this.listeners.get(type) ?? [];
      list.push(fn);
      this.listeners.set(type, list);
    }

    dispatch(type) {
      for (const fn of this.listeners.get(type) ?? []) fn();
    }

    querySelectorAll(selector) {
      const matches = [];
      const visit = (node) => {
        for (const child of node.children) {
          if (typeof child !== "object" || child === null) continue;
          const hit = (selector === ".task-list" && child.className.includes("task-list"))
            || (selector === "[data-task-key]" && "taskKey" in child.dataset)
            || (selector === "h3" && child.tagName === "H3")
            || (selector === ".task-card" && child.className.includes("task-card"));
          if (hit) matches.push(child);
          visit(child);
        }
      };
      visit(this);
      return matches;
    }

    querySelector(selector) {
      if (selector === '.task-lane[data-lane="Finished"] .task-list') {
        const lane = this.children.find(
          (child) => child.className.includes("task-lane") && child.dataset.lane === "Finished",
        );
        return lane?.querySelector(".task-list") ?? null;
      }
      return this.querySelectorAll(selector)[0] ?? null;
    }
  }

  const elements = new Map([
    ["task-lanes", new FakeElement("div")],
    ["task-status", new FakeElement("div")],
    ["finished-tasks", new FakeElement("button")],
    ["task-lane-nav", new FakeElement("nav")],
  ]);
  const prevDocument = globalThis.document;
  globalThis.document = {
    getElementById: (id) => elements.get(id),
    createElement: (tag) => new FakeElement(tag),
    activeElement: null,
  };

  try {
    // 160 finished tasks (#170..#11), excluding #15 which is still open.
    const finishedNums = [];
    for (let n = 170; n >= 11; n--) {
      if (n !== 15) finishedNums.push(n);
    }
    const makeFinished = (num) => ({
      task_id: `task-${num}`,
      task_number: String(num),
      title: `Task ${num}`,
      description: null,
      status: "finished",
      version: 2,
      creator_member_id: "m1",
      addressed_member_ids: [],
      participant_member_ids: ["m1"],
      visible_to: ["s1"],
      created_at: "2026-12-01T00:00:00Z",
      finished_at: "2026-12-02T00:00:00Z",
    });

    const panel = taskPanel({
      active: () => true,
      room: () => "room-1",
      actor: () => ({id: "s1", member_id: "m1", label: "Alpha"}),
      sessions: () => [{id: "s1", member_id: "m1", label: "Alpha"}],
      readOnly: () => false,
      request: async (path, params) => {
        const ordered = [...finishedNums].sort((a, b) => b - a);
        const filtered = params.before
          ? ordered.filter((n) => n < Number(params.before))
          : ordered;
        const limit = params.limit ?? 50;
        const slice = filtered.slice(0, limit);
        const hasMore = filtered.length > limit;
        return {
          state: "ready",
          tasks: slice.map(makeFinished),
          next_after: null,
          next_before: hasMore ? String(slice[slice.length - 1]) : null,
          total_count: ordered.length,
          total_count_exact: true,
        };
      },
    });

    // Load 3 pages (150 items > FINISHED_RECONCILE_LIMIT = 100)
    elements.get("finished-tasks").dispatch("click");
    await new Promise((resolve) => setTimeout(resolve, 10));
    const list = elements.get("task-lanes").querySelector(".task-list");
    list.scrollTop = 900;
    list.dispatch("scroll");
    await new Promise((resolve) => setTimeout(resolve, 10));
    list.dispatch("scroll");
    await new Promise((resolve) => setTimeout(resolve, 10));
    assert.equal(list.querySelectorAll(".task-card").length, 150);

    // Older task #15 finishes below page 1 -> unexplained count change on deep list
    finishedNums.push(15);
    await panel.refresh();
    const lanes = elements.get("task-lanes");
    const status = elements.get("task-status");
    assert.equal(list.querySelectorAll(".task-card").length, 150, "keeps loaded rows intact");
    assert.equal(lanes.querySelector("h3").textContent, "Finished (160)", "updates heading");
    assert.equal(lanes.dataset.stale, "true", "marks deep list stale");
    assert.equal(status.textContent, "Older finished tasks changed · Reopen Finished to refresh");

    // Stale marker persists across subsequent idle background polls until Finished is reopened
    await panel.refresh();
    assert.equal(lanes.dataset.stale, "true");
    assert.equal(status.textContent, "Older finished tasks changed · Reopen Finished to refresh");

    // Reopening Finished clears stale state immediately and loads fresh data (F1)
    elements.get("finished-tasks").dispatch("click");
    assert.equal(lanes.dataset.stale, undefined, "leaving Finished clears stale marker immediately");
    elements.get("finished-tasks").dispatch("click");
    assert.equal(lanes.dataset.stale, undefined, "reopening Finished keeps stale marker cleared");
    await new Promise((resolve) => setTimeout(resolve, 10));
    assert.equal(lanes.dataset.stale, undefined);
    assert.equal(status.textContent, "");
  } finally {
    globalThis.document = prevDocument;
  }
});

test("Finished replaces an N+ lower bound with the exact union count from /api/task-count", async () => {
  class FakeElement {
    // The panel places its quiet filter beside the Finished button.
    before(...nodes) {
      this.precedingSiblings = [...(this.precedingSiblings ?? []), ...nodes];
    }

    constructor(tag) {
      this.tagName = tag.toUpperCase();
      this.children = [];
      this.parentElement = null;
      this.dataset = {};
      this.className = "";
      this.textContent = "";
      this.attributes = new Map();
      this.listeners = new Map();
      this.hidden = false;
      this.scrollTop = 0;
      this.scrollHeight = 1000;
      this.clientHeight = 900;
      this.isConnected = true;
    }

    append(...nodes) {
      for (const node of nodes) {
        if (typeof node === "object" && node !== null) node.parentElement = this;
        this.children.push(node);
      }
    }

    replaceChildren(...nodes) {
      this.children = [];
      this.append(...nodes);
    }

    setAttribute(name, value) {
      this.attributes.set(name, String(value));
    }

    removeAttribute(name) {
      this.attributes.delete(name);
    }

    addEventListener(type, fn) {
      const list = this.listeners.get(type) ?? [];
      list.push(fn);
      this.listeners.set(type, list);
    }

    dispatch(type) {
      for (const fn of this.listeners.get(type) ?? []) fn();
    }

    querySelectorAll(selector) {
      const matches = [];
      const visit = (node) => {
        for (const child of node.children) {
          if (typeof child !== "object" || child === null) continue;
          const hit = (selector === ".task-list" && child.className.includes("task-list"))
            || (selector === "[data-task-key]" && "taskKey" in child.dataset)
            || (selector === "h3" && child.tagName === "H3")
            || (selector === ".task-card" && child.className.includes("task-card"));
          if (hit) matches.push(child);
          visit(child);
        }
      };
      visit(this);
      return matches;
    }

    querySelector(selector) {
      if (selector === '.task-lane[data-lane="Finished"] .task-list') {
        const lane = this.children.find(
          (child) => child.className.includes("task-lane") && child.dataset.lane === "Finished",
        );
        return lane?.querySelector(".task-list") ?? null;
      }
      return this.querySelectorAll(selector)[0] ?? null;
    }
  }

  const elements = new Map([
    ["task-lanes", new FakeElement("div")],
    ["task-status", new FakeElement("div")],
    ["finished-tasks", new FakeElement("button")],
    ["task-lane-nav", new FakeElement("nav")],
  ]);
  const prevDocument = globalThis.document;
  globalThis.document = {
    getElementById: (id) => elements.get(id),
    createElement: (tag) => new FakeElement(tag),
    activeElement: null,
  };

  try {
    const makeFinished = (num) => ({
      task_id: `task-${num}`,
      task_number: String(num),
      title: `Task ${num}`,
      description: null,
      status: "finished",
      version: 2,
      creator_member_id: "m1",
      addressed_member_ids: [],
      participant_member_ids: ["m1"],
      visible_to: ["s1"],
      created_at: "2026-12-01T00:00:00Z",
      finished_at: "2026-12-02T00:00:00Z",
    });
    const calls = [];
    let countResult = {state: "ready", total_count: 251, total_count_exact: true};
    let lowerBound = 246;
    const panel = taskPanel({
      active: () => true,
      room: () => "room-1",
      actor: () => ({id: "s1", member_id: "m1", label: "Alpha"}),
      sessions: () => [{id: "s1", member_id: "m1", label: "Alpha"}],
      readOnly: () => false,
      request: async (path, params) => {
        calls.push(path);
        if (path === "/api/task-count") {
          assert.deepEqual(params, {room: "room-1", status: "finished"});
          const answer = await countResult;
          if (answer instanceof Error) throw answer;
          return answer;
        }
        const slice = Array.from({length: 50}, (_, i) => 300 - i);
        return {
          state: "ready",
          tasks: slice.map(makeFinished),
          next_after: null,
          next_before: "251",
          total_count: lowerBound,
          total_count_exact: false,
        };
      },
    });

    elements.get("finished-tasks").dispatch("click");
    await new Promise((resolve) => setTimeout(resolve, 10));
    const lanes = elements.get("task-lanes");
    assert.equal(lanes.querySelector("h3").textContent, "Finished (251)");
    assert.equal(calls.filter((path) => path === "/api/task-count").length, 1);

    // A background poll with the same lower bound reuses the exact count without asking again.
    await panel.refresh();
    assert.equal(lanes.querySelector("h3").textContent, "Finished (251)");
    assert.equal(calls.filter((path) => path === "/api/task-count").length, 1);

    // A new lower bound asks again; without an exact answer (older Client or bridge) the
    // honest lower bound stays.
    lowerBound = 247;
    countResult = {state: "ready", total_count: 247, total_count_exact: false};
    await panel.refresh({force: true});
    await new Promise((resolve) => setTimeout(resolve, 10));
    assert.equal(lanes.querySelector("h3").textContent, "Finished (247+)");
    assert.equal(calls.filter((path) => path === "/api/task-count").length, 2);
    countResult = new Error("connection");
    await panel.refresh({force: true});
    await new Promise((resolve) => setTimeout(resolve, 10));
    assert.equal(lanes.querySelector("h3").textContent, "Finished (247+)");
    // F2: a non-exact answer is remembered, so polls do not ask again within the TTL.
    assert.equal(calls.filter((path) => path === "/api/task-count").length, 2);

    // After the TTL the same bound asks again, and a stale count is never shown as exact.
    const realNow = performance.now.bind(performance);
    let skew = EXACT_COUNT_TTL_MS + 1;
    performance.now = () => realNow() + skew;
    try {
      let release;
      countResult = new Promise((resolve) => { release = resolve; });
      await panel.refresh({force: true});
      assert.equal(calls.filter((path) => path === "/api/task-count").length, 3);
      assert.equal(lanes.querySelector("h3").textContent, "Finished (247+)");
      // F1: the reply for bound 247 arrives after the bound moved to 248; it is not applied.
      lowerBound = 248;
      await panel.refresh({force: true});
      release({state: "ready", total_count: 252, total_count_exact: true});
      await new Promise((resolve) => setTimeout(resolve, 10));
      assert.equal(lanes.querySelector("h3").textContent, "Finished (248+)");
    } finally {
      performance.now = realNow;
    }
  } finally {
    globalThis.document = prevDocument;
  }
});

// --- Task outcomes and quiet open tasks (room-tasks.md#task-outcomes) ---

test("a finished task names how it ended only when the Server recorded an outcome", () => {
  assert.deepEqual(taskOutcome({outcome: "completed", outcome_reason: null}),
    {label: "Completed", reason: null});
  assert.deepEqual(taskOutcome({outcome: "stale", outcome_reason: "No reply since March"}),
    {label: "Closed as stale", reason: "No reply since March"});
  assert.deepEqual(taskOutcome({outcome: "superseded", outcome_reason: "Replaced by #9"}),
    {label: "Superseded", reason: "Replaced by #9"});
  // Finished before outcomes existed, or by an older Client: never called completed.
  assert.equal(taskOutcome({outcome: null, outcome_reason: null}), null);
  assert.equal(taskOutcome({}), null);
  // An outcome this Console does not know is not guessed at.
  assert.equal(taskOutcome({outcome: "constructor"}), null);
  assert.equal(taskOutcome({outcome: "abandoned", outcome_reason: "x"}), null);
});

test("last activity falls back to the timestamps an older Server sends", () => {
  assert.equal(taskLastActivity({last_activity_at: "A", last_progress_at: "B", started_at: "C", created_at: "D"}), "A");
  assert.equal(taskLastActivity({last_progress_at: "B", started_at: "C", created_at: "D"}), "B");
  assert.equal(taskLastActivity({last_progress_at: null, started_at: "C", created_at: "D"}), "C");
  assert.equal(taskLastActivity({last_progress_at: null, started_at: null, created_at: "D"}), "D");
  assert.equal(taskLastActivity({}), null);
});

test("the quiet filter keeps open tasks with no activity for at least the chosen time", () => {
  const now = Date.parse("2026-12-10T00:00:00Z");
  const items = [
    {task_id: "exact", last_activity_at: "2026-12-09T00:00:00Z"},
    {task_id: "fresh", last_activity_at: "2026-12-09T00:00:01Z"},
    {task_id: "old", created_at: "2026-11-01T00:00:00Z"},
    {task_id: "progressed", created_at: "2026-11-01T00:00:00Z", last_progress_at: "2026-12-09T12:00:00Z"},
    {task_id: "unknown"},
  ];
  assert.equal(quietTasks(items, 0, now), items);
  assert.deepEqual(quietTasks(items, 86_400, now).map(({task_id}) => task_id), ["exact", "old"]);
  assert.deepEqual(quietTasks(items, 604_800, now).map(({task_id}) => task_id), ["old"]);
});

class OutcomeElement {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.parentElement = null;
    this.dataset = {};
    this.className = "";
    this.attributes = new Map();
    this.listeners = new Map();
    this.hidden = false;
    this.isConnected = true;
    this.value = "";
    this.own = "";
  }

  set textContent(value) {
    this.children = [];
    this.own = String(value);
  }

  // Like the DOM: an element's text is its own plus its descendants'.
  get textContent() {
    return this.own + this.children
      .map((child) => (typeof child === "string" ? child : child.textContent)).join("");
  }

  get childElementCount() {
    return this.children.filter((child) => typeof child === "object").length;
  }

  append(...nodes) {
    for (const node of nodes) {
      if (typeof node === "object" && node !== null) node.parentElement = this;
      this.children.push(node);
    }
  }

  before(...nodes) {
    this.precedingSiblings = [...(this.precedingSiblings ?? []), ...nodes];
  }

  replaceChildren(...nodes) {
    this.children = [];
    this.own = "";
    this.append(...nodes);
  }

  remove() {
    if (this.parentElement) {
      this.parentElement.children = this.parentElement.children.filter((child) => child !== this);
    }
  }

  setAttribute(name, value) { this.attributes.set(name, String(value)); }
  removeAttribute(name) { this.attributes.delete(name); }

  focus() { globalThis.document.focused = this; }

  addEventListener(type, fn) {
    this.listeners.set(type, [...(this.listeners.get(type) ?? []), fn]);
  }

  async dispatch(type) {
    for (const fn of this.listeners.get(type) ?? []) await fn({currentTarget: this});
  }

  all(match) {
    const hits = [];
    const visit = (node) => {
      for (const child of node.children) {
        if (typeof child !== "object" || child === null) continue;
        if (match(child)) hits.push(child);
        visit(child);
      }
    };
    visit(this);
    return hits;
  }

  querySelector(selector) {
    if (selector === '.task-lane[data-lane="Finished"] .task-list') {
      return this.all((node) => node.dataset.lane === "Finished")[0]?.querySelectorAll(".task-list")[0] ?? null;
    }
    return this.querySelectorAll(selector)[0] ?? null;
  }

  querySelectorAll(selector) {
    if (selector === "h3") return this.all((node) => node.tagName === "H3");
    if (selector === "[data-task-key]") return this.all((node) => "taskKey" in node.dataset);
    if (selector === "[data-task-member]") return this.all((node) => "taskMember" in node.dataset);
    return this.all((node) => node.className.split(" ").includes(selector.slice(1)));
  }
}

async function outcomePanel(run) {
  const elements = new Map([
    ["task-lanes", new OutcomeElement("div")],
    ["task-status", new OutcomeElement("p")],
    ["finished-tasks", new OutcomeElement("button")],
    ["task-lane-nav", new OutcomeElement("nav")],
  ]);
  const previous = globalThis.document;
  globalThis.document = {
    getElementById: (id) => elements.get(id),
    createElement: (tag) => new OutcomeElement(tag),
    activeElement: null,
  };
  const day = 86_400_000;
  const ago = (days) => new Date(Date.now() - days * day).toISOString();
  const base = {
    room_id: "room-1", description: null, version: 1, creator_member_id: "m1",
    addressed_member_ids: [], participant_member_ids: [], visible_to: ["s1"],
    assignment: null, stalled_since: null, started_at: null, last_progress_at: null,
    finished_at: null, outcome: null, outcome_reason: null, finished_by_member_id: null,
  };
  const open = [
    {...base, task_id: "new", task_number: "1", title: "Fresh idea", status: "open",
      created_at: ago(0.5), last_activity_at: ago(0.5)},
    {...base, task_id: "week", task_number: "2", title: "Forgotten survey", status: "open",
      created_at: ago(9), last_activity_at: ago(9)},
    {...base, task_id: "worked", task_number: "3", title: "Slow migration", status: "open",
      participant_member_ids: ["m1"], created_at: ago(20), started_at: ago(19),
      last_progress_at: ago(4), last_activity_at: ago(4)},
  ];
  const finished = [
    {...base, task_id: "f-stale", task_number: "4", title: "Old survey", status: "finished",
      version: 2, created_at: ago(40), finished_at: ago(1), outcome: "stale",
      outcome_reason: "Nobody picked this up in a month", finished_by_member_id: "m2"},
    {...base, task_id: "f-done", task_number: "5", title: "Ship the fix", status: "finished",
      version: 2, created_at: ago(5), finished_at: ago(2), outcome: "completed",
      finished_by_member_id: "m1"},
    {...base, task_id: "f-legacy", task_number: "6", title: "Before outcomes", status: "finished",
      version: 2, created_at: ago(90), finished_at: ago(80)},
  ];
  const requests = [];
  const panel = taskPanel({
    active: () => true,
    room: () => "room-1",
    actor: () => ({id: "s1", member_id: "m1", label: "Alpha"}),
    sessions: () => [{id: "s1", member_id: "m1", label: "Alpha"}],
    readOnly: () => false,
    request: async (path, params) => {
      requests.push([path, params]);
      if (path === "/api/tasks") {
        return {state: "ready", tasks: params.status === "open" ? open : finished,
          next_after: null, open_count: open.length, finished_count: finished.length};
      }
      if (path === "/api/task-events") {
        return {state: "ready", next_after: null, events: [
          {actor_member_id: "m1", kind: "created", created_at: ago(40), note: null},
          {actor_member_id: "m2", kind: "finished", created_at: ago(1), note: null,
            outcome: "stale", outcome_reason: "Nobody picked this up in a month"},
        ]};
      }
      return {state: "ready", count: finished.length, exact: true};
    },
  });
  panel.updateMemberNames(new Map([["m1", "Alpha"], ["m2", "Room Lead"]]));
  try {
    await run({panel, elements, requests});
  } finally {
    globalThis.document = previous;
  }
}

const headings = (lanes) => lanes.querySelectorAll("h3").map((node) => node.textContent);
const cardTitles = (lanes) => lanes.querySelectorAll(".task-card").map((node) => node.children[0].textContent);

test("Quiet for narrows the open lanes on screen and never asks the Server to change a task", async () => {
  await outcomePanel(async ({panel, elements, requests}) => {
    const lanes = elements.get("task-lanes");
    const archive = elements.get("finished-tasks");
    await panel.refresh({force: true});
    const bar = archive.precedingSiblings[0];
    const select = bar.children.find((child) => typeof child === "object");
    assert.equal(archive.precedingSiblings.length, 1);
    assert.equal(bar.tagName, "LABEL");
    assert.equal(bar.textContent.startsWith("Quiet for"), true);
    assert.deepEqual(select.children.map((option) => [option.textContent, option.value]),
      [["Any time", "0"], ["1 day", "86400"], ["3 days", "259200"], ["7 days", "604800"]]);
    assert.deepEqual(headings(lanes), ["Available (2)", "Taken (1)", "Ongoing (1)"]);

    const before = requests.length;
    select.value = "259200";
    await select.dispatch("change");
    assert.deepEqual(headings(lanes), ["Available (1 of 2)", "Taken (1 of 1)", "Ongoing (1 of 1)"]);
    assert.deepEqual(cardTitles(lanes), ["Forgotten survey", "Slow migration", "Slow migration"]);

    select.value = "604800";
    await select.dispatch("change");
    assert.deepEqual(headings(lanes), ["Available (1 of 2)", "Taken (0 of 1)", "Ongoing (0 of 1)"]);
    assert.equal(lanes.querySelectorAll(".muted").some((node) => node.textContent === "No quiet tasks"), true);
    // Filtering is a view: no request, and so no write, follows from choosing a threshold.
    assert.equal(requests.length, before);

    select.value = "0";
    await select.dispatch("change");
    assert.deepEqual(headings(lanes), ["Available (2)", "Taken (1)", "Ongoing (1)"]);
  });
});

test("Finished cards say how each task ended, who closed it, and stay plain without an outcome", async () => {
  await outcomePanel(async ({panel, elements}) => {
    const lanes = elements.get("task-lanes");
    const archive = elements.get("finished-tasks");
    await panel.refresh({force: true});
    await archive.dispatch("click");
    await new Promise((resolve) => setTimeout(resolve, 0));
    assert.equal(archive.precedingSiblings[0].hidden, true);

    const cards = lanes.querySelectorAll(".task-card");
    const text = Object.fromEntries(cards.map((card) => [card.children[0].textContent, card]));
    const outcomeOf = (card) => card.querySelectorAll(".task-outcome").map((node) => node.textContent);
    const lines = (card) => card.querySelectorAll(".muted").map((node) => node.textContent);

    assert.deepEqual(outcomeOf(text["Old survey"]), ["Closed as stale · Nobody picked this up in a month"]);
    assert.equal(text["Old survey"].querySelectorAll(".task-outcome")[0].dataset.outcome, "stale");
    assert.equal(lines(text["Old survey"]).some((line) => /^Finished · .* · by Room Lead$/.test(line)), true);

    assert.deepEqual(outcomeOf(text["Ship the fix"]), ["Completed"]);
    assert.equal(lines(text["Ship the fix"]).some((line) => /^Finished · .* · by Alpha$/.test(line)), true);

    // No recorded outcome: the card says Finished and nothing about completion.
    assert.deepEqual(outcomeOf(text["Before outcomes"]), []);
    assert.equal(lines(text["Before outcomes"]).some((line) => /^Finished · /.test(line)), true);
    assert.equal(/complete/i.test(text["Before outcomes"].textContent), false);

    const history = text["Old survey"].all((node) => node.tagName === "BUTTON" && node.textContent === "History")[0];
    await history.dispatch("click");
    const events = text["Old survey"].querySelectorAll(".task-events")[0].children.map((node) => node.textContent);
    assert.equal(events.length, 2);
    assert.match(events[1], /^Room Lead · finished · .* · Closed as stale · Nobody picked this up in a month$/);
  });
});

// Finishing with an outcome and the leader's close (client-console.md#finishing-with-an-outcome).
const leadBy = (leader, deputy, emergency) => ({
  leadership_epoch: 1,
  leader: leader ? {member_id: leader[0], available: leader[1]} : null,
  deputy: deputy ? {member_id: deputy[0], available: deputy[1]} : null,
  emergency_deputy: emergency ? {member_id: emergency[0], available: emergency[1]} : null,
  acting_member_id: null,
});

test("the leader's authority follows availability and never reaches the emergency deputy", () => {
  assert.equal(closingLeader(leadBy(["lead", true], ["dep", true])), "lead");
  assert.equal(closingLeader(leadBy(["lead", false], ["dep", true])), "dep");
  assert.equal(closingLeader(leadBy(["lead", false], ["dep", false], ["em", true])), "lead");
  assert.equal(closingLeader(leadBy(["lead", false], null, ["em", true])), "lead");
  assert.equal(closingLeader(leadBy(null, ["dep", true])), "dep");
  assert.equal(closingLeader(null), null);
});

test("a card offers outcome controls only to those who may use them and only when outcomes are recorded", () => {
  const actor = {id: "s1", member_id: "m1"};
  const led = leadBy(["m1", true]);
  const open = {status: "open", visible_to: ["s1"], participant_member_ids: [], creator_member_id: "other",
    outcome: null};
  assert.equal(finishRole({...open, creator_member_id: "m1"}, actor, null), "owner");
  assert.equal(finishRole({...open, participant_member_ids: ["m1"]}, actor, null), "owner");
  // A leader who also owns the task finishes it as its owner, with every outcome.
  assert.equal(finishRole({...open, creator_member_id: "m1"}, actor, led), "owner");
  assert.equal(finishRole(open, actor, led), "leader");
  assert.equal(finishRole(open, actor, leadBy(["lead", true], ["m1", true])), null);
  assert.equal(finishRole(open, actor, leadBy(["lead", false], ["m1", true])), "leader");
  assert.equal(finishRole(open, actor, leadBy(["lead", false], ["dep", false], ["m1", true])), null);
  assert.equal(finishRole(open, actor, null), null);
  // Not visible to the acting session, finished, or nobody acting: nothing.
  assert.equal(finishRole({...open, visible_to: ["s2"]}, actor, led), null);
  assert.equal(finishRole({...open, status: "finished"}, actor, led), null);
  assert.equal(finishRole(open, null, led), null);
  // A Server that records no outcomes sends no outcome field: the plain button, and no leader close.
  const {outcome: _, ...legacy} = open;
  assert.equal(recordsOutcome(legacy), false);
  assert.equal(finishRole({...legacy, creator_member_id: "m1"}, actor, led), "plain");
  assert.equal(finishRole(legacy, actor, led), null);
});

test("a close always carries its reason and the version that was shown", () => {
  const shown = {version: 7};
  assert.deepEqual(finishBody(shown, "completed", "  "), {body: {outcome: "completed"}});
  assert.deepEqual(finishBody(shown, "completed", " Shipped in 1.4 "),
    {body: {outcome: "completed", outcome_reason: "Shipped in 1.4"}});
  for (const outcome of ["stale", "superseded"]) {
    assert.deepEqual(finishBody(shown, outcome, " Replaced by task 9 "),
      {body: {outcome, outcome_reason: "Replaced by task 9", expected_version: 7}});
    assert.match(finishBody(shown, outcome, "   ").problem, /Enter a reason/);
    assert.equal(finishBody(shown, outcome, "   ").body, undefined);
  }
  assert.match(finishBody(shown, "stale", "x".repeat(501)).problem, /500 characters/);
  assert.match(finishBody(shown, "abandoned", "why").problem, /Choose how/);
  assert.match(finishBody(shown, "toString", "why").problem, /Choose how/);
});

test("each refusal of a close is said in plain words", () => {
  // `not_found` names no cause, so it is worded from a fresh read instead (finishRefusal).
  assert.equal(finishError("not_found"), undefined);
  assert.match(finishError("conflict", "leader"), /changed before it could be closed/);
  assert.match(finishError("conflict", "owner"), /read it again/);
  assert.match(finishError("unsupported_capability", "owner"), /does not record how tasks ended/);
  assert.match(finishError("invalid_request", "owner"), /Check the reason/);
  assert.equal(finishError("toString", "owner"), undefined);
});

async function closePanel({actor, leadership = () => null, workspace, tasks, answer}, run) {
  const elements = new Map([
    ["task-lanes", new OutcomeElement("div")],
    ["task-status", new OutcomeElement("p")],
    ["finished-tasks", new OutcomeElement("button")],
    ["task-lane-nav", new OutcomeElement("nav")],
  ]);
  const previous = globalThis.document;
  globalThis.document = {
    getElementById: (id) => elements.get(id),
    createElement: (tag) => new OutcomeElement(tag),
    activeElement: null,
  };
  const writes = [];
  const panel = taskPanel({
    active: () => true,
    room: () => "room-1",
    actor: () => actor,
    sessions: () => [actor],
    leadership,
    readOnly: () => false,
    request: async (path, params, action) => {
      if (path === "/api/tasks") return {state: "ready", tasks: tasks(), next_after: null};
      // What the Client reports now; the page's own projection may be older.
      if (path === "/api/workspace") return {rooms: [{id: "room-1", leadership: (workspace ?? leadership)()}]};
      writes.push([path, params, action?.body]);
      return answer(writes.length);
    },
  });
  const lanes = elements.get("task-lanes");
  const card = (title) => lanes.querySelectorAll(".task-card")
    .find((node) => node.children[0].textContent === title);
  const controls = (title) => {
    const found = card(title);
    const [form] = found.querySelectorAll(".task-finish");
    return {
      form,
      buttons: found.all((node) => node.tagName === "BUTTON").map((node) => node.textContent),
      choice: form?.all((node) => node.tagName === "SELECT")[0],
      reason: form?.all((node) => node.tagName === "TEXTAREA")[0],
      send: form?.all((node) => node.tagName === "BUTTON")[0],
      // A label's caption: its own text, or the caption element before its control.
      labels: form?.all((node) => node.tagName === "LABEL")
        .map((node) => node.own || node.children[0].textContent) ?? [],
      press: (label) => found.all((node) => node.tagName === "BUTTON" && node.textContent === label)[0]
        .dispatch("click"),
    };
  };
  try {
    await panel.refresh({force: true});
    await run({panel, writes, controls, status: elements.get("task-status")});
  } finally {
    globalThis.document = previous;
  }
}

const closable = {
  room_id: "room-1", description: null, version: 3, creator_member_id: "author", status: "open",
  addressed_member_ids: [], participant_member_ids: [], visible_to: ["s1"], assignment: null,
  stalled_since: null, started_at: null, last_progress_at: null, finished_at: null,
  created_at: "2026-12-01T00:00:00.000000Z", last_activity_at: "2026-12-01T00:00:00.000000Z",
  outcome: null, outcome_reason: null, finished_by_member_id: null,
};

test("a creator finishes with an outcome; a close needs a reason before anything is sent", async () => {
  const mine = {...closable, task_id: "mine", task_number: "1", title: "My task", creator_member_id: "m1"};
  await closePanel({
    actor: {id: "s1", member_id: "m1", label: "Alpha"},
    tasks: () => [mine],
    answer: () => ({state: "ready"}),
  }, async ({writes, controls, status}) => {
    let {choice, reason, send, labels, buttons} = controls("My task");
    assert.deepEqual(choice.children.map((option) => [option.value, option.textContent]),
      [["completed", "Completed"], ["stale", "Closed as stale"], ["superseded", "Superseded"]]);
    assert.deepEqual(labels, ["How it ended", "Reason (optional)"]);
    assert.equal(send.textContent, "Finish task");
    // One way to finish: the bodiless button is not drawn beside the form.
    assert.equal(buttons.filter((label) => label === "Finish task").length, 1);

    choice.value = "superseded";
    await choice.dispatch("change");
    assert.deepEqual(controls("My task").labels, ["How it ended", "Reason (required)"]);
    await send.dispatch("click");
    assert.match(status.textContent, /Enter a reason/);
    assert.deepEqual(writes, []);

    reason.value = "Replaced by task 9";
    await reason.dispatch("input");
    await send.dispatch("click");
    assert.deepEqual(writes, [["/api/tasks/mine/finish", {room: "room-1", session: "s1"},
      {outcome: "superseded", outcome_reason: "Replaced by task 9", expected_version: 3}]]);
    assert.equal(status.textContent, "Task finished.");

    // Completed needs no reason and sends no version.
    ({choice, reason, send} = controls("My task"));
    assert.equal(choice.value, "completed");
    assert.equal(reason.value, "");
    await send.dispatch("click");
    assert.deepEqual(writes[1][2], {outcome: "completed"});
  });
});

test("a draft of the close survives a repaint of the card", async () => {
  let version = 3;
  const mine = () => ({...closable, task_id: "mine", task_number: "1", title: "My task",
    creator_member_id: "m1", version});
  await closePanel({
    actor: {id: "s1", member_id: "m1", label: "Alpha"},
    tasks: () => [mine()],
    answer: () => ({state: "ready"}),
  }, async ({panel, writes, controls}) => {
    const {choice, reason} = controls("My task");
    choice.value = "stale";
    await choice.dispatch("change");
    reason.value = "Owner left the project";
    await reason.dispatch("input");
    version = 4;  // Someone else's progress arrives and the card is drawn again.
    await panel.refresh({force: true});
    const again = controls("My task");
    assert.notEqual(again.choice, choice);
    assert.equal(again.choice.value, "stale");
    assert.equal(again.reason.value, "Owner left the project");
    await again.send.dispatch("click");
    // The version sent is the one now on screen, not the one the draft began with.
    assert.equal(writes[0][2].expected_version, 4);
  });
});

test("a refused close is worded by what reading the task again shows", async () => {
  const lead = {id: "s1", member_id: "lead", label: "Lead"};
  const led = leadBy(["lead", true], ["dep", true]);
  const open = {...closable, task_id: "theirs", task_number: "2", title: "Abandoned task"};
  const mine = {...open, creator_member_id: "lead"};
  const says = (...args) => finishRefusal(...args);
  // Still open, still leading: the Server's trust rule is the only cause left.
  assert.match(says("leader", true, open, lead, led), /acting leader or deputy, with an account in the room’s trusted pool/);
  // Finished, removed or hidden meanwhile: never blamed on leadership.
  for (const now of [undefined, {...open, status: "finished"}, {...open, visible_to: ["s2"]}]) {
    assert.match(says("leader", true, now, lead, led), /no longer open, or the selected session can no longer see it/);
    assert.doesNotMatch(says("leader", true, now, lead, led), /leader|deputy|trusted/);
    assert.match(says("owner", true, now, lead, led), /no longer open/);
  }
  // Leadership moved while the form was open.
  assert.match(says("leader", true, open, lead, leadBy(["other", true])), /leadership changed/);
  assert.match(says("leader", true, open, lead, null), /leadership changed/);
  // The session's own task, still open: no claim about leadership.
  assert.match(says("owner", true, mine, lead, led), /still open, but this operation is unavailable/);
  assert.match(says("leader", true, mine, lead, led), /still open, but this operation is unavailable/);
  // The re-read failed: say so instead of guessing.
  for (const role of ["leader", "owner"]) {
    assert.match(says(role, false, open, lead, led), /could not be read again to say why/);
  }
  for (const role of ["leader", "owner"]) {
    for (const read of [true, false]) {
      for (const now of [undefined, open, mine]) {
        assert.match(says(role, read, now, lead, led), /Nothing was changed\.$/);
      }
    }
  }
});

test("a conflict is worded by whether the task could be read again and is still shown", () => {
  const open = {...closable, task_id: "theirs", task_number: "2", title: "Abandoned task"};
  assert.match(conflictRefusal(true, open, false), /Its current state is shown; read it again/);
  // The re-read failed: never claim the current state is shown.
  assert.match(conflictRefusal(false, open, false), /its current state could not be loaded/);
  assert.doesNotMatch(conflictRefusal(false, open, false), /is shown/);
  // Still open, but the Quiet for filter hides the card: say so, never "no longer open".
  assert.match(conflictRefusal(true, open, true), /no longer matches the Quiet for filter/);
  assert.doesNotMatch(conflictRefusal(true, open, true), /no longer open|is shown;/);
  for (const gone of [undefined, {...open, status: "finished"}]) {
    assert.match(conflictRefusal(true, gone, false), /no longer open/);
  }
});

test("the page reads the tasks again after a refused close and says what it found", async () => {
  const lead = {id: "s1", member_id: "lead", label: "Lead"};
  const theirs = {...closable, task_id: "theirs", task_number: "2", title: "Abandoned task"};
  const other = {...closable, task_id: "other", task_number: "4", title: "Other task"};
  let listed = [theirs, other];
  let leadership = leadBy(["lead", true], ["dep", true]);
  let reads = 0;
  let broken = false;
  let reported = null;
  const answers = [];
  await closePanel({
    actor: lead,
    leadership: () => leadership,
    workspace: () => reported ?? leadership,
    tasks: () => {
      reads++;
      if (broken) throw new Error("connection");
      return listed;
    },
    answer: () => answers.shift() ?? {state: "not_found"},
  }, async ({panel, writes, controls, status}) => {
    const close = async (title) => {
      const current = controls(title);
      current.reason.value = "Nobody is continuing this";
      await current.reason.dispatch("input");
      const before = reads;
      await current.send.dispatch("click");
      return reads - before;
    };
    // Someone finished it meanwhile: the list no longer has it.
    listed = [other];
    assert.equal(await close("Abandoned task"), 1);
    assert.match(status.textContent, /no longer open, or the selected session can no longer see it/);
    assert.doesNotMatch(status.textContent, /leader/);
    // The same when the Server calls it a conflict: there is no current state to point at.
    listed = [other, theirs];
    await panel.refresh({force: true});
    answers.push({state: "conflict"});
    listed = [other];
    await close("Abandoned task");
    assert.match(status.textContent, /no longer open, or the selected session can no longer see it/);
    assert.doesNotMatch(status.textContent, /current state is shown/);
    // A conflict whose re-read fails does not claim the current state is shown.
    listed = [other, theirs];
    await panel.refresh({force: true});
    answers.push({state: "conflict"});
    broken = true;
    await close("Abandoned task");
    assert.match(status.textContent, /its current state could not be loaded/);
    broken = false;
    listed = [other];
    await panel.refresh({force: true});
    // Leadership moved before the next close was answered.
    const pending = controls("Other task");
    pending.reason.value = "Nobody is continuing this";
    await pending.reason.dispatch("input");
    leadership = leadBy(["dep", true]);
    await pending.send.dispatch("click");
    assert.match(status.textContent, /leadership changed/);
    assert.equal(controls("Other task").form, undefined);
    // The page still draws the old leadership, but the Client already reports the new one:
    // the refusal is worded by the fresh read, not by the stale projection.
    leadership = leadBy(["lead", true]);
    reported = leadBy(["dep", true]);
    await panel.refresh({force: true});
    assert.equal(controls("Other task").send.textContent, "Close task");
    await close("Other task");
    assert.match(status.textContent, /leadership changed/);
    assert.doesNotMatch(status.textContent, /trusted pool/);
    reported = null;
    // The tasks cannot be read again.
    leadership = leadBy(["lead", true]);
    listed = [other, theirs];
    await panel.refresh({force: true});
    broken = true;
    await close("Abandoned task");
    assert.match(status.textContent, /could not be read again to say why/);
    assert.equal(writes.length, 6);
  });
});

test("the leader closes a task it has not joined, as stale or superseded only", async () => {
  const theirs = {...closable, task_id: "theirs", task_number: "2", title: "Abandoned task"};
  const hidden = {...closable, task_id: "hidden", task_number: "3", title: "Not mine to see",
    addressed_member_ids: ["other"], visible_to: ["s2"]};
  const answers = [{state: "not_found"}, {state: "conflict"}, {state: "unsupported_capability"},
    {state: "command_outcome_unknown"}, {state: "ready"}];
  await closePanel({
    actor: {id: "s1", member_id: "lead", label: "Lead"},
    leadership: () => leadBy(["lead", true], ["dep", true]),
    tasks: () => [theirs, hidden],
    answer: (count) => answers[count - 1],
  }, async ({writes, controls, status}) => {
    const {choice, reason, send, labels, buttons} = controls("Abandoned task");
    assert.deepEqual(choice.children.map((option) => option.value), ["stale", "superseded"]);
    assert.deepEqual(labels, ["How it ended", "Reason (required)"]);
    assert.equal(send.textContent, "Close task");
    // An unaddressed task can still be joined; nothing offers a plain or completed finish.
    assert.deepEqual(buttons, ["Join task", "Close task", "History"]);
    // No control at all for a task the acting session cannot see.
    assert.equal(controls("Not mine to see").form, undefined);
    assert.deepEqual(controls("Not mine to see").buttons, ["History"]);

    await send.dispatch("click");
    assert.match(status.textContent, /Enter a reason/);
    assert.deepEqual(writes, []);

    const close = async () => {
      const current = controls("Abandoned task");
      current.reason.value = "Nobody has worked on this since November";
      await current.reason.dispatch("input");
      await current.send.dispatch("click");
    };
    await close();
    assert.deepEqual(writes[0], ["/api/tasks/theirs/finish", {room: "room-1", session: "s1"},
      {outcome: "stale", outcome_reason: "Nobody has worked on this since November", expected_version: 3}]);
    // The task is still listed and the session still leads: only the Server's trust rule is left.
    assert.match(status.textContent, /still open, but the Server refused to close it: only the room’s acting leader/);
    await close();
    assert.match(status.textContent, /changed before it could be closed/);
    await close();
    assert.match(status.textContent, /does not record how tasks ended/);
    await close();
    assert.match(status.textContent, /could not determine whether the operation committed/);
    // Every refusal kept the reason, and the same request went out each time.
    assert.equal(new Set(writes.map((write) => JSON.stringify(write))).size, 1);
    await close();
    assert.equal(status.textContent, "Task closed.");
    assert.equal(writes.length, 5);
  });
});

test("the close control follows the room's leadership and is absent without recorded outcomes", async () => {
  let leadership = leadBy(["lead", true], ["dep", true]);
  const theirs = {...closable, task_id: "theirs", task_number: "2", title: "Abandoned task"};
  const {outcome: _o, outcome_reason: _r, finished_by_member_id: _f, last_activity_at: _l, ...legacy} = closable;
  const older = {...legacy, task_id: "older", task_number: "4", title: "From an older Server"};
  const olderMine = {...legacy, task_id: "older-mine", task_number: "5", title: "Mine on an older Server",
    creator_member_id: "dep"};
  await closePanel({
    actor: {id: "s1", member_id: "dep", label: "Deputy"},
    leadership: () => leadership,
    tasks: () => [theirs, older, olderMine],
    answer: () => ({state: "ready"}),
  }, async ({panel, writes, controls}) => {
    // The leader is available, so the deputy holds no authority yet.
    assert.equal(controls("Abandoned task").form, undefined);
    leadership = leadBy(["lead", false], ["dep", true]);
    await panel.refresh({force: true});
    assert.equal(controls("Abandoned task").send.textContent, "Close task");
    // The pair cannot record outcomes for these: no close, and the owner's plain finish only.
    assert.equal(controls("From an older Server").form, undefined);
    assert.deepEqual(controls("From an older Server").buttons, ["Join task", "History"]);
    assert.equal(controls("Mine on an older Server").form, undefined);
    assert.deepEqual(controls("Mine on an older Server").buttons, ["Join task", "Finish task", "History"]);
    await controls("Mine on an older Server").press("Finish task");
    assert.deepEqual(writes, [["/api/tasks/older-mine/finish", {room: "room-1", session: "s1"}, undefined]]);
    // Leadership moving back removes the control without any task changing.
    leadership = leadBy(["lead", true], ["dep", true]);
    await panel.refresh({});
    assert.equal(controls("Abandoned task").form, undefined);
  });
});
