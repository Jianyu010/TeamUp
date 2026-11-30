const updatePath = "/api/desktop-updates";
const checkInterval = 15 * 60 * 1000;

export function desktopUpdateControls(get, send) {
  const trigger = get("desktop-updates");
  const dialog = get("update-dialog");
  const channel = get("update-channel");
  const summary = get("update-summary");
  const download = get("update-download");
  const notes = get("update-notes");
  const status = get("update-status");
  let snapshot;
  let pending = false;

  function render() {
    const update = snapshot?.update;
    trigger.hidden = !snapshot;
    trigger.textContent = update ? "NEW" : "Updates";
    trigger.dataset.available = String(Boolean(update));
    trigger.setAttribute("aria-label", update ? "NEW TeamUp update available" : "TeamUp updates");
    if (snapshot) channel.value = snapshot.channel;
    channel.disabled = pending;
    download.hidden = notes.hidden = !update;
    download.disabled = notes.disabled = pending;
    summary.textContent = update ? "TeamUp " + update.version + " is available. Download it to install manually."
      : snapshot?.state === "ready" ? "TeamUp is up to date."
      : "TeamUp could not check for updates.";
  }

  async function exchange(path, body, failure, apply) {
    if (pending) return;
    pending = true;
    render();
    status.textContent = "";
    try {
      const response = await send(updatePath + path, body === undefined ? {
        cache: "no-store",
      } : {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify(body),
      });
      if (!response.ok) throw new Error("Update request failed");
      apply(await response.json());
    } catch {
      status.textContent = failure;
    } finally {
      pending = false;
      render();
    }
  }

  function refresh() {
    return exchange("", undefined, "TeamUp could not check for updates.", (result) => { snapshot = result; });
  }

  function open(path, failure) {
    const version = snapshot?.update?.version;
    if (!version) return;
    return exchange(path, {version}, failure, () => {});
  }

  trigger.addEventListener("click", () => {
    status.textContent = "";
    dialog.showModal();
  });
  dialog.addEventListener("keydown", (event) => {
    if (event.key === "Escape") event.stopPropagation();
  });
  channel.addEventListener("change", () => exchange(
    "/channel", {channel: channel.value}, "TeamUp could not save the update channel.",
    (result) => { snapshot = result; },
  ));
  download.addEventListener("click", () => open("/download", "TeamUp could not open the update download."));
  notes.addEventListener("click", () => open("/notes", "TeamUp could not open the release notes."));

  return refresh;
}

export function startDesktopUpdates() {
  const refresh = desktopUpdateControls((id) => document.getElementById(id), fetch);
  void refresh();
  window.setInterval(refresh, checkInterval);
}
