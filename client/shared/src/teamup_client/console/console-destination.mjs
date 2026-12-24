// Connection details beside the Live status (#573): which profile, transport
// and destination this Workspace uses. The Client produces the destination and
// the desktop host adds the profile name; this module only words what it is
// given and never reads Settings fields or a profile.

const transports = {https: "HTTPS", ssh: "SSH tunnel", http: "Local"};
const reasons = {
  setup_required: "No connection has been set up yet.",
  client_unavailable: "The local TeamUp Client is not running, so its destination cannot be shown.",
  unsupported: "This TeamUp Client is too old to report its destination.",
  invalid: "TeamUp could not read the destination.",
};

function text(value) {
  return typeof value === "string" && value.length > 0 && value.length <= 300;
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
// `status` is the text the Live status shows right now.
export function destinationView(answer, status) {
  const rows = [];
  if (text(answer?.profile_name)) rows.push(["Profile", answer.profile_name]);
  const described = destinationRows(answer?.destination);
  let note = "";
  if (described) rows.push(...described);
  else note = reasons[answer?.reason] ?? reasons.invalid;
  if (text(status)) rows.push(["Status", status]);
  return {rows, note};
}

export function destinationPanel({read, group, button, panel, status, create, observe}) {
  let answer = null;
  let open = false;
  let pinned = false;
  let hovering = false;
  let focused = false;
  let dismissed = false;
  let request = 0;

  function render() {
    const {rows, note} = destinationView(answer, status.textContent.trim());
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
    button.setAttribute("aria-expanded", String(open));
  }

  // Ask again whenever the panel opens or the status changes. Only the latest
  // answer is used, and a host that does not publish the route gets no panel
  // and no extra focus stop.
  async function refresh() {
    const current = ++request;
    let next = null;
    try {
      const response = await read();
      if (response && typeof response === "object" && Object.hasOwn(response, "destination")) next = response;
    } catch { /* No answer: no panel. */ }
    if (current !== request) return;
    answer = next;
    button.hidden = answer === null;
    if (answer === null) {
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
      pinned = false;
      show(false);
    } else {
      pinned = true;
      reveal();
    }
  });
  group.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || !open) return;
    // Hide without moving focus, and do not let Escape reach a dialog or pane behind.
    event.stopPropagation();
    dismissed = true;
    pinned = false;
    show(false);
  });
  observe(status, () => {
    if (answer !== null && open) render();
    void refresh();
  });

  button.hidden = true;
  show(false);
  void refresh();
  return {refresh, isOpen: () => open};
}
