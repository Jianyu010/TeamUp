// A share is a one-use secret. Never put it in a URL or a durable command.
const tokenPattern = /^tu1\.([0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})\.[A-Za-z0-9_-]{43}$/;
const guidance = "Ask your agent to register with teamup_register, approve the session in TeamUp, then reopen this dialog.";

export function roomShareDialog({get, renderSessionChoices, request, refresh, workspace, focused,
  available, connectionName}) {
  const trigger = get("open-room-share");
  const dialog = get("room-share-dialog");
  const chooser = get("room-share-session");
  const input = get("room-share-input");
  const preview = get("room-share-preview");
  const status = get("room-share-status");
  const confirm = get("room-share-confirm");
  let epoch = 0;
  let selected;
  let connection;
  const sessions = () => workspace().sessions.filter(s => s.state === "ready" && s.member_id);
  function current() {
    return selected && sessions().some(s => s.id === selected.id && s.member_id === selected.member_id &&
      s.profile_name === selected.profile_name && s.owner_username === selected.owner_username);
  }
  function clear() {
    epoch++;
    selected = null;
    connection = "";
    input.value = preview.textContent = status.textContent = "";
    chooser.replaceChildren();
    get("room-share-owner").textContent = "";
    confirm.disabled = input.disabled = chooser.disabled = true;
  }
  function reset() {
    clear();
    if (dialog.open) dialog.close();
  }
  function observe() {
    trigger.hidden = !available();
    if (dialog.open && (trigger.hidden || (selected && !current()))) reset();
  }
  function review() {
    const room = tokenPattern.exec(input.value.trim())?.[1];
    confirm.disabled = !room || !current() || !connection || input.disabled;
    preview.textContent = !confirm.disabled
      ? [connection, selected.label + " (" + selected.member_id.slice(0, 8) + ")", selected.owner_username, "Room " + room].filter(Boolean).join(" · ")
      : "";
    status.textContent = input.value && !room ? "Paste a complete TeamUp room token." : "";
    return room;
  }
  async function select() {
    const scope = ++epoch;
    input.value = preview.textContent = "";
    input.disabled = confirm.disabled = true;
    selected = sessions().find(s => s.id === chooser.value);
    if (!selected) {
      status.textContent = guidance;
      return;
    }
    status.textContent = "Checking connection…";
    let name;
    try { name = selected.profile_name || await connectionName(); } catch {}
    if (epoch !== scope || !dialog.open || !current()) return;
    connection = name || "Current TeamUp connection";
    input.disabled = false;
    status.textContent = "";
    input.focus();
  }
  trigger.addEventListener("click", () => {
    if (!available()) return;
    clear();
    const choices = sessions();
    const preferred = choices.find(s => s.id === focused()) ?? choices[0];
    renderSessionChoices(chooser, choices, preferred?.id, "No approved member");
    chooser.disabled = !choices.length;
    dialog.showModal();
    void select();
  });
  dialog.addEventListener("close", () => { if (!dialog.open) clear(); });
  chooser.addEventListener("change", select);
  input.addEventListener("input", review);
  confirm.addEventListener("click", async () => {
    if (!dialog.open || !available() || confirm.disabled || !current()) return;
    const room = review();
    if (confirm.disabled) return;
    const scope = epoch;
    const body = {share_token: input.value.trim()};
    input.value = "";
    input.disabled = confirm.disabled = chooser.disabled = true;
    status.textContent = "Joining…";
    let result;
    try {
      result = await request("/api/room-share-tokens/redeem",
        {session: selected.id, expected_member: selected.member_id, room}, {body});
    } catch {} finally {
      body.share_token = "";
    }
    if (epoch !== scope || !dialog.open || !available() || !current()) return;
    preview.textContent = "";
    if (result?.state === "ready") {
      status.textContent = "Joined the room. The token has been used.";
      await refresh();
      return;
    }
    chooser.disabled = input.disabled = false;
    status.textContent = result?.state === "forbidden"
      ? "The token is no longer valid or belongs to another account."
      : result?.state === "conflict"
        ? "Check whether this member already belongs to the room."
        : "TeamUp could not confirm the join. Check the connection and membership before retrying.";
  });
  return {reset, observe};
}
