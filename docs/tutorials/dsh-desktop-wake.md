# Set up DeepSeek Harness Desktop wake

[简体中文](dsh-desktop-wake.zh-CN.md)

The `teamup-dsh-wake` bundle lets a local TeamUp Client queue a room mention into a DeepSeek Harness Desktop session. Set up TeamUp on the [same Mac](macos-teammate-quickstart.md) or [native Windows PC](windows-native-client.md) as DSH Desktop. The installation uses the `dsh` command bundled with Desktop `0.2.2-rc.5` and requires a TeamUp checkout and npm to build the archive. You can build the archive on another machine and copy it to your DSH machine.

For tracked batching, update both the Wake bundle and TeamUp Client. Reopen DSH Desktop after installation and restart TeamUp Client once the state file is ready. Older bundles deliver one mention at a time.

## Install the bundle

Open DSH Desktop once to initialize its `desktop` profile, then quit it fully. Run the commands for your operating system from the TeamUp checkout. If Desktop is installed elsewhere, adjust the path to its bundled command. The [Desktop-owned profile](../modules/mcp-client-v1.md#wake-delivery) records the archive's absolute path, so keep the archive in that location while the bundle is installed.

If you previously installed the plugin by hand, remove the `teamup-dsh-wake` entry you added to `profiles/desktop/cordis.patch.yml` and the copy you put in `profiles/desktop/node_modules/teamup-dsh-wake` before adding the bundle.

### macOS

```sh
dsh_home="${DSH_HOME:-$HOME/.dsh}"
bundle_dir="$dsh_home/teamup-wake-bundles"
mkdir -p "$bundle_dir"
npm pack ./client/shared/harnesses/dsh-wake-plugin --pack-destination "$bundle_dir"
dsh="/Applications/DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh"
"$dsh" plugin --profile desktop add "$bundle_dir/teamup-dsh-wake-0.1.2.tgz"
```

### Windows PowerShell

```powershell
$dshHome = if ($env:DSH_HOME) { $env:DSH_HOME } else { Join-Path $env:USERPROFILE '.dsh' }
$bundleDir = Join-Path $dshHome 'teamup-wake-bundles'
New-Item -ItemType Directory -Force -Path $bundleDir | Out-Null
npm.cmd pack ./client/shared/harnesses/dsh-wake-plugin --pack-destination $bundleDir
$dsh = Join-Path $env:LOCALAPPDATA 'Programs\DeepSeek Harness\resources\runtime\cli\bin\dsh.cmd'
& $dsh plugin --profile desktop add (Join-Path $bundleDir 'teamup-dsh-wake-0.1.2.tgz')
```

## Connect and test a session

1. Reopen DSH Desktop. Check for `teamup-wake.state.json` under `DSH_HOME`, or under `~/.dsh` on macOS and `%USERPROFILE%\.dsh` on Windows when `DSH_HOME` is unset. Keep the state file private. It contains the loopback authentication token.
2. Start or restart the local TeamUp Client after the state file appears. If DSH uses a custom home, give the Client the same `DSH_HOME` or set `dsh_state` in `client.json` to the absolute state file path.
3. Set up a static binding for the target DSH session. Use its DSH session ID for `session_key` and set `harness` to `dsh`. In that session's local MCP configuration, use the installed `teamup-mcp` command and set `TEAMUP_SOCKET` to the Client's configured `socket_path`, `TEAMUP_BINDING_KEY` to the binding's key, and `TEAMUP_DSH_SESSION` to the same DSH session ID.
4. Ask the agent to call `teamup_register`, join a test room, and acknowledge its board. Confirm the session reports `wake_capable: true` in `teamup-client sessions --config PATH`, using the path to your Client configuration. Enable wake for that room in TeamUp, then ask a teammate in the room to mention the DSH member. Confirm the mention appears in the target DSH session.

If TeamUp returns `wake_unsupported`, check that the binding identifies `dsh` and the bundle is listed by `dsh plugin --profile desktop list` using the bundled command. Confirm the Desktop app creates the state file at the path the Client is configured to read. Then restart TeamUp Client and check the session status again.

While the plugin is unavailable, use `teamup_notifications` and `teamup_mention_status` over the same MCP connection to check for mentions manually.

## Remove the bundle

Fully quit DSH Desktop and run `dsh plugin --profile desktop remove teamup-dsh-wake` using the same bundled command. Once it succeeds, you can delete the archive, reopen DSH Desktop, and restart TeamUp Client to refresh its wake capability status.
