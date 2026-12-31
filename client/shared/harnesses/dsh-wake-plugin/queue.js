import { createHash } from 'node:crypto';

export const TRACKED_QUEUE_CAPABILITY = 'tracked-queue-v1';

const REQUEST_ID = /^teamup-wake-[a-f0-9]{64}$/;
const ITEM_ID = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/;
const MAX_HISTORY_PAGES = 8;
const PAGE_MESSAGES = 64;
const MAX_HISTORY_RECORDS = 8192;
const UNKNOWN = { status: 'unknown' };
const MISSING_ITEM = 'session/queue-item-not-found';
const SUBMISSION_REFUSALS = new Set(['gateway/bad-request', 'session/not-found', 'session/writer-held']);
// DSH can synthesize an interrupted ending during a cold read without writing it.
const FAILED_TURN_REASONS = new Set(['aborted', 'blocked', 'error', 'max-tokens']);

export function supportsTrackedQueue(controller) {
  return typeof controller.state === 'function'
    && typeof controller.events === 'function'
    && typeof controller.updateQueue === 'function';
}

export function validQueueIdentity({ action, requestId, itemId, text }) {
  if (typeof requestId !== 'string' || !REQUEST_ID.test(requestId)) return false;
  if (itemId !== undefined && !isItemId(itemId)) return false;
  switch (action) {
    case 'inspect': return itemId === undefined && text === undefined;
    case 'submit': return itemId === undefined;
    case 'edit': return itemId !== undefined;
    case 'observe':
    case 'retract': return true;
    default: return false;
  }
}

function isItemId(value) {
  return typeof value === 'string' && ITEM_ID.test(value);
}

function textContent(text) {
  return [{ type: 'text', text }];
}

function digestText(text) {
  return createHash('sha256').update(text, 'utf8').digest('hex');
}

function inputEvidence({ id, content }, itemId) {
  if (!isItemId(id) || itemId !== undefined && id !== itemId) return null;
  if (!Array.isArray(content) || content.length !== 1) return null;
  const [part] = content;
  if (part?.type !== 'text' || typeof part.text !== 'string') return null;
  return { itemId: id, digest: digestText(part.text) };
}

async function submit(controller, { sessionId, requestId, text }, signal) {
  try {
    const reply = await controller.prompt({ requestId, sessionId, mode: 'queue', content: textContent(text) }, signal);
    return reply?.accepted === true ? { status: 'accepted' } : UNKNOWN;
  } catch (error) {
    return SUBMISSION_REFUSALS.has(error?.code) ? { status: 'failed' } : UNKNOWN;
  }
}

// A cold session can report running=false without a readable queue.
async function inspectSession(controller, sessionId, signal) {
  const state = await controller.state({ sessionId }, signal);
  const result = { status: 'inspected', queue: 'unknown', turn: 'unknown' };
  if (state?.active !== true) return result;
  if (Array.isArray(state.queue)) result.queue = state.queue.length ? 'pending' : 'empty';
  if (typeof state.running === 'boolean') result.turn = state.running ? 'active' : 'idle';
  return result;
}

async function pendingInput(controller, { sessionId, requestId, itemId }, signal) {
  const state = await controller.state({ sessionId }, signal);
  if (state?.queue === null) return null;
  if (!Array.isArray(state?.queue)) return UNKNOWN;
  const matches = state.queue.filter((item) => item?.rpcId === requestId);
  if (matches.length === 0) return null;
  if (matches.length !== 1) return UNKNOWN;
  const [match] = matches;
  const evidence = inputEvidence(match, itemId);
  if (!evidence) return UNKNOWN;
  if (match.placement === 'queued') return { status: 'queued', ...evidence };
  if (match.placement === 'steering') return { status: 'in_progress', ...evidence };
  return UNKNOWN;
}

