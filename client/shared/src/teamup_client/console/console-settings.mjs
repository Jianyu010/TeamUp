const get = id => document.getElementById(id);
const messages = {
  unsupported_connection: "This connection type is no longer supported. Remove it to delete its saved record.",
  invalid_configuration: "Check the address, port and required fields.",
  invalid_name: "Enter a unique connection name.",
  host_verification_failed: "Verify the host key with your operator and add it to OpenSSH known hosts.",
  authentication_failed: "SSH authentication failed. Check the username, key and SSH agent.",
  ssh_unavailable: "OpenSSH could not reach this host.",
  server_unavailable: "The endpoint did not give a usable TeamUp answer.",
  connection_failed: "TeamUp could not reach this address. Check the address and your network.",
  certificate_untrusted: "TeamUp could not confirm that this address is your team's Server. Try another network or ask your team operator.",
  file_unavailable: "The file is missing or inaccessible. Use an absolute path.",
  access_denied: "Access denied. Check the account, membership and history permissions.",
  secure_storage_unavailable: "Protected credential storage is unavailable.",
  invalid_request: "Check your input and try again.",
  profile_exists: "A TeamUp profile already exists on this computer. Choose Try again to use it.",
  client_running: "TeamUp is still running in the background from an earlier setup, so it cannot connect yet. Restart this computer, then open TeamUp and connect again.",
  profile_location_unusable: "TeamUp cannot use the place where it keeps its profile on this computer. Ask the person who set up TeamUp here to check that folder, then try again.",
  profile_present: "This connection's profile is still on this computer, so it stays in the list. Remove is only for a connection whose profile file is gone.",
  profile_blocked: "Something other than a profile file is in the place of this connection's profile. Move it away, then try again.",
  profile_not_private: "Other users of this computer can open this connection's folder or a file in it, so TeamUp does not use it. Make the folder and its files private to your account, then try again.",
  profile_undecided: "TeamUp cannot tell whether this connection was deleted or is on a disk that is not connected. Connect the disk and try again, or remove this connection and add it again.",
  profile_unconfirmed: "TeamUp could not look at this connection's folder. Restore access to it or check its disk, then try again.",
  profile_in_use: "The profile is gone, but its TeamUp Client is still running in the background. Restart this computer, then remove the connection again.",
  update_required: "Update the TeamUp Client runtime, then try again.",
  switching: "TeamUp is already opening a connection.",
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
    throw new Error("unavailable");
  }
  if (!response.ok || result.error) throw Object.assign(new Error(result.error || "unavailable"), {answer: result});
  return result;
}

// What a failed connection check most likely means for each connection type
// (#572). The certificate line may point at the form's own CA field, for a
// file the operator handed out; it never suggests trusting anything else.
const probeMessages = {
  connection_failed: {
    https: "TeamUp could not reach this address. Check the address and your network or VPN.",
    http: "TeamUp could not reach this address. Check the address and that a TeamUp Server is running there.",
  },
  certificate_untrusted: {
    https: "TeamUp could not confirm that this address is your team's Server, so it sent nothing. If your team operator gave you a CA certificate file, choose it under Custom CA certificate path. Otherwise try another network, or ask your team operator.",
  },
  // An older helper (WSL installs it separately) gives this code for every
  // direct failure, so the line must not say that something answered.
  server_unavailable: {
    https: "This address did not give a usable TeamUp answer. Check the address and port with your team operator.",
    ssh: "SSH connected, but that port did not give a usable TeamUp answer. Check the TeamUp server port.",
    http: "This address did not give a usable TeamUp answer. Check the address and that the Server is running.",
  },
};

// The sentence for a settings error code, worded for the connection type when one is known.
export function checkMessage(code, type) {
  return (Object.hasOwn(probeMessages, code) && Object.hasOwn(probeMessages[code], type ?? "") && probeMessages[code][type]) ||
    (Object.hasOwn(messages, code) && messages[code]) ||
    "Could not complete the request. Check the Client runtime and connection.";
}

// Which private socket has no room beside the profile, and by how much (#858).
function pathTooLong({socket, over} = {}) {
  const bytes = Number.isSafeInteger(over) && over > 0 ? over + (over === 1 ? " byte" : " bytes") + " " : "";
  return "TeamUp cannot keep a connection in its profile folder: the path of the " +
    (socket === "server" ? "SSH forward's" : "Client's") + " private socket would be " + bytes +
    "too long for this computer. Nothing was saved. Use a profile folder with a shorter path: on Windows, set " +
    "TEAMUP_DESKTOP_CONFIG to a shorter path inside WSL and open TeamUp again, which opens a separate list of connections; on a Mac, use an account with a shorter home folder.";
}

