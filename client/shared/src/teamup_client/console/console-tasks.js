const byId = (id) => document.getElementById(id);
const laneNames = ["Available", "Taken", "Ongoing"];
const errors = {
  board_ack_required: "Read and acknowledge the room board through your agent.",
  conflict: "The task changed. Its current state has been refreshed.",
  not_found: "This task operation is unavailable to the selected session.",
  not_registered: "Register the selected session first.",
  unauthorized: "This session is no longer authorized.",
  invalid_request: "Check the progress note and try again.",
  unavailable: "TeamUp could not confirm the operation. You can retry.",
};
const commandErrors = {
  command_not_sent: "TeamUp could not connect before sending the operation. Retry with the same request.",
  command_outcome_unknown: "TeamUp could not determine whether the operation committed. Do not submit a replacement.",
  command_pending: "An earlier operation is still pending for this room.",
  command_blocked: "TeamUp blocked the operation before sending it.",
  command_result_unavailable: "The operation committed, but its result is unavailable.",
  member_identity_changed: "The selected session no longer matches its registered TeamUp member.",
  retirement_pending: "TeamUp has yet to confirm this session’s retirement.",
};

// Refusals of a finish that says how the task ended, in the reader's words
// (client-console.md#finishing-with-an-outcome).
const closeErrors = {
  conflict: "The task changed before it could be closed. Its current state is shown; read it again before closing.",
  unsupported_capability: "The Server does not record how tasks ended. Nothing was changed.",
  invalid_request: "Check the reason and try again.",
};
// A refused finish that names no cause is worded by what a fresh read of the tasks shows.
const closeRefused = {
  unread: "The Server refused this, and the tasks could not be read again to say why. Nothing was changed.",
  gone: "This task is no longer open, or the selected session can no longer see it. Nothing was changed.",
  leadership: "The room’s leadership changed, so the selected session can no longer close a task "
    + "it has not joined. Nothing was changed.",
  authority: "The task is still open, but the Server refused to close it: only the room’s acting leader "
    + "or deputy, with an account in the room’s trusted pool, can close a task they have not joined. "
    + "Nothing was changed.",
  owner: "The task is still open, but this operation is unavailable to the selected session. "
    + "Nothing was changed.",
  conflictUnread: "The task changed before it could be closed, and its current state could not be "
    + "loaded. Nothing was changed; read the tasks again before closing.",
  filtered: "The task changed before it could be closed and no longer matches the Quiet for filter, "
    + "so its card is hidden. Nothing was changed; choose Any time to see its current state.",
};

// How a `conflict` on a finish is worded once the tasks were read again: `read` is false when
// that read failed, `task` is the task as now loaded, `hidden` whether the Quiet for filter hides it.
export function conflictRefusal(read, task, hidden) {
  if (!read) return closeRefused.conflictUnread;
  if (!task || task.status !== "open") return closeRefused.gone;
  return hidden ? closeRefused.filtered : closeErrors.conflict;
}

export function roomCommandError(state, disposition) {
  if (disposition?.state === "confirmed") return "The operation committed. Do not resend.";
  if (disposition?.state === "unknown") {
    if (disposition.can_retry === true && disposition.reason === "board_changed") {
      return "Read and acknowledge the current Board, then retry exactly the same operation.";
    }
    return "Delivery is unknown. Do not submit a replacement.";
  }
  if (disposition?.state === "refused" && disposition.can_retry === true &&
      disposition.reason === "stale_board_version") {
    return "The earlier operation did not commit. Repeat the same request after Board review.";
  }
  return Object.hasOwn(commandErrors, state) ? commandErrors[state] : undefined;
}

function element(tag, text, css) {
  const item = document.createElement(tag);
  if (text) item.textContent = text;
  if (css) item.className = css;
  return item;
}

function button(label, handler, css) {
  const item = element("button", label, css);
  item.type = "button";
  item.addEventListener("click", handler);
  return item;
}

function time(stamp) {
  if (!stamp) return "";
  const date = new Date(stamp);
  return Number.isNaN(date.getTime()) ? "" : date.toLocaleString([], {
    month: "short", day: "numeric", hour: "2-digit", minute: "2-digit",
  });
}

export function openTaskLanes(items, actor) {
  const available = items.filter((task) => !task.participant_member_ids.length);
  const ongoing = items.filter((task) => task.participant_member_ids.length);
  const taken = actor
    ? ongoing.filter((task) => task.visible_to.includes(actor.id)
      && task.participant_member_ids.includes(actor.member_id))
    : [];
  return [["Available", available], ["Taken", taken], ["Ongoing", ongoing]];
}

// How a finished task ended (room-tasks.md#task-outcomes). A finished task with no
// recorded outcome, or one this Console does not know, is only ever called finished.
const outcomeLabels = {
  completed: "Completed",
  stale: "Closed as stale",
  superseded: "Superseded",
};

export function taskOutcome(task) {
  const label = Object.hasOwn(outcomeLabels, task.outcome) ? outcomeLabels[task.outcome] : null;
  return label ? {label, reason: task.outcome_reason || null} : null;
}

// Outcome controls are drawn only for a task whose record carries the outcome field,
// which a Server that does not record outcomes never sends.
export function recordsOutcome(task) {
  return Object.hasOwn(task, "outcome");
}

// The member the room's leadership projection shows holding the leader's authority now:
// the leader while available, otherwise the deputy while available, otherwise the leader.
// The emergency deputy never does. The projection does not say whether that member is
// trusted, so the Server still decides each close (leadership.md#authority).
export function closingLeader(leadership) {
  const leader = leadership?.leader;
  const deputy = leadership?.deputy;
  if (leader?.available) return leader.member_id;
  if (deputy?.available) return deputy.member_id;
  return leader?.member_id ?? null;
}

