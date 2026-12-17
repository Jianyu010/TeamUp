const { execFile } = require("node:child_process");
const { homedir } = require("node:os");
const { posix: { join, resolve } } = require("node:path");
const { promisify } = require("node:util");

const execute = promisify(execFile);
const options = { timeout: 35000, maxBuffer: 4096, windowsHide: true };

function distributionArguments(value) {
  if (value === undefined || value === "") return [];
  if (typeof value !== "string" || value.startsWith("-") || /[\0\r\n]/.test(value)) {
    throw new Error("TEAMUP_DESKTOP_WSL_DISTRO must name an installed WSL distribution.");
  }
  return ["--distribution", value];
}

async function runtimePath(file, environment = process.env, run = execute, platform = process.platform) {
  if (platform !== "win32") return file;
  const distribution = distributionArguments(environment.TEAMUP_DESKTOP_WSL_DISTRO);
  const { stdout } = await run("wsl.exe", [...distribution, "--exec", "wslpath", "-u", file], options);
  const translated = stdout.trim();
  if (!translated.startsWith("/") || /[\0\r\n]/.test(translated)) {
    throw new Error("WSL could not translate the TeamUp launcher path.");
  }
  return translated;
}

async function launchConsole({
  launcher,
  windowsLauncher, sshProvider, settingsCommand = false,
  platform = process.platform,
  environment = process.env,
  home = homedir(),
  run = execute,
}) {
  if (platform === "win32") {
    const distribution = distributionArguments(environment.TEAMUP_DESKTOP_WSL_DISTRO);
    const translate = file => runtimePath(file, environment, run, platform);
    const nativeLauncher = await translate(launcher);
    const bridge = await translate(windowsLauncher);
    const args = [
      ...distribution, "--exec", "python3", "-I", bridge,
      "--launcher", nativeLauncher,
      "--runtime", environment.TEAMUP_DESKTOP_RUNTIME || "~/.local/share/teamup/clients/current/.venv/bin",
      "--config", environment.TEAMUP_DESKTOP_CONFIG || "~/.config/teamup/client.json",
      "--state-dir", environment.TEAMUP_DESKTOP_STATE_DIR || "~/.local/state/teamup/launcher",
      ...(sshProvider ? ["--ssh-provider", await translate(sshProvider)] : []),
    ];
    if (settingsCommand) return ["wsl.exe", ...args, "--settings"];
    return run("wsl.exe", args, options);
  }
  const runtime = resolve(environment.TEAMUP_DESKTOP_RUNTIME ||
    join(home, ".local/share/teamup/clients/current/.venv/bin"));
  const profile = resolve(environment.TEAMUP_DESKTOP_CONFIG || join(home, ".config/teamup/client.json"));
  const state = resolve(environment.TEAMUP_DESKTOP_STATE_DIR || join(home, "Library/Application Support/TeamUp Launcher"));
  if (settingsCommand) return [join(runtime,"python"), "-IB", "-m", "teamup_client.settings", sshProvider];
  return run(join(runtime, "python"), [
    "-I", launcher, "--config", profile, "--client", join(runtime, "teamup-client"),
    "--state-dir", state,
    ...(sshProvider ? ["--ssh-provider", sshProvider] : []),
  ], options);
}

module.exports = { distributionArguments, launchConsole, runtimePath };
