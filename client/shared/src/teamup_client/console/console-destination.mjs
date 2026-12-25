// Connection details beside the Live status (#573): which profile, transport
// and destination this Workspace uses. The Client produces the destination and
// the desktop host adds the profile name; this module only words what it is
// given and never reads Settings fields or a profile.

const transports = {https: "HTTPS", ssh: "SSH tunnel", http: "Local"};
const reasons = {
  setup_required: "No connection has been set up yet.",
  client_unavailable: "The local TeamUp Client cannot be reached, so its destination cannot be shown.",
  unauthorized: "This window can no longer read from the local TeamUp Client, so its destination cannot be shown.",
  unsupported: "This TeamUp Client is too old to report its destination.",
  invalid: "TeamUp could not read the destination.",
};
// When the Client stops answering, the destination it last reported stays.
const kept = {
  client_unavailable: "The local TeamUp Client cannot be reached. This is the destination it last reported.",
  unauthorized: "This window can no longer read from the local TeamUp Client. This is the destination it last reported.",
};

// Text that may be shown: bounded, and free of control and format characters
// (line breaks, bidirectional overrides, zero-width characters).
function text(value) {
  return typeof value === "string" && value.length > 0 && value.length <= 300 &&
    !/[\p{Cc}\p{Cf}]/u.test(value);
}

function destinationRows(destination) {
  if (!destination || typeof destination !== "object") return null;
  const {transport, origin, host, port} = destination;
  if (transport === "ssh" && text(host) && Number.isInteger(port)) {
    return [["Connection", transports.ssh], ["Server", host + ", TeamUp port " + port]];
  }
  if ((transport === "https" || transport === "http") && text(origin)) {
    const through = transport === "http" && destination.private_socket === true
      ? ", through a private socket" : "";
    return [["Connection", transports[transport] + through], ["Server", origin]];
  }
  return null;
}

// Rows for the panel. `answer` is the body of GET /api/destination and
// `status` is the text the Live status shows right now. `last` is an earlier
// answer with a destination: it is shown, and said to be the last one
// reported, only while the same profile's Client cannot be asked.
export function destinationView(answer, status, last = null) {
  const rows = [];
  if (text(answer?.profile_name)) rows.push(["Profile", answer.profile_name]);
  let described = destinationRows(answer?.destination);
  let note = "";
  if (!described) {
    note = reasons[answer?.reason] ?? reasons.invalid;
    const earlier = Object.hasOwn(kept, answer?.reason) && last &&
      (last.profile_name ?? null) === (answer.profile_name ?? null) ? destinationRows(last.destination) : null;
    if (earlier) {
      described = earlier;
      note = kept[answer.reason];
    }
  }
  if (described) rows.push(...described);
  if (text(status)) rows.push(["Status", status]);
  return {rows, note};
}

// `read` resolves the body of GET /api/destination. It rejects with an error
// whose `status` is the HTTP status when the host answered without one, and
// with any other error when nothing answered.
export function destinationPanel({read, group, button, panel, status, create, observe, root}) {
  let answer = null;
  let last = null;
  let open = false;
  let pinned = false;
  let hovering = false;
  let focused = false;
  let dismissed = false;
  let request = 0;

  function render() {
    const {rows, note} = destinationView(answer, status.textContent.trim(), last);
    const list = create("dl");
    for (const [label, value] of rows) {
      const name = create("dt");
      name.textContent = label;
      const detail = create("dd");
      detail.textContent = value;
      list.append(name, detail);
    }
    const nodes = [list];
    if (note) {
      const sentence = create("p");
      sentence.textContent = note;
      nodes.push(sentence);
    }
    panel.replaceChildren(...nodes);
  }

  function show(visible) {
    open = visible && answer !== null;
    panel.hidden = !open;
    if (open) button.setAttribute("data-open", "true");
    else button.removeAttribute("data-open");
  }

  // Ask again whenever the panel opens or the status changes. Only the latest
  // answer is used. A host that does not publish the route gets no button and
  // no extra focus stop. Once there is a button, a read that fails keeps it,
  // with the last destination and a sentence saying why it may be out of date.
  async function refresh() {
    const current = ++request;
    let next = null;
    try {
      const response = await read();
      if (response && typeof response === "object" && Object.hasOwn(response, "destination")) next = response;
    } catch (error) {
      const code = error?.status;
      if (code !== 404 && code !== 409) {
        next = {
          ...(answer && Object.hasOwn(answer, "profile_name") ? {profile_name: answer.profile_name} : {}),
          destination: null,
          reason: code === 401 || code === 403 ? "unauthorized" : "client_unavailable",
        };
      }
    }
    if (current !== request) return;
    answer = next;
    // "Last reported" means the newest answer that said anything: once a newer
    // answer was unreadable or for another profile, an older value is dropped.
    if (answer?.destination) last = answer;
    else if (!answer || !Object.hasOwn(kept, answer.reason) ||
        (last && (last.profile_name ?? null) !== (answer.profile_name ?? null))) last = null;
    button.hidden = answer === null;
    if (answer === null) {
      last = null;
      pinned = false;
      show(false);
      panel.replaceChildren();
      return;
    }
    render();
    show(!dismissed && (pinned || hovering || focused));
  }

  function reveal() {
    dismissed = false;
    if (answer !== null) render();
    show(true);
    void refresh();
  }

  group.addEventListener("mouseenter", () => { hovering = true; reveal(); });
  group.addEventListener("mouseleave", () => {
    hovering = false;
    if (!focused) dismissed = false;
    if (!pinned && !focused) show(false);
  });
  button.addEventListener("focus", () => { focused = true; reveal(); });
  button.addEventListener("blur", () => {
    focused = false;
    pinned = false;
    if (!hovering) dismissed = false;
    if (!hovering) show(false);
  });
  button.addEventListener("click", () => {
    if (pinned) {
      // Closed on purpose: a refresh must not reopen it while focus or the pointer stays.
      dismissed = true;
      pinned = false;
      show(false);
    } else {
      pinned = true;
      reveal();
    }
  });
  // Escape closes the panel wherever focus is, because hover alone can open it.
  // It is heard first, so it does not also close a dialog or pane behind, and
  // focus stays where it was.
  root.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || !open) return;
    event.stopPropagation();
    dismissed = true;
    pinned = false;
    show(false);
  }, true);
  observe(status, () => {
    if (answer !== null && open) render();
    void refresh();
  });

  button.hidden = true;
  show(false);
  void refresh();
  return {refresh, isOpen: () => open};
}
