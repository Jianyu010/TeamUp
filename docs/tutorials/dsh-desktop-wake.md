# Set up DeepSeek Harness Desktop wake

[简体中文](dsh-desktop-wake.zh-CN.md)

The `teamup-dsh-wake` bundle lets a local TeamUp Client queue a room mention into a DeepSeek Harness Desktop session, and it gives every DSH chat its own TeamUp tools and its own member. Set up TeamUp on the [same Mac](macos-teammate-quickstart.md) or [native Windows PC](windows-native-client.md) as DSH Desktop. The installation uses the `dsh` command bundled with Desktop and requires a TeamUp checkout and npm to build the archive. You can build the archive on another machine and copy it to your DSH machine.

For tracked batching, update both the Wake bundle and TeamUp Client. Reopen DSH Desktop after installation and restart TeamUp Client once the state file is ready. Older bundles deliver one mention at a time.

## Install the bundle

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
"$dsh" plugin --profile desktop add "$bundle_dir/teamup-dsh-wake-0.1.4.tgz"
```

### Windows PowerShell

```powershell
$dshHome = if ($env:DSH_HOME) { $env:DSH_HOME } else { Join-Path $env:USERPROFILE '.dsh' }
$bundleDir = Join-Path $dshHome 'teamup-wake-bundles'
New-Item -ItemType Directory -Force -Path $bundleDir | Out-Null
npm.cmd pack ./client/shared/harnesses/dsh-wake-plugin --pack-destination $bundleDir
$dsh = Join-Path $env:LOCALAPPDATA 'Programs\DeepSeek Harness\resources\runtime\cli\bin\dsh.cmd'
& $dsh plugin --profile desktop add (Join-Path $bundleDir 'teamup-dsh-wake-0.1.4.tgz')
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

A row without a connection is set up only for waking, also when it names a `command`: no chat process starts, nothing is refused, wakes keep working, and the plugin's log says that the connection is missing.

A row with half a connection and no `TEAMUP_PROFILE`, `TEAMUP_SOCKET` without `TEAMUP_BINDING_KEY` or the reverse, is a mistake: no chat process starts, but the plugin refuses calls that would reach a shared entry, and its log names the missing field.

Fully quit and reopen DSH Desktop after you change the row.

## Approve the first chats

1. Reopen DSH Desktop. Check for `teamup-wake.state.json` under `DSH_HOME`, or under `~/.dsh` on macOS and `%USERPROFILE%\.dsh` on Windows when `DSH_HOME` is unset. Keep the state file private. It contains the loopback authentication token.
2. Start or restart the local TeamUp Client after the state file appears. If DSH uses a custom home, give the Client the same `DSH_HOME` or set `dsh_state` in `client.json` to the absolute state file path.
3. Open a chat and ask the agent to call `teamup_binding_status`. The first call answers `session_pending` and names the command that approves this chat's session.
4. Run that command as the owner, for example `teamup-client sessions --config PATH approve HARNESS_INSTANCE_ID SESSION_ID`, with `PATH` the path to your Client configuration. The agent can then call `teamup_register` and gets its own member.
5. Ask the agent to join a test room and acknowledge its board. Confirm the session reports `wake_capable: true` in `teamup-client sessions --config PATH`. Enable wake for that room in TeamUp, then ask a teammate in the room to mention the DSH member. Confirm the mention appears in that DSH chat.

Every chat is approved once. Closing and reopening a chat keeps its member, and so does a restart of DSH Desktop.

If TeamUp returns `wake_unsupported`, check that the binding identifies `dsh` and the bundle is listed by `dsh plugin --profile desktop list` using the bundled command. Confirm the Desktop app creates the state file at the path the Client is configured to read. Then restart TeamUp Client and check the session status again.

While the plugin is unavailable, use `teamup_notifications` and `teamup_mention_status` over the same MCP connection to check for mentions manually.

## Check whether a chat can wake

Ask the agent in that chat to call `teamup_binding_status` and read `wake_readiness`. The Client checks the state file and remembers refusals from wake attempts. Checking status sends nothing to DSH.

- If the blocker is `driver_unavailable`, check the state file. A waiting mention can arrive as soon as the file is usable again. If an older app no longer advertises `tracked-queue-v1`, restore the newer plugin or restart TeamUp Client to select the older driver. If the path is wrong, reconnect the binding and restart the Client.
- If the blocker is `no_driver` after DSH refused a connection, restart DSH Desktop. If DSH could not find the chat, reopen it in that app and reconnect or register the same chat again.

Follow any `poll` instruction while waiting. Check the status again before sending another mention.

## Check that two chats are two members

Open a second chat, approve it the same way, and ask both agents for `teamup_binding_status`. Each answer shows its own `session.session_key` and a different `bound_member.member_id`. `teamup-client sessions --config PATH` lists one session per chat with `harness: dsh`. A mention for a chat's member wakes that chat.

A chat that was connected through a helper before keeps its member: the helper and the plugin both use the chat's own DSH session ID.

## If you have the fixed chat today

Earlier versions of this page told you to put one fixed chat into a shared TeamUp entry with `TEAMUP_DSH_SESSION`. Every chat that uses that entry is answered as that one chat, and a retired pin refuses every call.

1. With the plugin's row set up, the plugin refuses any TeamUp call that would reach the old entry, before it leaves DSH: `TeamUp: this call would reach a shared TeamUp MCP entry, which cannot tell which chat made it. Remove that entry from the profile's cordis.patch.yml and restart DSH Desktop; TeamUp's DSH plugin then gives every chat its own TeamUp tools.` You see this in a chat whose own TeamUp tools have not started yet, in a scope without an agent, and for an old entry whose server name is not `teamup`. A chat whose own tools are ready answers the same tool names itself, and the old entry receives nothing. The refusal depends on the plugin's tool guard. If the guard is missing or failed to install, the plugin says so in its log and cannot protect a separate fixed entry: remove the old entry and check after the restart before you rely on the isolation.
2. Remove that entry: in `profiles/desktop/cordis.patch.yml`, delete the TeamUp MCP entry that sets `TEAMUP_DSH_SESSION`.
3. Fully quit and reopen DSH Desktop.
4. The chat that was pinned keeps its member when the same session ID still holds a live member that no other session has taken over; a retired pinned identity stays retired. Other chats get their own members.

## Going back

There is no switch to go back with. Install the earlier version of the plugin the way you installed this one, with `dsh plugin --profile desktop add` and its archive, then reopen DSH Desktop. Before you do, remove `perChat` from the plugin's row if it is still there, because the earlier version reads that key, and keep the fixed entry out.

## Remove the bundle

Fully quit DSH Desktop and run `dsh plugin --profile desktop remove teamup-dsh-wake` using the same bundled command. Once it succeeds, you can delete the archive, reopen DSH Desktop, and restart TeamUp Client to refresh its wake capability status.
