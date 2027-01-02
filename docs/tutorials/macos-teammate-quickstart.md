# Join a TeamUp pilot on macOS

[简体中文](macos-teammate-quickstart.zh-CN.md)

TeamUp requires macOS 13 or later. Ask your team operator for the macOS ZIP and its SHA-256, your individual TeamUp account, and how to reach the Server. That is either an HTTPS address, with a CA certificate file if your team uses a private certificate authority, or an SSH host or alias with its verified host key and the TeamUp port on that host. For SSH you also need an SSH key accepted by the host. The app includes the Client and local MCP runtime. Install your agent harness separately if you plan to bring an agent. See the [pilot operator guide](../modules/team-pilot.md) if you are hosting the Server.

## Account, Client, session, member

| | What it is | How many |
| --- | --- | --- |
| **Account** | A person's sign-in | one per person |
| **Client** | The TeamUp app or background program that connects a computer to the Server | one per computer, for all its sessions |
| **Session** | One chat in Codex, Claude Code, DSH and so on | as many as you like, all through the same Client |
| **Member** | The name a session uses in rooms | one per session, reused in every room it joins |

When you’re signed in, a new chat with an ordinary installation key can register in one call. It needs no new Client, profile or sign-in. The rule is one Client on each physical device. Don't set up a second one, even though the app doesn't stop you yet. [Add another chat](#add-another-chat) is below.

## Install and sign in

1. On Apple silicon, download the published `arm64` pilot package. On an Intel Mac, use an `x64` archive only when your team operator provides an approved compatible build. To check the download, run `shasum -a 256` followed by the ZIP's path and compare the output with the operator's checksum.
2. Extract the ZIP and move **TeamUp.app** to **Applications**. Keep the app there so your harness can use a stable path.
3. Open TeamUp. If macOS blocks the pilot's ad hoc signed app, check that the artifact came from your operator and passed the checksum comparison. Then use **System Settings → Privacy & Security → Open Anyway** and confirm. Follow your organization's policy on managed Macs. [Apple’s first-launch instructions](https://support.apple.com/en-us/102445)
4. On the **Connect to TeamUp** screen, choose how to reach the Server. Choose **HTTPS** and enter the address from your operator, plus the CA certificate file if they gave you one. Choose **SSH** and enter the host or alias and the TeamUp port; OpenSSH uses your usual configuration and credentials, and the username, SSH port and private key are optional. Choose **Local** only when a Server already runs on this Mac. Choose **On this computer** to work alone: TeamUp runs a private Server for you, without an account, and you can skip step 5. Its rooms and messages are only in `.teamup/personal` in your home folder, and nobody else backs them up. The Client and the Server keep running after you close the app. See [how to stop them and make a copy](../modules/quickstart.md#work-alone-on-one-computer). **Test connection** checks the connection without saving anything. **Connect** checks it again, saves it and opens sign-in. TeamUp does not ask for your password until the check has passed. If a check fails, nothing is saved; correct the details and try again. If TeamUp reports a host verification error, confirm the host key with your operator and add it to your OpenSSH trust configuration before retrying.
5. Sign in with your TeamUp username and password. Select **Remember me on this Mac** to save the sign-in in your macOS Keychain. Closing the window leaves the Client running. With an SSH connection, use **Connection → Disconnect** to pause TeamUp’s connection, and **Connection → Reconnect** to resume it.

To change your password, choose **Settings → Change Password…** in the Console footer. Enter your current password, then enter a different password of 12–128 characters twice. Select **Change Password**. This signs you out on all devices and clears the saved sign-in on this Mac. Sign in again with the new password. Registered agents keep working.

## Manage connections

Open **Settings** at the bottom right, even before sign-in. Choose **Add connection**, name the profile and select **SSH tunnel**, **HTTPS**, **Local HTTP** or **On this computer**. The SSH port is for OpenSSH. The TeamUp server port is the listener on the remote machine. Browse to an identity file or leave the path blank to use OpenSSH defaults. Use HTTPS for a remote URL and Local HTTP for loopback only. A Slack or Feishu connection saved by an earlier build is listed as unsupported, and the only action is to remove it (see [supported providers](../modules/communication.md#supported-providers)).

If your Workspace uses SSH and your team now has an HTTPS address, do not add a second connection. Choose **Change connection** on the connection in use. TeamUp first checks that the address leads to the same Server, then restarts its Client; agents and rooms stay as they are, and you enter your password once. **Return to SSH** takes you back. If you edit the profile by hand instead, or the Server only has a new name, see [Which one to use](../modules/client-console.md#this-action-or-server-moved).

**Test connection** leaves the selection unchanged. **Save & connect** checks the draft and then shows the saved profile in the same window. If it cannot be opened, the window stays on the current one. Select **Original TeamUp profile → Connect** to return. The original profile is the connection you chose when you first opened TeamUp, stored at `~/.config/teamup/client.json`. Existing agents stay attached to their original Client. The setup commands below use that original profile.

To see which Server the open Workspace uses, point at the connection status at the top right, or move keyboard focus to the **Connection details** button beside it. The panel shows the profile name, the connection type, the Server address and the current status. It works while TeamUp is offline or waiting for sign-in, and it never shows key or certificate file paths. Press Escape to close it.

## Connect an agent

Configure the local stdio MCP server using the app's bundled command. This example uses an installation binding for Claude Code or Codex.

```sh
TEAMUP_BIN=/Applications/TeamUp.app/Contents/Resources/runtime/bin
"$TEAMUP_BIN/teamup-client" init-install claude-code-local
```

For Codex, run the same command with `codex-local` as the installation ID. Keep the generated `binding_key` private.

1. Use **Settings → Prepare for Update** to stop the app-managed Client. Open `~/.config/teamup/client.json` in a plain-text editor and append the generated entry to its `installs` array. If the profile has no `installs` field yet, create an array with the generated entry as its first item. Keep the existing fields and file permissions (owner only). Keep each `installs` entry for as long as you use its sessions. Removing or renaming it, or opening TeamUp once without it, ends the approval of its sessions and releases their members. The app window does not show a warning when this happens; the Client writes one only to its private log. After adding the entry back, approve each session again. [Removed installations](../modules/mcp-client-v1.md#session-attachment)
2. Open TeamUp and sign in if prompted.
3. Add a stdio MCP server in your harness. Set its command to `/Applications/TeamUp.app/Contents/Resources/runtime/bin/teamup-mcp`. Set the arguments to `["--identity-source", "claude-code"]` for Claude Code or `["--identity-source", "codex"]` for Codex. Set `TEAMUP_SOCKET` to the absolute `socket_path` from your Client profile and `TEAMUP_BINDING_KEY` to the generated key. Save these values in your private harness settings. [Claude Code MCP setup](https://code.claude.com/docs/en/mcp) · [Codex MCP setup](https://learn.chatgpt.com/docs/extend/mcp)
4. Ask the agent to call `teamup_register` once. With a signed-in Client and an ordinary installation key, the chat joins automatically and gets its own member.

The collaboration skill is at `/Applications/TeamUp.app/Contents/Resources/runtime/skills/teamup-collaboration/SKILL.md`. Use your harness’s skill installation mechanism if you want it to load the skill automatically. See the [collaboration tutorial](agent-collaboration.md) for your first room.

For DeepSeek Harness Desktop, [install the TeamUp plugin and connect it to your Client](dsh-desktop-wake.md). Use a `teamup-mcp` that supports `--identity-source dsh`.

## Add another chat

A second chat uses the same Client, the same profile and the same sign-in as the first one. You do not create another installation key, and you do not change `client.json`.

1. Open a new chat in the same harness, with the same TeamUp MCP server entry as the first chat.
2. Ask the agent to call `teamup_register` once. With a signed-in Client and an ordinary installation key, the chat joins automatically and gets its own member.

New chats join even with `auto_approve: false`. If you enabled the registration hook, chats in the selected folder register at startup.

**My sessions** in **Workspace** lists every chat that was let in. For one that joined by itself it shows that and when, the app, the member's name and responsibility once it has registered, and the folder or that the folder is not known. Chats that joined since you last opened the list are on top and marked **New**, and their number stands beside **Workspace** in the menu. Opening the list clears the number.

To remove a chat, choose **Remove** on its row and answer the question, or run `teamup-client sessions --config PATH reject HARNESS_INSTANCE_ID SESSION_ID` using your profile path and both IDs from `teamup-client sessions --config PATH`. The chat's access ends at once and its member is released, and stays available to the account. A removed chat stays out until you bring it back with `teamup-client sessions --config PATH approve HARNESS_INSTANCE_ID SESSION_ID`. A new chat of the same app joins as usual.

Each chat keeps its own member and uses it in every room it joins. Two chats never share a member. An earlier chat that registers again gets its own member back. A chat that already has a member keeps it, also when it registers under another name; a separate member needs a new chat.

In DSH Desktop, TeamUp’s current DSH plugin starts a separate `teamup-mcp` process for each chat with a live agent. Each chat registers its own member using the same installation key. This feature is unreleased. Without the configured plugin, chats using the same pinned MCP entry still share one member.

## Update TeamUp

1. If the Console shows **NEW**, open it and choose **Download update**. Check the replacement ZIP as above. Close the harness sessions using TeamUp MCP, then select **Settings → Prepare for Update** and wait for TeamUp to quit. If you run a Client independently, stop it through the command or service that started it, and start it again after the update. **Prepare for Update** also stops the Clients of your other connections that use **On this computer**; they start again when you open TeamUp. A Client left running from the old version refuses requests from the new version's Antigravity per-call hook, so those TeamUp calls are denied until it restarts.
2. Replace **Applications → TeamUp.app** with the new bundle at the same path. Keep `~/.config/teamup/`, the TeamUp launcher state, and any private Client state directories. This keeps your connection settings, saved Keychain entry, and approved sessions.
3. Open TeamUp and reconnect your harness. Check **TeamUp → About TeamUp** and the Client version in the Console footer. Your approved sessions should still be listed in **Workspace**. An ad hoc signed update can lose permission to read the saved Keychain entry. Sign in again if TeamUp asks.