// Which finish controls a task card offers the acting session: "owner" for the creator
// or a participant, "leader" for a leader closing a task it has not joined, "plain" for
// the bodiless finish, or null for none.
export function finishRole(task, actor, leadership) {
  if (!actor || task.status !== "open" || !task.visible_to.includes(actor.id)) return null;
  const owner = task.participant_member_ids.includes(actor.member_id)
    || task.creator_member_id === actor.member_id;
  if (!recordsOutcome(task)) return owner ? "plain" : null;
  if (owner) return "owner";
  return closingLeader(leadership) === actor.member_id ? "leader" : null;
}

// The finish body for a choice, or the reason nothing can be sent yet.
export function finishBody(task, outcome, reason) {
  const text = (reason ?? "").trim();
  if (!Object.hasOwn(outcomeLabels, outcome)) return {problem: "Choose how the task ended."};
  if (text.length > 500) return {problem: "Keep the reason to 500 characters."};
  if (outcome === "completed") return {body: text ? {outcome, outcome_reason: text} : {outcome}};
  if (!text) return {problem: "Enter a reason: say why the task is closed without being completed."};
  return {body: {outcome, outcome_reason: text, expected_version: task.version}};
}

export function finishError(state) {
  return Object.hasOwn(closeErrors, state) ? closeErrors[state] : undefined;
}

// Why a finish answered `not_found`, from the tasks and leadership read after the refusal:
// `read` is false when that read failed, `task` is the task as now listed, if it still is.
export function finishRefusal(role, read, task, actor, leadership) {
  if (!read) return closeRefused.unread;
  if (!task || task.status !== "open" || !actor || !task.visible_to.includes(actor.id)) {
    return closeRefused.gone;
  }
  const now = finishRole(task, actor, leadership);
  if (role === "leader" && now === "leader") return closeRefused.authority;
  if (role === "leader" && now === null) return closeRefused.leadership;
  return closeRefused.owner;
}

// When the task last moved: its latest progress, else its first join, else its creation.
// A Server without `last_activity_at` sends the three timestamps it is derived from.
export function taskLastActivity(task) {
  return task.last_activity_at || task.last_progress_at || task.started_at || task.created_at || null;
}

export const quietChoices = [
  ["Any time", 0],
  ["1 day", 86_400],
  ["3 days", 259_200],
  ["7 days", 604_800],
];

// Open tasks with no activity for at least `seconds`. Only narrows what is shown.
export function quietTasks(items, seconds, now) {
  if (!seconds) return items;
  const cutoff = now - seconds * 1000;
  return items.filter((task) => {
    const at = Date.parse(taskLastActivity(task));
    return Number.isFinite(at) && at <= cutoff;
  });
}

// Reconciling an unexplained count change refetches the loaded prefix. Keep that within
// the local baseline window (100 finished tasks) so it stays cheap; a deeper list keeps
// its loaded rows, updates the heading, and marks itself stale until re-entry.
export const FINISHED_RECONCILE_LIMIT = 100;
// How long an exact Finished count stays trusted while its lower bound is unchanged.
export const EXACT_COUNT_TTL_MS = 30_000;

export function hasUnexplainedFinishedChange({
  previousTotal,
  nextTotal,
  totalExact,
  loadedCount,
  freshCount,
  fullyLoaded,
  page1Count = 0,
}) {
  if (!totalExact) {
    const next = Math.max(nextTotal, loadedCount);
    return loadedCount > page1Count
      && previousTotal !== null && next !== previousTotal
      && next - previousTotal !== freshCount;
  }
  if (fullyLoaded && loadedCount + freshCount !== nextTotal) return true;
  return previousTotal !== null && nextTotal !== previousTotal
    && nextTotal - previousTotal !== freshCount;
}

export function shouldReloadFinished({
  previousTotal,
  nextTotal,
  totalExact,
  loadedCount,
  freshCount,
  fullyLoaded,
  page1Count = 0,
  force = false,
}) {
  if (loadedCount > FINISHED_RECONCILE_LIMIT) return false;
  if (force && loadedCount > page1Count) return true;
  return hasUnexplainedFinishedChange({
    previousTotal,
    nextTotal,
    totalExact,
    loadedCount,
    freshCount,
    fullyLoaded,
    page1Count,
  });
}

