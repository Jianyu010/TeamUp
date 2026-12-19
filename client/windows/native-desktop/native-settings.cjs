const { dirname, join, isAbsolute } = require("node:path");
const { createConsoleHandler, parseConsoleEndpoint } = require("./console-protocol.cjs");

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
    async invoke(input) {
      const result = await manager.runHelper(
        helperCommand(python, executable), input, helperEnvironment(process.env),
      );
      if (input.op !== "describe") return result;
      // The native Workspace already owns discovery of configured servers.
      return { providers: result.providers.filter(form => form.mode === "chat") };
    },
  });
  if (settings.current.id !== "default" && settings.current.mode !== "chat") {
    throw new Error("Unsupported native selection");
  }
  return settings;
}

function connectionHandler(assets, settings, workspaces) {
  const unified = settings.current.id === "default";
  return createConsoleHandler(assets,
    () => settings.launch().then(parseConsoleEndpoint),
    () => settings.stop(),
    unified ? (request, target) => workspaces.handle(request, target) : null,
    settings);
}

module.exports = { helperEnvironment, helperCommand, nativeSettings, connectionHandler };