function report(error, type) {
  if (error.message === "profile_path_too_long") return pathTooLong(error.answer);
  return checkMessage(error.message, type);
}

// The saved SSH connection offer (#572): the other saved connections by name
// and transport, and the existing select operation. Neither sends a credential.
export async function connectionAlternatives() {
  return (await request("alternatives")).alternatives;
}

export async function selectConnection(id) {
  await request("select", {id});
}

// One labelled input for a provider form field. `run` wraps the file picker
// when the host offers one.
function fieldInput(field, value, remembered, run) {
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
  if (field.type === "file" && run) {
    const group = element("div", undefined, "file-field");
    const browse = button("Browse…", () => run(async () => {
      const {path} = await request("browse");
      if (path) box.value = path;
    }, "", browse));
    group.append(box, browse);
    label.append(group);
  } else label.append(box);
  return label;
}

// First-run connection screen (#571). The order and the short names are the
// screen's; fields, defaults and checks come from the provider forms.
const setupChoices = [
  ["https", "HTTPS", "An address from your team operator"],
  ["ssh", "SSH", "Through a host you reach with SSH"],
  ["http", "Local", "A TeamUp Server on this computer"],
];

export function startSetup({onConnected}) {
  const section = get("connection-setup"), form = get("connection-setup-form");
  const controls = get("setup-controls"), types = get("setup-types"), inputs = get("setup-inputs");
  const status = get("setup-status"), help = get("setup-help"), retry = get("setup-retry");
  const saved = get("setup-saved"), savedList = get("setup-saved-list");
  let data, boxes = [], chosen, busy = false;
  // `stale`: the screen was hidden, so it loads when it is shown again.
  // `connecting`: the running operation is reading the setup state.
  let stale = true, connecting = false, slow = false;

  function showStatus(text, error = false, reveal = error) {
    status.textContent = text;
    status.dataset.error = String(error);
    // The form is taller than a default window, so the reason would end below it.
    if (reveal) status.scrollIntoView({block: "nearest"});
  }
  async function run(operation, working = "", origin) {
    if (busy) return;
    busy = true;
    // Disabling the controls drops keyboard focus; remember where it was.
    const previous = document.activeElement;
    controls.disabled = saved.disabled = true;
    section.setAttribute("aria-busy", "true");
    showStatus(working);
    try { await operation(); }
    catch (error) {
      // Before the message: the button above it would push it out of view again.
      if (error.message === "profile_exists") retry.hidden = false;
      showStatus(report(error, chosen?.id), true);
    } finally {
      busy = false;
      controls.disabled = saved.disabled = false;
      section.removeAttribute("aria-busy");
      if (!section.hidden) {
        const target = previous && previous !== document.body && !previous.hidden && section.contains?.(previous) ? previous
          : typeof origin === "function" ? origin() : origin;
        target?.focus?.();
        // Hidden and shown again during the operation.
        if (stale) void load();
      }
    }
  }
  async function readSetup() {
    connecting = true;
    slow = false;
    try { await onConnected(); }
    finally { connecting = false; }
  }
  // A named entry is selected and its file is gone: add a named connection.
  const named = () => data.active !== "default";

  function choose(provider) {
    chosen = provider;
    help.textContent = provider.help;
    boxes = [];
    const labels = [];
    if (named()) labels.push(fieldInput({id: "name", label: "Connection name", placeholder: "My team"}));
    // The screen never asks for a secret: the connection is checked first.
    for (const field of provider.fields.filter(field => field.type !== "password")) {
      labels.push(fieldInput(
        field.optional ? {...field, label: field.label + " (optional)"} : field, undefined, false,
        data.actions.includes("browse") && run));
    }
    for (const label of labels) {
      const box = label.querySelector("input");
      if (box.name === "name") box.maxLength = 64;
      boxes.push(box);
    }
    inputs.replaceChildren(...labels);
    retry.hidden = true;
    showStatus("");
  }

  function populate() {
    const providers = setupChoices.flatMap(([id, label, hint]) => {
      const provider = data.providers.find(entry => entry.id === id);
      return provider ? [{provider, label, hint}] : [];
    });
    retry.hidden = providers.length > 0;
    controls.hidden = !providers.length;
    types.replaceChildren(element("legend", "Connection type"));
    for (const [index, {provider, label, hint}] of providers.entries()) {
      const option = element("label", undefined, "setup-type");
      const radio = element("input");
      radio.type = "radio";
      radio.name = "setup-type";
      radio.value = provider.id;
      radio.checked = index === 0;
      radio.addEventListener("change", () => choose(provider));
      option.append(radio, element("span", label), element("small", hint));
      types.append(option);
    }
    // Other saved connections can be opened as they are. Only their names
    // are shown, never their fields.
    const others = data.profiles.filter(profile => profile.id !== data.active &&
      (profile.id !== "default" || named()) && (!profile.mode || profile.mode === "native"));
    saved.hidden = !others.length;
    savedList.replaceChildren(...others.map(profile => {
      const row = element("li");
      const open = button("Connect", () => run(async () => {
        await request("select", {id: profile.id});
        showStatus("Opening connection…");
      }, "Opening connection…", open));
      open.setAttribute("aria-label", "Connect to " + profile.name);
      row.append(element("span", profile.name), open);
      return row;
    }));
    if (!providers.length) {
      showStatus("Install or update the TeamUp Client runtime to add a connection.", true);
      return;
    }
    choose(providers[0].provider);
  }

  async function list() {
    stale = false;
    try {
      data = await request("list");
    } catch (error) {
      retry.hidden = false;
      controls.hidden = true;
      throw error;
    }
    populate();
  }
  // Focus starts at the first control, in reading order.
  const first = () =>
    (saved.hidden ? null : savedList.querySelector("button")) ?? types.querySelector("input") ?? retry;
  const load = () => run(list, "Loading connection types…", first);

  // The profile may have been created elsewhere meanwhile (#831): read the
  // setup state first, which hides this screen when it is no longer needed.
  const again = () => run(async () => {
    await readSetup();
    if (section.hidden || slow) return;
    if (controls.hidden) return list();
    retry.hidden = true;
    showStatus("");
  }, "Checking again…", first);

  function submit(op, origin) {
    if (!data || !chosen || !form.reportValidity()) return;
    const fields = Object.fromEntries(boxes.map(box => [box.name, box.value.trim()]));
    const name = fields.name;
    delete fields.name;
    retry.hidden = true;
    // A first-run test names the original entry, as the save does, so the
    // host also reports what Connect would refuse.
    const target = named() ? (op === "test" ? {} : {name}) : {id: "default"};
    void run(async () => {
      const result = await request(op, {...target, provider: chosen.id, fields});
      if (op === "test") return showStatus("Connection verified. Choose Connect to continue.");
      showStatus("Connected. Opening sign-in…");
      if (result.state === "ready") await readSetup();
    }, op === "test" ? "Testing connection…" : "Checking connection…", origin);
  }

  form.onsubmit = event => { event.preventDefault(); submit("save", get("setup-connect")); };
  get("setup-test").onclick = () => submit("test", get("setup-test"));
  retry.onclick = () => { void again(); };

  return {
    show() {
      section.hidden = false;
      if (slow) {
        slow = false;
        retry.hidden = !controls.hidden;
        if (!busy || connecting) showStatus("");
      }
      if (stale && !busy) void load();
    },
    // The launcher has not answered yet (#831).
    checking() {
      slow = true;
      if (!busy || connecting) showStatus("Starting the local Client is taking longer than usual. TeamUp is still checking…", false, true);
    },
    hide() {
      section.hidden = true;
      stale = true;
      slow = false;
      inputs.replaceChildren();
    },
  };
}

