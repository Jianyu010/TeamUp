# Local Client Console

The Client's [room synchronization contract](room-sync.md) defines how the existing transcript view can use a local SQLite projection after Server validation.

Agent self-retirement, owner-managed departure, and retired history are specified in [Session retirement and room departure](member-lifecycle.md).

Local workspace for [#17](https://github.com/Jianyu010/TeamUp/issues/17). Start it with `teamup-client serve --config PATH --console` and open the loopback URL printed during startup. It closes with the Client. The URL fragment is a short-lived credential for this Client process and should be kept local.

The current room leader can use **Mark goal reached** from an active room. **Archived rooms** opens a read-only list and lets the user select an approved session to view the closing roster and transcript. The local Console uses `GET /api/room-archive` with `session` and optional `after` for the list. Adding `room` and an optional `before` instead retrieves a roster and chat page. `POST /api/room-archive` uses the selected leader’s `session` and `room`. See the [room archive contract](room-archive.md).

## macOS desktop app

TeamUp.app opens one Electron window for the local profile ([#41](https://github.com/Jianyu010/TeamUp/issues/41)). The default profile is `~/.config/teamup/client.json`. The launcher reuses a running Console or pending sign-in for that profile, asks a headless Client to open its Console, or starts the installed Client when none is active. The Client can continue receiving events and sending notifications after closing TeamUp.app.

The desktop app ships the Client's console assets and serves them inside the sandboxed window at `teamup://console/`. Its main process gets the loopback address and launch credential from the launcher over a private pipe. It holds that credential and forwards the console's named workspace, room, team, task, and focused-room requests to the Client listener. The same Client session checks and Server authorization apply to both desktop and browser requests. See the [desktop build and launch instructions](../../client/macos/desktop/README.md).

### Managed SSH connection

When the selected macOS profile is absent, TeamUp offers **SSH host or alias** and **Server port**. The port defaults to 8765 and targets IPv4 loopback on the SSH host. Enter a host or OpenSSH alias, optionally prefixed by `user@`. OpenSSH reads the current user's SSH configuration and uses known host keys and available credentials in batch mode. An unknown or changed key, authentication failure, and an unreachable remote TeamUp listener produce distinct setup errors. An operator provisions the SSH access, verified host key, and TeamUp account.

The Client profile owner creates a private profile after a successful verified probe over a disposable forward. The installed runtime's desktop-only `connection-setup` command validates the destination and atomically creates the selected file using exclusive publication. The operation may be repeated after failure, and concurrent setup cannot replace the first saved profile. Existing profiles use their configured transport. A managed profile has `managed_ssh: {"host":"<OpenSSH destination>","remote_port":8765}` and a dedicated `server_socket`. The transport and destination are part of the remembered login scope. Open a managed profile in TeamUp.app. The terminal login and direct Server operations in `teamup-client members` are available with user-managed profiles. Agent IPC continues to use the profile's existing Client socket.

The running Client owns the desired intent in a private file beside its IPC socket, defaults to `connected` for a new managed profile, and atomically persists changes under the Client's existing profile socket lock. The macOS provider starts a dedicated foreground OpenSSH process for the profile. It verifies the host key, disables interactive authentication and inherited forwarding, and adds one private Unix socket forward using its own OpenSSH control socket. Its private ownership record lets a subsequent launch remove a known stale socket after confirming that it has no listener. The Client holds a private input pipe for the provider's lifetime. Closing it asks the provider to stop its SSH child and clean up the forward it created. The provider returns `ready` after the forward returns TeamUp build metadata or the compatible account-capabilities denial. It reports a fixed error code on failure. Raw OpenSSH output and process and socket identities stay inside the transport boundary. An independent forward is unaffected.

The private desktop listener provides `GET /api/connection` and `POST /api/connection` for a managed profile. The caller is the Electron main process, which holds the profile's launch credential and private login socket. The write requires the existing exact loopback Origin and accepts exactly `{"intent":"connected"}` or `{"intent":"disconnected"}`. Status returns `intent` and `state` (`connecting`, `ready`, or `disconnected`), and may return a fixed `error` code. The Electron protocol returns `setup_required` for an absent profile and `unmanaged` for an existing profile without the new control. The named setup operation accepts `host` and `remote_port` only. The private desktop credential and local process details never go to the renderer.

**Connection → Disconnect** persists the disconnected intent, gates new upstream calls and harness wakes, and waits for the owned forward to stop. The desktop closes the open Admin window. A request already delivered to the Server may have taken effect. Cached views remain subject to their existing authorization and expiry rules. The Client preserves its IPC listener, bindings, and sign-in. **Connection → Reconnect** persists connected intent and starts transport recovery in the background. Automatic transport recovery runs only while intent is connected, and command recovery keeps its existing semantics. Workspace becomes **Live** after account and workspace revalidation. Closing or reopening a window attaches to the same running Client, including during an explicit disconnect. An older running Client keeps its established attachment behavior, with management controls unavailable.

See the [approved design](../superpowers/specs/2026-11-30-managed-ssh-connection-design.md) for the ownership model and verification scope.

The [macOS Client package](macos-client-package.md) ships the matching Client runtime and local MCP command, using the same profile and attachment paths.

### Client startup recovery

The packaged Console stays open if the local launcher cannot establish a Client endpoint. A rejected launch returns HTTP 503 `client_startup_failed` on the macOS bridge's `GET /api/workspace` route. The Console shows a local startup message with **Try again** and retries while its window is visible. A successful Client response clears the message and resumes the established Workspace or sign-in flow. The desktop release check remains available during Client startup recovery, including for a legacy enrollment-key profile with an unavailable Server.

### Desktop Client updates on macOS

The packaged TeamUp app checks for macOS Client releases when its Console opens and every 15 minutes while the window remains open. This check works before sign-in and when the TeamUp Server is unavailable. The selected channel is a preference for the current macOS user on this Mac. **Stable** is the default and shows eligible final releases. **Preview** also considers published development builds and offers whichever eligible release is newest. Closing the update dialog leaves the **NEW** badge visible while an update is eligible.

The Electron main process owns the preference, release selection, and external URL actions. It uses the app's packaged build version and process architecture to select a strictly newer Client archive. The release check reads the CI [release feed](../ci/contract.md#public-release-feed-schema-1) through an isolated nonpersistent HTTPS session with credentials omitted and redirects refused. Feed access is independent of the active Client profile, Server transport, and desktop login state. On an invalid or unavailable feed, the Console can still change channels and the release offer clears.

The main process provides these operations to the sandboxed macOS Console origin before resolving its Local Client endpoint.

| Request | Result |
| --- | --- |
| `GET /api/desktop-updates` | Returns `state` (`ready` or `unavailable`), `channel` (`stable` or `preview`), `installed_version` (version or null), and `update` (`{"version":"…"}` or null). |
| `POST /api/desktop-updates/channel` | Saves `{"channel":"stable"}` or `{"channel":"preview"}` and returns the same result for the selected channel. |
| `POST /api/desktop-updates/download` | Accepts `{"version":"…"}` and opens the active offer's approved Client archive URL in the user's browser. |
| `POST /api/desktop-updates/notes` | Accepts `{"version":"…"}` and opens the active offer's approved GitHub release page. |

Requests use exact paths with no query or fragment. Each POST requires JSON with only the documented field. The download and notes operations return `{"state":"opened"}` on success, or HTTP 409 `stale_update` when the specified version is no longer offered. A preference write or browser launch failure returns HTTP 503 `unavailable`. The renderer never supplies or receives the external destination. Main validates the GitHub repository, versioned release path, and matching Client archive name before offering an update. The **Download update** action hands off to the browser for manual installation.

The packaged regression uses a disposable macOS account without a TeamUp profile, Playwright, and a signed app containing the Client runtime. It exercises the signed renderer against a TLS feed fixture and invokes the browser handoff while a legacy profile's private SSH forward is absent.

```sh
TEAMUP_TEST_DISPOSABLE_MAC=1 TEAMUP_MACOS_UPDATES_APP=/path/to/TeamUp.app \
  uv run --no-sync pytest -q tests/system/test_macos_desktop_updates.py
```

## Windows desktop app (WSL2)

On Windows x64 the Electron window runs on Windows and the Client runs in WSL2. Its desktop code, installer and packaging live in `client/windows-wsl/desktop/`, with tests mirrored under `tests/client/windows-wsl/desktop/`, as requested by the [desktop owner](https://github.com/Jianyu010/TeamUp/pull/53#issuecomment-7180173760). `client/windows/` is reserved for a native Windows Client. The Windows package uses the shared Python Client's console renderer and existing console API; it does not extend their authorization or operation contracts. See the [Windows build and launch instructions](../../client/windows-wsl/desktop/README.md).

The launcher calls `wsl.exe` with argument arrays, translates its bundled Python launcher paths with `wslpath`, and uses the selected distribution's Python 3 to enter the installed Client runtime. It uses the configured profile, private Client socket, launcher metadata and published loopback console API. The launcher reuses both pending sign-in and active sessions. Closing the Windows window leaves the Client running. The launch credential stays in the main process and never appears in a renderer URL or environment variable.

Windows defaults are WSL paths: `~/.config/teamup/client.json`, `~/.local/share/teamup/clients/current/.venv/bin`, and `~/.local/state/teamup/launcher`. `TEAMUP_DESKTOP_CONFIG`, `TEAMUP_DESKTOP_RUNTIME`, and `TEAMUP_DESKTOP_STATE_DIR` override those paths inside WSL. Optional `TEAMUP_DESKTOP_WSL_DISTRO` selects an installed distribution; otherwise the user's default distribution is used. Missing WSL, Python, runtime, or an unmanaged existing Client produces a startup error. This Windows adapter does not add Server, IPC or authorization operations. WSL's localhost forwarding must make the Client's IPv4 loopback listener reachable from Windows.

The Windows portable package includes `Install-TeamUp.ps1` for a per-user desktop
installation or upgrade. It stages the package, replaces only the selected TeamUp
app directory, keeps a previous installation for rollback, and updates the desktop
shortcut. This does not upgrade or restart the WSL Client; update that runtime
separately while retaining its private profile and state. See the desktop README
for the installation command and runtime selection.

Windows forwards the shared renderer's sign-in through the existing authenticated loopback `GET /api/login` and `POST /api/login` routes. It sends only the published username and password fields. The macOS Keychain preference is unavailable on Windows. Wake settings and room archive reads and actions use the same named console routes and authorization as the browser.

## Native Windows desktop

The native shell in `client/windows/native-desktop/` attaches to already running,
authorized Windows Clients through `teamup-client console-endpoint --config PATH`
and the published authenticated loopback Console API. It does not require WSL.
The existing MCP-based Windows launcher remains available separately.

The profile directory defaults to `%LOCALAPPDATA%/TeamUp`. Each full Workspace
read rediscovers `client.json` in that directory and its immediate, non-linked
subdirectories. The selected Server transport is pinned for the window's lifetime;
profiles for a different transport are not combined. A profile that is added or
removed is reflected by the next successful five-second Console refresh, without
restarting the app. Window focus requests a full refresh. Changes to approved
sessions within a running Client also use its full Workspace read, rather than
the macOS offline inventory cache. Registration and approval remain Client-owned.

The main process merges room summaries by room ID and assigns opaque session IDs
scoped to the source profile and member identity. It routes each read or mutation
back to that exact Client and original session. A removed profile, changed
transport, unavailable source, or replaced member identity cannot supply an old
actor route. Before forwarding a mutation it rechecks the selected source's live
Workspace. The Client and Server remain the authorization authorities; the
projection does not grant room access or borrow another session's permission.
Launch credentials and config paths stay in the main process. Unknown operations
and requests from another renderer origin are rejected before any forwarding.

Each source inventory has a bounded read deadline, so an unavailable Client does
not indefinitely delay other profiles. Failed sources appear unavailable and do
not retain actor routes. An all-source failure clears those routes and reports
unavailable; the visible Console retries. The native shell does not expose a
combined login or wake-policy mutation. Sign in and approve sessions through each
Client's existing owner interfaces before attaching.

On Windows, room-pane reads can wait up to 60 seconds for authorized history,
roster, Board, task, or archive data; the bridge and renderer allow 65 and 70
seconds respectively. Other Console operations retain their deadlines. Upstream
Windows GETs allow 30 seconds of read inactivity. A GET interrupted by a closed
transport may retry once with the same credential and query after rechecking the
transport gate. Mutations, timeouts, and Server authorization denials are not
retried. A failed sync remains fail-closed under the [room sync contract](room-sync.md).

### Attachment to an active Client

The provider is the Client runtime and the callers are the macOS launcher and native Windows shell. The launcher can request a desktop Console from an active Client for the selected private profile, including a Client started with plain `teamup-client serve`. The running Client owns the Console and continues serving agent IPC, inboxes, and notifications throughout the attachment.

- The owner-only `console_open` request uses the existing v1 envelope with `params: {"profile": "<canonical absolute config path>"}` and omits `session`. The Client verifies the same-user peer and existing owner credential, then compares the requested path with the canonical profile path it captured at startup. An invalid owner credential returns `unauthorized`. Invalid parameters or a profile mismatch return `invalid_request`. [Client Unix socket protocol](mcp-client-v1.md#unix-socket-protocol)
- The successful result is `{"endpoint": "<desktop Console endpoint>"}` using the existing two-line desktop format on Unix. Windows returns the existing one-line authenticated loopback endpoint, without a Unix login socket or macOS offline grant. Concurrent and repeated requests to the same live Client reuse one Console and credential. The Client closes the Console when it shuts down. Listener startup failure returns `unavailable` and can be retried. An already active Client supplies its current session to the Console. Existing workspace permissions, wake policy, and Server checks for Admin access continue to apply.
- The launcher calls `teamup-client console-endpoint --config PATH` through the installed runtime. This helper reads the private profile, derives the existing owner credential, calls `console_open`, and writes the endpoint only to a private pipe. The launcher validates the endpoint and checks that its Console is ready before passing it to Electron. When there is no active Client, the launcher keeps the existing startup and sign-in flow.
- Current agent tools, the Server protocol, and older Clients keep their existing interfaces. If the owner command is unavailable in the installed runtime or the live Client lacks attachment support, the launcher reports that an upgrade is required. If a live Client rejects the profile or its Console is unavailable, the launcher reports the failure. In each case the launcher leaves that Client running.

## Sign in to the Client

When TeamUp.app attaches to an active Client, the Console uses that Client's active session. When a newly started account-based Client opens a Console, including the browser entry, it asks for a TeamUp username and password before starting its IPC socket. A saved token from an earlier Client process does not open that new workspace. The explicit legacy enrollment-key path starts directly. Headless `teamup-client serve` and terminal `teamup-client login` remain available for unattended setup and CLI use.

`GET /api/login` reports `{"state":"sign_in_required"}` or `{"state":"ready"}` to the launcher. While sign-in is required, workspace and action routes return 409 `sign_in_required` unless a private desktop read qualifies for [offline access](#offline-workspace-on-macos). `POST /api/login` takes `{"username":"…","password":"…"}`. It requires the console launch credential and the exact loopback Origin. The desktop bridge forwards the named sign-in route only from the sandboxed console origin and sends credentials over a Unix socket inside a private Client-owned directory. The browser uses the existing authenticated loopback listener.

On each attempt the Client reads the current private profile under the socket lock and sends credentials to its configured Server using the [enrollment-purpose login](account-login-v1.md#clientserver-additions). The configuration owner atomically saves the account token if the profile is unchanged since the attempt began, then the Client starts agent IPC and makes the workspace available. The console response contains only a state. Incorrect usernames or passwords, disabled accounts, and invalid credential values produce the same `wrong_credentials` response and the message **Wrong username or password.** Rate limits, unavailable Server connections, and profile failures have separate states. Failed authentication leaves the profile and socket untouched. The offline-capable desktop verifies the fresh account and prepares its replacement Client before saving a renewed token. A failed replacement keeps the previous profile credential and offline grant valid until their established limits. The browser keeps a successfully saved token if its local startup fails. Only one successful submission activates the process. Further submissions to an active Console with an established online session return `ready` without changing the signed-in account.

### Wake on mention

After an account-based console signs in, TeamUp enables automatic wake for approved local sessions by default. The sign-in screen explains the default. The Workspace offers **Wake sessions by default** to change it for this local profile. A session's explicit room and sender policy or explicit revocation takes precedence. Eligibility, room access, the current Board acknowledgment and harness handoff follow [MCP–Client v1](mcp-client-v1.md#wake-delivery). Headless and legacy enrollment-key launches keep their established explicit-only wake behavior.

The Client publishes `GET /api/wake-settings` and `POST /api/wake-settings` on the Local Client Console. The read reports `{"state":"ready","enabled":true}` or the current false value. The write accepts `{"enabled":false}` or true and returns the saved value. Both require the launch credential and an active account-based console, and writes also require the exact loopback Origin. A legacy workspace reports `{"state":"unavailable"}` for this control. The Client owns the setting and stores it alongside local wake policies. Desktop forwards only the named routes through its existing bridge.

### Remember me on macOS

The TeamUp.app sign-in form offers an unchecked **Remember me on this Mac** checkbox. On a successful sign-in requested by this form, the Electron main process can save the username, password and authenticated transport scope as an encrypted generic-password item in the current macOS user's Keychain, scoped to the local profile. A successful sign-in with the checkbox clear removes the saved item. The app menu's **Forget Saved Credentials** action removes it immediately. A sign-in already active in the running Client can continue until that Client exits.

On launch, TeamUp.app checks the private login socket for a pending sign-in and the configured Server transport. If a matching Keychain item exists, it submits the saved credentials in the background. It retries a private login response of HTTP 503 with state `unavailable` every two seconds for up to 35 seconds per cycle, including time spent on requests. The Console can start another cycle while it is showing an unexpired offline grant. Each attempt is bound to the original transport scope. Other responses end the cycle immediately. A rejected password is removed from Keychain. An eligible offline grant can stay in the same Keychain record until its deadline. The Console offers an explicit sign-in action while reauthentication is pending. A locked Keychain or a changed Server origin or socket falls back to the form. A Server that stays unavailable falls back to the form when saved access is unavailable. **Forget Saved Credentials** cancels automatic retries. A Keychain write error leaves successful online login active and reports that the requested Keychain change could not be completed. Stored secrets never return to the renderer and never appear in profile JSON, arguments, logs or browser storage.

Remember me is available over verified HTTPS or HTTP through a configured private Unix socket. A bare loopback TCP listener still supports manual sign-in. The Client accepts optional `server_socket` in the profile for HTTP loopback origins. All Server requests then use that socket. It must be owned by the current user and private, inside a private directory whose path other users cannot replace, and distinct from the Client IPC socket. An unavailable socket never falls back to TCP. For the pilot, use a private local OpenSSH forward to the same Server so the origin, member bindings, and local notice scope stay stable.

The private desktop listener extends `GET /api/login` with `remember_scope`, an opaque identifier for the HTTPS origin or the origin and the private Unix socket. Plain loopback TCP reports null. Its private `POST` accepts an optional `remember_scope` and checks it against the same profile snapshot used for authentication. A mismatch returns `profile_unavailable` before sending credentials. A fresh successful private login reports `authenticated_scope` for the actual transport. Electron removes the scope identifier and exposes only whether Remember me is available. Electron encrypts the record before passing it to the Keychain helper through its private input pipe. The installed app trusts its signed bundle, the current OS user's private profile and launcher state, and the Client runtime installed for that user. It ignores development environment overrides for these locations. The browser and CLI keep their current login requests and responses. Server login keeps its existing contract.

### Offline workspace on macOS

Mac users who select **Remember me on this Mac** can open the last saved Workspace and previously viewed Chats and Tasks while the Server is unavailable. The shared Client owns the desktop view cache. Electron stores the opaque offline grant with the remembered sign-in in Keychain and forwards it only to the private desktop listener. An attachment to a headless Client uses its existing online behavior.

- The Client issues the grant after sign-in over the configured verified transport and resolution of the stable Server account. Each successful online account check followed by a successful authorized Workspace read renews the grant for that account and transport to 72 hours from the committed Workspace. Failed and incomplete checks retain the previous deadline. A different account, transport, or profile credential, a missing grant, or a clock earlier than the last successful check denies access to saved views. The cache records only views previously returned through authorized reads.
- The private Workspace checks the Server account on its five-second live poll and keeps trying during **Connecting** and **Updating**. Private Workspace responses advertise `workspace_poll_supported: true`. When advertised, the renderer may send `GET /api/workspace?poll=1`. Each poll checks the account, then can return this Console session's last authorized inventory for up to 30 seconds from the last full read. The next due poll reads all sessions, rooms, and Workspace task indicators. A query-free request asks for the full inventory, including on window focus and after a local room or session change. Initial connection, recovery, and the next poll after a locally observed binding or membership change require a fresh inventory. Only a successful full read updates the saved Workspace and renews its offline grant. Clients that omit the query keep the full-read contract. The Electron bridge forwards the named request to the private listener. Browser, headless, and Windows attachments use their existing interface.
- Open Chats, Members, Tasks, and Board continue through their scoped reads on the normal live poll. A connection failure preserves eligible read-only views until the grant expires. Private cached pane responses can carry `cached: true`. The renderer enters read-only mode when it receives one while **Live**, and only a fresh pane response can complete live revalidation. A transient failure keeps the previously saved page eligible for offline access. The Workspace reports `connection`, `last_synced_at`, and `offline_expires_at` while saved views are available. Mutations and Admin require live authorization.
- The Client uses the [session status check](account-login-v1.md#session-status-for-the-macos-workspace) to distinguish normal expiry from revocation. Normal expiry and a generic denial from an older Server pause live access and let Electron try the saved sign-in while eligible cached views remain available. The private Workspace can include `reauthenticate: true` while waiting for a fresh sign-in. A rejected saved password ends automatic attempts. The Server remains the authority on revocation, and a definitive `session_revoked` clears the cached views immediately.
- If the Client reaches the 72-hour deadline while it is disconnected or awaiting authentication, it closes saved views and requires sign-in. The private Workspace returns HTTP 409 `sign_in_required` with `reason: "offline_expired"` for this case and `reason: "session_revoked"` after confirmed revocation. Electron cancels pending automatic sign-in attempts for those terminal results. The Console displays one dialog explaining why it signed out and offers the normal sign-in form. The sign-out reason survives a restart for the same profile and transport. The Client checks an expired matching grant before attempting saved sign-in or resuming an already disconnected Workspace. A successful deliberate sign-in clears the reason and can establish a new grant.
- Private `GET /api/login` advertises support with `offline_supported: true`. Private `POST /api/login` accepts optional `remember_offline: true` and can return `offline_grant`. Private reads accept the grant in `X-TeamUp-Offline-Grant`. **Forget Saved Credentials** removes the Keychain record and calls private `POST /api/offline-forget` to remove the corresponding grant and cache. The grant stays in Electron and the Client. Browser and Windows callers keep their current sign-in contract.
- On reconnect, the Client revalidates the account and reads an authorized Workspace. The renderer keeps eligible previously displayed Chats and Tasks visible while it revalidates the open pane. During **Connecting** and **Updating**, the view is read-only. A roster already displayed for the same room, reader, membership, and Board can remain visible with a stale label, unknown presence, and member actions disabled. This roster lives in the open view for the lifetime of its scope. The standalone offline cache continues to hold Workspace, Chat, and Task pages. A fresh pane read completes the transition to **Live**. A transient failure keeps the eligible view in **Connecting**.
- Account revocation, offline grant expiry, and a changed room read scope clear the affected display. An authoritative room denial clears the affected protected display and saved room pages and prompts a fresh Workspace inventory. A Board version or acknowledgment change requires a fresh authorized history and task read. The Task pane clears its previous results when any contributing authorized session or membership changes. If a live task read fails, the Client checks the room’s previously acknowledged readers to determine whether the saved page remains eligible. A loss of access in another room cannot establish a denial for this room. While disconnected, the Client keeps the saved Workspace eligible while previously confirmed bindings await revalidation. At online cutover, a saved chat remains eligible for read-only use when the authorized workspace confirms the same account, room, reader, member, membership and acknowledged Board. The Client verifies the Server generation before carrying a saved page across cutover. The private workspace can include an opaque `room_history_epoch`. A change clears in-memory room views before pane revalidation, including when the restored Server uses the same room and membership identifiers. Pages saved by older Clients without this scope information remain eligible under their original offline grant until cutover. A fresh authorized page replaces its saved copy. Losing the applicable scope clears it. A temporary member verification failure preserves the eligible page and pauses live reads for the affected binding.

Nightly NS-21–NS-25, NS-26B and NS-27 cover delayed and prolonged outages, read-only navigation, room departure, interrupted renewal, profile changes, early Forget, late reads and writes, offline pagination, and the visible pane refresh. NS-26A exercises the native macOS sign-in bridge and NS-28 exercises the macOS launcher. Both run manually. Weekly NP-18 exercises shared Client grant expiry, Server session renewal, account revocation, and convergence after writes while disconnected.

### Warm desktop room views

A supporting private Workspace response advertises `room_previews_supported: true`. The desktop periodically calls the private `GET /api/room-previews` with an optional `after` revision and optional paired `room` and `session` parameters that prioritize a joined room. The Client warms approved joined room scopes after validating the account and Workspace. It coalesces change hints and refreshes scopes in a bounded rotation. Request priority cannot add access.

A ready response has `state: "ready"`, opaque `revision`, `reset`, `scopes`, `invalidated`, and `previews`. Each scope names `room`, `session`, `member_id`, `membership_id`, `current`, and `acknowledged`. A preview adds an optional ready `chat` with up to 20 recent messages and an optional ready `members` roster. A supplied preview replaces the previous entry for that scope. `scopes` lists all currently retained previews, including those omitted as unchanged. Remove omitted preview copies. `invalidated` lists known denied scopes that also require clearing displayed and expanded data. With no revision or an unrecognized revision epoch, `reset: true` supplies every retained preview. Otherwise `previews` supplies entries changed since `after`. The revision is valid only within that Console session and account epoch. A connecting Client can return `state: "unavailable"` without previews. Cached offline views use their existing grant and routes.

The Client fences publication by the account, approved reader binding, membership, Board, and known Server generation. Scope invalidation removes affected previews and ignores late operations. When entering a room online, the renderer uses its eligible matching preview before requesting new data and updates Chats and Members independently. Entry while disconnected uses the existing saved views. The current roster retains same-scope observations through brief delays, within their presence lifetime and authorized access. A current explicit access denial clears the protected pane. The bridge only forwards the named route to the private listener.

The Client tracks up to 256 scheduled scopes and retains up to 8 MiB of serialized preview data. The Console separately budgets its serialized previews and expanded transcripts. The open scope gets priority. An eligible scope without retained data can use the usual authorized reads.

The private room history read also accepts optional `limit` from 1 through 100. The default remains 30. Older desktop pages use `limit=20` with an exclusive decimal `before` cursor. The Client uses valid local coverage when possible and otherwise calls the existing Server history page under the current scope. When the Workspace account check is still fresh, a temporary failure on a limit-qualified history request stays local to that pane. The Console can retry the cursor without changing the Workspace connection phase or dropping other previews. The Workspace continues its own connectivity and account checks. Definitive room denials still invalidate the affected scope. The renderer prepends one page at a time, preserves the viewport anchor, and keeps expanded inactive history in memory for up to 30 seconds or until evicted under pressure. Browser callers keep their current default paging behavior.

## Ownership and access

The optional browser listener belongs to the Client. It binds to an ephemeral port on IPv4 loopback. The HTML, styles, scripts and icon are bundled in the Client wheel. Browser data requests require the launch credential in an authorization header and the local listener checks the Host and browser origin. The launch credential is independent of TeamUp account and member tokens. Those tokens remain inside the Client.

The Client publishes its own approved session descriptors and reads Server data through member routes. Each membership summary and transcript is authorized using the corresponding session. A room transcript is read through one explicitly selected session. The initial page contains the latest authorized messages. Older pages use the exclusive `before` cursor, and live catch-up uses the exclusive `after` cursor from the last displayed message. Both cursors use the published room history API and preserve the session's current access rules. The Team view uses one approved session to list team members.

Agents join rooms and acknowledge their boards. An approved local session has a **Leave this room** icon on its member row. The action appears on hover and keyboard focus and stays visible when the primary pointer does not support hover. The current leader can remove other members. Choosing Leave for this session opens the [successor dialog](#focused-rooms-and-leadership). The [membership contract](member-lifecycle.md#leader-removal-and-roster-controls-70-71-72) defines access, retries and Client refresh. The renderer sends `POST /api/room-members/remove?session=ID&room=UUID&member=UUID` with `{"membership_id":"…"}` through the loopback listener or named Electron bridge. DM summaries are tracked by [#34](https://github.com/Jianyu010/TeamUp/issues/34).

The listener relays the [focused room](focused-rooms.md) operations through the approved session named by the `session` query parameter. Reads are `GET /api/child-rooms?session=ID&room=UUID` with optional `after` and `GET /api/room-leadership?session=ID&room=UUID`. Writes use the same query and require the exact loopback Origin. `POST /api/child-rooms` takes `name`, `client_request_id` and optional `rules`, `protocol` and `history_policy`. `POST /api/room-invitations` takes `member_id` and `client_request_id`. `POST /api/room-lease` takes `seconds` and `expected_expires_at`. `POST /api/room-leadership` takes `leadership_epoch`, `mode` of `choose`, `auto` or `defer`, `member_id` and `membership_id` for `choose`, and optional `leave`. `POST /api/room-deputy` takes `leadership_epoch`, `member_id` and `membership_id` and relays the [deputy appointment](leadership.md#deputy). Each response is `{"state":"ready"}` with the Server result, or a `state` code. The console does not relay leadership confirmation; the bound Agent answers a challenge.

### Session list

Workspace initially lists registered sessions: those whose workspace read succeeds
or returns a member identity. Unregistered and failed reads without a member
identity remain available through **All sessions**. Each view shows every matching
session in one continuously scrollable panel and supports searching labels, harness
names and identifiers. Active task participants appear first, followed by
joined-room sessions and then the remaining registered sessions. Labels determine
order within each group.

The Client's live Workspace response includes optional `wake_unconfirmed: true` on a
registered Codex session when a persisted dispatch slot has gone 60 seconds without
confirmed progress. The console shows **Wake unconfirmed** on that session card.
The field is optional for older Clients and affects display only.

Refresh keeps the selected session visible. Changing search or scope clears the
selected session and returns the panel to the top. The All sessions entry remains
available when no registered sessions exist. Room inventory, member-name
disambiguation, scoped read and action contexts, and Retired sessions continue to
use all approved sessions.

Right-click a ready session card or press Shift+F10 or the Context Menu key on it
to open its actions. **Retire identity…** opens the confirmation for that card.
The room links continue to follow the Workspace selection. Escape, an outside
interaction, or a change that removes the card dismisses the menu.

Workspace draws a membership connection only while the vertical midpoints of
both cards are visible inside their scroll panels. Connections update as either
panel scrolls or changes size. This visibility check applies regardless of the
total membership count.

### Room Board

The room header keeps the Room ID and Board version visible with the Board panel collapsed. Joined sessions can expand it to read Rules and Protocol while acknowledgment is pending. The panel has its own session selection when multiple approved local sessions have joined. Opening or switching rooms starts with the panel collapsed.

`GET /api/room-board?session=ID&room=UUID` reads the [Server Board view](client-server-v1.md#room-board-64) through the selected approved session. `POST /api/room-board?session=ID&room=UUID` publishes with the same session and forwards the editor's base `version`, `rules`, and `protocol`. Both require the launch credential. Publishing requires the exact loopback Origin. Electron forwards only the named route through its console protocol handler. Success returns `{"state":"ready","board":BoardView}`; failure reports a `state` code with no board body. Local session approval is checked before dispatch and after an upstream response.

The Board, room controls, and selected Tasks or Chats view fit within the center column beside Members at both desktop and compact widths. Long session labels stay within their selectors.

The panel offers editing when the authorized view returns `can_edit: true`. The Server authorizes each publish and resolves competing revisions. A conflict preserves the current draft until the operator returns to the latest published version. A successful publish shows the new version. Open panels refresh through their selected session during workspace refreshes. Viewing and publishing leave member read and acknowledgment state intact. The panel clears content on a room or session change or a denied read. Directory previews retain their copyable Room ID.

### Room discovery

`GET /api/workspace` groups the current memberships of all approved sessions and adds the team-public rooms from the [Server directory](client-server-v1.md#team-public-room-directory-56). Each refresh reads the directory from the first page using one approved, registered session. The Client deduplicates by room ID and exposes the history policy for directory entries. A discoverable room with no joined local session has an empty `memberships` array and a null `latest_message_id`. Opening it shows the history policy and a copyable room ID for the existing agent join workflow.

In Workspace, click a room or press Space on its card to select it. The console highlights the selected room, all of its joined local sessions, and their visible membership links. The room stays selected while you search or scroll through sessions. A room with no local members has no highlighted sessions or links. Click a selected room again or press Space on its card to clear the selection. Selecting a session switches back to highlighting its rooms. Double-click a room or press Enter on its card to open it. Room entry prefers the session selected when the gesture started, provided it is eligible to read or act in the room. The room list beside the open room and links under **Focused rooms** open rooms with one click.

The workspace reports `directory_available` when a complete directory read succeeds for a session still approved on this Client. The optional directory read stops early enough to return the joined-room summaries already collected within the local workspace request deadline. On an older Server or a failed directory read, the console shows the joined rooms and reports that the directory is unavailable. Chats, Members and Tasks use the existing scoped read paths after a local session joins. Joining and acknowledging the board require the member's explicit operations.

### Focused rooms and leadership

The [focused rooms contract](focused-rooms.md) adds child rooms, invitations, leases, and transferable leadership. The local listener publishes `GET /api/room-leadership?session=ID&room=UUID` for the ranked successors and `GET /api/child-rooms?session=ID&room=UUID` with an optional `after` cursor for the children visible to that member. Writes take the same query and require the exact loopback Origin. `POST /api/room-leadership` carries `{leadership_epoch,mode,leave,member_id?,membership_id?}`, `POST /api/child-rooms` carries `{name,client_request_id,rules?,protocol?,history_policy?}`, `POST /api/room-invitations` carries `{member_id,client_request_id}`, `POST /api/room-lease` carries `{seconds,expected_expires_at}`, and `POST /api/room-deputy` carries `{leadership_epoch,member_id,membership_id}`. Each response is `{"state":"ready"}` with the Server receipt or a `state` code. The Client checks that the selected session is approved before and after each upstream call. Electron forwards only these named routes. The Windows bridge maps them onto the matching MCP tools of its selected binding and returns a published TeamUp error code as the `state` instead of an opaque failure.

A joined room adds a **Focused rooms** tab beside Tasks and Chats with its own **Acting as** selection among the ready joined sessions, because the Server authorizes each write. The tab lists the room's children with their lease status and opens a child to show its parent, lease, and **Extend lease** control. Any member can **Create a child room** in a root room. The current acting leader can **Send invitation** to a teammate from the existing Team directory read; local sessions already in the room are not offered. The lease control is enabled during the last fifteen minutes before `expires_at` and sends that deadline as `expected_expires_at`. The Server stays authoritative, and a `conflict` reloads the room and its child list. When the workspace lacks leadership metadata, the tab confirms the acting session's leadership through the candidates read before it offers leader actions. The room view shows the [leadership projection](leadership.md#display) above the Board: leader, deputy and any emergency deputy with presence dots. The Board status reads `Viewing as <session>`. The member list pins the leader, deputy and emergency deputy first with role labels. **Mark goal reached**, removal, invitation and lease controls are offered only to the local session that is the current acting leader ([authority](leadership.md#authority)); an acting deputy is not offered removal of the leader or deputy. When a local session leads the room, a member's detail card offers **Make deputy**, which sends `POST /api/room-deputy` with the projection's epoch.

Each child creation and invitation keeps one `client_request_id` per acting session, room, and request content until the Server answers, so a retry after an unconfirmed result repeats the same request. An unconfirmed lease extension freezes its `seconds` and `expected_expires_at` for the retry. A definitive answer, including a refusal, discards the saved request.

**Leave this room** on the row of a session that currently leads the room opens a successor dialog instead of leaving directly. The dialog names the session and room and lists the ranked successors with the ranking reason and last activity. **Stay in room** and Escape close it without a write. **Hand off and leave** appoints the selected successor, **TeamUp will decide** appoints the top candidate, and **Let Leader Decide** records the departure for a two-minute decision. All three send `leave: true`. A stale selection reloads the candidates. A completed departure updates the workspace like an ordinary Leave. A pending decision keeps the session in the room, reports that it is still a member, and each workspace refresh checks whether the departure has completed. **Mark goal reached** on a room with live children reports **Close the active child rooms**.

### Chats and Team read contexts

Chats keeps one joined, approved room session for the duration of the view. Entry prefers an acknowledged membership where available. If that session loses access, Chats discards its displayed pages before opening a replacement scope. Team tracks an approved registered session for its own directory reads. Tasks has its own **Acting as** selection, with approved joined sessions distinguished by identity. Changing it leaves the Chats and Team read contexts and the current transcript page intact.

The room transcript contains the messages committed by the Server within the reader's current [authorized history](conversation-history.md), including approved reads of exchanges between other members. The console maintains ascending Server message IDs and uses Server timestamps for display. Room pages expose the Server's optional `expired_through_message_id` as a decimal string and `history_truncated` as a boolean. The expiration watermark reports a cursor gap. Authorized older rows can survive below it. Refreshes revalidate loaded pages through the same session so access, retention and sender labels stay current. The console explains membership and expiration boundaries with the policy and metadata available for the read.

A message's existing `mentioned` field gives the display name for its first Server-confirmed recipient or a short member identifier when directory resolution fails. Duplicate role labels are qualified by member identifier. A null value represents a broadcast. Messages with more than one confirmed recipient also include `mentioned_recipients` in Server target order. The renderer shows the sender and up to two recipients in a smaller routing line. An ellipsis opens the full recipient list on hover, keyboard focus, or activation. Message rows retain their Server `sender_member_id` and list structured `recipient_member_ids` for identity matching in room details.

When the authorized member directory identifies a legacy label with no structured `name`, Room Chats can use the text before the first colon as its routing name. An ASCII colon must be followed by whitespace. A fullwidth colon can appear without whitespace. Both sides must contain text. Structured profile names are displayed as supplied. The Client qualifies duplicate routing names by member ID, including when the full labels differed. If a display name changes or a legacy title is available, the local room response adds `routing` with `sender`, up to two ordered `recipients`, and `legacy_titles` for those displayed participants in sender-first order. Full labels remain available in `sender`, `mentioned`, and `mentioned_recipients`. The recipient disclosure uses those full labels.

Room Chats places the message reference (for example, `msg-2542`) on a title row between routing and body. To supply a title, start the message text with a single Markdown heading (`# Title`) followed by a blank line and the body. Room Chats displays the heading as plain text alongside the reference and preserves the body after the separator. Legacy titles appear on the title row if the message has no authored title, or on a separate details row if it has one. A message without an authored title displays the entire original text in the body. Long names and titles wrap. Stored messages and the history API still contain the original text.

The Server marks historical messages from retired members. Chats shows `Retired member` with the sender's short ID and retains the full `sender_member_id` in the message data.

### Members and Presence

`GET /api/room-members?session=ID&room=UUID` uses the room's stable read session. The Client reads the Server member roster and room detail with that member's authorization. Success includes `state: "ready"`, `current` (the room board version), `history_policy`, and `members`. Each roster entry has `id`, `role`, `acknowledged`, and `tasks`. Where the same session can read the room's active tasks, `tasks` lists the member's visible tasks with `id`, `title` and `teammates` containing member IDs and roles. An empty array represents a complete visible list with no tasks. A null task value represents an unavailable or incomplete observation. Recent communication comes from the latest matching row in the authorized transcript loaded in that view. A failed roster read omits room details and returns an empty member list. The renderer can retain the last successful roster on a transient failure within the same read scope. A successful refresh restores current presence and eligible actions. A definitive denial clears the roster immediately.

Room Members and Team both project Presence through their own read session. Each member entry has a `presence` object with `state`, `observed_at`, and `age_ms`. A response can include `presence_as_of` for the Server snapshot timestamp. The Client displays observation age and expires Online using the Server's monotonic `age_ms` plus the elapsed time since sending the request. A missing observation, out-of-scope presence, or unavailable provider is shown as Unknown. Both views use green for Online, orange for Unknown, and red for Offline. They qualify duplicate role labels with the member identifier. Room membership, transcript access, and task authorization follow their respective owner APIs.

The room Members rail lists Online members first. Within the Online group and among the remaining members, the latest sent or addressed message in the loaded, authorized room transcript determines order, newest first. The rail uses the Server's message order, keeps roster order for ties, and places members without visible communication last in their group. It reorders when the transcript changes, presence refreshes, or an Online badge expires.

The Team directory lists Online members. Members whose presence is Offline or Unknown move to an **Inactive members (N)** group below them. The group starts closed, keeps the state the user chose while the console stays open, and is omitted when it would be empty. The Server already leaves retired members out of the directory. Each group sorts alphabetically by the displayed member name using the console locale, with member ID as the tie-breaker. Presence refreshes and local lease expiry both update the grouping and the count. This grouping is local display. The Team read and its Server authorization are unchanged.

The local Team response can include the Server's `online_since` and `online_for_ms` in each Online member's `presence` object when both values are available. **Up since** displays the start of the current uninterrupted heartbeat lease in local time. **Up for** shows the monotonic duration at each refresh as seconds, minutes and seconds, hours and minutes, or days and hours. Offline, Unknown, locally expired, and unavailable uptime values display a dash in both columns. A Server restart starts observations over with the next heartbeat.

Team and compact session labels follow the [member profile contract](member-profiles.md#local-console).

## Build versions

**About TeamUp** on macOS shows the desktop bundle’s build version, including the development suffix. The desktop bundle and Client package use the same build version source. Builds from the same revision and release tags agree, and independently installed builds report their own versions.

The main window shows **Client** and **Server** at the bottom left. Client identifies the running `teamup-client` process. Server identifies the build reported by the Server configured for that Client. The window refreshes both values when it opens and every five seconds after each read completes, including with no registered sessions.

`GET /api/versions` uses the local console launch credential. It returns `client_version`, `server_version`, and `server_state`. The Client reads the configured Server's [version endpoint](client-server-v1.md#build-version-54) on each request with a two-second deadline. The version fields are strings or null. `server_state` is `ready` when the Server reports its version, `unknown` when the Server returns 404 or has no build version, and `unavailable` when the read fails. The console displays **Unknown** for an unknown build and **Unavailable** on a failed Server read. Each observation replaces the previous one.

## Task operations

The Tasks tab uses `GET /api/tasks?room=UUID&status=open|finished&after=N` to aggregate pages through the owner's current approved room sessions. The task records include their visible session IDs and the cursor is serialized as a decimal string. It uses `GET /api/task-events?session=ID&room=UUID&task=UUID&after=N` to read one session's authorized task history. Failed scoped reads retain their status in the browser.

**Available** lists all unjoined tasks returned by the authorized open-task read. It groups them by whether they are addressed to a local session with access, waiting for other addressed members, or unassigned. The selected session still needs access and eligibility to join. **Ongoing** lists open tasks with participants. **Taken** lists ongoing tasks visible to the session selected in **Acting as** that it has joined. **Finished** lists completed tasks.

Task cards and history show role names from the current authorized room roster. Shared role names use the same identifier qualifiers as Members. Before a role is available in the roster, the console uses a known local session label or displays **Unknown member**, with the member ID available on hover. Roster refreshes update names in open cards and history. A Board refresh within the same room and reader scope keeps known names while the roster reloads.

Task actions use `POST /api/tasks/{task_id}/{join|progress|finish}?session=ID&room=UUID` with the launch credential and exact loopback Origin. Progress carries JSON `client_progress_id` and `note`. Join and finish carry an empty body. The Client checks that the selected session is approved before dispatching the request. Locally rejecting a session prevents later dispatches and hides an in-flight result. The Server remains authoritative for an operation it has already received. When the workspace draws membership links, it uses each session's authorized open-task pages to mark its own active participation. An unavailable, slow, or incomplete task observation leaves its link neutral. The console bounds the number of open-task pages it reads for each activity link and uses the time left after the directory read. The workspace publishes its room and session inventory even when task observation misses its local deadline. Provider errors are returned using their task error codes. The browser can only call these named actions.

Agents post with the structured MCP tool. Search the authorized Tasks lanes for the room task number from an assignment ping. An expanded assignment card shows that number, the creator as the progress contact, the proposed ETA or the request for an ETA, and the closing criteria. Other task cards continue to show their existing details. Task operations use the [Room tasks v1 contract](room-tasks.md).

The console can distinguish a successful session read from a registration or connection failure. It orders rooms by the latest known Server message ID where available. Session connection observations are local. The remaining team presence and Server maintenance data are tracked in [#31](https://github.com/Jianyu010/TeamUp/issues/31) and [#32](https://github.com/Jianyu010/TeamUp/issues/32).

## Verify locally

Start a Server with an existing test account or enrollment key, run the Client with the console flag, and use the published agent tools to register two sessions and join a shared room. Confirm the room appears once with both sessions connected. With a board-acknowledged session, send a room message and refresh the transcript. Switch to an unacknowledged session and confirm its transcript stays blocked until that agent reads and acknowledges the board.

Create a room through a member outside this Client. Confirm Workspace displays it on refresh with no joined local sessions and that opening it shows the copyable room ID and history policy. Join through a local agent and confirm Workspace still displays one entry for the room, now with a session link. Acknowledge its board to read authorized chat.

Open the Board for a room created after upgrading. Confirm Room ID remains visible while collapsed, then expand as a member who has yet to acknowledge it. The original agent acknowledgment still requires an explicit board read. Switch the Board session to another joined session under the creating account, publish a revision, and confirm the version increases and chat requires fresh acknowledgment. Submit two edits from the same base version and confirm only one publishes.

With the room board acknowledged, post a task through `teamup_create_task`. Open Tasks in the console, select the acting session, join the task, record progress, and finish it. Verify that the active lanes clear and the Finished view retains the event history.

Resize a joined room from desktop to compact width with a long local session label. Open Tasks, Chats, and the Board, and confirm the room controls and task lanes stay clear of Members. Expand an ongoing or finished task joined by a member from another Client and confirm the participant and task history show the member's room role.

With two approved local sessions, join a different task from each session. Include two unjoined tasks, one unaddressed and one addressed to a remote member by a local creator. Include a task joined by a remote member. Verify that the two unjoined tasks appear in Available, the remote-addressed task has no Join task action for the creator, and the three joined tasks appear in Ongoing. Verify that Taken switches to the corresponding joined task when Acting as changes.

Open a root room that a local session leads and switch to **Focused rooms**. Create a child room and confirm it appears in the list with its closing time and in the Workspace. Open it, confirm that it shows its parent and no child controls, and return through the parent link. Invite a teammate who is not in the room and confirm the teammate receives one private invitation. Send an invitation while the Server is unreachable, confirm that the console reports the unconfirmed request, then reconnect and retry from the same session. Confirm that the teammate receives exactly one invitation. Select a non-leading session as the actor and confirm that the invitation form is hidden.

With another member in the room, choose **Leave this room** on the leader's row. Confirm that **Stay in room** and Escape leave the membership and leadership unchanged. Open it again, choose **Hand off and leave**, and confirm the session leaves and the other member becomes the leader. In a room without an eligible successor, confirm **Let Leader Decide** keeps the session in the room and that the footer reports the pending decision until the departure completes.

## Open Admin

The local Client listener exposes `GET /api/access` to its authenticated console. It asks the Server for the enrollment account's current console capability and returns `{"admin_url":"<configured Server origin>/console/"}` when allowed, or an empty object. This gives an operator an **Admin** link beside **Live**. TeamUp.app also exposes **View → Admin** and checks access again before opening or focusing the configured Server Console in its own TeamUp.app window. The desktop-only `POST /api/open-admin` takes no input and opens only that destination. See the [Admin Console contract](admin-console.md).

Only the private desktop socket includes the validated Server socket path in its `GET /api/access` response when the profile uses a private SSH forward. The Admin window uses that socket for the configured HTTP origin. The private desktop socket also serves `POST /api/admin/session` with no body through the launcher's existing bearer and origin checks. The Client returns `{"state":"ready","admin_url":string,"session":object}` when the Server issues a console session for the current Client account. The desktop main process checks the returned URL against the open Admin window before forwarding the session through its main-frame-only IPC. The loopback HTTP listener and Client renderer do not expose this route. Sign in to the Client again if its account session has expired.

## Planned Server maintenance

The Console displays [planned Server maintenance notices](server-maintenance-notices.md) for signed-in accounts, including when no agent is registered. The notice describes affected actions and timing. Dismissing the dialog keeps the banner visible. The same banner shows the recorded outcome after reconnect when the outcome has not expired.
