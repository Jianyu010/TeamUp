const get = id => document.getElementById(id);
const messages = {
  not_sent: "Could not connect. Your message was not sent. Retry when the connection returns.",
  invalid_configuration: "Check the address, port and required fields.",
  invalid_name: "Enter a unique connection name.",
  host_verification_failed: "Verify the host key with your operator and add it to OpenSSH known hosts.",
  authentication_failed: "SSH authentication failed. Check the username, key and SSH agent.",
  ssh_unavailable: "OpenSSH could not reach this host.",
  server_unavailable: "The endpoint did not respond as a TeamUp server.",
  file_unavailable: "The file is missing or inaccessible. Use an absolute path.",
  access_denied: "Access denied. Check the account, membership and history permissions.",
  rate_limited: "The provider is limiting requests. Wait before retrying.",
  outcome_unknown: "Send outcome unknown. Check the conversation before trying again.",
  missing_configuration: "Enter the required credentials or configure a CLI profile.",
  ambiguous_configuration: "Specify only one credential source.",
  secure_storage_unavailable: "Protected credential storage is unavailable.",
  invalid_agent: "Use 1–32 letters, numbers, underscores or hyphens for your agent label.",
  history_gap: "The previous message is missing from history. Review the conversation in the provider.",
  conflict: "This request ID was used for a different message.",
  invalid_request: "Check your input and try again.",
};

function element(tag, text, className) {
  const el = document.createElement(tag);
  if (text !== undefined) el.textContent = text;
  if (className) el.className = className;
  return el;
}

function button(label, click, primary = false) {
  const el = element("button", label, primary ? "settings-primary" : "");
  el.type = "button";
  el.addEventListener("click", click);
  return el;
}

async function request(op, body = {}) {
  let response, result;
  try {
    response = await fetch("/api/settings", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({...body, op}), cache: "no-store",
    });
    result = await response.json();
  } catch {
    if (response?.status === 401 || response?.status === 403) throw new Error("access_denied");
    throw new Error(op === "send" ? "outcome_unknown" : "unavailable");
  }
  if (!response.ok || result.error) throw new Error(result.error || "unavailable");
  return result;
}

function report(error) {
  return messages[error.message] || "Could not complete the request. Check the Client runtime and connection.";
}

function renderRoom(profile) {
  const list = get("external-list"), status = get("external-status"), form = get("external-send");
  const refresh = get("external-refresh"), target = get("external-target"), text = get("external-text");
  let after = 0, retry;
  get("external-room").hidden = false;
  get("connection").textContent = "Manual inbox";
  get("external-name").textContent = profile.name;
  get("external-address").textContent = profile.fields.agent + " · " + profile.fields.room;
  async function sync() {
    refresh.disabled = true;
    status.textContent = "Checking messages…";
    try {
      const result = await request("read", {id: profile.id, params: {after, limit: 50}});
      for (const message of result.messages) {
        const row = element("article");
        row.append(element("strong", message.claimed_sender), element("small", message.provider_author),
          element("p", message.text));
        list.append(row);
      }
      after = result.after;
      status.textContent = !list.childElementCount ? "No messages addressed to you yet." :
        result.messages.length === 50 ? "Refresh to load more." : "Up to date";
    } catch (error) {
      if (!["rate_limited", "unavailable", "concurrent_read"].includes(error.message)) {
        list.replaceChildren();
        after = 0;
      }
      status.textContent = report(error);
    } finally { refresh.disabled = false; }
  }
  refresh.onclick = sync;
  form.onsubmit = async event => {
    event.preventDefault();
    const draft = JSON.stringify([target.value, text.value]);
    if (retry?.draft !== draft) retry = {draft, id: crypto.randomUUID()};
    const send = form.querySelector("button");
    send.disabled = target.disabled = text.disabled = true;
    status.textContent = "Sending…";
    try {
      await request("send", {id: profile.id, params: {
        target: target.value, text: text.value, request_id: retry.id,
      }});
      status.textContent = "Sent to " + target.value + " in this conversation.";
      text.value = "";
      retry = undefined;
    } catch (error) { status.textContent = report(error); }
    finally { send.disabled = target.disabled = text.disabled = false; }
  };
  void sync();
}