export function startSettings() {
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
    catch (error) { showStatus(report(error, form.elements?.namedItem?.("provider")?.value), true); }
    finally {
      busy = false;
      get("profile-fields").disabled = false;
      panel.removeAttribute("aria-busy");
    }
  }
  function input(field, value, remembered = false) {
    return fieldInput(field, value, remembered, data.actions.includes("browse") && run);
  }

  function removeButton(profile) {
    return button("Remove", () => {
      if (!window.confirm("Remove this unsupported connection and its saved credential? " +
          "The record is deleted locally. The provider token is not revoked.")) return;
      void run(async () => {
        await request("remove", {id: profile.id});
        data = undefined;
        await reload();
      }, "Removing connection…");
    });
  }

  // A saved connection can go only when its profile file is gone (#763). The
  // host decides that when asked, so the list needs no look at every file.
  function removeMissingButton(profile) {
    const remove = button("Remove", async () => {
      if (!window.confirm("Remove this connection from the list? This works only if its profile file is gone. " +
          "Other files it left on this computer, which can include old messages, are not deleted.")) return;
      // The working state disables the button, which drops keyboard focus.
      let next = remove;
      const row = id => [...profiles.children].find(el => el.dataset.id === id);
      await run(async () => {
        let result;
        try { result = await request("remove", {id: profile.id}); }
        catch (error) {
          if (error.message !== "profile_undecided") throw error;
          if (!window.confirm("TeamUp cannot tell whether this connection was deleted or is on a disk that is not connected. " +
              "Removing it only takes it off this list; no file is deleted. If the disk comes back, TeamUp will not find the " +
              "connection again: you would have to add it as a new connection, sign in and set up your agents again. " +
              "Remove it anyway?")) return showStatus("");
          result = await request("remove", {id: profile.id, confirm_undecided: true});
        }
        if (result.state === "switching") {
          next = row("default");
          return showStatus("Connection removed. Other files it left on this computer were not deleted. " +
            "Opening the original profile…");
        }
        data = undefined;
        await reload();
        next = row(data.active);
        showStatus("Connection removed. Other files it left on this computer were not deleted.");
      }, "Removing connection…");
      next?.focus();
    });
    return remove;
  }

  async function reload() {
    data = await request("list");
    populate(false);
  }

  function unsupported(profile) {
    return Boolean(profile?.mode && profile.mode !== "native");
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
    // An unsupported record offers removal only. Handle it before the
    // empty provider list and type lookup, so removal also works when no
    // connection types are offered at all.
    if (profile && unsupported(profile)) {
      get("profile-help").textContent = messages.unsupported_connection;
      actions.append(removeButton(profile));
      return;
    }
    if (!data.providers.length) {
      // An app that offers no connection types says so; elsewhere an empty
      // list means the shared runtime is missing.
      get("profile-help").textContent = data.noConnectionTypes
        ? "TeamUp finds the Clients on this computer automatically. There are no connection types to add here."
        : "Install or update the shared TeamUp Client runtime to manage connections.";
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
    if (profile) actions.append(removeMissingButton(profile));
    actions.append(button("Test connection", () => submit("test")));
    const save = button("Save & connect", () => {}, true);
    save.type = "submit";
    actions.append(save);
  }

  function switchButton(profile) {
    return button("Connect", () => run(async () => {
      try {
        await request("select", {id: profile.id});
      } catch (error) {
        if (error.message === "unsupported_connection") {
          data = undefined;
          await reload();
          showStatus(messages.unsupported_connection, true);
          return;
        }
        throw error;
      }
    }, "Switching profiles…"), true);
  }

  function submit(op) {
    const {name, provider, ...fields} = Object.fromEntries(new FormData(form));
    const nameBox = form.elements.namedItem("name");
    nameBox.required = op === "save";
    if (!form.reportValidity()) return;
    void run(async () => {
      try {
        const result = await request(op, {id: selected?.id, name, provider, fields});
        showStatus(result.state === "ready" ? "Connection verified." : "Opening connection…");
      } catch (error) {
        if (error.message === "unsupported_connection" && selected) {
          data = undefined;
          await reload();
          showStatus(messages.unsupported_connection, true);
          return;
        }
        throw error;
      }
    }, "Testing connection…");
  }

  function populate(adding = false) {
    host.replaceChildren();
    profiles.replaceChildren();
    // An app with no connection types cannot add one.
    add.hidden = Boolean(data.noConnectionTypes);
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
          data = undefined;
          profiles.replaceChildren();
          host.replaceChildren();
          panel.close();
        } else panel.close();
      })));
    }
    edit(adding && data.providers.length ? undefined : data.profiles.find(p => p.id === data.active));
  }

  form.onsubmit = event => { event.preventDefault(); submit("save"); };
  add.onclick = () => { if (!busy && data && !data.noConnectionTypes) edit(); };
  get("settings-close").onclick = () => { if (!busy) panel.close(); };
  panel.oncancel = event => { if (busy) event.preventDefault(); };
  panel.onclose = () => controls.replaceChildren();
  trigger.hidden = get("versions").hidden = false;
  function openSettings(adding) {
    panel.showModal();
    void run(async () => {
      data = await request("list");
      populate(adding);
    }, "Loading connections…");
  }
  trigger.onclick = () => openSettings(false);
}
