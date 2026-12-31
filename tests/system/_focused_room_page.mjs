// Drive the real focused-room page code against a real Console listener.
//
// usage: node _focused_room_page.mjs <page module> <origin> <plan>
// plan: {"session": id, "room": id, "name": text, "stale": id,
//        "steps": ["create" | "invite" | "invite:<member id>" | "revoke" | "reopen"]}
// With "stale" the page keeps that session, which the Console does not know.
// The Console's own authorization header arrives in TEAMUP_CONSOLE_AUTHORIZATION, so
// that it stays out of the command line a failing run prints.
//
// The page module is the console's own console-focused-rooms.mjs. Every request goes
// to the Console listener the way console.js sends it: the same method, headers,
// body and 21 s limit, and a thrown error when the answer never arrives. The report
// on stdout holds what the page shows after each step and every request it made.
import {pathToFileURL} from "node:url";

const [modulePath, origin, planJson] = process.argv.slice(2);
const authorization = process.env.TEAMUP_CONSOLE_AUTHORIZATION;
const {focusedRoomPanel} = await import(pathToFileURL(modulePath).href);
const plan = JSON.parse(planJson);

// The page's own controls: text, value, children and listeners, as the tests of
// console-focused-rooms.mjs model them.
class Control {
  children = [];
  listeners = new Map();
  dataset = {};
  value = "";
  text = "";
  hidden = false;
  disabled = false;
  checked = false;

  get textContent() { return this.text + this.children.map((child) => child.textContent).join(""); }
  set textContent(value) { this.children = []; this.text = String(value); }
  addEventListener(name, fn) { this.listeners.set(name, fn); }
  append(...items) {
    this.children.push(...items.map((item) => typeof item === "string" ? {textContent: item} : item));
  }
  replaceChildren(...children) { this.children = children; }
  contains(item) { return this === item || this.children.some((child) => child.contains?.(item)); }
  focus() { globalThis.document.activeElement = this; }
  click() { return this.listeners.get("click")?.(); }
  submit() { return this.listeners.get("submit")({preventDefault() {}}); }
}

globalThis.document = {activeElement: null};
const elements = new Map();
const get = (id) => {
  if (!elements.has(id)) elements.set(id, new Control());
  return elements.get(id);
};
const node = (tag, textContent, className) =>
  Object.assign(new Control(), {tag, text: textContent ?? "", className});

const calls = [];
async function request(path, params, action) {
  const url = new URL(path, origin);
  for (const [field, value] of Object.entries(params || {})) {
    if (value !== null && value !== undefined) url.searchParams.set(field, value);
  }
  let response;
  let result;
  try {
    response = await fetch(url, {
      method: action ? "POST" : "GET",
      headers: {
        Authorization: authorization,
        Origin: origin,
        ...(action?.body ? {"Content-Type": "application/json"} : {}),
      },
      body: action?.body ? JSON.stringify(action.body) : undefined,
      cache: "no-store",
      signal: AbortSignal.timeout(action?.timeout ?? 21000),
    });
    result = await response.json();
  } catch {
    calls.push({
      method: action ? "POST" : "GET", path, params: params ?? null,
      body: action?.body ?? null, status: null, state: null, disposition: null,
    });
    throw new Error("connection");
  }
  calls.push({
    method: action ? "POST" : "GET", path, params: params ?? null,
    body: action?.body ?? null, status: response.status, state: result?.state ?? null,
    disposition: result?.disposition ?? null,
  });
  if (!response.ok && !action) throw new Error(response.status >= 500 ? "connection" : "request");
  return result;
}

const state = {room: null, actor: null, rooms: [], sessions: []};
async function loadWorkspace() {
  const workspace = await request("/api/workspace");
  state.sessions = workspace.sessions ?? [];
  state.rooms = workspace.rooms ?? [];
  state.actor = state.sessions.find((session) => session.id === plan.session) ?? null;
  state.room = state.rooms.find((room) => room.id === plan.room) ?? null;
  if (plan.stale && state.actor && state.room) {
    // The page has not refreshed: it still holds a session the Console no longer knows.
    state.actor = {...state.actor, id: plan.stale};
    state.room = {
      ...state.room,
      memberships: state.room.memberships.map((membership) =>
        membership.session === plan.session ? {...membership, session: plan.stale} : membership),
    };
  }
}

const text = (id) => get(id).textContent;
const list = (id) => get(id).children.map((child) => child.textContent);
const snapshot = () => ({
  status: text("focus-status"),
  inviteStatus: text("focus-invite-status"),
  pendingHidden: get("focus-invite-pending-wrap").hidden,
  pending: list("focus-invite-pending-list"),
  children: list("focus-children"),
  name: get("focus-create-name").value,
});

// The history select of the real form starts on its first option (index.html).
get("focus-create-history").value = "since_joining";
await loadWorkspace();
const api = focusedRoomPanel({
  get, node, request,
  room: () => state.room,
  actor: () => state.actor,
  rooms: () => state.rooms,
  sessions: () => state.sessions,
  active: () => true,
  nativeShell: () => false,
  openRoom: () => {},
  changed: async () => { await loadWorkspace(); },
});

const opened = await api.refresh({forceSettings: true}).then(() => snapshot());
const steps = [];
for (const step of plan.steps) {
  if (step === "create") {
    get("focus-create-name").value = plan.name;
    await get("focus-create-form").submit();
  } else if (step === "invite" || step.startsWith("invite:")) {
    if (step.startsWith("invite:")) {
      get("focus-invite-member").value = step.slice("invite:".length);
    }
    await get("focus-invite-form").submit();
  } else if (step === "revoke") {
    await get("focus-invite-pending-list").children[0]?.children[1]?.click();
  } else if (step === "reopen") {
    await api.refresh({forceSettings: true});
  } else {
    throw new Error("unknown step " + step);
  }
  steps.push({step, ...snapshot()});
}

console.log(JSON.stringify({
  opened,
  steps,
  writes: calls.filter((call) => call.body).map((call) => ({path: call.path, body: call.body})),
  calls: calls.map((call) => [call.method, call.path, call.status, call.state, call.disposition]),
}));
