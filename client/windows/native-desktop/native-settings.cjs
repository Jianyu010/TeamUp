const { dirname, join, isAbsolute } = require("node:path");
const { createConsoleHandler } = require("./console-protocol.cjs");

function helperCommand(python, executable) {
  const path = python || (isAbsolute(executable) && join(dirname(executable), "python.exe"));
  if (!path || !isAbsolute(path) || (process.platform === "win32" && !/^[a-z]:[\\/]/i.test(path))) {
    throw new Error("Select an absolute native Client runtime");
  }
  return [path, "-IB", "-X", "utf8", "-m", "teamup_client.settings", "-"];
}

function helperEnvironment(source) {
  // Preserve OS paths for native CLI profiles without inheriting Python or agent overrides.
  const allowed = new Set([
    "SYSTEMROOT", "WINDIR", "PATH", "PATHEXT", "TEMP", "TMP", "USERPROFILE",
    "LOCALAPPDATA", "APPDATA", "PROGRAMDATA", "PROGRAMFILES", "HOMEDRIVE", "HOMEPATH",
  ]);
  return Object.fromEntries(Object.entries(source).filter(([key]) => allowed.has(key.toUpperCase())));
}

async function nativeSettings({ manager, directory, storage, python, executable, restart }) {
  const settings = await manager.createSettings({
    base: "unified",
    namespace: "windows-native-v1",
    directory,
    storage,
    actions: {},
    restart,
    // The native Workspace owns discovery of configured servers, and chat
    // connections are no longer supported: no connection types are offered
    // here, and the dialog says so instead of asking for a runtime.
    noConnectionTypes: true,
    async invoke(input) {
      if (input.op === "describe") return { providers: [] };
      return manager.runHelper(
        helperCommand(python, executable), input, helperEnvironment(process.env),
      );
    },
  });
  if (settings.current.id !== "default") {
    throw new Error("Unsupported native selection");
  }
  return settings;
}

function connectionHandler(assets, settings, workspaces) {
  // Settings cannot select anything but the unified Workspace here: saved
  // chat records are unsupported and fall back to the original profile. The
  // Workspace handles every Console route, so no endpoint is ever requested.
  return createConsoleHandler(assets,
    () => { throw new Error("The unified Workspace serves every Console route."); },
    () => {},
    (request, target) => workspaces.handle(request, target),
    settings);
}

module.exports = { helperEnvironment, helperCommand, nativeSettings, connectionHandler };
