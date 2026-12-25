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

// Why a direct HTTPS or Local destination could not be used (#572). The Client
// names the class; these sentences are all a person is told. None of them asks
// the person to install or trust a certificate.
const problems = {
  connection_failed: {
    https: origin => "TeamUp could not reach " + origin + ". Check your network or VPN, then try again. " +
      "If it keeps failing, ask your team operator whether this address is still right.",
    http: origin => "TeamUp could not reach " + origin + ". Check that a TeamUp Server is running at this address.",
  },
  certificate_untrusted: {
    https: origin => "TeamUp could not confirm that " + origin + " is your team's Server, so it sent nothing. " +
      "This can happen on a guest network, behind a network sign-in page or a security proxy, or when the " +
      "Server's certificate has expired or changed. Try another network, or ask your team operator.",
  },
  server_unavailable: {
    https: origin => origin + " did not give a usable TeamUp answer. The Server may be restarting or down " +
      "for maintenance. Try again later, or ask your team operator.",
    http: origin => origin + " did not give a usable TeamUp answer. The Server may be restarting or down " +
      "for maintenance. Try again later, or ask your team operator.",
  },
};

// The line under the sign-in form after an attempt that did not reach an answer.
const signInProblems = {
  connection_failed: "TeamUp could not reach the Server, so sign-in did not finish.",
  certificate_untrusted: "TeamUp could not confirm the Server's identity, so your password was not sent.",
  server_unavailable: "The address did not give a usable TeamUp answer, so sign-in did not finish.",
};

// `explained` says that the connection problem notice is on screen. A host
// without the destination route shows none, so the line must not point at it.
export function signInProblem(failure, explained = false) {
  if (!Object.hasOwn(signInProblems, failure)) return "";
  return signInProblems[failure] + (explained ? " See the connection message above." : "");
}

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

// The sentence for a failed direct destination, or "" when the answer names no
// failure class, an unknown one, or a destination that is not direct.
export function problemText(answer) {
  const destination = answer?.destination;
  if (!destination || typeof destination !== "object" || destination.private_socket === true) return "";
  if (typeof answer.failure !== "string" || !Object.hasOwn(problems, answer.failure)) return "";
  const {transport, origin} = destination;
  const word = text(origin) && typeof transport === "string" && Object.hasOwn(problems[answer.failure], transport)
    ? problems[answer.failure][transport] : null;
  return word ? word(origin) : "";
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
  const problem = problemText(answer);
  if (problem) rows.push(["Problem", problem]);
  return {rows, note};
}

// The connection problem notice under the Live status (#572). It shows the
// classified sentence for as long as the destination answer carries a failure,
// and, for an HTTPS destination with a saved SSH connection, an explicit
// button that switches this window to it. Nothing here switches by itself.
//
// `alternatives()` resolves the other saved connections as {id, name,
// transport}; `select(id)` asks the host to open one; `settings()` returns a
// function that opens Settings, or null. All three are optional.
//
// The saved connections are read once each time a failure appears and again
// when `refreshOffers` says that they may have changed. A read that failed is
// repeated by a later poll, `RETRY_MS` after it at the earliest.
const RETRY_MS = 30_000;

