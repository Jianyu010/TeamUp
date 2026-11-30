const outcomes = {
  completed: ["Server maintenance completed", "The Server is back online."],
  rolled_back: ["Server update rolled back", "The previous Server release is back online."],
  failed: ["Server update failed", "Server recovery was not confirmed."],
};
const plannedTitle = "Planned Server maintenance";
const timeFormat = new Intl.DateTimeFormat(undefined, {dateStyle: "medium", timeStyle: "short"});

function validNotice(notice) {
  return notice && typeof notice.id === "string" && typeof notice.message === "string"
    && [notice.starts_at, notice.ends_at, notice.expires_at].every((time) =>
      typeof time === "string" && Number.isFinite(Date.parse(time)))
    && Date.parse(notice.starts_at) <= Date.parse(notice.ends_at)
    && (notice.outcome === null || Object.hasOwn(outcomes, notice.outcome));
}

export function maintenanceNoticeState() {
  let notice = null;
  const dismissed = new Set();

  function current(now) {
    if (notice && Date.parse(notice.expires_at) <= now) notice = null;
    return notice ? {...notice, popup: notice.outcome === null && !dismissed.has(notice.id)} : null;
  }

  return {
    current,
    observe(response, now) {
      if (response.state === "ready" && (response.notice === null || validNotice(response.notice))) {
        notice = response.notice;
      } else if (["unauthorized", "sign_in_required"].includes(response.state) ||
          (response.state === "unsupported" && response.reason !== "server_route_missing")) {
        notice = null;
      }
      return current(now);
    },
    dismiss() {
      if (notice) dismissed.add(notice.id);
    },
    reset() {
      notice = null;
      dismissed.clear();
    },
  };
}

export function maintenanceNoticePanel({read, interval, banner, dialog, dismiss}) {
  const state = maintenanceNoticeState();
  const bannerTitle = banner.querySelector("strong");
  const bannerDetails = banner.querySelector("span");
  const dialogDetails = dialog.querySelector("p");
  let active = false;
  let scope = 0;
  let pollTimer;
  let expiryTimer;

  function render(view) {
    clearTimeout(expiryTimer);
    banner.hidden = view === null;
    if (view === null) {
      if (dialog.open) dialog.close();
      return;
    }
    const [title, details] = view.outcome === null
      ? [plannedTitle,
        "Expected " + timeFormat.formatRange(new Date(view.starts_at), new Date(view.ends_at))
          + ". " + view.message]
      : outcomes[view.outcome];
    if (bannerTitle.textContent !== title) bannerTitle.textContent = title;
    if (bannerDetails.textContent !== details) bannerDetails.textContent = details;
    if (view.popup) {
      if (dialogDetails.textContent !== details) dialogDetails.textContent = details;
      if (!dialog.open) dialog.showModal();
    } else if (dialog.open) {
      dialog.close();
    }
    expiryTimer = setTimeout(
      () => render(state.current(Date.now())),
      Math.min(2_147_483_647, Math.max(0, Date.parse(view.expires_at) - Date.now())),
    );
  }

  async function poll(requestScope) {
    let response;
    try {
      response = await read();
    } catch (error) {
      const state = error.message === "access" ? "unauthorized" : error.message;
      response = {state};
    }
    if (requestScope !== scope) return;
    render(state.observe(response, Date.now()));
    pollTimer = setTimeout(() => poll(requestScope), interval);
  }

  function dismissNotice() {
    state.dismiss();
    render(state.current(Date.now()));
  }

  dismiss.addEventListener("click", dismissNotice);
  dialog.addEventListener("cancel", (event) => {
    event.preventDefault();
    dismissNotice();
  });

  return {
    start() {
      if (active) return;
      active = true;
      void poll(++scope);
    },
    stop() {
      active = false;
      scope++;
      clearTimeout(pollTimer);
      state.reset();
      render(null);
    },
  };
}
