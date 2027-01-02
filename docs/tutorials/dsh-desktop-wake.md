# Set up DeepSeek Harness Desktop wake

[简体中文](dsh-desktop-wake.zh-CN.md)

The `teamup-dsh-wake` bundle lets a local TeamUp Client queue a room mention into a DeepSeek Harness Desktop session, and it gives every DSH chat its own TeamUp tools and its own member. Set up TeamUp on the [same Mac](macos-teammate-quickstart.md) or [native Windows PC](windows-native-client.md) as DSH Desktop.

## Connect DSH Desktop

Open DeepSeek Harness Desktop once to create the desktop profile. If you use a custom `DSH_HOME`, set it in the terminal too. Use the command your shared chat gives you, or the example for your original profile below. If you have several profiles, use the one your chats already use.

Setup looks for Desktop’s bundled `dsh` first. If you installed Desktop elsewhere, put the folder containing its bundled command first on `PATH` in the terminal you use for setup. A standalone npm copy may refuse to change the desktop profile. If that happens at step 4, setup restores the previous connection and Client profile. Check which command is on `PATH` before retrying.

**On macOS**, select the connection in TeamUp, choose **Settings → Prepare for Update** and wait for TeamUp to quit. Ordinary Quit leaves the Client running. If you started the Client separately, stop it with its original launcher.

```sh
/Applications/TeamUp.app/Contents/Resources/runtime/bin/teamup-client dsh-setup --config "$HOME/.config/teamup/client.json"
```

**On native Windows**, closing the Console leaves the Client running. Stop it in the terminal that started it with Ctrl+C or use the service that started it.

```powershell
teamup-client.exe dsh-setup --config "$env:LOCALAPPDATA\TeamUp\client.json"
```

The command reuses the installation of your DSH chats or sets up `dsh-local`. It writes a private `teamup-connection.json` in the DSH home and installs the packaged plugin. Keep that file private. A repeat run reuses the installation. If TeamUp is still running, stop it and repeat the command.

