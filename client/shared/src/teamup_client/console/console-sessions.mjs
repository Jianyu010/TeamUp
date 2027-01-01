// A chat that joined by itself is a chat of the person, with or without a member.
const registered = (session) => session.state === "ready" || Boolean(session.member_id) ||
  session.joined_by_itself === true;

export function sessionPage(workspace, {all = false, query = "", marked = new Set()} = {}) {
  const joined = new Set();
  const active = new Set();
  for (const room of workspace.rooms) {
    for (const membership of room.memberships) {
      joined.add(membership.session);
      if (membership.active_task === true) active.add(membership.session);
    }
  }
  // New ones stand out: on top, whether the page marked them or the Client still does.
  const priority = (session) => session.new === true || marked.has(session.id) ? -1
    : active.has(session.id) ? 0 : joined.has(session.id) ? 1 : registered(session) ? 2 : 3;
  const term = query.trim().toLocaleLowerCase();
  const matches = workspace.sessions.filter((session) => (all || registered(session)) &&
    (!term || [session.label, session.harness, session.id].some((text) =>
      text.toLocaleLowerCase().includes(term))));
  matches.sort((a, b) => priority(a) - priority(b) ||
    a.label.localeCompare(b.label, undefined, {numeric: true, sensitivity: "base"}) ||
    a.id.localeCompare(b.id));
  return {
    sessions: matches,
    count: matches.length,
    registered: workspace.sessions.filter(registered).length,
    total: workspace.sessions.length,
  };
}
