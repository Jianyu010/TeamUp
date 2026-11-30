"use strict";

function createServerUpdatesView({api, basePath, element, sessionExpired}) {
  const path = basePath + "/server-updates";
  const pollInterval = 3000;
  const requestTimeout = 14000;
  const activeStates = new Set(["queued", "staging", "planned", "restarting"]);
  const get = (id) => document.getElementById("serverUpdate" + id);
  const els = {
    version: get("Version"), new: get("New"), releases: get("Releases"),
    actions: get("Actions"), target: get("Target"), review: get("Review"),
    confirmation: get("Confirmation"), impact: get("Impact"), confirm: get("Confirm"),
    cancel: get("Cancel"), status: get("Status"), retry: get("Retry"),
  };

  let active = false;
  let generation = 0;
  let busy = false;
  let timer = null;
  let controller = null;
  let readFailed = false;
  let overview = null;
  let selection = null;
  let attempt = null;
  let watchedJobId = null;
  let retryReady = false;

  function jobText(job) {
    switch (job.state) {
      case "queued": return `Update to ${job.version} queued.`;
      case "staging": return `Verifying and preparing ${job.version}.`;
      case "planned": return `Maintenance announced for update to ${job.version}.`;
      case "restarting": return `Server restarting for update to ${job.version}.`;
      case "completed": return `Server updated to ${job.observed_version || job.version}.`;
      case "failed": return `Update to ${job.version} failed.`;
      case "rolled_back":
        return `Update to ${job.version} failed. Server restored to ${job.observed_version || job.previous_version}.`;
      case "rollback_failed": return `Update to ${job.version} failed. Rollback failed.`;
      default: return "Update status is unavailable.";
    }
  }

  function setEnabled() {
    const blocked = busy || readFailed || Boolean(watchedJobId) || overview?.availability !== "available";
    els.target.disabled = blocked || Boolean(selection);
    els.review.disabled = blocked || Boolean(selection) || !els.target.value;
    els.confirm.disabled = blocked || !selection;
    els.retry.hidden = !retryReady;
    els.retry.disabled = busy;
  }

  function dismissReview() {
    selection = null;
    els.confirmation.hidden = true;
    els.impact.textContent = "";
    setEnabled();
  }

  function showOverview(payload, message) {
    const releases = payload.releases;
    const targetId = selection?.release_id ?? els.target.value;
    const expectedVersion = selection?.expected_version ?? overview?.running_version;
    const target = payload.can_deploy && payload.availability === "available" &&
      !watchedJobId && payload.running_version === expectedVersion
      ? releases.find((release) => release.release_id === targetId &&
          (!selection || release.version === selection.version))
      : null;
    const reviewInvalidated = selection && !target;
    const choices = releases.map((release) => element("li", "", `${release.version} (${release.channel})`));
    const placeholder = element("option", "", "Choose a release");
    placeholder.value = "";
    const options = releases.map((release) => {
      const option = element("option", "", `${release.version} (${release.channel})`);
      option.value = release.release_id;
      return option;
    });
    overview = payload;
    readFailed = false;
    els.version.textContent = payload.running_version || "Unknown";
    els.new.hidden = releases.length === 0;
    els.releases.replaceChildren(...choices);
    els.actions.hidden = !payload.can_deploy || releases.length === 0;
    els.target.replaceChildren(placeholder, ...options);
    els.target.value = target?.release_id ?? "";
    if (reviewInvalidated) dismissReview();
    else setEnabled();
    const releaseStatus = payload.availability === "available"
      ? (releases.length ? "" : "No newer eligible Server release.")
      : "Server updates are unavailable.";
    els.status.textContent = message || (payload.job ? jobText(payload.job) : "") ||
      (reviewInvalidated ? "The reviewed update is no longer available." : releaseStatus);
  }

  function clearTimer() {
    clearTimeout(timer);
    timer = null;
  }

  function poll() {
    clearTimer();
    timer = setTimeout(refresh, pollInterval);
  }

  function showCheckFailure(message = "Could not check update status. Waiting to retry…") {
    readFailed = true;
    retryReady = false;
    setEnabled();
    if (watchedJobId) {
      els.status.textContent = message;
      poll();
    } else {
      els.status.textContent = "Could not check Server updates. Try Refresh.";
    }
  }

  async function request(url, options, update) {
    const current = generation;
    const pending = new AbortController();
    controller = pending;
    const deadline = setTimeout(() => pending.abort(), requestTimeout);
    busy = true;
    let result;
    try {
      setEnabled();
      result = await api(url, {...options, controller: pending});
    } catch {
      result = {status: 0, payload: null};
    } finally {
      clearTimeout(deadline);
      if (controller === pending) {
        controller = null;
        busy = false;
      }
    }
    if (current !== generation) return;
    try {
      setEnabled();
      if (result.status === 401) sessionExpired();
      else await update(result);
    } catch {
      if (current === generation && controller === null) showCheckFailure();
    }
  }

  async function refresh(message = "") {
    if (!active || busy) return;
    clearTimer();
    const url = watchedJobId ? path + "?job_id=" + watchedJobId : path;
    await request(url, {}, async ({status, payload}) => {
      if (status === 403 && watchedJobId) {
        watchedJobId = null;
        attempt = null;
        close();
        await open();
        return;
      }
      if (status !== 200 || !payload) {
        if (status === 403) close();
        showCheckFailure("Could not reach the Server. Waiting to reconnect…");
        return;
      }
      if (payload.job) {
        watchedJobId = activeStates.has(payload.job.state) ? payload.job.job_id : null;
        attempt = null;
      }
      retryReady = Boolean(attempt && payload.can_deploy && payload.availability === "available");
      showOverview(payload, message || (
        watchedJobId && !payload.job ? (
          attempt ? `Waiting to confirm update to ${attempt.version}…` : "Waiting for Server update status…"
        ) : ""
      ));
      if (watchedJobId) poll();
    });
  }

  function open() {
    active = true;
    return refresh();
  }

  function close({keepReceipt = false} = {}) {
    active = false;
    generation += 1;
    controller?.abort();
    controller = null;
    clearTimer();
    busy = false;
    readFailed = false;
    overview = null;
    retryReady = false;
    if (!keepReceipt) {
      attempt = null;
      watchedJobId = null;
    }
    els.version.textContent = "";
    els.new.hidden = true;
    els.releases.replaceChildren();
    els.actions.hidden = true;
    els.target.replaceChildren();
    els.status.textContent = "";
    dismissReview();
  }

  els.target.addEventListener("change", setEnabled);
  els.review.addEventListener("click", () => {
    if (!active || busy || readFailed || watchedJobId || !overview?.can_deploy || selection) return;
    const release = overview.releases.find((item) => item.release_id === els.target.value);
    if (!release) return;
    selection = {
      version: release.version, release_id: release.release_id,
      expected_version: overview.running_version,
    };
    els.impact.textContent =
      `Update Server from ${selection.expected_version} to ${selection.version}? ` +
      "The deployment prepares a recovery snapshot and posts a maintenance notice before restart. " +
      "Clients will briefly disconnect. A failed health check triggers rollback.";
    els.confirmation.hidden = false;
    setEnabled();
    els.confirm.focus();
  });

  els.cancel.addEventListener("click", () => {
    dismissReview();
    els.review.focus();
  });

  async function submit({retry = false} = {}) {
    clearTimer();
    retryReady = false;
    watchedJobId = attempt.job_id;
    dismissReview();
    els.status.textContent = "Submitting update…";
    await request(path, {method: "POST", body: attempt}, async ({status, payload}) => {
      if (status === 202 && payload?.job) {
        attempt = null;
        els.status.textContent = jobText(payload.job);
      } else if (!retry && status >= 400 && status < 500) {
        watchedJobId = null;
        attempt = null;
        const text = status === 409 ? "The release or Server state changed. Review the available releases."
          : "The Server declined the update request.";
        await refresh(text);
        return;
      } else {
        // A rejected retry cannot settle the receipt from the original request.
        els.status.textContent = "Waiting to recover the update status…";
      }
      poll();
    });
  }

  els.confirm.addEventListener("click", () => {
    if (!active || busy || readFailed || watchedJobId || !selection || !overview?.can_deploy) return;
    attempt = {...selection, job_id: crypto.randomUUID()};
    return submit();
  });

  els.retry.addEventListener("click", () => {
    if (!active || busy || !retryReady || !attempt) return;
    return submit({retry: true});
  });

  return {open, close, refresh};
}