function problemNotice({
  notice, message, actions, note, result, create, alternatives, select, settings, now = Date.now,
}) {
  let shown = "";
  let origin = "";
  let profile = "";
  let offers = [];
  let episode = 0;
  let busy = false;
  let outcome = "";
  let drawn = "";
  let buttons = [];
  let https = false;
  let request = 0;
  let retryAt = Infinity;

  function noteText() {
    if (!offers.length) return "";
    // TeamUp compares nothing between the two connections, so it must not
    // suggest that they lead to the same Server.
    return "Only this window switches. Agents connected through " + profile + " stay on that connection. " +
      (offers.length === 1 ? "\u201c" + offers[0].name + "\u201d" : "Each SSH connection") +
      " uses its own sign-in, and TeamUp cannot check whether it leads to the same TeamUp Server.";
  }

  function draw() {
    const open = settings?.();
    // The buttons are replaced only when they differ: this runs after every
    // Workspace poll, and a rebuilt button loses the keyboard focus.
    const wanted = JSON.stringify([offers.map(({id, name}) => [id, name]), Boolean(open)]);
    if (wanted !== drawn) {
      drawn = wanted;
      buttons = offers.map(offer => {
        const button = create("button");
        button.textContent = "Switch this window to \u201c" + offer.name + "\u201d (SSH)";
        // The sentence that warns about another Server belongs to this choice.
        button.setAttribute("aria-describedby", note.id);
        button.addEventListener("click", () => { void choose(offer); });
        return button;
      });
      if (open) {
        const button = create("button");
        button.textContent = "Open Settings";
        button.addEventListener("click", () => { if (!busy) settings()?.(); });
        buttons.push(button);
      }
      for (const button of buttons) button.type = "button";
      // A new list of connections replaces the buttons, for example just after
      // Settings closed and gave the focus back to one of them.
      const focused = [...actions.children].find(button => button === button.ownerDocument?.activeElement);
      actions.replaceChildren(...buttons);
      if (focused) (buttons.find(button => button.textContent === focused.textContent) ?? buttons.at(-1))?.focus();
    }
    // aria-disabled, not disabled: a disabled button drops the focus too.
    for (const button of buttons) button.setAttribute("aria-disabled", String(busy));
    // Two statuses, never hidden inside the notice: a screen reader announces
    // words that change in a status it already knows. The warning stays while
    // the outcome of a click changes, because the buttons are described by it.
    for (const [line, words] of [[note, noteText()], [result, outcome]]) {
      if (line.textContent !== words) line.textContent = words;
    }
  }

  async function choose(offer) {
    if (busy) return;
    busy = true;
    outcome = "Opening \u201c" + offer.name + "\u201d\u2026";
    draw();
    const current = episode;
    try {
      await select(offer.id);
    } catch (error) {
      if (current !== episode) return;
      busy = false;
      outcome = error?.message === "switching" ? "TeamUp is already opening a connection."
        : "TeamUp could not switch connections. Open Settings to choose a connection.";
      draw();
    }
  }

  async function ask() {
    const current = ++request;
    retryAt = Infinity;
    // What an earlier click led to is old news now, unless it is still under way.
    if (!busy) outcome = "";
    draw();
    let saved;
    try {
      saved = await alternatives();
    } catch {
      // Nothing is known about the connections: what is on screen stays.
      if (current === request) retryAt = now() + RETRY_MS;
      return;
    }
    if (current !== request) return;
    offers = (Array.isArray(saved) ? saved : []).filter(entry =>
      entry && entry.transport === "ssh" && text(entry.id) && text(entry.name));
    draw();
  }

  return {
    get visible() { return Boolean(shown); },
    refreshOffers() { if (shown && https && alternatives && select) void ask(); },
    update(answer) {
      const next = problemText(answer);
      const where = next ? answer.destination.origin : "";
      const appeared = Boolean(next) && where !== origin;
      origin = where;
      notice.hidden = !next;
      // Setting the same words again would make a screen reader repeat them.
      if (next !== shown) message.textContent = next;
      shown = next;
      if (!shown || appeared) {
        episode++;
        request++;
        retryAt = Infinity;
        offers = [];
        outcome = "";
        busy = false;
      }
      if (!shown) {
        drawn = "";
        buttons = [];
        actions.replaceChildren();
        note.textContent = result.textContent = "";
        return;
      }
      profile = text(answer.profile_name) ? "\u201c" + answer.profile_name + "\u201d" : "this connection";
      draw();
      // Never per poll, and only for HTTPS.
      https = answer.destination.transport === "https";
      if (appeared || now() >= retryAt) this.refreshOffers();
    },
  };
}

// `read` resolves the body of GET /api/destination. It rejects with an error
// whose `status` is the HTTP status when the host answered without one, and
// with any other error when nothing answered.
export function destinationPanel({read, group, button, panel, status, create, observe, root, problem}) {
  let answer = null;
  let last = null;
  let open = false;
  let pinned = false;
  let hovering = false;
  let focused = false;
  let dismissed = false;
  let request = 0;
  const notice = problem ? problemNotice({...problem, create}) : null;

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
    notice?.update(answer);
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
  return {
    refresh, isOpen: () => open,
    // After a sign-in answer or a Workspace poll (#572): the failure class can
    // change without the Live text changing. A host without the route is not asked again.
    recheck: () => answer === null ? Promise.resolve() : refresh(),
    // The saved connections may have changed (#572).
    refreshOffers: () => notice?.refreshOffers(),
    get problemShown() { return Boolean(notice?.visible); },
  };
}
