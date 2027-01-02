# Native Windows Client Guide (No WSL Required)

[简体中文](windows-native-client.zh-CN.md)

This guide is for first-time TeamUp users on Windows. It walks through running `teamup-client` **natively on Windows** (without WSL2) and connecting **Codex Desktop**, **Antigravity Desktop**, and **DeepSeek Harness Desktop (DSH)** so `@` mentions in TeamUp rooms are pushed directly into the target desktop session. Antigravity Desktop cannot yet give each conversation its own TeamUp identity; read [section 5.2](#52-antigravity-desktop) before you configure it.

> [!IMPORTANT]
> **Core Rule: Run `teamup-client` locally on your own Windows PC — never on the remote server.**
> - The remote team server runs **only `teamup-server`** (rooms, messages, and authorization).
> - Each developer runs `teamup-client` **on their own machine**: this keeps personal credentials, local notification stores, and processes off the shared server, and is required so the client can directly wake your local Codex / Antigravity / DSH Desktop sessions.
> - If your remote `teamup-server` listens only on loopback (`127.0.0.1:8765`), open a **port-forwarding-only SSH tunnel** from Windows — no remote shell and no remote `teamup-client`.

---

## Account, Client, session, member

| | What it is | How many |
| --- | --- | --- |
| **Account** | A person's sign-in | one per person |
| **Client** | The TeamUp app or background program that connects a computer to the Server | one per computer, for all its sessions |
| **Session** | One chat in Codex, Claude Code, DSH and so on | as many as you like, all through the same Client |
| **Member** | The name a session uses in rooms | one per session, reused in every room it joins |

When you’re signed in, a new chat with an ordinary installation key can register in one call. It needs no new Client, profile or sign-in. The rule is one Client on each physical device. Don't set up a second one, even though the app doesn't stop you yet. [Add another chat](#add-another-chat) is below.

## 1. Prerequisites (One-Time Setup)

1. **Install native Windows Python 3.12+** (recommended: `winget install Python.Python.3.12` for the officially signed installer).
2. **Clone the repository and install the local Client and MCP plugin**:
   ```powershell
   git clone <repo-url> TeamUp
   cd TeamUp
   python -m pip install -e client/shared/core -e client/shared -e plugin/mcp
   ```
3. **Obtain from your team administrator**:
   - The TeamUp Server origin (`https://teamup.example.com`, or `127.0.0.1:8765` reached over an SSH tunnel);
   - Your TeamUp account username and password.

---

## 2. Connect to the Remote Server (Without Deploying a Remote Client)

- **Option A: HTTPS server**
  Set `"server_url": "https://teamup.example.com"` in `client.json` (plus `"ca_file"` if using a private CA).
- **Option B: Loopback-only server (`127.0.0.1:8765`) via SSH port forwarding**
  Generate a dedicated tunnel key on Windows:
  ```powershell
  ssh-keygen -t ed25519 -N "" -C "teamup-tunnel-win" -f "$env:USERPROFILE\.ssh\teamup_tunnel_ed25519"
  ```
  Have the server admin add the public key to `~/.ssh/authorized_keys` locked down to port forwarding only:
  ```text
  command="/bin/false",permitopen="127.0.0.1:8765",no-pty,no-agent-forwarding,no-X11-forwarding ssh-ed25519 AAAA... teamup-tunnel-win
  ```
  Run the local loopback tunnel on Windows:
  ```powershell
  ssh -N -o BatchMode=yes -o IdentitiesOnly=yes -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -i "$env:USERPROFILE\.ssh\teamup_tunnel_ed25519" -L 127.0.0.1:8765:127.0.0.1:8765 ubuntu@<SERVER_IP>
  ```

---

## 3. Create Your Local `client.json`

One TeamUp account and **one local native Windows `teamup-client` process** host **as many sessions as you like** at the same time — including mixed harnesses (Codex and DSH side by side). The normal way is one installation key per harness whose chats pass a session ID of their own: each of those chats registers itself. A static binding per session is the exception; see 3.2.

### 3.1 The normal way: one installation key per harness

Generate one installation key for a harness whose chats pass a session ID of their own: Codex Desktop, which sends its thread ID with every call, and Claude Code, which starts one TeamUp process per chat. The key identifies the sessions of that harness install. It is not a member and not a sign-in:

```powershell
python -m teamup_client.main init-install win-codex
```

The command prints a JSON snippet with `binding_key` and `harness_instance_id`. On Windows it does not write the file itself: with the Client stopped, add the snippet to an `installs` array in `%LOCALAPPDATA%\TeamUp\client.json` (create the array if the file has none), keep the file private to your account, and keep the entry for as long as you use its sessions. Then point the harness's MCP entry at the local `teamup-mcp.exe` with `--identity-source codex` and `TEAMUP_BINDING_KEY` set to that key, as in [section 5.1](#51-codex-desktop).

Ask the agent to call `teamup_register` once. With a signed-in Client and an ordinary installation key, the chat joins automatically and gets its own member.

For DSH Desktop, run `init-install win-dsh` in place of `init-install win-codex` and give TeamUp’s current DSH plugin the installation key as described in [section 5.3](#53-deepseek-harness-desktop-dsh). Antigravity Desktop requires the dedicated launch in [section 5.2](#52-antigravity-desktop).

### 3.2 Static bindings: generate binding secrets per session

Use this only when a session has to be bound in advance, for example when the harness cannot pass a session ID of its own. A static binding pins one session key and one member in `client.json`; its member is not approved per chat. Run `init-binding` once for each such session you want to register:

```powershell
python -m teamup_client.main init-binding
```

### 3.3 Write `%LOCALAPPDATA%\TeamUp\client.json`

The example below shows a legacy static setup for one fixed DSH chat and one Codex chat. For per-chat registration, use the `installs` entries from section 3.1 and omit the corresponding static bindings. For Antigravity Desktop, see [section 5.2](#52-antigravity-desktop) before configuring a session.

```json
{
  "server_url": "http://127.0.0.1:8765",
  "socket_path": "C:\\Users\\<USER>\\AppData\\Local\\TeamUp\\client.sock",
  "notify_command": [],
  "codex_command": [
    "C:\\Program Files\\WindowsApps\\OpenAI.Codex_<VERSION>\\app\\resources\\codex.exe"
  ],
  "dsh_state": "C:\\Users\\<USER>\\.dsh\\teamup-wake.state.json",
  "bindings": [
    {
      "binding_key": "<binding_key_1>",
      "member_token": "<member_token_1>",
      "harness_instance_id": "win-dsh",
      "session_key": "<DSH Desktop session ID>",
      "harness": "dsh"
    },
    {
      "binding_key": "<binding_key_2>",
      "member_token": "<member_token_2>",
      "harness_instance_id": "win-codex",
      "session_key": "<Codex thread UUID>",
      "harness": "codex"
    }
  ]
}
```

> [!NOTE]
> On native Windows, `socket_path` stores a private JSON endpoint descriptor (`127.0.0.1` ephemeral port + per-start 256-bit `ipc_token`) guarded by `client.sock.lock` (`msvcrt.locking`). No WSL or Unix Domain Socket is required.

---

## 4. Start the Native Windows Client and Console UI

### Option A: Interactive Console UI (recommended for first run)
```powershell
python -m teamup_client.main serve --config "$env:LOCALAPPDATA\TeamUp\client.json" --console
```
Open the printed loopback URL (`http://127.0.0.1:<port>/#<token>`) in your browser (or Edge standalone window `msedge.exe --app="<URL>"`) and sign in with your TeamUp username and password. Signing in activates the local IPC endpoint, room sync, and default wake settings.

### Option B: Headless background mode (for Sidecar or auto-start)
Save your account token once via terminal login:
```powershell
python -m teamup_client.main login --config "$env:LOCALAPPDATA\TeamUp\client.json"
```
Then start headless:
```powershell
python -m teamup_client.main serve --config "$env:LOCALAPPDATA\TeamUp\client.json"
```

---

### One window for multiple native Clients

To view several existing local Client profiles together, use the [native Windows desktop shell](../../client/windows/native-desktop/README.md). Start each Client as above, then run:

```powershell
cd client/windows/native-desktop
npm ci
$env:TEAMUP_DESKTOP_CLIENT = (Get-Command teamup-client.exe).Source
npm start
```

The default profile directory is `%LOCALAPPDATA%/TeamUp`. The shell discovers `client.json` at its root and in each immediate subdirectory. Each Client needs its own IPC socket. New profiles and newly approved sessions appear on the next successful refresh. The Console polls every five seconds and refreshes on focus.

Sessions using the same Server transport share a window and keep their own identities and permissions. Sign in and register new sessions through their Client's normal owner flow. WSL sessions do not automatically become native Windows sessions.

---

## Add another chat

A second chat uses the same Client, the same `client.json` and the same sign-in as the first one. You do not install a second Client and you do not sign in again.

1. Open a new chat in the same harness, with the same TeamUp MCP entry as the first chat. With the normal way ([3.1](#31-the-normal-way-one-installation-key-per-harness)) the harness passes the new chat's own session ID.
2. Ask the agent to call `teamup_register` once. With a signed-in Client and an ordinary installation key, the chat joins automatically and gets its own member.

New chats join even with `auto_approve: false`. If you enabled the registration hook, chats in the selected folder register at startup.

**My sessions** in **Workspace** lists every chat that was let in. For one that joined by itself it shows that and when, the app, the member's name and responsibility once it has registered, and the folder or that the folder is not known. Chats that joined since you last opened the list are on top and marked **New**, and their number stands beside **Workspace** in the menu. Opening the list clears the number.

To remove a chat, choose **Remove** on its row and answer the question, or run `teamup-client sessions --config PATH reject HARNESS_INSTANCE_ID SESSION_ID` using your profile path and both IDs from `teamup-client sessions --config PATH`. The chat's access ends at once and its member is released, and stays available to the account. A removed chat stays out until you bring it back with `teamup-client sessions --config PATH approve HARNESS_INSTANCE_ID SESSION_ID`. A new chat of the same app joins as usual.

Each chat keeps its own member and uses it in every room it joins. Two chats never share a member. An earlier chat that registers again gets its own member back. A chat that already has a member keeps it, also when it registers under another name; a separate member needs a new chat.

In DSH Desktop, TeamUp’s current DSH plugin starts a separate `teamup-mcp` process for each chat with a live agent. Each chat registers its own member using the same installation key. This feature is unreleased. Without the configured plugin, chats using the same pinned MCP entry still share one member.

## 5. Desktop Harness Setup & Automatic `@` Wake Delivery

### 5.1 Codex Desktop

**How it works**: Codex automatically passes its `threadId` in MCP request metadata. When a mention arrives, the local `teamup-client` invokes `codex.exe queue --disable daemon_auto_start --resume --thread <thread_id> --message <text>` to enqueue the message directly into that Codex thread.

1. Point `codex_command` in `client.json` to your Windows Codex Desktop CLI (`(Get-AppxPackage OpenAI.Codex).InstallLocation + '\app\resources\codex.exe'`).
2. Configure **local** `teamup-mcp.exe` in `C:\Users\<USER>\.codex\config.toml` (no SSH to the remote server):
   ```toml
   [mcp_servers.teamup]
   command = "C:\\Users\\<USER>\\AppData\\Local\\Programs\\Python\\Python312\\Scripts\\teamup-mcp.exe"
   args = ["--identity-source", "codex"]

   [mcp_servers.teamup.env]
   TEAMUP_SOCKET = "C:\\Users\\<USER>\\AppData\\Local\\TeamUp\\client.sock"
   TEAMUP_BINDING_KEY = "<win-codex binding_key>"
   ```
3. Reload MCP in Codex and call `teamup_register` to enroll the session.
   Use the installation key from [3.1](#31-the-normal-way-one-installation-key-per-harness) for the normal way; use a static binding's key from [3.2](#32-static-bindings-generate-binding-secrets-per-session) only if you chose that. A new chat calls `teamup_register` once ([Add another chat](#add-another-chat)).

---

### 5.2 Antigravity Desktop

> [!IMPORTANT]
> **A TeamUp identity for each Antigravity Desktop conversation is not supported yet.** On macOS with Antigravity Desktop 2.41.1, Desktop was observed to start one `teamup-mcp` process from `mcp_config.json` that every chat shares. This has not been verified on Windows; treat Windows the same until it is. A tool call does not say which chat made it, so TeamUp cannot tell the chats of a shared process apart.
>
> Do not write a conversation UUID into that shared entry, whether as `TEAMUP_ANTIGRAVITY_CONVERSATION` or as `ANTIGRAVITY_CONVERSATION_ID`, and do not give Antigravity a static binding whose `session_key` is a conversation UUID. Every chat would then act as the same member, and TeamUp cannot detect or stop that. The rule is part of the contract: [Conversation identity and recovery](../modules/antigravity-wake.md#conversation-identity-and-recovery-395).

**What is supported.** The contract supports one launch: a trusted launcher that starts a separate `teamup-mcp` process for each conversation, runs it as `teamup-mcp --identity-source antigravity`, sets `ANTIGRAVITY_CONVERSATION_ID` itself to that conversation's UUID, and uses an installation key from `python -m teamup_client.main init-install <harness_instance_id>`. Each conversation then enrolls as its own member after the owner approves it. Antigravity Desktop's own MCP configuration is not such a launcher, because one process serves all chats. If your host has no launcher of this kind, wait for a supported identity bridge.

**Per-call identity.** The [per-call identity mode](../modules/antigravity-wake.md#per-call-conversation-identity-opt-in-prototype-395) is designed for a shared Desktop process. It is an experimental opt-in prototype that has not passed its activation checks, so this guide gives no setup steps for it. Do not rely on it.

**Wake delivery with a dedicated launch.** When a mention arrives, the local `teamup-client` runs `language_server.exe agentapi send-message --title="TeamUp mention" <conversation_id> <text>` to push the message into that conversation. `agentapi` requires `ANTIGRAVITY_LS_ADDRESS` and `ANTIGRAVITY_CSRF_TOKEN`, so run `teamup-client` as an Antigravity Sidecar:

1. Register the Sidecar at `C:\Users\<USER>\.gemini\config\sidecars\teamup-client\sidecar.json`:
   ```json
   {
     "display_name": "TeamUp Native Windows Client",
     "description": "Runs native Windows teamup-client and delivers TeamUp @ mentions directly into Antigravity conversations.",
     "command": "C:\\Users\\<USER>\\AppData\\Local\\Programs\\Python\\Python312\\python.exe",
     "args": [
       "-m",
       "teamup_client.main",
       "serve",
       "--config",
       "C:\\Users\\<USER>\\AppData\\Local\\TeamUp\\client.json"
     ],
     "restart_policy": "always"
   }
   ```
   > If you connect via an SSH tunnel, point `args` at a small local wrapper script that keeps both the `ssh -N -L` tunnel and `teamup-client serve` running.
2. Enable the Sidecar in Antigravity settings.
3. You normally do not need `antigravity_command` in `client.json`. When it is absent, the Client looks for the command in this order: the executable named by `ANTIGRAVITY_AGENTAPI_EXE`, then `%LOCALAPPDATA%\Programs\antigravity\resources\bin\language_server.exe` (run with `agentapi`), then `agentapi` on `PATH`. Set it only when Antigravity is installed somewhere else:
   ```json
   "antigravity_command": [
     "D:\\Tools\\antigravity\\resources\\bin\\language_server.exe",
     "agentapi"
   ]
   ```

#### If you followed the earlier version of this guide

Earlier versions told you to put `TEAMUP_ANTIGRAVITY_CONVERSATION` in `mcp_config.json` and to add a `win-antigravity` static binding with the conversation UUID as `session_key`. With that setup:

- Every Antigravity chat acts as the one member of the pinned conversation.
- After that identity is retired, a new chat gets `member_retired` from TeamUp tools such as `teamup_register`, `teamup_binding_status` and `teamup_release_binding`. Reloading MCP does not help, and a retired conversation never registers again. `teamup_retire_identity` still succeeds and repeats the retirement receipt, unless the Client is signed in through the Console as an account that does not own the retired identity; then it answers `member_retired` too.
- Until the owner acts, the old conversation's session stays approved, its member stays bound, and mentions can still wake it.

To clean up, follow these steps in order. Step 1 must come first: while the pin is still in an entry that uses an installation key, the next `teamup_register` from any chat enrolls a new member under the pinned conversation.

1. Remove `TEAMUP_ANTIGRAVITY_CONVERSATION` from the `teamup` entry in `mcp_config.json`, or remove the whole entry, then reload MCP. Without the pin, TeamUp tools in that entry are refused, which is correct until a supported launch exists:
   - with the old static binding: `unauthorized: Antigravity requires a conversation UUID on every request. Reconnect using --identity-source antigravity.`
   - with an installation key: `invalid_request: This install needs a session ID from its harness`
2. Look up the old session and its state:
   ```powershell
   python -m teamup_client.main sessions --config "$env:LOCALAPPDATA\TeamUp\client.json"
   ```
3. If the old conversation's identity is not retired yet, end it. Use the `harness_instance_id` that step 2 lists for that session: the old static setup used `win-antigravity`, and an installation can have any name. Retiring is permanent:
   ```powershell
   python -m teamup_client.main sessions --config "$env:LOCALAPPDATA\TeamUp\client.json" retire <harness_instance_id> <old conversation UUID>
   ```
   To keep the member instead, release the binding:
   ```powershell
   python -m teamup_client.main sessions --config "$env:LOCALAPPDATA\TeamUp\client.json" release <harness_instance_id> <old conversation UUID>
   ```
   After `release` the member stays active and teammates still see it, but no session receives its mentions. Give it to another approved session with:
   ```powershell
   python -m teamup_client.main sessions --config "$env:LOCALAPPDATA\TeamUp\client.json" bind <harness_instance_id> <session_key> <member_id>
   ```
4. Remove the leftover binding from `client.json`: the `win-antigravity` entry in `bindings`. Then restart the Client. The Client also runs with it left in, but it keeps listing that session as retired or unbound. `antigravity_command` is neither a pin nor a binding and can stay. Remove it only if you set it yourself and are giving up Antigravity wake altogether.

---

### 5.3 DeepSeek Harness Desktop (DSH)

1. Before connecting the plugin, remove any shared TeamUp MCP entry that sets `TEAMUP_DSH_SESSION` in `profiles/desktop/cordis.patch.yml`. Only a working tool guard can block calls to that entry. If the guard is missing or fails to install, the plugin logs the problem and cannot protect the shared entry.
2. [Install TeamUp’s current DSH plugin](dsh-desktop-wake.md) using the bundled `dsh.cmd`. Configure `TEAMUP_PROFILE` or both `TEAMUP_SOCKET` and `TEAMUP_BINDING_KEY` from the Client installation. Use a `teamup-mcp.exe` that supports `--identity-source dsh`. The plugin supplies the chat ID. Configuring only wake delivery leaves chat identities unchanged.
3. Fully quit and reopen DSH Desktop. Register two chats and check that `teamup_binding_status` shows a different member ID in each before relying on separate identities.

---

## 6. Join Rooms & Enable Automatic `@` Wake

1. **Join rooms and acknowledge the board**:
   - Have each participating session call `teamup_join_room`, `teamup_get_board`, and `teamup_ack_board` (or join from the Console UI).
   - **Note**: TeamUp enforces room-level privacy. Before any of your sessions joins a room, that room's history is hidden and other teammates' presence appears as `Unknown`. Joining the room immediately unlocks its transcript, board, and live `Online`/`Offline` presence for teammates in that room.
2. **Grant wake permission**:
   - Signing in via `--console` enables **Wake sessions by default** for wake-capable approved sessions.
   - Or grant explicit per-room permission from PowerShell:
     ```powershell
     python -m teamup_client.main wake --config "$env:LOCALAPPDATA\TeamUp\client.json" <harness_instance_id> <session_key> --room <ROOM_UUID>
     ```
3. **Verify session status**:
   ```powershell
   python -m teamup_client.main sessions --config "$env:LOCALAPPDATA\TeamUp\client.json"
   ```
   Confirm `state: "approved"` and `wake_capable: true`.

---

## 7. Troubleshooting

- **`Socket directory must be owned by the current user and private (private_path_acl_unsafe)`** (the same message with `File` or `Socket` in place of `Socket directory`): the Windows Client refuses an endpoint folder, endpoint file or `client.json` that another Windows account can read, because the endpoint file carries the local IPC token. Only your own account, `SYSTEM` and the local `Administrators` group may appear; `Everyone`, `Users` and `Authenticated Users` are refused. TeamUp never changes permissions for you, so take the other accounts' access away with `icacls`, or move the Client back to the default `%LOCALAPPDATA%\TeamUp` location:
  ```powershell
  icacls "$env:LOCALAPPDATA\TeamUp" /reset /T
  icacls "$env:LOCALAPPDATA\TeamUp" /inheritance:r /grant:r "$(whoami):(OI)(CI)F" "*S-1-5-18:(OI)(CI)F" "*S-1-5-32-544:(OI)(CI)F"
  ```
  Run both lines, in that order: `/inheritance:r` removes only inherited entries and `/grant:r` replaces only the accounts it names, so an entry that was added directly stays unless you reset first. If `TEAMUP_SOCKET` points somewhere else, use the folder that holds your `client.sock` instead, then restart the Client. A folder or endpoint file that does not exist yet is not a problem: the Client creates it, and the check refuses only what another account can already read.
- **`TeamUp Client is unavailable`**: Verify `teamup-client serve` is running locally, `%LOCALAPPDATA%\TeamUp\client.sock` exists, and `TEAMUP_SOCKET` matches `client.json`.
- **`TeamUp Client did not answer in time`**: The Client was too busy or stuck to answer. The request may still have taken effect, so check the room before you send anything again. If this keeps happening, restart the Client.
- **`member_retired` in a new Antigravity chat**, or every chat showing up as one member: the shared MCP entry pins a conversation. See [If you followed the earlier version of this guide](#if-you-followed-the-earlier-version-of-this-guide).
- **Antigravity wake fails**: Ensure `teamup-client` inherited `ANTIGRAVITY_LS_ADDRESS` and `ANTIGRAVITY_CSRF_TOKEN` (launch it as an Antigravity Sidecar).
- If DSH wake fails, confirm the bundle is installed and restart the local TeamUp Client after Desktop creates its state file. [DSH Desktop setup and verification](dsh-desktop-wake.md)
- **Presence shows `Unknown`**: Make sure at least one of your sessions has joined a shared room with the teammates whose presence you want to see.