**Start TeamUp again first**, then fully quit and reopen DeepSeek Harness Desktop. The command leaves both apps under your control. Continue with [Register the first chats](#register-the-first-chats).

## Install the bundle

For a source checkout without the packaged archive, use the manual steps below. They require npm. Skip these steps if `dsh-setup` succeeded.

Open DSH Desktop once to initialize its `desktop` profile, then quit it fully. Run the commands for your operating system from the TeamUp checkout. If Desktop is installed elsewhere, adjust the path to its bundled command. The [Desktop-owned profile](../modules/mcp-client-v1.md#wake-delivery) records the archive's absolute path, so keep the archive in that location while the bundle is installed.

Install the packed file. A folder link does not install the bundle's own dependencies, and then the plugin cannot start a chat's TeamUp process.

If you previously installed the plugin by hand, remove the `teamup-dsh-wake` entry you added to `profiles/desktop/cordis.patch.yml` and the copy you put in `profiles/desktop/node_modules/teamup-dsh-wake` before adding the bundle.

### macOS

```sh
dsh_home="${DSH_HOME:-$HOME/.dsh}"
bundle_dir="$dsh_home/teamup-wake-bundles"
mkdir -p "$bundle_dir"
npm pack ./client/shared/harnesses/dsh-wake-plugin --pack-destination "$bundle_dir"
dsh="/Applications/DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh"
"$dsh" plugin --profile desktop add "$bundle_dir/teamup-dsh-wake-0.1.5.tgz"
```

### Windows PowerShell

```powershell
$dshHome = if ($env:DSH_HOME) { $env:DSH_HOME } else { Join-Path $env:USERPROFILE '.dsh' }
$bundleDir = Join-Path $dshHome 'teamup-wake-bundles'
New-Item -ItemType Directory -Force -Path $bundleDir | Out-Null
npm.cmd pack ./client/shared/harnesses/dsh-wake-plugin --pack-destination $bundleDir
$dsh = Join-Path $env:LOCALAPPDATA 'Programs\DeepSeek Harness\resources\runtime\cli\bin\dsh.cmd'
& $dsh plugin --profile desktop add (Join-Path $bundleDir 'teamup-dsh-wake-0.1.5.tgz')
```

## Give the plugin its connection

The plugin starts one TeamUp process for each open chat. It needs to know how to reach your TeamUp Client. There is no switch to turn on: as soon as the row says how to connect, every chat with a live agent gets its own process and its own member.

Add the row to `profiles/desktop/cordis.patch.yml` under `DSH_HOME` (`~/.dsh` on macOS, `%USERPROFILE%\.dsh` on Windows when `DSH_HOME` is unset), next to the entries that are already there:

```yaml
- id: teamup-dsh-wake
  name: teamup-dsh-wake
  config:
    command: /Applications/TeamUp.app/Contents/Resources/runtime/bin/teamup-mcp
    env:
      TEAMUP_SOCKET: /Users/<you>/.config/teamup/teamup.sock
      TEAMUP_BINDING_KEY: <the binding key of this TeamUp installation>
```

- `command` is optional. By default the plugin starts `teamup-mcp` from `PATH`. To choose an executable, use the path to `teamup-mcp` in your TeamUp Client installation. On Windows, point `command` directly at `teamup-mcp.exe` because a wrapper such as `cmd.exe` can exit first and leave the child process running. The plugin adds `--identity-source dsh` itself.
- If `teamup-mcp` cannot start, the chat has no TeamUp tools, the plugin's log says why, and calls that would reach a shared entry are still refused.
- The plugin starts `teamup-mcp --identity-source dsh`. A TeamUp Client whose `teamup-mcp` does not know that option refuses to start; update the Client. The chat then has no TeamUp tools, and the plugin's log says that connecting to `teamup-mcp` failed.
- `TEAMUP_SOCKET` is the `socket_path` from your Client configuration, and `TEAMUP_BINDING_KEY` is the `binding_key` of the installation in the same file, under `installs`. Both files are private. Never paste the key into a chat, an issue or a log.
- Instead of the two values you can set `TEAMUP_PROFILE` to a private JSON file with `socket_path` and `binding_key`, mode `0600`, beside the Client configuration.
- If the row still carries `perChat`, either value is ignored and the plugin says so once in its log. Remove the key.

A complete connection in the plugin row takes priority. If the row has only one of `TEAMUP_SOCKET` and `TEAMUP_BINDING_KEY` and no `TEAMUP_PROFILE`, the plugin logs which field is missing and takes both values from `teamup-connection.json`. It never combines values from the two sources.

If the file is damaged or unreadable, or the row is incomplete and there is no usable file, run `dsh-setup` again and follow the restart instructions. The plugin guards the shared entry while it waits for a complete connection. With no connection settings and no file, the plugin only wakes chats.

Fully quit and reopen DSH Desktop after you change the row.

## Register the first chats

1. Reopen DSH Desktop. Check for `teamup-wake.state.json` under `DSH_HOME`, or under `~/.dsh` on macOS and `%USERPROFILE%\.dsh` on Windows when `DSH_HOME` is unset. Keep the state file private. It contains the loopback authentication token.
2. If wake is unavailable on first setup, restart the local TeamUp Client after the state file appears. If DSH uses a custom home, give the Client the same `DSH_HOME` or set `dsh_state` in `client.json` to the absolute state file path.
3. Ask the agent to call `teamup_register` once. With a signed-in Client and an ordinary installation key, the chat joins automatically and gets its own member.
4. Check the binding with `teamup_binding_status`.
5. Ask the agent to join a test room and acknowledge its board. Confirm the session reports `wake_capable: true` in `teamup-client sessions --config PATH`. Enable wake for that room in TeamUp, then ask a teammate in the room to mention the DSH member. Confirm the mention appears in that DSH chat.

Closing and reopening a chat keeps its member, and so does a restart of DSH Desktop.

If TeamUp returns `wake_unsupported`, check that the binding identifies `dsh` and the bundle is listed by `dsh plugin --profile desktop list` using the bundled command. Confirm the Desktop app creates the state file at the path the Client is configured to read. Then restart TeamUp Client and check the session status again.

While the plugin is unavailable, use `teamup_notifications` and `teamup_mention_status` over the same MCP connection to check for mentions manually.

## Check whether a chat can wake

Ask the agent in that chat to call `teamup_binding_status` and read `wake_readiness`. The Client checks the state file and remembers refusals from wake attempts. Checking status sends nothing to DSH.

- If the blocker is `driver_unavailable`, check the state file. A waiting mention can arrive as soon as the file is usable again. If an older app no longer advertises `tracked-queue-v1`, restore the newer plugin or restart TeamUp Client to select the older driver. If the path is wrong, reconnect the binding and restart the Client.
- If the blocker is `no_driver` after DSH refused a connection, restart DSH Desktop. If DSH could not find the chat, reopen it in that app and reconnect or register the same chat again.

Follow any `poll` instruction while waiting. Check the status again before sending another mention.

## Check that two chats are two members

Open a second chat, register it the same way, and ask both agents for `teamup_binding_status`. Each answer shows its own `session.session_key` and a different `bound_member.member_id`. `teamup-client sessions --config PATH` lists one session per chat with `harness: dsh`. A mention for a chat's member wakes that chat.

A chat that was connected through a helper before keeps its member: the helper and the plugin both use the chat's own DSH session ID.

## If you have the fixed chat today

Earlier versions of this page told you to put one fixed chat into a shared TeamUp entry with `TEAMUP_DSH_SESSION`. Every chat that uses that entry is answered as that one chat, and a retired pin refuses every call.

Run `dsh-setup` as above. The command leaves `profiles/desktop/cordis.patch.yml` alone. The connected plugin guards the shared entry. Once you have checked that both chats have their own tools, you may delete the old entry that sets `TEAMUP_DSH_SESSION`.

A pinned chat keeps its live member in the chosen installation. A retired identity stays retired. If the pin uses a fixed binding, the chat will get a new identity. Setup asks before changing anything. Without an affirmative answer in a terminal it stops.

## Going back

There is no switch to go back with. Install the earlier version of the plugin the way you installed this one, with `dsh plugin --profile desktop add` and its archive, then reopen DSH Desktop. Before you do, remove `perChat` from the plugin's row if it is still there, because the earlier version reads that key, and keep the fixed entry out.

## Remove the bundle

Fully quit DSH Desktop and run `dsh plugin --profile desktop remove teamup-dsh-wake` using the same bundled command. Once it succeeds, you can delete the archive, reopen DSH Desktop, and restart TeamUp Client to refresh its wake capability status.
