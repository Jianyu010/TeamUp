import assert from "node:assert/strict";
import test from "node:test";
import {
  EXACT_COUNT_TTL_MS,
  hasUnexplainedFinishedChange,
  openTaskLanes,
  roomCommandError,
  shouldReloadFinished,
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