export function taskPanel(context) {
  const lanes = byId("task-lanes");
  const status = byId("task-status");
  const archive = byId("finished-tasks");
  const tabs = byId("task-lane-nav");
  const expanded = new Set();
  const drafts = new Map();
  let memberNames = new Map();
  let selectedLane = "Available";
  let finished = false;
  let sequence = 0;
  let signature = "";
  let complete = false;
  let busy = false;
  let pending = false;
  let nextPoll = 0;
  let finishedItems = [];
  let finishedCursor = null;
  let finishedPaged = false;
  let finishedTotal = null;
  let finishedTotalExact = true;
  let finishedDeepStale = false;
  let loadingMore = false;
  // Exact union count from /api/task-count, keyed by the room and the lower bound it upgraded.
  let exactCount = null;
  let exactCountInFlight = false;
  let quietFor = 0;
  let painted = [];
  let quietBar = null;

  // The filter sits beside the Finished button and is built with the first task list.
  function showQuietFilter(visible) {
    if (!quietBar) {
      quietBar = element("label", "Quiet for ", "task-quiet");
      const choice = element("select");
      choice.id = "task-quiet-for";
      choice.title = "Show only open tasks with no progress for at least this long";
      for (const [label, seconds] of quietChoices) {
        const option = element("option", label);
        option.value = String(seconds);
        choice.append(option);
      }
      choice.addEventListener("change", () => {
        quietFor = Number(choice.value) || 0;
        if (!finished) paint(painted, true);
      });
      quietBar.append(choice);
      archive.before(quietBar);
    }
    quietBar.hidden = !visible;
  }

  function clearFinishedState() {
    finishedItems = [];
    finishedCursor = null;
    finishedPaged = false;
    finishedTotal = null;
    finishedTotalExact = true;
    finishedDeepStale = false;
    delete lanes.dataset.stale;
    loadingMore = false;
  }

  function reset() {
    sequence++;
    finished = false;
    archive.setAttribute("aria-pressed", "false");
    signature = "";
    complete = false;
    busy = false;
    pending = false;
    nextPoll = 0;
    clearFinishedState();
    exactCount = null;
    delete lanes.dataset.stale;
    selectedLane = "Available";
    expanded.clear();
    drafts.clear();
    lanes.replaceChildren();
    status.textContent = "";
  }

  function finishedHeading() {
    const count = finishedTotal ?? finishedItems.length;
    return "Finished (" + count + (finishedTotalExact === false ? "+" : "") + ")";
  }

  function finishedHeadingNode() {
    const list = lanes.querySelector('.task-lane[data-lane="Finished"] .task-list');
    return list?.parentElement?.querySelector("h3") ?? null;
  }

  // The lower bound N+ means several local sessions see private tasks the first page
  // cannot deduplicate. Ask the Client for the exact union at most once per lower bound
  // and TTL, whatever the outcome, and apply only an answer for the current bound.
  function settleFinishedTotal(room) {
    if (finishedTotalExact !== false) return;
    const bound = finishedTotal;
    const fresh = exactCount && exactCount.room === room && exactCount.bound === bound
      && performance.now() - exactCount.at < EXACT_COUNT_TTL_MS;
    if (fresh) {
      if (exactCount.total !== null) {
        finishedTotal = Math.max(exactCount.total, finishedItems.length);
        finishedTotalExact = true;
      }
      return;
    }
    if (!exactCountInFlight) requestExactCount(room, bound);
  }

  async function requestExactCount(room, bound) {
    exactCountInFlight = true;
    let total = null;
    try {
      const result = await context.request("/api/task-count", {room, status: "finished"});
      if (result?.state === "ready" && result.total_count_exact === true
        && typeof result.total_count === "number") total = result.total_count;
    } catch {
      // Older Clients and single-session bridges lack the route: keep the lower bound.
    } finally {
      exactCountInFlight = false;
    }
    // Remember failures as well, so a poll does not ask again until the TTL passes.
    exactCount = {room, bound, total, at: performance.now()};
    if (total === null || !finished || room !== context.room() || !context.active()) return;
    if (finishedTotalExact !== false || finishedTotal !== bound) return;
    finishedTotal = Math.max(total, finishedItems.length);
    finishedTotalExact = true;
    const heading = finishedHeadingNode();
    if (heading) heading.textContent = finishedHeading();
  }

  function validCursor(value) {
    return typeof value === "string" && /^[1-9][0-9]*$/.test(value);
  }

  function extractFinishedCursor(result) {
    if (result.next_before !== null && result.next_before !== undefined) {
      return {kind: "before", value: result.next_before};
    }
    if (result.next_after !== null && result.next_after !== undefined) {
      return {kind: "after", value: result.next_after};
    }
    return null;
  }

  async function loadMoreFinished(list) {
    if (!finished || !finishedCursor || loadingMore || pending || !context.active()) return;
    const room = context.room();
    const request = sequence;
    const cursor = finishedCursor;
    loadingMore = true;
    try {
      const params = cursor.kind === "before"
        ? {room, status: "finished", order: "desc", before: cursor.value, limit: 50}
        : {room, status: "finished", after: cursor.value, limit: 50};
      const result = await context.request("/api/tasks", params);
      if (request !== sequence || room !== context.room() || !context.active() || !finished) return;
      if (result.state !== "ready") {
        lanes.dataset.stale = "true";
        status.textContent = "Showing last loaded tasks · Refresh delayed";
        return;
      }
      const next = cursor.kind === "before" ? result.next_before : result.next_after;
      if (next !== null && next !== undefined) {
        if (!validCursor(next)) {
          lanes.dataset.stale = "true";
          status.textContent = "Showing last loaded tasks · Refresh delayed";
          return;
        }
        const monotonic = cursor.kind === "before"
          ? BigInt(next) < BigInt(cursor.value)
          : BigInt(next) > BigInt(cursor.value);
        if (!monotonic) {
          lanes.dataset.stale = "true";
          status.textContent = "Showing last loaded tasks · Refresh delayed";
          return;
        }
      }
      const seen = new Set(finishedItems.map((task) => task.task_id));
      const added = [];
      for (const task of result.tasks) {
        if (!seen.has(task.task_id)) {
          seen.add(task.task_id);
          finishedItems.push(task);
          added.push(task);
        }
      }
      finishedPaged = true;
      finishedCursor = next !== null && next !== undefined ? {kind: cursor.kind, value: next} : null;
      if (finishedTotalExact === false) {
        if (finishedTotal === null || finishedItems.length > finishedTotal) {
          finishedTotal = finishedItems.length;
        }
        if (finishedCursor === null) {
          finishedTotalExact = true;
          finishedTotal = finishedItems.length;
        }
      }
      if (list.isConnected) {
        for (const task of added) list.append(card(task, "Finished"));
        const heading = list.parentElement?.querySelector("h3");
        if (heading) heading.textContent = finishedHeading();
      }
    } catch {
      if (request === sequence && room === context.room() && context.active() && finished) {
        lanes.dataset.stale = "true";
        status.textContent = "Showing last loaded tasks · Refresh delayed";
      }
    } finally {
      // Always release the flag: a refresh that bumped `sequence` must not strand paging.
      loadingMore = false;
    }
  }

  function reconcileFinishedList(list, model, oldById, oldTop, fresh, removed, desc) {
    const number = (task) => Number(task.task_number);
    // Reuse unchanged cards and rebuild only fresh or changed ones, so a refresh never
    // rebuilds the whole loaded list.
    const nodes = new Map();
    for (const child of Array.from(list.children)) {
      const key = child.querySelector?.("[data-task-key]")?.dataset.taskKey;
      if (key?.startsWith("Finished:")) nodes.set(key.slice("Finished:".length), child);
    }
    const nextNodes = model.map((task) => {
      const node = nodes.get(task.task_id);
      const old = oldById.get(task.task_id);
      return node && old && JSON.stringify(old) === JSON.stringify(task)
        ? node
        : card(task, "Finished");
    });
    const current = Array.from(list.children);
    if (nextNodes.length !== current.length || nextNodes.some((node, i) => node !== current[i])) {
      const previousScroll = list.scrollTop;
      const previousHeight = list.scrollHeight;
      // Only rows added above the old top shift the content under the viewport.
      const prependOnly = fresh.length > 0 && !removed.size
        && fresh.every((task) => (desc ? number(task) > oldTop : number(task) < oldTop));
      list.replaceChildren(...nextNodes);
      list.scrollTop = prependOnly && previousScroll > 0
        ? previousScroll + (list.scrollHeight - previousHeight)
        : previousScroll;
    }
  }

  async function refreshFinished({force = false, revalidate = false} = {}) {
    const room = context.room();
    const request = ++sequence;
    pending = true;
    if (!signature && !busy) status.textContent = "Loading tasks…";
    let result;
    let problem;
    try {
      result = await context.request("/api/tasks", {
        room, status: "finished", order: "desc", limit: 50,
      });
      if (request !== sequence || room !== context.room() || !context.active()) return;
      if (revalidate && result.cached) {
        problem = "unavailable";
      } else if (result.state !== "ready") {
        problem = result.state;
      }
    } catch (error) {
      problem = error.message === "connection" || error.message === "connection_changed"
        ? "unavailable" : "unauthorized";
    } finally {
      if (request === sequence) pending = false;
    }
    if (request !== sequence || room !== context.room() || !context.active()) return;
    nextPoll = context.readOnly?.() ? 0 : performance.now() + 500;
    if (problem === "unavailable" && signature) {
      lanes.dataset.stale = "true";
      status.textContent = "Showing last loaded tasks · Refresh delayed";
      return false;
    }
    delete lanes.dataset.stale;
    if (problem) {
      lanes.replaceChildren();
      signature = "";
      complete = false;
      clearFinishedState();
      status.textContent = problem === "board_ack_required"
        ? errors[problem] : "Room tasks are unavailable to your current sessions.";
      return problem !== "unavailable";
    }
    if (!busy) status.textContent = "";
    const page1 = Array.from(new Map(result.tasks.map((task) => [task.task_id, task])).values());
    const page1Cursor = extractFinishedCursor(result);
    if (page1Cursor !== null && !validCursor(page1Cursor.value)) {
      if (signature) {
        lanes.dataset.stale = "true";
        status.textContent = "Showing last loaded tasks · Refresh delayed";
        return false;
      }
    }
    const previousTotal = finishedTotal;
    const previousCount = finishedItems.length;
    const wasFullyLoaded = finishedCursor === null;
    finishedTotal = typeof result.total_count === "number" ? result.total_count : page1.length;
    finishedTotalExact = result.total_count_exact !== false;
    settleFinishedTotal(room);
    const existingList = lanes.querySelector('.task-lane[data-lane="Finished"] .task-list');
    const desc = page1Cursor === null || page1Cursor.kind === "before";
    let reloadPaged = false;
    let oldById = null;
    let oldTop = NaN;
    if (finishedPaged && existingList && finishedItems.length) {
      // Page 1 is authoritative for its own number range: reconcile the loaded rows in that
      // range (fresh, changed and removed tasks) whatever the total says, and keep every
      // loaded row below it.
      const number = (task) => Number(task.task_number);
      const page1Ids = new Set(page1.map((task) => task.task_id));
      const bound = page1.length ? number(page1[page1.length - 1]) : NaN;
      const covered = (task) => page1Cursor === null
        || (Number.isFinite(bound) && (desc ? number(task) >= bound : number(task) <= bound));
      oldById = new Map(finishedItems.map((task) => [task.task_id, task]));
      oldTop = number(finishedItems[0]);
      const removed = new Set(
        finishedItems.filter((task) => covered(task) && !page1Ids.has(task.task_id)),
      );
      const fresh = page1.filter((task) => !oldById.has(task.task_id));
      const page1ById = new Map(page1.map((task) => [task.task_id, task]));
      const model = [
        ...fresh,
        ...finishedItems
          .filter((task) => !removed.has(task))
          .map((task) => page1ById.get(task.task_id) ?? task),
      ].sort((a, b) => (desc ? number(b) - number(a) : number(a) - number(b)));
      const reconcileArgs = {
        previousTotal,
        nextTotal: finishedTotal,
        totalExact: finishedTotalExact,
        loadedCount: previousCount,
        freshCount: fresh.length - removed.size,
        fullyLoaded: wasFullyLoaded,
        page1Count: page1.length,
        force,
      };
      reloadPaged = shouldReloadFinished(reconcileArgs);
      if (!reloadPaged) {
        if (previousCount > FINISHED_RECONCILE_LIMIT && hasUnexplainedFinishedChange(reconcileArgs)) {
          finishedDeepStale = true;
        }
        finishedItems = model;
        if (finishedTotalExact === false && finishedItems.length > finishedTotal) {
          finishedTotal = finishedItems.length;
        }
        if (!model.length) {
          paint(finishedItems, true);
        } else {
          reconcileFinishedList(existingList, model, oldById, oldTop, fresh, removed, desc);
          signature = paintKey(finishedItems, context.sessions(), context.actor());
        }
        const heading = existingList.parentElement?.querySelector("h3");
        if (heading) heading.textContent = finishedHeading();
        if (finishedDeepStale) {
          lanes.dataset.stale = "true";
          if (!busy) status.textContent = "Older finished tasks changed · Reopen Finished to refresh";
        }
        complete = true;
        return true;
      }
    }
    let items = page1;
    let cursor = page1Cursor;
    let paged = false;
    if (reloadPaged && cursor !== null) {
      const seen = new Set(items.map((task) => task.task_id));
      const target = wasFullyLoaded && finishedTotalExact
        ? Math.max(previousCount, finishedTotal)
        : previousCount;
      let pages = 1;
      pending = true;
      try {
        while (cursor !== null && items.length < target && pages < 20) {
          const params = cursor.kind === "before"
            ? {room, status: "finished", order: "desc", before: cursor.value, limit: 50}
            : {room, status: "finished", after: cursor.value, limit: 50};
          const pageResult = await context.request("/api/tasks", params);
          if (request !== sequence || room !== context.room() || !context.active() || !finished) {
            return;
          }
          if (pageResult.state !== "ready") break;
          const next = cursor.kind === "before" ? pageResult.next_before : pageResult.next_after;
          if (next !== null && next !== undefined) {
            if (!validCursor(next)) break;
            const monotonic = cursor.kind === "before"
              ? BigInt(next) < BigInt(cursor.value)
              : BigInt(next) > BigInt(cursor.value);
            if (!monotonic) break;
          }
          for (const task of pageResult.tasks) {
            if (!seen.has(task.task_id)) {
              seen.add(task.task_id);
              items.push(task);
            }
          }
          paged = true;
          pages++;
          cursor = next !== null && next !== undefined ? {kind: cursor.kind, value: next} : null;
        }
      } catch {
        // Keep the consistent prefix reloaded so far; the user can scroll for more.
      } finally {
        if (request === sequence) pending = false;
      }
      if (request !== sequence || room !== context.room() || !context.active() || !finished) {
        return;
      }
    }
    finishedItems = items;
    finishedCursor = cursor;
    finishedPaged = paged;
    finishedDeepStale = false;
    delete lanes.dataset.stale;
    if (finishedTotalExact === false) {
      if (finishedItems.length > finishedTotal) finishedTotal = finishedItems.length;
      if (finishedCursor === null) {
        finishedTotalExact = true;
        finishedTotal = finishedItems.length;
      }
    }
    if (reloadPaged && existingList && finishedItems.length && oldById) {
      const nextIds = new Set(finishedItems.map((task) => task.task_id));
      const fresh = finishedItems.filter((task) => !oldById.has(task.task_id));
      const removed = new Set(
        Array.from(oldById.values()).filter((task) => !nextIds.has(task.task_id)),
      );
      reconcileFinishedList(existingList, finishedItems, oldById, oldTop, fresh, removed, desc);
      signature = paintKey(finishedItems, context.sessions(), context.actor());
      const heading = existingList.parentElement?.querySelector("h3");
      if (heading) heading.textContent = finishedHeading();
    } else {
      paint(finishedItems, force);
    }
    complete = true;
    return true;
  }

  async function refresh({force = false, revalidate = false, background = false} = {}) {
    if (!context.active() || (!force && (busy || pending || (background && performance.now() < nextPoll)
        || document.activeElement?.matches("#task-board textarea")))) return;
    if (finished) return refreshFinished({force, revalidate});
    const room = context.room();
    const view = "open";
    const request = ++sequence;
    pending = true;
    if (!signature && !busy) status.textContent = "Loading tasks…";
    let next = null;
    const items = [];
    let pageCount = 0;
    let problem;
    try {
      do {
        const after = next;
        const result = await context.request("/api/tasks", {room, status: view, after});
        if (request !== sequence || room !== context.room() || !context.active()) return;
        if (revalidate && result.cached) {
          problem = "unavailable";
          break;
        }
        if (result.state !== "ready") {
          problem = result.state;
          break;
        }
        items.push(...result.tasks);
        pageCount++;
        next = result.next_after;
        if (pageCount === 1 && next !== null && !signature && !revalidate) {
          paint(items);
        }
        if (next !== null && (typeof next !== "string" || !/^[1-9][0-9]*$/.test(next)
            || BigInt(next) <= BigInt(after ?? "0"))) {
          problem = "unavailable";
          break;
        }
      } while (next !== null);
    } catch (error) {
      problem = error.message === "connection" || error.message === "connection_changed"
        ? "unavailable" : "unauthorized";
    } finally {
      if (request === sequence) pending = false;
    }
    if (request !== sequence || room !== context.room() || !context.active()) return;
    // Keep small boards on the Workspace cadence and space out large idle scans.
    nextPoll = context.readOnly?.() ? 0 : performance.now() + Math.min(30_000, pageCount * 500);
    const incomplete = problem === "unavailable" && next !== null && !revalidate && context.readOnly?.();
    if (incomplete) problem = undefined;
    if (problem === "unavailable" && signature) {
      if (!complete && !revalidate && items.length) paint(items);
      lanes.dataset.stale = "true";
      status.textContent = "Showing last loaded tasks · Refresh delayed";
      return false;
    }
    delete lanes.dataset.stale;
    if (problem) {
      lanes.replaceChildren();
      signature = "";
      complete = false;
      status.textContent = problem === "board_ack_required"
        ? errors[problem] : "Room tasks are unavailable to your current sessions.";
      return problem !== "unavailable";
    }
    if (!busy) status.textContent = incomplete ? "Showing saved tasks · List incomplete" : "";
    if (!incomplete || !complete) paint(items, force);
    if (!incomplete) complete = true;
    return true;
  }

  function paintKey(data, sessions, actor) {
    const sessionMembers = finished ? [] : sessions.map(({id, member_id}) => [id, member_id]);
    // A quiet filter depends on the clock, so repaint when the minute changes.
    const quiet = finished || !quietFor ? 0 : [quietFor, Math.floor(Date.now() / 60_000)];
    // Who may close a task follows the room's leadership, which changes without the tasks.
    const leader = finished ? null : closingLeader(context.leadership?.());
    return JSON.stringify([
      finished, finishedTotal, finishedTotalExact, actor?.id, actor?.member_id, sessionMembers, data,
      quiet, leader,
    ]);
  }

  function paint(items, force = false) {
    const data = Array.from(new Map(items.map((task) => [task.task_id, task])).values());
    painted = data;
    const actor = context.actor();
    const sessions = context.sessions();
    const key = paintKey(data, sessions, actor);
    if (key === signature && !force) return;
    signature = key;
    render(data, sessions, actor);
  }

  function changeActor({revalidate = false} = {}) {
    lanes.replaceChildren();
    signature = "";
    complete = false;
    clearFinishedState();
    status.textContent = "";
    return refresh({force: true, revalidate});
  }

  function render(items, sessions, actor) {
    const oldScroll = new Map(Array.from(lanes.querySelectorAll(".task-list"), (list) =>
      [list.parentElement.dataset.lane, list.scrollTop]));
    const active = document.activeElement;
    const focusKey = active?.dataset.taskKey;
    archive.setAttribute("aria-pressed", String(finished));
    const filtering = !finished && quietFor > 0;
    const groups = finished ? [["Finished", items]]
      : openTaskLanes(quietTasks(items, quietFor, Date.now()), actor);
    const totals = new Map(filtering ? openTaskLanes(items, actor).map(([name, all]) => [name, all.length]) : []);
    showQuietFilter(!finished);
    tabs.hidden = finished;
    tabs.replaceChildren(...laneNames.map((name) => {
      const tab = button(name, () => {
        selectedLane = name;
        showLane();
      });
      tab.dataset.lane = name;
      return tab;
    }));
    lanes.dataset.finished = String(finished);
    lanes.replaceChildren(...groups.map(([name, tasks]) => {
      const lane = element("section", "", "task-lane");
      lane.dataset.lane = name;
      lane.setAttribute("aria-label", name + " tasks");
      const list = element("div", "", "task-list scroll-frame");
      if (name === "Available") {
        const assigned = [];
        const waiting = [];
        const unassigned = [];
        for (const task of tasks) {
          if (!task.addressed_member_ids.length) unassigned.push(task);
          else if (sessions.some(({id, member_id}) => task.visible_to.includes(id)
            && task.addressed_member_ids.includes(member_id))) assigned.push(task);
          else waiting.push(task);
        }
        for (const [label, rows] of [
          ["Assigned to your sessions", assigned],
          ["Waiting for addressed members", waiting],
          ["Unassigned", unassigned],
        ]) {
          if (rows.length) list.append(element("p", label, "task-group"));
          for (const task of rows) list.append(card(task, name));
        }
      } else {
        for (const task of tasks) list.append(card(task, name));
      }
      if (!tasks.length) list.append(element("p", filtering ? "No quiet tasks" : "No tasks", "muted"));
      if (name === "Finished") {
        list.addEventListener("scroll", () => {
          if (list.scrollHeight - list.scrollTop - list.clientHeight < 200) {
            loadMoreFinished(list);
          }
        });
      }
      const titleText = name === "Finished" ? finishedHeading()
        : name + " (" + tasks.length + (filtering ? " of " + totals.get(name) : "") + ")";
      lane.append(element("h3", titleText), list);
      return lane;
    }));
    showLane();
    lanes.querySelectorAll(".task-list").forEach((list) => {
      list.scrollTop = oldScroll.get(list.parentElement.dataset.lane) || 0;
    });
    if (focusKey) {
      Array.from(lanes.querySelectorAll("[data-task-key]"))
        .find((item) => item.dataset.taskKey === focusKey)?.focus({preventScroll: true});
    }
  }

  function showLane() {
    for (const lane of lanes.children) {
      lane.dataset.selected = String(finished || lane.dataset.lane === selectedLane);
    }
    for (const tab of tabs.children) tab.setAttribute("aria-pressed", String(tab.dataset.lane === selectedLane));
  }

  function memberLabel(id) {
    return memberNames.get(id)
      || context.sessions().find((session) => session.member_id === id)?.label;
  }

  function updateMemberName(name) {
    const id = name.dataset.taskMember;
    const label = memberLabel(id);
    const text = label || "Unknown member";
    if (text !== name.textContent) name.textContent = text;
    if (label) name.removeAttribute("title");
    else name.title = id;
  }

  function memberName(id) {
    const name = element("span");
    name.dataset.taskMember = id;
    updateMemberName(name);
    return name;
  }

  function appendNames(line, ids, prefix = "") {
    ids.forEach((id, index) => line.append(index ? ", " + prefix : prefix, memberName(id)));
  }

  function updateMemberNames(names) {
    memberNames = names;
    for (const name of lanes.querySelectorAll("[data-task-member]")) {
      updateMemberName(name);
    }
  }

  function card(task, lane) {
    const item = element("details", "", "task-card");
    const key = lane + ":" + task.task_id;
    item.open = expanded.has(key);
    item.addEventListener("toggle", () => {
      if (item.open) expanded.add(key);
      else expanded.delete(key);
    });
    const title = element("summary", task.assignment
      ? "Task #" + task.task_number + " · " + task.title
      : task.title);
    title.dataset.taskKey = key;
    item.append(title);
    if (task.stalled_since) item.append(element("p", "Stalled since " + time(task.stalled_since), "stalled"));
    const outcome = task.status === "finished" ? taskOutcome(task) : null;
    if (outcome) {
      const ended = element("p", "", "task-outcome");
      ended.dataset.outcome = task.outcome;
      ended.append(element("strong", outcome.label));
      if (outcome.reason) ended.append(" · " + outcome.reason);
      item.append(ended);
    }
    if (task.addressed_member_ids.length) {
      const addressed = element("p", "", "muted");
      appendNames(addressed, task.addressed_member_ids, "@");
      item.append(addressed);
    }

    const body = element("div", "", "task-expanded");
    if (task.description) body.append(element("p", task.description));
    if (task.assignment) {
      const contact = element("p", "", "muted");
      contact.append(element("strong", "Progress contact"), " · ", memberName(task.creator_member_id));
      const eta = element("p", "", "muted");
      eta.append(element("strong", "ETA"), " · ", task.assignment.eta ?? "Assignee to propose");
      const criteria = element("p");
      criteria.append(element("strong", "Closing criteria"), " · ", task.assignment.closing_criteria);
      body.append(contact, eta, criteria);
    }
    const people = element("p", "", "muted");
    people.append(element("strong", "Participants"), " · ");
    if (task.participant_member_ids.length) appendNames(people, task.participant_member_ids);
    else people.append("None yet");
    body.append(people);
    if (task.last_progress_at) body.append(element("p", "Last progress · " + time(task.last_progress_at), "muted"));
    else if (task.status === "open" && taskLastActivity(task)) {
      body.append(element("p", "No progress yet · Last activity " + time(taskLastActivity(task)), "muted"));
    }
    if (task.status === "finished") {
      // "Finished" says only that the task is closed; the outcome line says how.
      const closed = element("p", "Finished" + (task.finished_at ? " · " + time(task.finished_at) : ""), "muted");
      if (task.finished_by_member_id) closed.append(" · by ", memberName(task.finished_by_member_id));
      body.append(closed);
    }

    const actor = context.actor();
    const authorized = actor && task.visible_to.includes(actor.id);
    const participant = actor && task.participant_member_ids.includes(actor.member_id);
    const room = context.room();
    if (authorized && task.status === "open") {
      const actions = element("div", "", "task-actions");
      if (!participant && (!task.addressed_member_ids.length || task.addressed_member_ids.includes(actor.member_id))) {
        actions.append(button("Join task", () => change(task, actor, "join")));
      }
      if (participant) {
        const label = element("label", "Progress note");
        const entry = element("textarea");
        entry.maxLength = 8000;
        entry.rows = 2;
        const draftKey = [room, task.task_id, actor.id].join(":");
        entry.value = drafts.get(draftKey)?.note || "";
        entry.addEventListener("input", () => {
          const note = entry.value.trim();
          if (drafts.get(draftKey)?.note !== note) drafts.set(draftKey, {note, id: crypto.randomUUID()});
        });
        label.append(entry);
        body.append(label);
        actions.append(button("Report progress", () => {
          const draft = drafts.get(draftKey);
          if (!draft?.note) {
            status.textContent = "Enter a progress note.";
            entry.focus();
            return;
          }
          change(task, actor, "progress", {client_progress_id: draft.id, note: draft.note}, draftKey);
        }));
      }
      const role = finishRole(task, actor, context.leadership?.());
      // Against a Server that records no outcomes the finish stays a single button.
      if (role === "plain") actions.append(button("Finish task", () => change(task, actor, "finish")));
      if (actions.childElementCount) body.append(actions);
      if (role === "owner" || role === "leader") body.append(finishForm(task, actor, role, key));
    }
    const historyActor = authorized ? actor.id : task.visible_to[0];
    if (historyActor) {
      const events = element("div", "", "task-events");
      body.append(button("History", async (event) => {
        event.currentTarget.remove();
        await history(task, historyActor, room, events);
      }), events);
    }
    item.append(body);
    return item;
  }

  // How the task ended, a reason, and the button that sends them.
  function finishForm(task, actor, role, cardKey) {
    const leader = role === "leader";
    const draftKey = ["finish", context.room(), task.task_id, actor.id].join(":");
    const choices = leader ? ["stale", "superseded"] : ["completed", "stale", "superseded"];
    const draft = () => {
      const kept = drafts.get(draftKey);
      return kept && choices.includes(kept.outcome) ? kept : {outcome: choices[0], reason: ""};
    };
    const form = element("div", "", "task-finish");
    form.dataset.role = role;
    const how = element("label", "How it ended");
    const choice = element("select");
    choice.dataset.taskKey = cardKey + ":outcome";
    for (const outcome of choices) {
      const option = element("option", outcomeLabels[outcome]);
      option.value = outcome;
      choice.append(option);
    }
    choice.value = draft().outcome;
    how.append(choice);
    const why = element("label");
    const entry = element("textarea");
    entry.maxLength = 500;
    entry.rows = 2;
    entry.value = draft().reason;
    entry.dataset.taskKey = cardKey + ":reason";
    const caption = element("span", "Reason");
    const describe = () => {
      const required = choice.value !== "completed";
      caption.textContent = required ? "Reason (required)" : "Reason (optional)";
      entry.required = required;
    };
    why.append(caption, entry);
    describe();
    choice.addEventListener("change", () => {
      drafts.set(draftKey, {outcome: choice.value, reason: entry.value});
      describe();
    });
    entry.addEventListener("input", () => {
      drafts.set(draftKey, {outcome: choice.value, reason: entry.value});
    });
    const send = button(leader ? "Close task" : "Finish task", () => {
      const {body, problem} = finishBody(task, choice.value, entry.value);
      if (problem) {
        status.textContent = problem;
        entry.focus();
        return undefined;
      }
      return change(task, actor, "finish", body, draftKey, role);
    });
    send.dataset.taskKey = cardKey + ":finish";
    const actions = element("div", "", "task-actions");
    actions.append(send);
    form.append(how, why, actions);
    return form;
  }

  async function history(task, session, room, region, after = null) {
    const loading = element("p", "Loading task history…", "muted");
    region.append(loading);
    try {
      const result = await context.request("/api/task-events", {room, session, task: task.task_id, after});
      if (!region.isConnected || room !== context.room()) return;
      loading.remove();
      if (result.state !== "ready") throw new Error();
      for (const entry of result.events) {
        const event = element("p", "", "muted");
        const ended = entry.kind === "finished" ? taskOutcome(entry) : null;
        event.append(memberName(entry.actor_member_id), " · " + entry.kind + " · " +
          time(entry.created_at) + (entry.note ? " · " + entry.note : "") +
          (ended ? " · " + ended.label + (ended.reason ? " · " + ended.reason : "") : ""));
        region.append(event);
      }
      if (result.next_after) region.append(button("More history", async (click) => {
        click.currentTarget.remove();
        await history(task, session, room, region, result.next_after);
      }));
    } catch {
      loading.textContent = "Task history is unavailable.";
      if (region.isConnected && !loading.isConnected) region.append(loading);
    }
  }

  async function change(task, actor, action, body, draftKey, role) {
    const room = context.room();
    const current = () => context.active() && room === context.room() &&
      actor.id === context.actor()?.id && actor.member_id === context.actor()?.member_id;
    if (busy || context.readOnly?.() || lanes.dataset.stale || !current() || task.room_id !== room) return;
    busy = true;
    status.textContent = "Saving…";
    try {
      const result = await context.request("/api/tasks/" + task.task_id + "/" + action, {room, session: actor.id}, {body});
      if (!current()) return;
      const draft = draftKey && drafts.get(draftKey);
      if (draft && draft.id === body.client_progress_id) {
        if (result.state === "ready") drafts.delete(draftKey);
        else if (result.disposition?.state === "refused" && result.disposition.can_retry === false) {
          // Keep the note for the next explicit submission. Its old key is spent.
          draft.id = crypto.randomUUID();
        }
      }
      if (result.state === "ready") {
        if (action === "join") selectedLane = "Ongoing";
        await refresh({force: true});
        if (!current()) return;
        status.textContent = role === "leader" ? "Task closed."
          : {join: "Task joined.", progress: "Progress recorded.", finish: "Task finished."}[action];
      } else {
        const reread = result.state === "conflict" || (role && result.state === "not_found");
        const read = reread ? await refresh({force: true}) === true : false;
        if (!current()) return;
        const now = painted.find((item) => item.task_id === task.task_id);
        // Word a leader's refusal by the leadership the Client reports now, not the
        // projection this page last drew, which is only as fresh as its Workspace poll.
        let leadership = context.leadership?.();
        if (role === "leader" && result.state === "not_found" && read && now) {
          try {
            const snapshot = await context.request("/api/workspace");
            const fresh = snapshot?.rooms?.find((item) => item.id === room);
            if (fresh) leadership = fresh.leadership ?? null;
          } catch {
            // Keep the projection already held.
          }
          if (!current()) return;
        }
        status.textContent = roomCommandError(result.state, result.disposition)
          ?? (role && result.state === "not_found" ? finishRefusal(role, read, now, context.actor(),
            leadership) : undefined)
          // `painted` holds every loaded open task; the Quiet for filter is applied when drawing.
          ?? (role && result.state === "conflict" ? conflictRefusal(read, now,
            Boolean(now) && quietTasks([now], quietFor, Date.now()).length === 0) : undefined)
          ?? (role ? finishError(result.state) : undefined)
          ?? errors[result.state] ?? errors.unavailable;
      }
    } catch {
      if (current()) status.textContent = errors.unavailable;
    } finally {
      busy = false;
    }
  }

  archive.addEventListener("click", () => {
    finished = !finished;
    signature = "";
    complete = false;
    clearFinishedState();
    lanes.replaceChildren();
    archive.setAttribute("aria-pressed", String(finished));
    refresh({force: true});
  });
  return {refresh, reset, changeActor, updateMemberNames};
}
