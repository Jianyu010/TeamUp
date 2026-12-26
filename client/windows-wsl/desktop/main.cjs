const { app, BrowserWindow, dialog, protocol, safeStorage, session } = require("electron");
const { join } = require("node:path");
const { performance } = require("node:perf_hooks");
const { CONSOLE_URL, createConsoleHandler, parseLaunch } = require("./console-protocol.cjs");
const { launchConsole, runtimePath } = require("./launcher-command.cjs");

const assetDirectory = app.isPackaged
  ? join(__dirname, "console")
  : join(__dirname, "../../shared/src/teamup_client/console");
const launcher = join(app.isPackaged ? process.resourcesPath : __dirname, "launch.py");
const windowsLauncher = join(app.isPackaged ? process.resourcesPath : __dirname, "launch-wsl.py");

protocol.registerSchemesAsPrivileged([{
  scheme: "teamup",
  privileges: { standard: true, secure: true, supportFetchAPI: true, corsEnabled: true },
}]);

const {createSettings, runHelper} = require(app.isPackaged ? "./settings.cjs" : "../../shared/desktop/settings.cjs");
const {createStartupNotice, startupReason} = require(app.isPackaged ? "./startup.cjs" : "../../shared/desktop/startup.cjs");
const startupNotice = createStartupNotice();
const sshProvider = app.isPackaged ? join(process.resourcesPath, "ssh.py") : join(__dirname, "../../shared/desktop/ssh.py");
const base = process.env.TEAMUP_DESKTOP_CONFIG || "~/.config/teamup/client.json";
let settings;
let endpointPromise;
// A profile can be created outside this window while the setup screen is shown
// (#831), so a setup answer, like a failed launch, only serves the requests that
// belong to the same attempt.
const attemptReuse = 1000;
// The renderer waits 6.5 seconds. The answer of a launch this slow may have come
// too late for it, and is kept beyond the renderer's 5 second poll.
const slowLaunch = 6000;
const lateAnswerReuse = 10000;
let answerExpires = Infinity;
let failedLaunch;
let mainWindow;
let opening;
let consoleSession;

async function prepareConsole() {
  let stdout;
  try {
    ({ stdout } = await launchConsole({ launcher, windowsLauncher, sshProvider, environment: {...process.env, TEAMUP_DESKTOP_CONFIG: settings.config} }));
  } catch (error) {
    const detail = error.code === 1
      ? error.stderr?.trim()
      : process.platform === "win32"
        ? "Check WSL2, Python 3 and the installed TeamUp Client profile. See the Windows setup instructions."
        : "Check the installed TeamUp Client runtime and try opening TeamUp again.";
    throw Object.assign(new Error(detail || "TeamUp could not start the local Client console."),
      {reason: startupReason(error, {localRuntime: process.platform !== "win32"})});
  }
  return parseLaunch(stdout);
}

function resetEndpoint(stale) {
  if (endpointPromise === stale && stale !== failedLaunch) endpointPromise = null;
}

function getEndpoint() {
  if (!endpointPromise || performance.now() >= answerExpires) {
    const started = performance.now();
    const pending = prepareConsole();
    endpointPromise = pending;
    answerExpires = Infinity;
    pending.then(endpoint => {
      if (endpointPromise !== pending) return;
      startupNotice.show();
      if (!endpoint.setupStatus) return;
      const now = performance.now();
      answerExpires = now + (now - started < slowLaunch ? attemptReuse : lateAnswerReuse);
    }, error => {
      if (endpointPromise !== pending) return;
      startupNotice.show(error.reason);
      failedLaunch = pending;
      answerExpires = performance.now() + attemptReuse;
    });
  }
  return endpointPromise;
}

async function openConsole() {
  void getEndpoint().catch(() => null);
  const consoleWindow = new BrowserWindow({
    title: "TeamUp",
    icon: join(assetDirectory, "jet-pair.png"),
    width: 1200,
    height: 800,
    minWidth: 720,
    minHeight: 520,
    show: false,
    webPreferences: {
      session: consoleSession,
      sandbox: true,
      contextIsolation: true,
      nodeIntegration: false,
    },
  });
  mainWindow = consoleWindow;
  startupNotice.attach(consoleWindow.webContents);
  consoleWindow.once("closed", () => {
    mainWindow = null;
    endpointPromise = null;
  });
  consoleWindow.webContents.on("will-navigate", (event) => event.preventDefault());
  consoleWindow.webContents.setWindowOpenHandler(() => ({ action: "deny" }));
  consoleWindow.once("ready-to-show", () => consoleWindow.show());
  await consoleWindow.loadURL(CONSOLE_URL);
}

function showConsole() {
  if (mainWindow) {
    if (mainWindow.isMinimized()) mainWindow.restore();
    mainWindow.show();
    mainWindow.focus();
  } else if (!opening) {
    opening = openConsole().catch((error) => {
      dialog.showErrorBox("Could not open TeamUp", error.message);
      app.quit();
    }).finally(() => { opening = null; });
  }
}

if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  app.on("window-all-closed", () => {
    if (process.platform !== "darwin") app.quit();
  });
  app.whenReady().then(async () => {
    const actions = {
      browse: async () => {
        if (!mainWindow || mainWindow.isDestroyed()) return {path: ""};
        const chosen = await dialog.showOpenDialog(mainWindow, {properties: ["openFile"]});
        if (chosen.canceled || !chosen.filePaths[0]) return {path: ""};
        return {path: await runtimePath(chosen.filePaths[0])};
      },
    };
    settings = await createSettings({
      base, directory: app.getPath("userData"), storage: safeStorage, actions,
      namespace: process.env.TEAMUP_DESKTOP_WSL_DISTRO || "default",
      invoke: async input => runHelper(await launchConsole({
        launcher, windowsLauncher, sshProvider, settingsCommand: true,
      }), input),
      restart: () => { app.relaunch(); app.quit(); },
      // The selected profile exists now, published by first run or found
      // there: ask the launcher again.
      reopen: () => { endpointPromise = null; },
    });

    if (process.platform === "win32") app.setAppUserModelId("org.teamup.desktop");
    consoleSession = session.fromPartition("teamup-console");
    consoleSession.setPermissionCheckHandler(() => false);
    consoleSession.setPermissionRequestHandler((_contents, _permission, callback) => callback(false));
    consoleSession.protocol.handle("teamup", createConsoleHandler(assetDirectory, getEndpoint, resetEndpoint, settings));
    app.on("activate", showConsole);
    app.on("second-instance", showConsole);
    showConsole();
  }).catch(() => {
    dialog.showErrorBox("Could not start TeamUp",
      "Check access to the desktop settings directory and the saved connection catalog. Your profiles have not been replaced.");
    app.quit();
  });
}
