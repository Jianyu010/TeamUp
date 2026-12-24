const { app, BrowserWindow, dialog, Menu, protocol, safeStorage, session } = require("electron");
const { join, resolve } = require("node:path");
const { mkdirSync } = require("node:fs");
const { CONSOLE_URL } = require("./console-protocol.cjs");
const { nativeSettings, connectionHandler } = require("./native-settings.cjs");
const { ProfileCatalog } = require("./profile-catalog.cjs");
const { NativeClients } = require("./native-client.cjs");
const { Workspaces } = require("./workspaces.cjs");

const localData = process.env.LOCALAPPDATA || join(app.getPath("home"), "AppData", "Local");
const root = process.env.TEAMUP_DESKTOP_PROFILES || join(localData, "TeamUp");
const executable = process.env.TEAMUP_DESKTOP_CLIENT || "teamup-client.exe";
const assets = app.isPackaged ? join(__dirname, "console") : join(__dirname, "../../shared/src/teamup_client/console");
const catalog = new ProfileCatalog(root);
const clients = new NativeClients(executable);
const workspaces = new Workspaces(async () => {
  const profiles = await catalog.discover();
  clients.retain(profiles);
  return profiles;
}, (profile, request, target, expectedMember, attachment) => clients.call(profile, request, target, expectedMember, attachment));

let userData;
let window;
let opening;

async function openConsole() {
  const manager = require(app.isPackaged ? "./settings.cjs" : "../../shared/desktop/settings.cjs");
  const settings = await nativeSettings({
    manager, directory: userData, storage: safeStorage,
    executable, python: process.env.TEAMUP_DESKTOP_PYTHON,
    restart: () => { app.relaunch(); app.quit(); },
  });
  const consoleSession = session.fromPartition("teamup-native-unified");
  consoleSession.setPermissionCheckHandler(() => false);
  consoleSession.setPermissionRequestHandler((_contents, _permission, callback) => callback(false));
  if (await consoleSession.protocol.isProtocolHandled("teamup")) consoleSession.protocol.unhandle("teamup");
  consoleSession.protocol.handle("teamup",
    connectionHandler(assets, settings, workspaces));
  const win = new BrowserWindow({ title: "TeamUp", width: 1280, height: 860, minWidth: 720, minHeight: 520,
    show: false, icon: join(assets, "jet-pair.png"),
    webPreferences: { session: consoleSession, sandbox: true, contextIsolation: true, nodeIntegration: false } });
  window = win;
  win.once("closed", () => { window = null; });
  win.webContents.on("will-navigate", event => event.preventDefault());
  win.webContents.setWindowOpenHandler(() => ({ action: "deny" }));
  win.once("ready-to-show", () => win.show());
  await win.loadURL(CONSOLE_URL);
}

function showConsole() {
  if (window) {
    if (window.isMinimized()) window.restore();
    window.show(); window.focus();
  } else if (!opening) {
    opening = openConsole().catch(() => {
      dialog.showErrorBox("TeamUp", "Could not open the local Console. Check the native Client installation.");
      app.quit();
    }).finally(() => { opening = null; });
  }
}

// Start-up is one function so that a refused launch runs nothing after the refusal.
function start() {
  app.setName("TeamUp");
  // The --user-data-dir switch isolates a run from the user's own desktop state, so a
  // switch without a usable value is refused and never falls back to the real profile.
  const requested = app.commandLine.getSwitchValue("user-data-dir");
  const refuse = message => { dialog.showErrorBox("TeamUp", message); app.exit(2); };
  if (app.commandLine.hasSwitch("user-data-dir") && (!requested || requested !== requested.trim())) {
    return refuse("--user-data-dir needs a value without surrounding spaces. Use --user-data-dir=PATH.");
  }
  let directory;
  try {
    // Resolving a relative path reads the working directory, which can fail too.
    directory = requested ? resolve(requested) : join(app.getPath("appData"), "TeamUpNativeDesktop");
    mkdirSync(directory, { recursive: true });
    app.setPath("userData", directory);
    userData = directory;
  } catch (error) {
    if (!requested) throw error;
    return refuse(`--user-data-dir=PATH needs a directory that can be created and used. ${directory || requested} failed (${error.code || String(error.message).split("\n")[0]}).`);
  }
  protocol.registerSchemesAsPrivileged([{
    scheme: "teamup", privileges: { standard: true, secure: true, supportFetchAPI: true, corsEnabled: true },
  }]);
  if (!app.requestSingleInstanceLock()) app.quit();
  else {
    app.on("second-instance", showConsole);
    app.on("window-all-closed", () => app.quit());
    app.whenReady().then(() => {
      app.setAppUserModelId("org.teamup.native.desktop");
      Menu.setApplicationMenu(Menu.buildFromTemplate([
        { label: "File", submenu: [{ role: "quit" }] },
        { label: "Edit", submenu: [{ role: "copy" }, { role: "paste" }, { role: "selectAll" }] },
        { label: "View", submenu: [{ role: "reload" }, { role: "resetZoom" }, { role: "zoomIn" }, { role: "zoomOut" }] },
        { label: "Window", submenu: [{ role: "minimize" }, { role: "close" }] },
      ]));
      showConsole();
    });
  }
}

start();