async function recentHistory(controller, sessionId, signal) {
  const address = { kind: 'session', sessionId };
  const pages = [];
  let throughSeq;
  let beforeSeq;
  let remaining = MAX_HISTORY_RECORDS;
  for (let page = 0; page < MAX_HISTORY_PAGES; page += 1) {
    signal.throwIfAborted();
    const { cursor, records, hasMore } = await controller.events({
      address,
      maxMessages: PAGE_MESSAGES,
      ...(throughSeq === undefined ? {} : { throughSeq, beforeSeq }),
    }, signal);
    if (!Number.isSafeInteger(cursor) || cursor < -1 || throughSeq !== undefined && cursor !== throughSeq) return null;
    if (!Array.isArray(records) || records.length > remaining) return null;
    const last = beforeSeq === undefined ? cursor : beforeSeq - 1;
    if (records.length === 0) return last === -1 && hasMore === false ? [] : null;
    const first = last - records.length + 1;
    if (first < 0 || hasMore !== (first > 0)) return null;
    if (!records.every((record, offset) => record?.type === 'event'
      && record.event?.seq === first + offset && typeof record.event.type === 'string')) return null;
    pages.push(records);
    if (!hasMore) break;
    throughSeq = cursor;
    beforeSeq = first;
    remaining -= records.length;
    if (!remaining) break;
  }
  return pages.reverse().flat().map(({ event }) => event);
}

async function observeTurn(controller, { sessionId, requestId, itemId }, signal) {
  const events = await recentHistory(controller, sessionId, signal);
  if (!events) return UNKNOWN;
  // A DSH fork includes its parent's records before this marker. They prove
  // nothing about which TeamUp input was admitted to the selected session.
  const seed = events.findLastIndex(({ type, data }) => type === 'session/end-seed' && data?.inherited === true);
  let turn;
  let ownedTurn;
  let observation = UNKNOWN;
  for (const { type, data, surfaceOp } of events.slice(seed + 1)) {
    if (type === 'turn/start') {
      if (ownedTurn !== undefined && ownedTurn === turn) return UNKNOWN;
      turn = Number.isSafeInteger(data?.turn) && data.turn > 0 ? data.turn : undefined;
    } else if (type === 'user/message' && data?.source?.kind === 'user' && data.source.rpcId === requestId) {
      if (ownedTurn !== undefined || turn === undefined || data.role !== 'user' || surfaceOp !== 'append') return UNKNOWN;
      const evidence = inputEvidence(data, itemId);
      if (!evidence) return UNKNOWN;
      ownedTurn = turn;
      observation = { status: 'in_progress', ...evidence };
    } else if (type === 'turn/end') {
      if (ownedTurn !== undefined && (ownedTurn === turn || ownedTurn === data?.turn)) {
        if (ownedTurn !== turn || ownedTurn !== data?.turn || observation.status !== 'in_progress') return UNKNOWN;
        const reason = data.reason?.kind;
        if (reason !== 'completed' && !FAILED_TURN_REASONS.has(reason)) return UNKNOWN;
        observation.status = reason === 'completed' ? 'completed' : 'failed_turn';
      }
      turn = undefined;
    }
  }
  return observation;
}

async function waitForMutation(operation, signal) {
  let onAbort;
  const deadline = new Promise((resolve) => {
    onAbort = () => resolve();
    if (signal.aborted) onAbort();
    else signal.addEventListener('abort', onAbort, { once: true });
  });
  try {
    // A deadline ends the bridge wait. DSH can still finish the mutation.
    return await Promise.race([deadline, operation]);
  } finally {
    signal.removeEventListener('abort', onAbort);
  }
}

export async function handleQueueRequest(controller, request, signal) {
  const { action, sessionId, text } = request;
  try {
    if (action === 'inspect') return await inspectSession(controller, sessionId, signal);
    if (action === 'submit') return await submit(controller, request, signal);
    const pending = await pendingInput(controller, request, signal);
    if (action === 'observe') return pending ?? await observeTurn(controller, request, signal);
    if (pending?.status !== 'queued') {
      if (pending === UNKNOWN) return UNKNOWN;
      if (action === 'edit') return { status: 'blocked' };
      return pending ?? await observeTurn(controller, request, signal);
    }

    const { itemId, digest } = pending;
    const mutation = action === 'edit' ? { kind: 'edit', content: textContent(text) } : { kind: 'remove' };
    signal.throwIfAborted();
    try {
      const reply = await waitForMutation(controller.updateQueue({ sessionId, itemId, action: mutation }), signal);
      if (reply?.accepted !== true) return UNKNOWN;
      return action === 'edit'
        ? { status: 'updated', itemId, digest: digestText(text) }
        : { status: 'retracted', itemId, digest };
    } catch (error) {
      if (error?.code !== MISSING_ITEM) return UNKNOWN;
      if (action === 'edit') return { status: 'blocked' };
      return await observeTurn(controller, { ...request, itemId }, signal);
    }
  } catch {
    return UNKNOWN;
  }
}
