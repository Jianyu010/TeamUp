"use strict";

// Why the Client could not start, as a desktop window may show it (#858,
// docs/modules/client-console.md). The launcher reports a reason as its exit
// status. Its output can hold private details and is never read here.
const reasons = new Map([
  [81, "socket_path_too_long"],
  [82, "home_unknown"],
  [83, "runtime_missing"],
]);
const texts = {
  socket_path_too_long: "TeamUp could not start the local Client: the path of its local socket is too long for this system. " +
    "In the profile file, set socket_path to a shorter path in a private folder. " +
    "If the profile has managed_ssh, do the same for server_socket. Then try again.",
  home_unknown: "TeamUp could not start the local Client: it did not find the home directory of the user that runs it. " +
    "Give this user a home directory and try again. Or set TEAMUP_DESKTOP_RUNTIME, TEAMUP_DESKTOP_CONFIG and " +
    "TEAMUP_DESKTOP_STATE_DIR to absolute paths (on Windows, paths inside WSL) and open TeamUp again.",
  runtime_missing: "TeamUp could not start the local Client: its runtime is missing or cannot be run. " +
    "Install the TeamUp Client again (on Windows, inside WSL), then try again.",
};
// Away from the page's own scripts, like a preload script.
const isolatedWorld = 858;

// The reason of a failed `execFile`, or undefined. `localRuntime` says that the
// command was the runtime's own Python, so its absence is the runtime's.
function startupReason(error, {localRuntime = false} = {}) {
  return localRuntime && error?.code === "ENOENT" ? "runtime_missing" : reasons.get(error?.code);
}

// Runs in the page. The general message is the page's own and comes back.
function setNotice(text) {
  const notice = document.querySelector('#client-startup [role="status"]');
  if (!notice) return;
  notice.dataset.general ??= notice.textContent;
  const next = text ?? notice.dataset.general;
  if (notice.textContent !== next) notice.textContent = next;
}

// Keeps the startup message of the current window at the latest reason.
function createStartupNotice() {
  let contents;
  let text = null;
  const apply = async () => {
    try {
      await contents?.executeJavaScriptInIsolatedWorld(isolatedWorld,
        [{code: `(${setNotice})(${JSON.stringify(text)})`}]);
    } catch { /* The window is gone; the next one applies the text itself. */ }
  };
  return {
    attach(webContents) {
      contents = webContents;
      // A new or reloaded page starts with its general message.
      webContents.on("did-finish-load", () => { if (text && contents === webContents) void apply(); });
    },
    show(reason) {
      const next = texts[reason] ?? null;
      if (next === text) return;
      text = next;
      void apply();
    },
  };
}

module.exports = {createStartupNotice, startupReason};