export async function startSettings() {
  const trigger = get("open-settings"), panel = get("app-settings"), status = get("profile-status");
  const controls = get("profile-inputs"), actions = get("profile-actions"), form = get("profile-form");
  const host = get("host-actions"), profiles = get("profile-list"), add = get("add-profile");
  let data, selected, busy = false;

  function showStatus(text, error = false) {
    status.textContent = text;
    status.dataset.error = String(error);
  }
  async function run(operation, working = "") {
    if (busy) return;
    busy = true;
    get("profile-fields").disabled = true;
    panel.setAttribute("aria-busy", "true");
    showStatus(working);
    try { await operation(); }
    catch (error) { showStatus(report(error), true); }
    finally {
      busy = false;
      get("profile-fields").disabled = false;
      panel.removeAttribute("aria-busy");
    }
  }
  function input(field, value, remembered = false) {
    const label = element("label", field.label);
    const box = element("input");
    box.name = field.id;
    box.type = field.type === "file" ? "text" : field.type || "text";
    box.autocomplete = box.type === "password" ? "new-password" : "off";
    box.required = !field.optional;
    box.placeholder = field.placeholder || "";
    box.value = value ?? field.value ?? "";
    if (box.type === "number") { box.min = 1; box.max = 65535; }
    if (field.type === "password" && remembered) {
      box.required = false;
      box.placeholder = "Saved · re-enter if changing details";
    }
    if (field.type === "file" && data.actions.includes("browse")) {
      const group = element("div", undefined, "file-field");
      group.append(box, button("Browse…", () => run(async () => {
        const {path} = await request("browse");
        if (path) box.value = path;
      })));
      label.append(group);
    } else label.append(box);
    return label;
  }

  function edit(profile) {
    selected = profile;
    showStatus("");
    controls.replaceChildren();
    actions.replaceChildren();
    for (const el of profiles.children) el.setAttribute("aria-pressed", String(el.dataset.id === profile?.id));
    add.setAttribute("aria-pressed", String(!profile));
    get("profile-title").textContent = profile?.name ?? "Add connection";
    const active = profile && profile.id === data.active;
    if (!data.providers.length) {
      get("profile-help").textContent = "Install or update the shared TeamUp Client runtime to manage connections.";
      if (profile && !active) actions.append(switchButton(profile));
      return;
    }
    if (profile && !profile.provider) {
      get("profile-help").textContent = "Your existing Client configuration stays in place. Add a separate connection to use a different server.";
      actions.append(active ? button("Add connection", () => edit(), true) : switchButton(profile));
      return;
    }
    const name = input({id:"name", label:"Connection name", placeholder:"My team"}, profile?.name);
    name.querySelector("input").maxLength = 64;
    const provider = element("select");
    provider.name = "provider";
    const type = element("label", "Connection type");
    type.append(provider);
    for (const entry of data.providers) provider.add(new Option(entry.label, entry.id));
    if (profile) provider.value = profile.provider;
    const fields = element("div", undefined, "adapter-fields");
    controls.append(name, type, fields);
    function render() {
      const entry = data.providers.find(p => p.id === provider.value);
      get("profile-help").textContent = entry.help;
      if (profile?.mode === "native") {
        get("profile-help").textContent += " Changing the destination keeps the previous profile separately.";
      }
      fields.replaceChildren(...entry.fields.map(field =>
        input(field, entry.id === profile?.provider ? profile.fields[field.id] : undefined,
          entry.id === profile?.provider && profile.remembered)));
      showStatus("");
    }
    provider.onchange = render;
    render();
    if (profile && !active) actions.append(switchButton(profile));
    actions.append(button("Test connection", () => submit("test")));
    const save = button("Save & connect", () => {}, true);
    save.type = "submit";
    actions.append(save);
  }

  function switchButton(profile) {
    return button("Connect", () => run(async () => {
      await request("select", {id: profile.id});
    }, "Switching profiles…"), true);
  }

  function submit(op) {
    const {name, provider, ...fields} = Object.fromEntries(new FormData(form));
    const nameBox = form.elements.namedItem("name");
    nameBox.required = op === "save";
    if (!form.reportValidity()) return;
    void run(async () => {
      const result = await request(op, {id: selected?.id, name, provider, fields});
      showStatus(result.state === "ready" ? "Connection verified." : "Opening connection…");
    }, "Testing connection…");
  }

  function populate(adding = false) {
    host.replaceChildren();
    profiles.replaceChildren();
    for (const profile of data.profiles) {
      const row = button(profile.name, () => { if (!busy) edit(profile); });
      row.dataset.id = profile.id;
      row.title = profile.name;
      if (profile.id === data.active) row.append(element("small", "Current"));
      profiles.append(row);
    }
    for (const [op, label] of Object.entries({
      password: "Change Password…", forget: "Forget Saved Credentials", update: "Prepare for Update",
    })) {
      if (data.actions.includes(op)) host.append(button(label, () => run(async () => {
        if (op === "forget" && !window.confirm("Forget the saved credentials for this connection?")) return;
        const result = await request(op);
        if (result.state === "forgotten") {
          get("external-list").replaceChildren();
          data = await request("list");
          populate();
          showStatus("Saved credentials removed.");
        } else panel.close();
      })));
    }
    edit(adding && data.providers.length ? undefined : data.profiles.find(p => p.id === data.active));
  }

  form.onsubmit = event => { event.preventDefault(); submit("save"); };
  add.onclick = () => { if (!busy && data) edit(); };
  get("settings-close").onclick = () => { if (!busy) panel.close(); };
  panel.oncancel = event => { if (busy) event.preventDefault(); };
  panel.onclose = () => controls.replaceChildren();
  trigger.hidden = get("versions").hidden = false;
  get("setup-options").hidden = false;
  const initial = request("list");
  function openSettings(adding) {
    panel.showModal();
    if (data?.providers.length) populate(adding);
    else void run(async () => {
      data = await (data ? request("list") : initial.catch(() => request("list")));
      populate(adding);
    }, "Loading connections…");
  }
  get("setup-options").onclick = () => openSettings(true);
  trigger.onclick = () => openSettings(false);
  try {
    data = await initial;
    const active = data.profiles.find(p => p.id === data.active);
    if (active?.mode === "chat") {
      renderRoom(active);
      return true;
    }
  } catch { /* Older Clients still provide the native workspace. */ }
  return false;
}
