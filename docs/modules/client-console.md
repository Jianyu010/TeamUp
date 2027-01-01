# Local Client Console

The Client's [room synchronization contract](room-sync.md) defines how the existing transcript view can use a local SQLite projection after Server validation.

Agent self-retirement, owner-managed departure, and retired history are specified in [Session retirement and room departure](member-lifecycle.md).

Local workspace for [#17](https://github.com/Jianyu010/TeamUp/issues/17). Start it with `teamup-client serve --config PATH --console` and open the loopback URL printed during startup. It closes with the Client. The URL fragment is a short-lived credential for this Client process and should be kept local.

A page load opens a new connection for each file, more than ten within a fraction of a second. Each Console listener therefore queues at least 128 connections that it has not accepted yet, or as many as the operating system allows. A shorter queue makes Windows refuse some of them, and a page that misses one script never starts.

The current room leader can use **Mark goal reached** from an active room. **Archived rooms** opens a read-only list and lets the user select an approved session to view the closing roster and transcript. The local Console uses `GET /api/room-archive` with `session` and optional `after` for the list. Adding `room` and an optional `before` instead retrieves a roster and chat page. `POST /api/room-archive` uses the selected leader’s `session` and `room`. See the [room archive contract](room-archive.md).

## Profile launcher warning (#347)

The live local Workspace exposes the [unmatched binding warning](mcp-client-v1.md#adding-an-installation-and-diagnosing-a-stale-launcher-347) through the existing optional `capability_notice` text. It names the launcher settings to check without reporting a credential or attributing the failure to a session. The Client adds it at response time, outside the persisted workspace snapshot. The notice clears on refresh after the five-minute window or Client restart. Owners can also use `teamup-client sessions --config PATH`.

## Native Windows Workspace projection

The native Windows shell supplies `native_shell: true` in its merged Workspace to enable the shared renderer's 70-second room and retired-history read budget and full refresh on focus. Missing capability retains the existing browser, macOS, and WSL behavior. This presentation capability grants no authorization.

Before each scoped room request and any recovery retry, the native shell compares the displayed source membership, including its `membership_id` when present and Board state, against that source's freshly authorized Workspace. A change returns `membership_changed` rather than forwarding the stale selection. Older Servers may omit `membership_id`; the shell preserves their existing compatibility, so it cannot distinguish a leave and rejoin when both snapshots omit the identifier and otherwise match. The Client and Server remain responsible for authorization.

The shell pins the selected Server transport. Until the Client owner publishes an opaque transport identity, it resolves each profile's relative CA path against that profile's directory and compares canonical CA file paths. This path comparison cannot establish whether different Client processes loaded the same CA file contents. The profile revision used to invalidate an attachment is separate from the stable session identifier.

## macOS desktop app

TeamUp.app opens one Electron window for the local profile ([#41](https://github.com/Jianyu010/TeamUp/issues/41)). The default profile is `~/.config/teamup/client.json`. The launcher reuses a running Console or pending sign-in for that profile, asks a headless Client to open its Console, or starts the installed Client when none is active. The Client can continue receiving events and sending notifications after closing TeamUp.app.

The desktop app ships the Client's console assets and serves them inside the sandboxed window at `teamup://console/`. Its main process gets the loopback address and launch credential from the launcher over a private pipe. It holds that credential and forwards the console's named workspace, room, team, task, and focused-room requests to the Client listener. The same Client session checks and Server authorization apply to both desktop and browser requests. See the [desktop build and launch instructions](../../client/macos/desktop/README.md).

### Managed SSH connection

When the selected profile is absent, TeamUp shows the [first-run connection screen](#first-run-connection-571), which offers HTTPS, SSH, Local and, where it can run, a personal Server on macOS and Windows (WSL2). The rest of this section describes the SSH forward that TeamUp.app manages on macOS. For SSH, the TeamUp port defaults to 8765 and targets IPv4 loopback on the SSH host. Enter a host or OpenSSH alias and, if needed, a user, an SSH port and an identity file. OpenSSH reads the current user's SSH configuration and uses known host keys and available credentials in batch mode. An unknown or changed key, authentication failure, and an unreachable remote TeamUp listener produce distinct setup errors. An operator provisions the SSH access, verified host key, and TeamUp account.

The Client profile owner creates a private profile after a successful verified probe over a disposable forward. The first-run screen publishes it through the settings bridge. The installed runtime's desktop-only `connection-setup` command, which the macOS host still serves at `POST /api/connection/setup` although no shipped renderer calls it (see [Compatibility](#compatibility)), does the same for a host and TeamUp port only: it validates the destination and atomically creates the selected file using exclusive publication, with a [new private directory](#the-private-directory-of-an-original-profile-762) for its sockets. The operation may be repeated after failure, and concurrent setup cannot replace the first saved profile. Existing profiles use their configured transport. A managed profile has `managed_ssh: {"host":"<OpenSSH destination>","remote_port":8765}` and a dedicated `server_socket`. The transport and destination are part of the remembered login scope. Open a managed profile in TeamUp.app. The terminal login and direct Server operations in `teamup-client members` are available with user-managed profiles. Agent IPC continues to use the profile's existing Client socket.

The running Client owns the desired intent in a private file beside its IPC socket, defaults to `connected` for a new managed profile, and atomically persists changes under the Client's existing profile socket lock. The macOS provider starts a dedicated foreground OpenSSH process for the profile. It verifies the host key, disables interactive authentication and inherited forwarding, and adds one private Unix socket forward using its own OpenSSH control socket. Its private ownership record lets a subsequent launch remove a known stale socket after confirming that it has no listener. The Client holds a private input pipe for the provider's lifetime. Closing it asks the provider to stop its SSH child and clean up the forward it created. The provider returns `ready` after the forward returns TeamUp build metadata or the compatible account-capabilities denial. It reports a fixed error code on failure. Raw OpenSSH output and process and socket identities stay inside the transport boundary. An independent forward is unaffected.

The private desktop listener provides `GET /api/connection` and `POST /api/connection` for a managed profile. The caller is the Electron main process, which holds the profile's launch credential and private login socket. The write requires the existing exact loopback Origin and accepts exactly `{"intent":"connected"}` or `{"intent":"disconnected"}`. Status returns `intent` and `state` (`connecting`, `ready`, or `disconnected`), and may return a fixed `error` code, one of the five SSH codes or `server_unavailable` from the [fixed codes](#fixed-codes). The Electron protocol returns `setup_required` for an absent profile and `unmanaged` for an existing profile without the new control. The named setup operation, `POST /api/connection/setup`, accepts `host` and `remote_port` only. It remains for older renderers; the current renderer does not call it. The private desktop credential and local process details never go to the renderer.

**Connection → Disconnect** persists the disconnected intent, gates new upstream calls and harness wakes, and waits for the owned forward to stop. The desktop closes the open Admin window. A request already delivered to the Server may have taken effect. Cached views remain subject to their existing authorization and expiry rules. The Client preserves its IPC listener, bindings, and sign-in. **Connection → Reconnect** persists connected intent and starts transport recovery in the background. Automatic transport recovery runs only while intent is connected, and command recovery keeps its existing semantics. Workspace becomes **Live** after account and workspace revalidation. Closing or reopening a window attaches to the same running Client, including during an explicit disconnect. An older running Client keeps its established attachment behavior, with management controls unavailable.

See the [approved design](../superpowers/specs/2026-11-30-managed-ssh-connection-design.md) for the ownership model and verification scope.

The [macOS Client package](macos-client-package.md) ships the matching Client runtime and local MCP command, using the same profile and attachment paths.

### Client startup recovery

The packaged Console stays open if the local launcher cannot establish a Client endpoint. A rejected launch returns HTTP 503 `client_startup_failed` on the macOS bridge's `GET /api/workspace` route. The Console shows a local startup message with **Try again**. It repeats the launch by itself three times, 5 seconds apart, and then every 60 seconds while its window is visible, so that a profile whose SSH forward comes up later is still picked up. It also tries again when the window gets the focus or the person chooses **Try again**. Three quick repeats are available again after a launch succeeded, after the setup screen was shown, and when the person asks after they were used up. On macOS and Windows (WSL2) a failed launch answers every request of the following second, so that the requests of one attempt start the launcher once. The message names what a person can do: stop a Client that was started in a terminal, check the profile file, any SSH connection the profile uses and the Client installation, or add another connection in Settings. A successful Client response clears the message and resumes the established Workspace or sign-in flow. The desktop release check remains available during Client startup recovery, including for a legacy enrollment-key profile with an unavailable Server.

#### Why the Client could not start (#858)

**Use case.** The launcher knows why it could not start the Client, and the
person who can correct it reads only the window. **Provider:** the two desktop
launchers (`launch.py` of each platform and the WSL bridge `launch-wsl.py`).
**Callers:** the main processes of TeamUp.app and of the Windows (WSL2) app,
through the shared desktop module `client/shared/desktop/startup.cjs`.

A launcher reports the reason as its exit status, from this closed set:

| Exit status | Reason | When |
| --- | --- | --- |
| 81 | `socket_path_too_long` | The profile's `socket_path` does not fit the system's limit for a Unix socket, by the same [rule as the Client](mcp-client-v1.md#socket-path-length). |
| 82 | `home_unknown` | A path given to the launcher starts with `~` and names no home directory. In WSL also when the runtime is missing and its path starts with `~`, but that home does not exist or is only `/`. This includes the desktop's own defaults for a WSL user without a home directory. A missing home that only the profile or the state directory needs is not refused, because the launcher can create it. |
| 83 | `runtime_missing` | The Client runtime that the desktop uses is not there or cannot be run. |
| 84 | `personal_server_unavailable` | The very first start of a [personal profile](personal-server.md#sign-in) found no personal Server that proved itself. The Client ends with the same status, and the launcher passes it on, as for the next seven. For such a profile the launcher waits 28 seconds for the Client instead of 12. |
| 85 | `personal_server_refused` | As 84, with this [code](personal-server.md#lease) of the personal Server. |
| 86 | `personal_server_unproven` | As 85. |
| 87 | `personal_data_newer` | As 85. |
| 88 | `personal_data_damaged` | As 85. |
| 89 | `personal_data_foreign` | As 85. |
| 90 | `personal_data_not_private` | As 85. |
| 91 | `personal_data_no_space` | As 85. |
| 1 | none | Every other refusal. |

- The window shows a fixed text that the host keeps for the reason, in place of
  the general startup message. It names only steps that work: a profile stores
  its socket paths as absolute paths, so moving the Client does not shorten them,
  and a managed SSH profile has `server_socket` beside `socket_path`. **Try again** and the repeats stay as they are.
- Launcher output is never shown, neither standard output nor standard error: it
  can hold paths, user names and other private details, and WSL can deliver it in
  another encoding. The message on standard error and the Client log stay as they
  were, for a person who runs the launcher or reads the log.
- Everything else falls back to the general message: any other exit status, a
  launcher that prints nothing or too much, does not end in time or is killed, a
  missing WSL or a missing Python 3 inside WSL. On macOS the host itself reports
  `runtime_missing` when the runtime's Python cannot be found, because no
  launcher runs then.
- The host changes only the text of the status element (`role="status"`) inside
  `#client-startup` of its own bundled page, as text and never as markup. That
  element is the page's published place for it; the page decides when it is
  visible. The reason of a launch that has been replaced is ignored. A later
  failure without a reason brings the general message back. Routes and their
  answers do not change.

**Compatibility.** Each app bundles its launcher, page and host together. An older
launcher exits with status 1 and so gives the general message; an older host
treats the new statuses as a failed launch and gives the general message too.

The launchers connect to the Client socket through `socket_path` as the profile
writes it, like the Client. They still refuse a socket that is not the current
user's own private socket, and still resolve the directory to find their private
state for the profile.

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

Windows defaults are WSL paths: `~/.config/teamup/client.json`, `~/.local/share/teamup/clients/current/.venv/bin`, and `~/.local/state/teamup/launcher`. `TEAMUP_DESKTOP_CONFIG`, `TEAMUP_DESKTOP_RUNTIME`, and `TEAMUP_DESKTOP_STATE_DIR` override those paths inside WSL. Optional `TEAMUP_DESKTOP_WSL_DISTRO` selects an installed distribution; otherwise the user's default distribution is used. Missing WSL, Python, runtime, or an unmanaged existing Client produces a startup error. The window [names the reason](#why-the-client-could-not-start-858) where the launcher reports one. An absent selected profile is not an error: the launcher reports the [setup state](#setup-state) and the window shows the first-run connection screen. This Windows adapter does not add Server, IPC or authorization operations. WSL's localhost forwarding must make the Client's IPv4 loopback listener reachable from Windows.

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

The shell keeps its Electron user data, including saved desktop settings and the
single-instance lock, in `%APPDATA%\TeamUpNativeDesktop`. The
`--user-data-dir=PATH` launch switch replaces that directory; a relative path is
resolved against the launch working directory. The `=` form is the only
accepted form. When the switch is present without a usable value
(`--user-data-dir`, `--user-data-dir=`, an empty or blank value, a value that
reaches the shell with leading or trailing whitespace, or the space-separated
`--user-data-dir PATH`, for which Electron reports an empty switch value), the
shell refuses to start: it shows an error naming the required
form `--user-data-dir=PATH` and exits with status 2 before it creates or selects
any user data directory or takes the single-instance lock. That holds for the
shell's own code: Electron reads the switch before any shell code runs and may
already have created the literal path it was given, for example a directory
whose name starts with a space under the working directory (observed on macOS
with Electron 45.5.0; not verified on Windows). It never falls back
to `%APPDATA%\TeamUpNativeDesktop` when the switch is present, and it never
trims or otherwise guesses a path. A path that cannot be created or selected
as a directory (for example an existing file, a missing drive, or a parent the
account cannot write) is refused the same way: the error names the switch, the
path, and the system error code (or, when the error carries none, the first
line of its message), without a stack trace, the status is 2, and no lock is
taken. This refusal also covers a relative path whose working directory can
no longer be read; the message then names the value as given. Unlike the
refusal of a malformed value, where the shell creates nothing, an unusable
path may be refused after the shell has already created the requested
directory or some of its parents; it leaves them in place, empty, and does
not delete anything. A failure to create the default directory, when the switch is
absent, is not part of this refusal and is unchanged. No environment
variable selects it. The switch does not move the Client profile directory
(`TEAMUP_DESKTOP_PROFILES`), so an isolated run sets both.

#### Native Windows connection host (#442)

The original selection opens the unified Windows Workspace. Shared Settings
offers the installed Client's chat forms. Native server configuration stays
with the existing profile owner. WSL and the MCP bridge remain separate.
The dedicated permission-denied partition accepts Settings only at the exact
`teamup://console/api/settings` URL from `teamup://console`. The host handles
this request locally and never forwards it to a Client.

The shared manager uses a native-only namespace even when WSL and native
hosts share the same user data directory. Neither reads or overwrites the
other catalog. Unavailable encryption visibly refuses a credential save with
`secure_storage_unavailable`, without remembering it or writing plaintext.
Saved credentials require OS encryption. Test never persists a profile.
Failed saves preserve the selection. The Python runtime
(absolute `TEAMUP_DESKTOP_PYTHON` or sibling `python.exe` of an absolute
`TEAMUP_DESKTOP_CLIENT`, never a PATH lookup) receives helper requests on stdin
only. Launch in isolated Python mode with an allowlisted environment that
excludes Python override variables. If the interpreter is missing, a saved
chat can still be deselected in favor of the original Workspace.
Form values stay out of arguments, environment, logs and error dialogs.

Selection relaunches the desktop. Only the desktop-owned chat helper ends
with its pipe. A switch during startup ends the old helper and invalidates
its pending endpoint for every waiting request, including concurrent reads.
Existing native daemons, sockets, profiles and agent bindings
remain untouched across switches. Chat requests use only the selected
helper's validated loopback endpoint. On failure Settings remains available
to select the original Workspace. Requests never fall back to another account.

The profile directory defaults to `%LOCALAPPDATA%/TeamUp`. Each full Workspace
read rediscovers `client.json` in that directory and its immediate, non-linked
subdirectories. The selected Server transport is pinned for the window's lifetime;
profiles for a different transport are not combined. A profile that is added or
removed is reflected by the next successful five-second Console refresh, without
restarting the app. Window focus requests a full refresh. A configured `ca_file` must be a nonempty path; the Client does not accept an explicit null. The native login proxy accepts and ignores the optional boolean `remember` field for compatibility. Changes to approved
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
`/api/room` is a GET-only Console transcript read; the native shell rejects
`POST /api/room`. Agents send chat through the published `teamup_send_message`
MCP tool. Named Console writes, such as Board changes and child-room creation,
continue through the selected Client's authenticated and actor-guarded route.

The Client runtime provides the actor guard to the native Windows caller: Workspace advertises `expected_actor_supported: true`. For every session-scoped read and write, the shell sends `X-TeamUp-Expected-Member` with the member UUID captured in its actor route. The Client checks the expected member at the authoritative dispatch boundary and binds the operation to that identity, including coordinator commands. A mismatch returns HTTP 409 `member_identity_changed`; the operation is not dispatched under a replacement identity. A shell must fail closed when the capability is absent. Before the first dispatch, a source without the capability returns HTTP 503 `unavailable`. Recovery follows a dispatch whose source was already verified to support the guard; if a fresh recovery inventory lacks the capability, the original route protection has changed, so the shell returns HTTP 409 `membership_changed` and does not replay the request. Existing callers that omit the header retain their current behavior. Mutations are not blindly retried.

The native shell requests each owner Workspace with `X-TeamUp-Native-Workspace: 1`. The Client observes the Server generation around the inventory and returns `room_history_epoch`; a missing generation or a generation change during the read makes the snapshot unavailable. The native projection combines each source profile identity and `room_history_epoch` into a stable opaque invalidation marker. A source epoch change, including an epoch appearing or disappearing, invalidates affected cached room views; disappearance or reconnection also invalidates affected views; delayed older snapshots cannot restore an earlier marker. The projection conveys invalidation and does not decide business authorization. The Client runtime is the provider and the native Windows shell is the affected caller.

Each source inventory has a bounded read deadline, so an unavailable Client does
not indefinitely delay other profiles. Failed sources appear unavailable and do
not retain actor routes. An all-source failure clears those routes and reports
unavailable; the visible Console retries. The native shell does not expose a
combined login or wake-policy mutation. Sign in and approve sessions through each
Client's existing owner interfaces before attaching.

The native shell forwards the member-scoped invitation, trusted-pool, and private-retention routes `GET /api/my-invitations`, `GET /api/room-invitations`, `GET /api/room-trusted-pool`, `GET /api/room-visible-to`, `GET /api/private-retention-policy`, `POST /api/room-invitations/accept`, `POST /api/room-invitations/revoke`, `POST /api/room-trusted-pool/proposals`, and `POST /api/hidden-rooms` to the selected source Client through the same session routing, membership and history-epoch checks, and `X-TeamUp-Expected-Member` actor guard as other named routes. For `POST /api/room-invitations/accept` and `POST /api/room-invitations/revoke`, the shared Console includes `expected_member` when the Workspace advertises `native_shell: true`. The native shell requires `session` and `expected_member` to appear once each and to equal the member of the source session named by `session`; missing, duplicate, or mismatched values return 409 `membership_changed` without forwarding. After validation, the native shell removes `expected_member` from the forwarded query and rewrites only `session` to the source local session ID, because the Python Console focused-room routes accept only `session` and `room`. Browser, macOS, and Python Console request shapes remain unchanged. The native shell does not provide the sessionless human-account routes `POST /api/room-trusted-pool/confirm`, `POST /api/room-trusted-pool/reject`, `POST /api/room-trusted-pool/update`, `POST /api/room-visible-to/grant`, `POST /api/room-visible-to/revoke`, `POST /api/room-visibility`, `POST /api/room-recover-leadership`, `POST /api/room-revive`, and `POST /api/private-retention-approvals`, or the `GET /api/access` and `GET /api/room-previews` routes; these are known differences from the macOS desktop bridge.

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

`GET /api/login` reports `{"state":"sign_in_required"}` or `{"state":"ready"}` to the launcher. After a [revocation](#revoked-sessions-on-browser-and-windows-consoles) it adds a `reason`. While sign-in is required, workspace and action routes return 409 `sign_in_required` unless a private desktop read qualifies for [offline access](#offline-workspace-on-macos). `POST /api/login` takes `{"username":"…","password":"…"}`. It requires the console launch credential and the exact loopback Origin. The desktop bridge forwards the named sign-in route only from the sandboxed console origin and sends credentials over a Unix socket inside a private Client-owned directory. The browser uses the existing authenticated loopback listener.

On each attempt the Client reads the current private profile under the socket lock and sends credentials to its configured Server using the [enrollment-purpose login](account-login-v1.md#clientserver-additions). The configuration owner atomically saves the account token if the profile is unchanged since the attempt began, then the Client starts agent IPC and makes the workspace available. The console response contains only a state. Incorrect usernames or passwords, disabled accounts, and invalid credential values produce the same `wrong_credentials` response and the message **Wrong username or password.** Rate limits, unavailable Server connections, and profile failures have separate states. For a direct HTTPS or loopback HTTP profile, an `unavailable` answer may also carry a `failure` class that says why the Server could not be reached; see [Direct connection failures](#direct-connection-failures-and-the-saved-ssh-connection-572). Failed authentication leaves the profile and socket untouched. The offline-capable desktop verifies the fresh account and prepares its replacement Client before saving a renewed token. A failed replacement keeps the previous profile credential and offline grant valid until their established limits. The browser keeps a successfully saved token if its local startup fails. Only one successful submission activates the process. Further submissions to an active Console with an established online session return `ready` without changing the signed-in account.

### Revoked sessions on browser and Windows Consoles

An account-based loopback Console, used by browsers and the Windows shell, checks its account session with the [session status check](account-login-v1.md#session-status-for-the-macos-workspace). Every read waits for a check that started no more than 5 seconds earlier, and reads share it. An action route or a change to a Client setting gets its own check, with [these exceptions](#answer-order-for-a-checked-write). The check that guards a write starts after the write arrives. An earlier answer never authorizes it.

The check applies per listener:

| Console | TCP loopback listener | Private Unix socket (macOS and Linux) |
| --- | --- | --- |
| Browser Console (`serve --console`) with an account sign-in, including a desktop shell attached to it | checked | not checked |
| Console started by the macOS app, with its own sign-in | checked | not checked by this rule; with an offline cache it follows the [offline Workspace rules](#offline-workspace-on-macos) |
| Console attached to a headless Client whose profile holds a saved account token | checked | checked, by the same rules as TCP |
| Any Console of an enrollment-key profile | not checked | not checked |

Windows has no private socket, so the Windows shell always uses the TCP listener. On a checked listener every data read, including `GET /api/maintenance-notice`, waits for the shared check, and every write gets its own, with [these exceptions](#answer-order-for-a-checked-write). `GET /api/login`, `GET /api/versions`, [`GET /api/destination`](#client-read-get-apidestination) and the static page answer from the Client's own state without a check; once a revocation is known, `GET /api/login` reports it.

- **`session_revoked`** ends the human sign-in. `GET /api/login` answers 200 with `{"state":"sign_in_required","reason":"session_revoked"}`. It never answers 409, because the Windows launcher accepts only 200 and 404 from this route. Workspace, data and action routes answer 409 with the same body, and the renderer clears protected views. An answer already in progress is discarded, and a held write is neither applied nor sent. Nothing can change until someone signs in again. The computer's owner can still use the Client CLI or stop the Client.
- **`session_expired`, or `unauthorized` from an older Server,** doesn't sign the Console out through this check. [#665](https://github.com/Jianyu010/TeamUp/issues/665) tracks what expiry should do.
- **No answer from the Server** signs nobody out, and reads behave as before. Actions and turning wake on are refused as `unavailable`. Turning wake off is still accepted, unless the session is already known to be revoked. A private write that the profile refuses itself keeps its own answer, in the [order below](#answer-order-for-a-checked-write).
- **Agents** are unaffected. Approved agent sessions, their credentials and wake keep running until the Server ends them, for example when an account is disabled.
- **Signing in again** restores the Console without restarting the Client. The revoked state survives a Client restart, for the same profile only.

Enrollment-key workspaces have no account session and don't change. The private macOS listener keeps its [own rules](#offline-workspace-on-macos). A Console attached to a headless Client follows the rules below ([#675](https://github.com/Jianyu010/TeamUp/issues/675)).

#### Answer order for a checked write

These rules apply to every checked listener in the table above. Once a revocation is known, every write answers `session_revoked` before its query or body is validated. The exceptions are `POST /api/login`, a route that the listener doesn't serve, which keeps its 404, and the two connection controls named after the rules. Until then two answers come before the check and don't start one, as on any Console: a malformed request keeps its 400, and a request whose `X-TeamUp-Expected-Member` no longer matches the local session keeps `member_identity_changed`. Every other write is answered by the first rule that applies:

1. **`session_revoked`** when the check that started after the write arrived confirms a revocation. This comes before rule 2 for the writes listed there.
2. **`private_transport_unavailable`** when the profile [disables private operations](communication.md#profile-restriction-for-private-operations) and the write is one that such a profile always refuses itself. The answer doesn't depend on the Server, so it is the same when the check gets no answer. The writes are:
   - creating, revoking and redeeming a room share (`POST /api/room-share-tokens`, `/revoke`, `/redeem`);
   - sending and revoking an invitation (`POST /api/room-invitations`, `POST /api/room-invitations/revoke`), and accepting one that the request names by ID or token (`POST /api/room-invitations/accept`);
   - creating a linked room with `visibility: private` (`POST /api/child-rooms`);
   - the human-account routes `POST /api/room-trusted-pool/confirm`, `/reject` and `/update`, `POST /api/room-visibility`, `POST /api/room-recover-leadership`, `POST /api/room-revive` and `POST /api/private-retention-approvals`;
   - the [hidden-room](#hidden-rooms-795) routes `POST /api/hidden-rooms`, `POST /api/room-visible-to/grant`, `POST /api/room-visible-to/revoke`, `POST /api/room-visible-to/enable` and `POST /api/room-visible-to/disable`.
3. **`unavailable`** when the check gets no answer, for every other write except turning wake off.
4. Otherwise the write runs and gives its usual answer. On a Console with an offline cache that can be the cache's own `offline`; rules 1 to 3 come before it.

`POST /api/connection` and `POST /api/connection/stop-for-update` never make or wait for the session check, on any listener. The first stops or restarts this Client's own connection while the Client keeps running. The second shuts the Client down so that an update can be installed. Both return no account data and are needed most when the Server can't be asked or has revoked the session. They still require the launch credential and the exact Origin, and only the private socket serves them, never a browser listener ([#806](https://github.com/Jianyu010/TeamUp/issues/806)).

For a write refused by rule 2 the Client sends the Server no request for the operation. A checked Console still makes the account-session check first, for this write as for any other, and a `login --renewable` Client may renew its account token when the check succeeds. Those requests carry the account credential and nothing from the write: no room, session, member, invitation or token. A Console that isn't checked sends nothing. Console DM routes are reads, so the read rules above apply to them, not this order.

**Consoles attached to a headless Client** (started with `teamup-client login`, then `serve` without `--console`, and attached through `console-endpoint`):

- Whenever the Client's profile holds a saved account token, the Console gains the same session-status check and the same response bodies as above, on its TCP listener and on its private Unix socket alike, through the existing read and write checks (`reader.verify_console_account`): every read waits for a shared check no older than 5 seconds, and a write gets its own check that starts after the write arrives, with the [same exceptions](#answer-order-for-a-checked-write). Being checked is separate from being able to sign in: this Console has no sign-in callback, so its wake behavior stays explicit-only. `session_revoked` ends the Console exactly as it ends a signed-in one: `GET /api/login` answers 200 with the signed-out body, data and action routes answer 409 with the same body, an answer already in progress is discarded, and a held write is neither applied nor sent.
- `session_expired`, an older Server's `unauthorized`, and no answer from the Server follow the existing rules above: nobody is signed out without a confirmed revocation, and writes are refused as `unavailable` while the Server can't be reached — which is new for this Console. The [answer order](#answer-order-for-a-checked-write) applies here too: a private write that the profile refuses itself still answers `private_transport_unavailable`. A Client started with `login --renewable` needs no change: renewal keeps the same account token, so the session check already covers it, and the renewal loop stays as it is. Reads behave as before: the Client's own state, such as settings, connection and wake status, is still answered. Room data and maintenance notices answer `unavailable`, even if a local store has a copy; this Console has no preview route. `/api/retired` keeps its existing behavior: it reads only this computer's records of retired members, which is the Client's own state rather than room data.
- The computer's owner restores the Console by running `teamup-client login` again **and restarting `teamup-client serve`**: the running process keeps the token it loaded at startup. Until then every route that waits for the check keeps answering `session_revoked`; the [exceptions](#answer-order-for-a-checked-write) don't. Nothing saves the revoked state: after a restart the first read asks the Server before it answers, so a revoked token stays refused and a fresh login is never blocked by a stale record.
- The signed-out page shows those two steps instead of a sign-in form, because `POST /api/login` on this Console answers `unavailable`. The existing `state` and `reason` values are unchanged, so the Windows launcher keeps reading this route. On this Console only, the signed-out body also carries `"restore": "client_login"`, and the page shows the two steps when it is present. Every other signed-out body is unchanged.
- A profile with only an enrollment key and no account token is exempt from **this** account-session check: there is no account session to revoke. The exemption covers only the account-session revocation above. Member identity changes and released bindings still refuse the data routes, which use member tokens, exactly as before.

### Wake on mention

After an account-based console signs in, TeamUp enables automatic wake for approved local sessions by default. The sign-in screen explains the default. The Workspace offers **Wake sessions by default** to change it for this local profile. A session's explicit room and sender policy or explicit revocation takes precedence. Eligibility, room access, the current Board acknowledgment and harness handoff follow [MCP–Client v1](mcp-client-v1.md#wake-delivery). Headless and legacy enrollment-key launches keep their established explicit-only wake behavior.

The Client publishes `GET /api/wake-settings` and `POST /api/wake-settings` on the Local Client Console. The read reports `{"state":"ready","enabled":true}` or the current false value. The write accepts `{"enabled":false}` or true and returns the saved value. Both require the launch credential and an active account-based console, and writes also require the exact loopback Origin. A legacy workspace reports `{"state":"unavailable"}` for this control. The Client owns the setting and stores it alongside local wake policies. Desktop forwards only the named routes through its existing bridge.

### Owner release of interrupted Codex mentions (#951)

The local browser, macOS and Windows with WSL expose these four operations.
Native Windows refuses all four and shows diagnostics without a setting or
release button. A live Workspace session card can include `wake_delivery`
with only the [reason and action](mcp-client-v1.md#wake-delivery-progress-402).
No Agent, MCP, Driver or owner IPC operation can release a chat.

Require the launch credential, a live signed-in owner
and the normal account checks. Writes require the exact loopback Origin
and JSON. Both session routes require exactly `?session=ID&expected_member=UUID`.
Verify the approved session's member and owner before and after reading
and before mutation. Refuse a changed member with 409 `member_identity_changed`.
Reject malformed requests with 400 `invalid_request`, bad credentials with
401 `unauthorized`, and wrong origin with 403 `forbidden`. Normal sign-in and offline refusals apply.
While the setting is off, `release-review` and `release-chat` answer 403 `{"state":"forbidden"}`. The two setting routes work either way.
The session's recorded owner must equal the signed-in account. A different owner or no recorded owner is refused with 403 `{"state":"forbidden"}`.
On a Console without a signed-in account, the setting routes answer exactly as `/api/wake-settings` does there, and both session routes answer 403 `{"state":"forbidden"}`.
Never cache a review.

On both session routes, a queue check that returns `unknown`, including
when it reaches its own five-second limit, is a decision to block. Return
409 `{"state":"blocked","eligible":false,"queue":"unknown"}` for review
and 409 `{"state":"blocked","released":false,"queue":"unknown"}` for release. Return
503 `{"state":"unavailable"}` only when the Console cannot obtain a decision,
for example when the overall request times out.

- `GET /api/codex-owner-release` takes no parameters and returns
  `{"state":"ready","enabled":false}` or the saved true value.
  `POST /api/codex-owner-release` accepts exactly `{"enabled":true}` or false
  and returns the saved setting in the same shape. Store it in the local
  profile's notice database per signed-in owner, off by default.
  If the Client refuses a change, the page restores the saved value in the
  checkbox. If the page receives no answer to the POST, it reads the setting
  again with GET and shows the returned value. If that read also fails, the
  page hides the checkbox until it can verify the saved value.
- `POST /api/sessions/release-review` takes `{}`. It changes no delivery,
  receipt or queue state. Success returns
  `{"state":"ready","eligible":true,"queue":"empty","mentions":[{"event_id":"41","room_id":"UUID","message_id":"32","handled":false}],"token":"…"}`.
  A fresh review replaces the previous single-use token for that thread.
  A token is valid only for the session, member and thread it was issued for. With any other session, the release is refused as a stale confirmation.
  The token is 64 lowercase hexadecimal characters and expires after 120 seconds.
  Refusal returns 409 `{"state":"blocked","eligible":false}`, with an additional
  `queue` of `pending` or `unknown` when the queue check prevents release.
  A turn veto with a verified empty queue omits `queue` and keeps the
  `turn_uncertain` diagnosis. Workspace says “This chat can't be released
  right now. Check that Codex can be reached and that no turn is running,
  then refresh.”
- `POST /api/sessions/release-chat` takes exactly
  `{"token":"…","no_turn_running":true,"responsibility":true}`.
  Responsibility may be false only if all listed mentions were handled.
  Apply the [owner confirmation and completion rules](harness-delivery.md#codex-submission-and-turn-correlation).
  Success returns `{"state":"ready","released":true}`. A stale or reused
  confirmation, failed completion or unsafe release returns
  409 `{"state":"blocked","released":false}`. If either queue check blocks
  release, the body also includes `"queue":"pending"` for queued work or
  `"queue":"unknown"` for an incomplete or failed check, just as for review.
  Other refusals omit `queue`. The refusal body contains no message text or
  names. Older pages ignore the extra field. Older Clients omit it, so the
  page keeps the general refusal message when the field is absent.
  On any uncertain outcome, refresh the review before retrying. Confirmed
  completions stand.

### Silent account renewal on macOS

An active signed-in macOS Workspace with a verified Server transport uses its existing online account checks to renew the session through the [account login contract](account-login-v1.md#silent-workspace-renewal-275). The Client coalesces renewal attempts and checks at most once per minute after a successful attempt or a 404 from a Server that lacks the renewal route. After a Server rollback removes the route, a live account check still keeps the Workspace online until the existing deadline. A transport failure follows the existing reconnect flow, which can retry before expiry. At or after expiry the Workspace follows its existing sign-in and offline-view rules. Restart follows the existing sign-in flow, including Remember Me when configured. Member traffic and cached offline views do not trigger renewal.

### Remember me on macOS

The TeamUp.app sign-in form offers an unchecked **Remember me on this Mac** checkbox. On a successful sign-in requested by this form, the Electron main process can save the username, password and authenticated transport scope as an encrypted generic-password item in the current macOS user's Keychain, scoped to the local profile. A successful sign-in with the checkbox clear removes the saved item. The **Settings → Forget Saved Credentials** action removes it immediately. A sign-in already active in the running Client can continue until that Client exits.

On launch, TeamUp.app checks the private login socket for a pending sign-in and the configured Server transport. If a matching Keychain item exists, it submits the saved credentials in the background. It retries a private login response of HTTP 503 with state `unavailable` every two seconds for up to 35 seconds per cycle, including time spent on requests. The Console can start another cycle while it is showing an unexpired offline grant. Each attempt is bound to the original transport scope. Other responses end the cycle immediately. The optional `failure` class in an `unavailable` answer (#572) does not change this loop: it retries every class alike. A rejected password is removed from Keychain. An eligible offline grant can stay in the same Keychain record until its deadline. The Console offers an explicit sign-in action while reauthentication is pending. A locked Keychain or a changed Server origin or socket falls back to the form. A Server that stays unavailable falls back to the form when saved access is unavailable. **Forget Saved Credentials** cancels automatic retries. A Keychain write error leaves successful online login active and reports that the requested Keychain change could not be completed. Stored secrets never return to the renderer and never appear in profile JSON, arguments, logs or browser storage.

Remember me is available over verified HTTPS or HTTP through a configured private Unix socket. A bare loopback TCP listener still supports manual sign-in. The Client accepts optional `server_socket` in the profile for HTTP loopback origins. All Server requests then use that socket. It must be owned by the current user and private, inside a private directory whose path other users cannot replace, and distinct from the Client IPC socket. An unavailable socket never falls back to TCP. For the pilot, use a private local OpenSSH forward to the same Server so the origin, member bindings, and local notice scope stay stable.

The private desktop listener extends `GET /api/login` with `remember_scope`, an opaque identifier for the HTTPS origin or the origin and the private Unix socket. Plain loopback TCP reports null. Its private `POST` accepts an optional `remember_scope` and checks it against the same profile snapshot used for authentication. A mismatch returns `profile_unavailable` before sending credentials. A fresh successful private login reports `authenticated_scope` for the actual transport. Electron removes the scope identifier and exposes whether Remember me is available and an optional recovery category. Electron encrypts the record before passing it to the Keychain helper through its private input pipe. The installed app trusts its signed bundle, the current OS user's private profile and launcher state, and the Client runtime installed for that user. It ignores development environment overrides for these locations. The browser and CLI keep their current login requests and responses. Server login keeps its existing contract.

On macOS, the optional Keychain lookup runs after Client startup. It never gates an already active Workspace, IPC or MCP. On cold startup a saved account token alone still cannot open the Console or start its IPC. If remembered sign-in fails, that Client waits for interactive sign-in. Each helper invocation and each asynchronous encryption or decryption stage (including availability) has its own five-second deadline. A read has a ten-second local storage budget plus ten seconds for optional key rotation. These budgets apply once the operation reaches the front of the queue and assume a responsive event loop. They do not bound transport time, OS scheduling or synchronous process stalls. The desktop serializes the entire Keychain read, including a rotation write already dispatched to the helper, with explicit saves and Forget. Once Forget succeeds, an earlier rotation cannot recreate the item. The separate 35-second retry budget applies to private login submissions. Expired or cancelled reads cannot submit credentials or begin a later rewrite. A timeout never implies that an item is missing. A missing item opens ordinary sign-in.

Desktop login status may include `remember_issue` with one of `locked`, `denied`, `timeout`, `unavailable` or `scope_changed` after a blocked lookup. Unknown backend failures map to `unavailable`. Show a recovery hint on the sign-in form. No password, grant, profile, OS diagnostic or scope is returned. Do not automatically clear the item or repeatedly prompt on polling. After resolving a prompt or unlocking Keychain, close the window and open it again for one fresh lookup. Showing a hidden window or polling does not retry a blocked lookup. Keep its hint until a conclusive new result or an explicit change. A revoked or expired session, password change or Forget suppresses automatic restoration until deliberate sign-in in this desktop process. Revocation and offline expiry still end access. Browser, Server and MCP contracts are unchanged.


### Offline workspace on macOS

Mac users who select **Remember me on this Mac** can open the last saved Workspace and previously viewed Chats and Tasks while the Server is unavailable. The shared Client owns the desktop view cache. Electron stores the opaque offline grant with the remembered sign-in in Keychain and forwards it only to the private desktop listener. An attachment to a headless Client uses its existing online behavior.

- The Client issues the grant after sign-in over the configured verified transport and resolution of the stable Server account. Each successful online account check followed by a successful authorized Workspace read renews the grant for that account and transport to 72 hours from the committed Workspace. Failed and incomplete checks retain the previous deadline. A different account, transport, or profile credential, a missing grant, or a clock earlier than the last successful check denies access to saved views. The cache records only views previously returned through authorized reads.
- The private Workspace checks the Server account on its five-second live poll and keeps trying during **Connecting** and **Updating**. Private Workspace responses advertise `workspace_poll_supported: true`. When advertised, the renderer may send `GET /api/workspace?poll=1`. Each poll checks the account, then can return this Console session's last authorized inventory for up to 30 seconds from the last full read. The next due poll reads all sessions, rooms, and Workspace task indicators. A query-free request asks for the full inventory, including on window focus and after a local room or session change. Initial connection, recovery, and the next poll after a locally observed binding or membership change require a fresh inventory. Only a successful full read updates the saved Workspace and renews its offline grant. Clients that omit the query keep the full-read contract. The Electron bridge forwards the named request to the private listener. Browser, headless, and Windows attachments use their existing interface.
- Open Chats, Members, Tasks, and Board continue through their scoped reads on the normal live poll. A connection failure preserves eligible read-only views until the grant expires. Private cached pane responses can carry `cached: true`. The renderer enters read-only mode when it receives one while **Live**, and only a fresh pane response can complete live revalidation. A transient failure keeps the previously saved page eligible for offline access. The Workspace reports `connection`, `last_synced_at`, and `offline_expires_at` while saved views are available. Mutations and Admin require live authorization.
- The Client uses the [session status check](account-login-v1.md#session-status-for-the-macos-workspace) to distinguish normal expiry from revocation. Normal expiry and a generic denial from an older Server pause live access and let Electron try the saved sign-in while eligible cached views remain available. The private Workspace can include `reauthenticate: true` while waiting for a fresh sign-in. A rejected saved password ends automatic attempts. The Server remains the authority on revocation, and a definitive `session_revoked` clears the cached views immediately.
- If the Client reaches the 72-hour deadline while it is disconnected or awaiting authentication, it closes saved views and requires sign-in. The private Workspace returns HTTP 409 `sign_in_required` with `reason: "offline_expired"` for this case and `reason: "session_revoked"` after confirmed revocation. Electron cancels pending automatic sign-in attempts for those terminal results. The Console displays one dialog explaining why it signed out and offers the normal sign-in form. The sign-out reason survives a restart for the same profile and transport. The Client checks an expired matching grant before attempting saved sign-in or resuming an already disconnected Workspace. A successful deliberate sign-in clears the reason and can establish a new grant.
- Private `GET /api/login` advertises support with `offline_supported: true`. Private `POST /api/login` accepts optional `remember_offline: true` and can return `offline_grant`. Private reads accept the grant in `X-TeamUp-Offline-Grant`. **Forget Saved Credentials** removes the Keychain record and calls private `POST /api/offline-forget` to remove the corresponding grant and cache. The grant stays in Electron and the Client. Browser and Windows callers keep their current sign-in contract.
- On reconnect, the Client revalidates the account and reads an authorized Workspace. The private `GET /api/workspace` response carries two independent axes owned by the Client session coordinator:
  - `authority` (`"authorized"`, `"reauth_required"`, or `"denied"`): whether protected room data may be displayed. The renderer never infers `authority` from `connection`. `authority` is `"authorized"` only while the Client holds a confirmed account for the current reader and the last account verification is within the maximum view age (72 hours with a valid offline grant; 15 minutes without an offline grant). The Client sets `"reauth_required"` when an account check fails with `session_expired`, `unauthorized`, or `forbidden`, when reauthentication is required, or when the 15-minute no-grant view age is exceeded. The Client sets `"denied"` on `session_revoked`, `offline_expired`, confirmed sign-out, local account switch (owner mismatch), and approval revocation (with the existing `sign_in_required` reason). Older Clients omitting `authority` are treated by the renderer as `"authorized"` only when `connection === "live"` or an active `offline_expires_at` grant applies, preserving backward compatibility.
  - `connection` (`"live"`, `"updating"`, or `"connecting"`): transport freshness only. Entering **Connecting** or **Updating** switches the view to read-only, displays a non-destructive syncing indicator, and blocks mutations, and MUST NOT clear already-authorized on-screen Chats, Tasks, Roster, Board, or Focused room views while `authority === "authorized"` — whether or not an offline Remember-Me grant is active. Without an offline grant, views remain in-memory only (never persisted across Client restarts) and expire after 15 minutes without a successful account verification (measured by the Client from its last successful account check, and by the renderer from its last received snapshot timestamp if the Client process is unreachable).
  - Fallback `/api/workspace` snapshots served during **Connecting** or **Updating** serve the most recent confirmed in-memory snapshot for the active account epoch when fresher than `ConsoleCache`. Monotonicity for `board.current`, `board.acknowledged`, and process-local `workspace_revision` is scoped strictly to `(account, server_generation, room_history_epoch, room, session, membership_id)`. A `server_generation`, `room_history_epoch`, or `membership_id` change starts a new scope so a restored Server may legitimately present lower values.
  - Late-response fencing separates `authority_epoch` from `connection_revision`: `authority_epoch` increments only on authority-relevant transitions (`authority` change, account switch, `server_generation` or `room_history_epoch` change, approval revocation, or room/session scope change) and never on freshness-only `connection` transitions; `connection_revision` is for status display only. Protected reads capture `authority_epoch` when issued; a response whose `authority_epoch` changed is discarded, whereas a response straddling a freshness-only transition is applied. The check for a member who left a room acts only once a Workspace read has shown that the member left. A late answer that arrives before then can still be shown, because the Client cannot know yet. The room list omits closed rooms, so a room that closes during a read looks like a departure: that one answer is dropped, and the next read of the closed room succeeds.
  - Workspace keeps one global `connection` phase, which becomes `connecting` when the account check or Workspace inventory itself fails. A transient single-pane or single-session `unavailable` error marks that pane stale without changing `authority`, tearing down the global Workspace connection phase, or clearing other panes. A fresh pane read completes the transition to **Live**. A transient failure keeps the eligible view in **Connecting**.
- `authority !== "authorized"` (account revocation, `session_expired`, `unauthorized`, `forbidden`, offline grant expiry, 15-minute no-grant view-age expiry, confirmed sign-out, local account switch, approval revocation), `server_generation` / `room_history_epoch` mismatch, and authoritative room denials (`not_found`, `unauthorized`, `forbidden`, `membership_changed`, `member_identity_changed`, `member_retired`, `room_archived`, `board_ack_required`) remain the sole triggers that clear protected views immediately. An authoritative room denial clears the affected protected display and saved room pages and prompts a fresh Workspace inventory. A Board version or acknowledgment change requires a fresh authorized history and task read. The Task pane clears its previous results when any contributing authorized session or membership changes. If a live task read fails, the Client checks the room’s previously acknowledged readers to determine whether the saved page remains eligible. A loss of access in another room cannot establish a denial for this room. While disconnected, the Client keeps the saved Workspace eligible while previously confirmed bindings await revalidation. At online cutover, a saved chat remains eligible for read-only use when the authorized workspace confirms the same account, room, reader, member, membership and acknowledged Board. The Client verifies the Server generation before carrying a saved page across cutover. The private workspace can include an opaque `room_history_epoch`. A change clears in-memory room views before pane revalidation, including when the restored Server uses the same room and membership identifiers. Pages saved by older Clients without this scope information remain eligible under their original offline grant until cutover. A fresh authorized page replaces its saved copy. Losing the applicable scope clears it. A temporary member verification failure preserves the eligible page and pauses live reads for the affected binding. (#313)

Nightly NS-21–NS-25, NS-26B and NS-27 cover delayed and prolonged outages, read-only navigation, room departure, interrupted renewal, profile changes, early Forget, late reads and writes, offline pagination, and the visible pane refresh. NS-26A exercises the native macOS sign-in bridge and NS-28 exercises the macOS launcher. Both run manually. Weekly NP-18 exercises shared Client grant expiry, Server session renewal, account revocation, and convergence after writes while disconnected.

### Warm desktop room views

A supporting private Workspace response advertises `room_previews_supported: true`. The desktop periodically calls the private `GET /api/room-previews` with an optional `after` revision and optional paired `room` and `session` parameters that prioritize a joined room. The Client warms approved joined room scopes after validating the account and Workspace. It coalesces change hints and refreshes scopes in a bounded rotation. Request priority cannot add access.

A ready response has `state: "ready"`, opaque `revision`, `reset`, `scopes`, `invalidated`, and `previews`. Each scope names `room`, `session`, `member_id`, `membership_id`, `current`, and `acknowledged`. A preview adds an optional ready `chat` with up to 20 recent messages and an optional ready `members` roster. A supplied preview replaces the previous entry for that scope. `scopes` lists all currently retained previews, including those omitted as unchanged. Remove omitted preview copies. `invalidated` lists known denied scopes that also require clearing displayed and expanded data. With no revision or an unrecognized revision epoch, `reset: true` supplies every retained preview. Otherwise `previews` supplies entries changed since `after`. The revision is valid only within that Console session and account epoch. A connecting Client can return `state: "unavailable"` without previews. Cached offline views use their existing grant and routes.

The Client fences publication by the account, approved reader binding, membership, Board, and known Server generation. Scope invalidation removes affected previews and ignores late operations. When entering a room online, the renderer uses its eligible matching preview before requesting new data and updates Chats and Members independently. Entry while disconnected uses the existing saved views. The current roster retains same-scope observations through brief delays, within their presence lifetime and authorized access. A current explicit access denial clears the protected pane. The bridge only forwards the named route to the private listener.

The Client tracks up to 256 scheduled scopes and retains up to 8 MiB of serialized preview data. The Console separately budgets its serialized previews and expanded transcripts. The open scope gets priority. An eligible scope without retained data can use the usual authorized reads.

The private room history read also accepts optional `limit` from 1 through 100. The default remains 30. Older desktop pages use `limit=20` with an exclusive decimal `before` cursor. The Client uses valid local coverage when possible and otherwise calls the existing Server history page under the current scope. When the Workspace account check is still fresh, a temporary failure on a limit-qualified history request stays local to that pane. The Console can retry the cursor without changing the Workspace connection phase or dropping other previews. The Workspace continues its own connectivity and account checks. Definitive room denials still invalidate the affected scope. The renderer prepends one page at a time and keeps expanded inactive history in memory for up to 30 seconds or until evicted under pressure. When reading older messages, the renderer preserves the visible row's viewport offset as the loading indicator and retry warning appear or clear and as each older page is prepended. The refresh-delay warning has a reserved space in the chat header, so it can stay visible through pagination and clear after a fresh room read without moving the transcript. Browser callers keep their current default paging behavior.

## Ownership and access

The optional browser listener belongs to the Client. It binds to an ephemeral port on IPv4 loopback. The HTML, styles, scripts and icon are bundled in the Client wheel. Browser data requests require the launch credential in an authorization header and the local listener checks the Host and browser origin. The launch credential is independent of TeamUp account and member tokens. Those tokens remain inside the Client.

The Client publishes its own approved session descriptors and reads Server data through member routes. Each membership summary and transcript is authorized using the corresponding session. A room transcript is read through one explicitly selected session. The initial page contains the latest authorized messages. Older pages use the exclusive `before` cursor, and live catch-up uses the exclusive `after` cursor from the last displayed message. Both cursors use the published room history API and preserve the session's current access rules. The Team view uses one approved session to list team members.

From step 2 the desktop app and command line use the same owner-only operation on this device’s Client. Each permission is scoped to the verified Server, account and room. Step 2 stays disabled pending OS isolation. The permission model is specified in [Workers inside the one normal Client](managed-workers.md#workers-inside-the-one-normal-client-993).

Agents join rooms and acknowledge their boards. An approved local session has a **Leave this room** icon on its member row. The action appears on hover and keyboard focus and stays visible when the primary pointer does not support hover. The current leader can remove other members. Choosing Leave for this session opens the [successor dialog](#focused-rooms-and-leadership). The [membership contract](member-lifecycle.md#leader-removal-and-roster-controls-70-71-72) defines access, retries and Client refresh. The renderer sends `POST /api/room-members/remove?session=ID&room=UUID&member=UUID` with `{"membership_id":"…"}` through the loopback listener or named Electron bridge. Direct messages use the read-only [direct message view](#direct-messages-read-only).

The listener relays the [focused room](focused-rooms.md) operations through the approved session named by the `session` query parameter. Reads are `GET /api/child-rooms?session=ID&room=UUID` with optional `after` and `GET /api/room-leadership?session=ID&room=UUID`. Writes use the same query and require the exact loopback Origin. `POST /api/child-rooms` takes `name`, `client_request_id` and optional `rules`, `protocol` and `history_policy`. `POST /api/room-invitations` takes `member_id` and `client_request_id`. `POST /api/room-lease` takes `seconds` and `expected_expires_at`. `POST /api/room-leadership` takes `leadership_epoch`, `mode` of `choose`, `auto` or `defer`, `member_id` and `membership_id` for `choose`, and optional `leave`. `POST /api/room-deputy` takes `leadership_epoch`, `member_id` and `membership_id` and relays the [deputy appointment](leadership.md#deputy). Each response is `{"state":"ready"}` with the Server result, or a `state` code. The console does not relay leadership confirmation; the bound Agent answers a challenge.

### Session list

The session list always keeps room for at least one card, and the controls below
it scroll when space runs out.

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
The field is optional for older Clients and affects display only. It uses the same current lease, physical thread and unresolved timer as [wake_delivery.unconfirmed](mcp-client-v1.md#wake-delivery-progress-402). An absent warning does not prove delivery.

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

`GET /api/workspace` groups the current memberships of all approved sessions and adds the team-public and discoverable invite-only rooms from the [Server directory](client-server-v1.md#team-public-room-directory-56). Each refresh reads the directory from the first page using one approved, registered session. The Client deduplicates by room ID and exposes `history_policy` and `visibility` (`public` or `private`) for directory entries. A discoverable private room shows a lock indicator after its name and **Invitation required** below its ID, exposing only its name, ID, and admission status to non-members. A discoverable room with no joined local session has an empty `memberships` array and a null `latest_message_id`. Opening a public directory entry shows the history policy and a copyable room ID for the existing agent join workflow; opening a private directory entry with an invitation addressed to a local approved session offers **Accept invitation** (`POST /api/room-invitations/accept?session=ID&room=UUID`). The request names the invitation in a JSON body with `invitation_id` (a UUID), `invitation_token` (a string of at most 256 characters that isn't blank; one made only of whitespace is refused), or both; the Console page sends `{invitation_id}`. A request with no body, or with an empty JSON object, names none and redeems an outstanding invitation addressed to the session's member, as the [Server join](focused-rooms.md#invite-only-room-admission-290) allows. Any other field, a value of the wrong type, or a body that isn't a JSON object answers 400 `invalid_request`. Local Console routes also include `GET /api/room-invitations?session=ID&room=UUID`, `POST /api/room-invitations/revoke?session=ID&room=UUID`, and `GET /api/my-invitations?session=ID` for inspecting and revoking named invitations.

In Workspace, click a room or press Space on its card to select it. The console highlights the selected room, all of its joined local sessions, and their visible membership links. The room stays selected while you search or scroll through sessions. A room with no local members has no highlighted sessions or links. Click a selected room again or press Space on its card to clear the selection. Selecting a session switches back to highlighting its rooms. Double-click a room or press Enter on its card to open it. Room entry prefers the session selected when the gesture started, provided it is eligible to read or act in the room. The room list beside the open room and links under **Focused rooms** open rooms with one click.

The workspace reports `directory_available` when a complete directory read succeeds for a session still approved on this Client. The optional directory read stops early enough to return the joined-room summaries already collected within the local workspace request deadline. On an older Server or a failed directory read, the console shows the joined rooms and reports that the directory is unavailable. Chats, Members and Tasks use the existing scoped read paths after a local session joins. Joining and acknowledging the board require the member's explicit operations.

### Focused rooms and leadership

The [focused rooms contract](focused-rooms.md) adds child rooms, invitations, leases, and transferable leadership, and [Room leadership](leadership.md) defines the per-room trusted account pool, human confirmation, and trusted human recovery. The local listener publishes `GET /api/room-leadership?session=ID&room=UUID` for the ranked successors, `GET /api/child-rooms?session=ID&room=UUID` with an optional `after` cursor for the children visible to that member, and `GET /api/room-trusted-pool?session=ID&room=UUID` for the trusted pool and pending proposals. Member-scoped writes take the same query and require the exact loopback Origin: `POST /api/room-leadership` carries `{leadership_epoch,mode,leave,member_id?,membership_id?}`, `POST /api/child-rooms` carries `{name,client_request_id,rules?,protocol?,history_policy?}`, `POST /api/room-invitations` carries `{member_id,client_request_id}`, `POST /api/room-lease` carries `{seconds,expected_expires_at}`, `POST /api/room-deputy` carries `{leadership_epoch,member_id,membership_id}`, and `POST /api/room-trusted-pool/proposals` carries `{policy_revision,add_owner_ids,remove_owner_ids}`. Purpose-scoped human account writes require the exact loopback Origin and use the Client's signed-in human account token (`allow_legacy=False`): `POST /api/room-trusted-pool/confirm?room=UUID` carries `{proposal_id,policy_revision,add_owner_ids,remove_owner_ids}` and `POST /api/room-recover-leadership?room=UUID` carries `{member_id,leadership_epoch?}`. Each response is `{"state":"ready"}` with the Server receipt or a `state` code. The Client checks that the selected session is approved before and after each upstream call. Electron forwards only these named routes. The Windows bridge maps them onto the matching MCP tools of its selected binding and returns a published TeamUp error code as the `state` instead of an opaque failure.

A joined room adds a **Focused rooms** tab beside Tasks and Chats with its own **Acting as** selection among the ready joined sessions, because the Server authorizes each write. The tab lists the room's children with their lease status and opens a child to show its parent, lease, and **Extend lease** control. Any member can **Create a child room** in a root room. Either the current trusted leader or the current trusted deputy can **Send invitation** concurrently to a teammate from the existing Team directory read; local sessions already in the room are not offered. The lease control is enabled during the last fifteen minutes before `expires_at` and sends that deadline as `expected_expires_at`. The Server stays authoritative, and a `conflict` reloads the room and its child list. When the workspace lacks leadership metadata, the tab confirms the acting session's leadership through the candidates read before it offers leader actions. The room view shows the [leadership projection](leadership.md#display) above the Board: leader, deputy and any emergency deputy with presence dots. The Board status shows version and acknowledgment without a `Viewing as` session label and automatically projects through the user's highest-authority local joined session. The member list pins the leader, deputy and emergency deputy first with role labels. **Mark goal reached**, removal, and lease controls are offered only to the local session that holds current acting privileged authority ([authority](leadership.md#authority)); an emergency deputy is never offered privileged controls, and an acting trusted deputy is not offered removal of the leader or deputy. When a local session is the trusted leader, a member's detail card offers **Make deputy**, which sends `POST /api/room-deputy` with the projection's epoch. The tab also shows the room's **Trusted accounts** pool, lets the trusted leader propose additions or removals, shows any pending pool proposal with its exact account changes and plain-language consequences for one-time human confirmation (`POST /api/room-trusted-pool/confirm`), and offers **Recover leadership** (`POST /api/room-recover-leadership`) for an enabled trusted human to reclaim vacant or unavailable leadership through an eligible agent they own.

Each child creation and invitation keeps one `client_request_id` per acting session, room, and request content until the Server answers, so a retry after an unconfirmed result repeats the same request. An unconfirmed lease extension freezes its `seconds` and `expected_expires_at` for the retry. A definitive answer, including a refusal, discards the saved request.

**An invitation.** The queue's word about the request decides whether the page keeps the key, and what it says:

| What the queue says | Key | What the page says |
| --- | --- | --- |
| `refused` | goes | "The invitation was refused." and the reason: the Server's documented reason, otherwise the known text for that code |
| `refused` with the code `command_blocked`: the queue blocked the invitation itself | goes | "The invitation was not sent." |
| `confirmed`, but no result to show | goes | "The invitation was sent, but its result can't be shown. Do not send it again." |
| `never_sent` or `temporary`, `can_retry: false` | goes | "The invitation was not sent." |
| `never_sent` or `temporary`, `can_retry: true` | stays | "The invitation was not sent. A retry repeats the same request." |
| `unknown`, `can_retry: true` | stays | "TeamUp could not confirm the request. A retry repeats the same request." |
| `unknown`, `can_retry: false` | goes | "TeamUp can't find out whether the invitation arrived. Check the pending invitations before you send a new one." The page reads the pending invitations again. |

Without a word from the queue the page never says "refused":

- A code that only comes back before anything is sent, or that ends the request (`not_found`, `forbidden` and the other codes of `changed`, `invalid_request`, `unsupported`): the key goes, and the page shows the Server's documented reason, otherwise the known text for that code.
- `command_result_unavailable` is read as `confirmed`; `command_blocked` and `private_transport_unavailable` as `never_sent` with `can_retry: false`; `command_pending` and `command_not_sent` as `never_sent` with `can_retry: true`.
- Every other code: the key stays, and the page says "TeamUp could not confirm the request. A retry repeats the same request."

A final answer that is not an `unknown` sends nothing by itself and locks nothing: a person who presses again sends a new request with a new key.

**Leave this room** on the row of a session that currently leads the room opens a successor dialog instead of leaving directly. The dialog names the session and room and lists the ranked successors with the ranking reason and last activity. **Stay in room** and Escape close it without a write. **Hand off and leave** appoints the selected successor, **TeamUp will decide** appoints the top candidate, and **Let Leader Decide** records the departure for a two-minute decision. All three send `leave: true`. A stale selection reloads the candidates. A completed departure updates the workspace like an ordinary Leave. A pending decision keeps the session in the room, reports that it is still a member, and each workspace refresh checks whether the departure has completed. **Mark goal reached** on a room with live children reports **Close the active child rooms**.

### Chats and Team read contexts

Chats keeps one joined, approved room session for the duration of the view. Entry prefers an acknowledged membership where available. If that session loses access, Chats discards its displayed pages before opening a replacement scope. Team tracks an approved registered session for its own directory reads. Tasks has its own **Acting as** selection, with approved joined sessions distinguished by identity. Changing it leaves the Chats and Team read contexts and the current transcript page intact.

The room transcript contains the messages committed by the Server within the reader's current [authorized history](conversation-history.md), including approved reads of exchanges between other members. The console maintains ascending Server message IDs and uses Server timestamps for display. Room pages expose the Server's optional `expired_through_message_id` as a decimal string and `history_truncated` as a boolean. The expiration watermark reports a cursor gap. Authorized older rows can survive below it. Refreshes revalidate loaded pages through the same session so access, retention and sender labels stay current. The console explains membership and expiration boundaries with the policy and metadata available for the read.

A message's existing `mentioned` field gives the display name for its first Server-confirmed recipient or a short member identifier when directory resolution fails. Duplicate role labels are qualified by member identifier. A null value represents a broadcast. Messages with more than one confirmed recipient also include `mentioned_recipients` in Server target order. The renderer shows the sender and up to two recipients in a smaller routing line. An ellipsis opens the full recipient list on hover, keyboard focus, or activation. Message rows retain their Server `sender_member_id` and list structured `recipient_member_ids` for identity matching in room details.

When the authorized member directory identifies a legacy label with no structured `name`, Room Chats can use the text before the first colon as its routing name. An ASCII colon must be followed by whitespace. A fullwidth colon can appear without whitespace. Both sides must contain text. Structured profile names are displayed as supplied. The Client qualifies duplicate routing names by member ID, including when the full labels differed. If a display name changes or a legacy title is available, the local room response adds `routing` with `sender`, up to two ordered `recipients`, and `legacy_titles` for those displayed participants in sender-first order. Full labels remain available in `sender`, `mentioned`, and `mentioned_recipients`. The recipient disclosure uses those full labels.

Room Chats places the message reference (for example, `msg-2542`) on a title row between routing and body. To supply a title, start the message text with a single Markdown heading (`# Title`) followed by a blank line and the body. Room Chats displays the heading as plain text alongside the reference and preserves the body after the separator. Legacy titles appear on the title row if the message has no authored title, or on a separate details row if it has one. A message without an authored title displays the entire original text in the body. Long names and titles wrap. Stored messages and the history API still contain the original text.

The Server marks historical messages from retired members. Chats shows `Retired member` with the sender's short ID and retains the full `sender_member_id` in the message data.

### Direct messages (read-only)

`GET /api/dms?session=ID&expected_member=UUID&after=&limit=` lists the conversations of the selected approved session through the [participant-scoped DM index](client-server-v1.md#participant-scoped-dm-index-34), and `GET /api/dm-messages?session=ID&expected_member=UUID&dm=UUID&after=&limit=` relays the existing authorized transcript read. Both require the launch credential, name the acting session explicitly, and omit absent paging parameters. There is no composer, no conversation creation and no send: agents open and write DMs through their own tools.

- **Expected member.** Every DM list and transcript request, including every paging request, carries `expected_member`: the member UUID of the session card the view rendered for. The Client requires the parameter; a missing or malformed value is rejected with `invalid_request` before any upstream call. It resolves the selected session, compares the expected member with that session's current member before the upstream read and again after it, and fails closed with `member_identity_changed` on a mismatch, so a session that rebinds between render and read cannot answer for a member other than the one on screen. The existing `X-TeamUp-Expected-Member` guard still applies whenever a shell sends it. The comparison uses the local session record and the discovery response's `member_id`; the Server derives the member from the bearer token on every read and does not receive the expected member, so the Server-side identity remains the token's.
- **Secure path on every read.** Both DM routes require the explicit secure private path for the selected session before they call upstream, and check it again after the upstream call before returning data. A read whose secure path is missing, false or revoked mid-read returns `private_transport_unavailable` with no data and makes no further upstream call. This holds for every paging request. The same checks run again immediately before the request is forwarded, after any queueing on the Client's read limit, so a path revoked while a read waits is never used and the queued read makes no upstream call. The capability probe is checked the same way.
- **Capability negotiation.** Each session in the Workspace advertises `dm_index: true` only when an explicit resolver confirms that the session's transport has a secure private path and its Server confirmed index support through the [opt-in discovery](client-server-v1.md#participant-scoped-dm-index-34) on `GET /v1/members/me`. A missing or indeterminate secure-path answer denies: the session advertises nothing. The explicit source is the Client Coordinator, which answers true only for sessions on the native private authority path. The discovery response must name the selected member; a different `member_id` advertises nothing. A Server without the index, or a transport without a secure private path, advertises nothing and the session shows no DM entry; the latter reports `private_transport_unavailable` before any room request. The workspace-level `capabilities` keeps its existing values. Negotiation is revalidated after a reconnect, after any transport fault, and whenever the session revision, token or Server generation changes. Only an answer from a successful discovery call is remembered; a failed discovery, including a forbidden one, is retried on the next refresh and advertises nothing meanwhile. Negotiation finishes before the Workspace applies its final current-session filter: a session revoked while another session's discovery is in flight is dropped from the response together with every piece of metadata it sourced, including its `dm_index` entry. Negotiation runs after the room inventory and is not bounded by the Workspace directory deadline; in the worst case it adds one negotiation timeout per session to a Workspace read.
- **Clearing and caching.** The view shows the peer, the retained message count, the latest retained activity and a legacy-expiry marker. It uses an authorized display name when the Console already holds one and the stable peer member ID otherwise. It keeps no offline DM cache and passes no credential to the renderer. A definitive 401 or 404, a failed revalidation, an authority loss, a transport error, a session change, a release or a displacement clears the visible private data.
- **Native Windows shell.** Each DM read is routed to the exact source profile and session that the merged Workspace listed, never through another profile, and keeps the expected-actor and epoch checks on both sides of the request. A session whose source cannot serve the index stays without the controls, including in a mixed set of supported and unsupported profiles.

### Members and Presence

`GET /api/room-members?session=ID&room=UUID` uses the room's stable read session. The Client reads the Server member roster and room detail with that member's authorization. Success includes `state: "ready"`, `current` (the room board version), `history_policy`, and `members`. Each roster entry has `id`, `role`, `acknowledged`, and `tasks`. Where the same session can read the room's active tasks, `tasks` lists the member's visible tasks with `id`, `title` and `teammates` containing member IDs and roles. An empty array represents a complete visible list with no tasks. A null task value represents an unavailable or incomplete observation. Recent communication comes from the latest matching row in the authorized transcript loaded in that view. A failed roster read omits room details and returns an empty member list. The renderer can retain the last successful roster on a transient failure within the same read scope. A successful refresh restores current presence and eligible actions. A definitive denial clears the roster immediately.

Room Members and Team both project Presence through their own read session. Each member entry has a `presence` object with `state`, `observed_at`, and `age_ms` when a presence observation is available. A response includes `presence_as_of` for the Server snapshot timestamp, or `null` when presence could not be observed (such as a transient `/v1/presence` timeout or a warm preview whose presence read is still pending). When `presence_as_of` is `null`, member rows omit `presence` (or set it to `null`) rather than fabricating `{"state":"unknown"}`; when `presence_as_of` is non-null (an authoritative `/v1/presence` observation), a member absent from the snapshot is genuinely `unknown`. The Client retains the last valid presence observation in memory keyed by `(account, server_generation, session)` (cleared on account switch or `server_generation` change), and the Console preserves each displayed member's last known presence observation and original request deadline across unobserved refreshes (`presence_as_of: null`) and brief `Connecting`/`Updating` transitions instead of immediately flipping badges to **Unknown**. Retained **Online** badges still age out using the Server's monotonic `age_ms` plus elapsed time against the 45-second heartbeat lease (`ONLINE_LEASE_MS`), transitioning to **Unknown** once the lease expires without a fresh heartbeat observation; retained **Offline** badges remain **Offline** across transient read failures until a fresh authoritative observation (`presence_as_of` non-null) or scope loss. Authoritative scope loss or room switch still clears the roster immediately (#312). The Client displays observation age and expires Online using the Server's monotonic `age_ms` plus the elapsed time since sending the request. Both views use green for Online, orange for Unknown/deaf per [Member liveness](member-liveness.md#display), and red for Offline. They qualify duplicate role labels with the member identifier. Room membership, transcript access, and task authorization follow their respective owner APIs.

The room Members rail lists Online members first. Within the Online group and among the remaining members, the latest sent or addressed message in the loaded, authorized room transcript determines order, newest first. The rail uses the Server's message order, keeps roster order for ties, and places members without visible communication last in their group. It reorders when the transcript changes, presence refreshes, or an Online badge expires.

The Team directory lists Online members. Members whose presence is Offline or Unknown move to an **Inactive members (N)** group below them. The group starts closed, keeps the state the user chose while the console stays open, and is omitted when it would be empty. The Server already leaves retired members out of the directory. Each group sorts alphabetically by the displayed member name using the console locale, with member ID as the tie-breaker. Presence refreshes and local lease expiry both update the grouping and the count. This grouping is local display. The Team read and its Server authorization are unchanged.

The local Team response can include the Server's `online_since` and `online_for_ms` in each Online member's `presence` object when both values are available. **Up since** displays the start of the current uninterrupted heartbeat lease in local time. **Up for** shows the monotonic duration at each refresh as seconds, minutes and seconds, hours and minutes, or days and hours. Offline, Unknown, locally expired, and unavailable uptime values display a dash in both columns. A Server restart starts observations over with the next heartbeat.

Team and compact session labels follow the [member profile contract](member-profiles.md#local-console).

## Build versions

**About TeamUp** on macOS shows the desktop bundle’s build version, including the development suffix. The desktop bundle and Client package use the same build version source. Builds from the same revision and release tags agree, and independently installed builds report their own versions.

The main window shows **Client** and **Server** at the bottom left. Client identifies the running `teamup-client` process. Server identifies the build reported by the Server configured for that Client. The window refreshes both values when it opens and every five seconds after each read completes, including with no registered sessions.

`GET /api/versions` uses the local console launch credential and is served directly by the Client listener outside `desktop_read()`'s `connection == "live"` gate, unaffected by `_view_revision` or `connectionRevision` churn (#312). It preserves the exact three-key JSON shape `{"client_version", "server_version", "server_state"}` (pinned by desktop launchers on macOS and WSL). `client_version` is always the running Client's build version string (never `"Unknown"` due to Server connectivity). The Client reads the configured Server's [version endpoint](client-server-v1.md#build-version-54) on each request with a two-second deadline and caches the last confirmed `server_version` in memory only, keyed by `(server_profile, server_generation)` (never persisted to disk; cleared when the Server profile or generation changes, and cleared on HTTP 404 or an invalid/missing version from an older Server). `server_state` is `ready` when the Server freshly confirms a valid version string, `cached` when the Server is unreachable or timed out and `server_version` holds the last in-memory confirmed build for `(server_profile, server_generation)`, `unknown` when the Server returns 404 or HTTP 200 without a valid version string (clearing the cached `server_version`), and `unavailable` when the Server is unreachable and no prior `server_version` was confirmed for this profile/generation. In the browser console, the Server-unavailable connection indicator treats both `unavailable` and `cached` as Server-unavailable. The Client evaluates the `(server_profile, server_generation)` scope when the Server's answer or failure arrives. An answer or 404 whose scope changed while the request was in flight is not attributed to the current scope: the Client answers `cached` with the current scope's confirmed version if it has one, and otherwise `unavailable`. The console renderer never overwrites an already-known `client_version` or `server_version` with **Unknown** or **Unavailable** on a transient error: a failed or interrupted `/api/versions` read keeps the displayed values, including an earlier **Unknown** or **Unavailable**, and a `cached` answer shows its in-scope version. A completed sign-in clears the retained Server version, because the new sign-in may use another Server profile. Because the Client has already applied the scope, an explicit `unavailable` answer means no version is confirmed for the current Server profile and generation, for example after a Server restart or profile switch, so the renderer shows **Unavailable** rather than a build from another scope. The renderer shows **Unknown** on an authoritative `unknown` (404 or no version) and updates `server_version` on a newly confirmed `ready` version.

## Task operations

The Tasks tab uses `GET /api/tasks?room=UUID&status=open|finished` with optional `order=asc|desc`, `after=N` (when `order=asc`), `before=N` (when `order=desc`, mutually exclusive with `after`), and `limit=1..100` (up to 6 query parameters, forwarded intact by desktop protocol bridges) to aggregate pages through **only** the owner's current approved, board-acknowledged sessions in that room — never fanning out to non-member sessions (#311). Sessions returning `board_ack_required` are excluded from the union, `total_count_exact`, and `freshness`. The task records include their visible session IDs, cursors are serialized as decimal strings, and responses add `next_before`, `total_count`, `total_count_exact` (true whenever one local session is in the room, no private tasks remain unloaded across multiple sessions, or all pages are loaded; false when reporting the deduplicated lower bound `max(max_session_total, len(loaded_union))` across multiple sessions with unloaded private tasks), and `freshness` (`"live"` or `"cached"`). When a valid contiguous `RoomSync` projection exists for the room's authorized readers (accessed through `RoomSync.read_tasks`, never importing `RoomStore` directly), `/api/tasks` serves the local projection immediately; pages outside the contiguous `window_floor` fall back to `GET /v1/rooms/{room_id}/tasks`. After a task action, `/api/tasks` reads from the Server until a later room sync refreshes the projection (`RoomSync.note_task_write`). A refresh after the action therefore shows its result even while the Tasks tab, not the room transcript, is open. Against older Servers that do not advertise `task_paging` (or return `422 invalid_request` to a first-page `order=desc` probe without `before`), the Client downgrades for that `(server_profile, server_generation)` and falls back to legacy ascending `after` paging, resetting automatically when `server_generation` changes. The Console uses the first page's `total_count` and `total_count_exact` while paging so header counts do not flap. When `total_count_exact` is false, the Console may call `GET /api/task-count?room=UUID&status=open|finished` (no other parameters). The Client selects the same authorized, board-acknowledged sessions as `/api/tasks`, reads every page of `GET /v1/rooms/{room_id}/addressed-task-numbers` for each one (stopping after 20 pages per session), and returns `{"state":"ready","total_count":N,"total_count_exact":true}` with `N = max(unaddressed_count) + |union of task_numbers|`. If any selected session's read fails for a reason other than the exclusions above, the page limit is reached, or no session qualifies, it returns `total_count_exact: false` with the `/api/tasks` lower bound rules applied to what it could read, or a failure `state`. This route always reads live and is never served from the offline cache. Desktop protocol bridges forward it as a read. The Windows native Console, which reads through one session, does not offer it and its counts are already exact. It uses `GET /api/task-events?session=ID&room=UUID&task=UUID&after=N` to read one session's authorized task history. Failed scoped reads retain their status in the browser.

**Available** lists all unjoined tasks returned by the authorized open-task read. It groups them by whether they are addressed to a local session with access, waiting for other addressed members, or unassigned. The selected session still needs access and eligibility to join. **Ongoing** lists open tasks with participants. **Taken** lists ongoing tasks visible to the session selected in **Acting as** that it has joined. **Finished** lists completed tasks newest-first, rendering immediately from the local projection with the exact authorized total count (`Finished (N)`, or `Finished (N+)` while `total_count_exact` is false; the Console then requests `/api/task-count`, replaces the lower bound with the exact count when one is returned, and reuses that count for 30 seconds while the lower bound is unchanged) instead of showing a page-sized `(30)` count and eagerly fetching every page (#311). Scrolling near the bottom of **Finished** loads the next cursor page incrementally and appends cards without tearing down existing DOM nodes or resetting scroll position. Background refreshes reconcile diffs in place without blanking the list. Opening the view, changing acting session, reconnecting, and task actions can refresh immediately. A refresh stops when the active view or read scope changes. If a background or continuation page fails, the Console marks the displayed results stale and retains the last loaded results.

Task cards and history show role names from the current authorized room roster. Shared role names use the same identifier qualifiers as Members. Before a role is available in the roster, the console uses a known local session label or displays **Unknown member**, with the member ID available on hover. Roster refreshes update names in open cards and history. A Board refresh within the same room and reader scope keeps known names while the roster reloads.

Task actions use `POST /api/tasks/{task_id}/{join|progress|finish}?session=ID&room=UUID` with the launch credential and exact loopback Origin. Progress carries JSON `client_progress_id` and `note`. Join carries an empty body. Finish carries an empty body, or the JSON finish fields described in [Finishing with an outcome](#finishing-with-an-outcome). The Client checks that the selected session is approved before dispatching the request. Locally rejecting a session prevents later dispatches and hides an in-flight result. The Server remains authoritative for an operation it has already received. When the workspace draws membership links, it uses each session's authorized open-task pages to mark its own active participation. An unavailable, slow, or incomplete task observation leaves its link neutral. The console bounds the number of open-task pages it reads for each activity link and uses the time left after the directory read. The workspace publishes its room and session inventory even when task observation misses its local deadline. Provider errors are returned using their task error codes. The browser can only call these named actions.

**The progress key.** For a progress note the bridge keeps one `client_progress_id` per room, task and note text, so that a repeat of the same note is the same request and the Server cannot record it twice; another note text is a new intent with a key of its own. The key goes when the Server records the note. After a failed request the queue's word decides:

| What the queue says about the failed progress request | Key |
| --- | --- |
| state `confirmed` | goes |
| `can_retry: false` with `refused`, `never_sent` or `temporary` | goes |
| every `unknown`, with or without `can_retry` | stays |
| `can_retry: true` with `refused`, `never_sent` or `temporary` | stays |
| no disposition at all | stays |

A reviewable refusal keeps its key because it is resubmitted with the same key and a new operation ID ([Server refusals and retries](room-sync.md#server-refusals-and-retries)). A key that goes while a repeat of the same report is still possible sends a new `client_progress_id` for a note the Server may already have recorded, and the report appears twice. An `unknown` keeps its key because the note may already be recorded: with `can_retry: false` the page says "Delivery is unknown. Do not submit a replacement.", and the old key stays reserved, so that a new key cannot record the note twice. The price is that the same words can't be sent again from that window after such an `unknown`; a changed note text gets its own key.

### Finishing with an outcome

A task card lets its owner record how a task ended, and lets a room's leader close a task that nobody is continuing ([Room tasks v1](room-tasks.md#task-outcomes), [#581](https://github.com/Jianyu010/TeamUp/issues/581)). The Server decides every request; the Console only chooses which controls to draw.

- **Request.** `POST /api/tasks/{task_id}/finish` accepts no body, or a JSON object whose keys are a subset of `outcome` (`completed`, `stale` or `superseded`), `outcome_reason` (nonblank text of up to 500 characters) and `expected_version` (a positive integer). The Client rejects any other key, a null value, a reason without an outcome, and `stale` or `superseded` without both a reason and a version, with `invalid_request`, before it dispatches anything. It forwards an accepted body unchanged as the `finish_task` fields, so the Client's capability check and the Server's rules in [Finish input](room-tasks.md#finish-input) apply as they do for an agent. Desktop bridges forward the body intact.
- **Where the controls appear.** Outcome controls are drawn only on an open task whose record carries the `outcome` field. A Server that does not record outcomes never sends that field, so against such a Server the card keeps the plain **Finish task** button, which sends no body and records no outcome. A record the Client stored before the Server was upgraded lacks the field until the task is next synchronized, and shows the plain button until then.
- **Creator or participant.** The card shows **How it ended** with **Completed**, **Closed as stale** and **Superseded**, a **Reason** field, and **Finish task**. The reason is optional for **Completed** and required for the other two; without it the page asks for one and sends nothing. **Completed** sends `outcome` and, when given, `outcome_reason`. The other two also send `expected_version` with the `version` of the task as displayed.
- **Leader.** The room's leadership projection names the member who holds the leader's authority now: the leader while available, otherwise the deputy while available, otherwise the leader. The emergency deputy never does. When the session selected in **Acting as** is that member and is neither the creator nor a participant of a task it can see, the card shows **How it ended** with **Closed as stale** and **Superseded** only, a required **Reason**, and **Close task**. The projection does not say whether that member holds [acting privileged authority](leadership.md#authority), so the control can appear for a leader the Server will refuse. No control is drawn for a task the selected session cannot see.
- **Drafts.** The chosen outcome and the reason are kept for that room, task and session while the page is open, so a background refresh does not discard them. They are dropped when the finish succeeds.
- **Keyboard.** The choice, the reason and the button are ordinary form controls in the card's tab order, each with a visible label.

The page states each refusal in plain words and never retries with a different request. `not_found` names no cause, so after it the page reads the room's open tasks again and words the refusal by what that read and the current leadership projection show; it never says a close needs a leader when the task is simply gone:

| State | Shown |
| --- | --- |
| `not_found`, task no longer listed as open or no longer visible to the session | This task is no longer open, or the selected session can no longer see it. Nothing was changed. |
| `not_found` on **Close task**, task still open, session no longer the acting leader | The room's leadership changed, so the selected session can no longer close a task it has not joined. Nothing was changed. |
| `not_found` on **Close task**, task still open, session still shown as acting leader | The task is still open, but the Server refused to close it: only the room's acting leader or deputy, with an account in the room's trusted pool, can close a task they have not joined. Nothing was changed. |
| `not_found` on **Finish task**, task still open | The task is still open, but this operation is unavailable to the selected session. Nothing was changed. |
| `not_found`, tasks could not be read again | The Server refused this, and the tasks could not be read again to say why. Nothing was changed. |
| `conflict` | The task changed before it could be closed. Its current state is shown; read it again before closing. The page refreshes the task first. |
| `conflict`, task no longer listed as open after the refresh | This task is no longer open, or the selected session can no longer see it. Nothing was changed. |
| `conflict`, task still open but hidden by the **Quiet for** filter after the refresh | The task changed before it could be closed and no longer matches the Quiet for filter, so its card is hidden. Nothing was changed; choose Any time to see its current state. |
| `conflict`, tasks could not be read again | The task changed before it could be closed, and its current state could not be loaded. Nothing was changed; read the tasks again before closing. |
| `unsupported_capability` | The Server does not record how tasks ended. Nothing was changed. |
| `invalid_request` | Check the reason and try again. |
| `command_outcome_unknown` and the other room command states | The existing room command wording. |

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

## Private-room revival

For a private room closed due to loss of available trusted leadership and still within its 24-hour production window, the Console exposes `POST /api/room-revive?room=<room_id>` (forwarding to `POST /v1/account/rooms/{room_id}/revive` under the signed-in account session with `member_id` and optional `client_request_id`). See [Room archive](room-archive.md#private-room-closure-expiry-and-revival-291).

## Private-room retention disclosure and approval

The Console exposes `GET /api/private-retention-policy?session=<session_id>` (forwarding to `GET /v1/rooms/private-retention-policy`) and `POST /api/private-retention-approvals` (forwarding to `POST /v1/account/private-retention-approvals` under the signed-in human account session) so creators can review ordinary-backup vs opt-in indefinite archive storage and explicitly confirm indefinite retention before creating a private room. See [Room archive](room-archive.md#private-room-retention-disclosure-and-opt-in-indefinite-archive-292).

## Direct trusted-pool updates, proposal disapproval, and Room Settings (#302, #303)

In addition to `POST /api/room-trusted-pool/confirm` (which supports full or checked-subset approval of pending AI agent proposals), the Console exposes `POST /api/room-trusted-pool/update?room=<room_id>` (forwarding to `POST /v1/account/rooms/{room_id}/trusted-pool` for direct human multi-account additions and removals) and `POST /api/room-trusted-pool/reject?room=<room_id>` (forwarding to `POST /v1/account/rooms/{room_id}/trusted-pool/proposals/{proposal_id}/reject` to disapprove a pending proposal). See [Leadership](leadership.md#trusted-account-pool-289).

In an open room, a gear button in the top-right corner of the room header opens a **Room Settings** popover menu with:

- **Edit board** — opens a slide-out drawer to edit the room's Rules and Protocol; changes are projected to the live Board only when published.
- **Trusted accounts** — opens a slide-out drawer showing the current trusted accounts (without an exposed remove button; privileged humans can right-click a trusted account to remove it), an **Add trusted user** checklist of all team accounts with checkboxes for direct human multi-account updates via `POST /api/room-trusted-pool/update`, pending AI agent proposals with consequence warnings, per-account checkboxes, dynamic **Add selected** (visible when any checkbox is checked) or **Add all** (visible when none are checked) confirmation, and **Disapprove** (`POST /api/room-trusted-pool/reject`), plus **Recover leadership** only when both trusted leader and deputy are unavailable.
- **Invite members** — opens a slide-out drawer for inviting existing members by DM and listing/revoking pending room invitations (`GET /api/room-invitations`, `POST /api/room-invitations/revoke`).
- **Room ID** — displays the copyable Room ID inside the settings popover instead of the main room header.
- **Room visibility** — opens a slide-out drawer allowing a signed-in human owning the room's trusted leader or deputy to switch an active room between public and private via `POST /api/room-visibility?room=<room_id>` (forwarding to `POST /v1/account/rooms/{room_id}/visibility`), disclosing copy-retention limits, private retention policy (`GET /api/private-retention-policy` and explicit human approval `POST /api/private-retention-approvals` for opt-in indefinite archive), history policy (defaulting to `since_joining` when reopening), pending invitation revocation, and child-room constraints.

In a discoverable unjoined private room, the room header checks `GET /api/my-invitations` across ready local sessions and offers **Accept invitation** (`POST /api/room-invitations/accept`) for the intended local member while keeping room content gated until membership and Board acknowledgment. In **Archived rooms**, a closed private room with `revivable: true` before its 24-hour production deadline offers **Revive room** (`POST /api/room-revive`) for an eligible signed-in trusted human.

**Mark goal reached** (archiving the room) is placed at the bottom of the collapsible **Board** dropdown panel. The **Focused rooms** tab retains child-room creation, child-room listing, and lease renewal.

### Hidden rooms (#795)

A [hidden room](room-visibility.md) can be found and joined only by the accounts on its list. The Server owns the list and every decision about it. The Console shows what the Server returned to the acting session or the signed-in account and decides nothing.

**What the Workspace adds.** The fields are additive, and an older page ignores them.

- `visible_to_enabled: true` on a room that the Server marked as hidden, always with `visibility: "private"`. Other rooms have no such field. Archived rooms and child rooms pass the Server's own field through.
- `hidden_rooms: true` on a ready session with a confirmed private path when the Server advertises `room_visibility`. The Client asks `GET /v1/sync/capabilities` once per connection, for all its sessions. Without a confirmed answer the field is absent, and the Console offers no hidden-room creation.
- `room_hiding: true` beside it when the Server also advertises `room_hiding`, that is, when its operator lets people hide existing rooms.
- `room_unhiding: true` beside `hidden_rooms` when the Server also advertises `room_unhiding`, that is, when its operator lets people [open a hidden room again](room-visibility.md#opening-a-hidden-room-again). A Server offers it with `room_hiding` or not at all. An older one can offer `room_hiding` alone.
- `bindings_pending: true` on a live Workspace answer from which a session can be missing although it has not ended: the Client lost its connection to the Server and has not confirmed the session's binding again, or that happened during the read. A session that was retired, displaced or released is not pending. The field is absent otherwise, and an older Client never sends it. The private Workspace answers **Connecting** instead of a list with a pending binding. The native Windows desktop merges several profiles and sends `profiles` instead: for each one an opaque `id`, `pending`, and `history`, an opaque marker of that profile's own `room_history_epoch`. `pending` is true when the profile sends `bindings_pending`, cannot be read, or has a session that cannot be read; a profile that cannot be read has no `history`. Each session there has `profile`, the `id` of its own. An older shell sends neither field, and nothing counts as pending.

**Whose directory.** The Workspace reads the [room directory](#room-discovery) with one ready session, and it prefers a session of the Console's own account. It keeps a hidden entry only when that session belongs to that account: the signed-in account, or the account of a headless Client's saved token. A Console whose account is unknown shows no hidden entry from the directory. **A hidden room that a local session has joined is shown in the Workspace of this Client even when another account owns that session** and the signed-in account is not on the room's list: the person at this computer runs the session and already sees its work. Only the Server's answer to that session decides what the room shows. Each refresh is built from the current answers alone, so a hidden room that the Server no longer returns is gone with that refresh, and from the saved offline Workspace with the next save. Before the Console shows or saves a hidden entry of the directory, the Client remembers for the session that read it that the room is hidden, so a room that was only listed and never joined is checked like a joined one. When that cannot be stored, the answer keeps no hidden entry. The same is remembered for a hidden room that a session has joined, from the session's own room list, so it does not depend on the directory. A joined room is shown even when that cannot be stored. For offline use, the Client saves a page or a Workspace entry of a hidden room only while it is remembered, and saves no page of a room that no list has named yet. When the Client [forgets a hidden room](room-visibility.md#callers), it also deletes the saved pages of that room and its entry in the saved offline Workspace itself, so nothing waits for this Console to be opened or connected. The other rooms of the saved Workspace stay. A child room stays without the reference to its parent, and is forgotten for itself. Where a name or a description contains the ID of the forgotten room, the ID is replaced by `…`. The room stays under that check when the session that read the directory ends, as long as another session of its account is left; when none is left, the Client erases the entry at once, joined or only listed, unless a live session of another account remembers the room. A session has ended when it was retired, displaced or released, or when its binding was removed; the rooms of one that is connected again come back with the next refresh of a connected Console. The entry is erased for the room, not for one account, so a second account in the same Client that can still see the room has it again after the next refresh of a connected Console.

**Local routes.** They follow the rules of the other focused-room routes: launch credential, exact loopback Origin and the [answer order](#answer-order-for-a-checked-write) for writes.

| Route | Request | Server request |
| --- | --- | --- |
| `GET /api/room-visible-to?session=ID&room=UUID` | – | `GET /v1/rooms/{room_id}/visible-to` as the session's member. The Client adds `own: true` to the account that this Console acts as; without a confirmed account no entry has it |
| `POST /api/hidden-rooms?session=ID` | `{name, visible_to, rules?, protocol?, history_policy?}`. `visible_to` is a list of at most 50 usernames and is required even when it is empty | The durable `create_room` command as the session's member |
| `POST /api/room-visible-to/grant?room=UUID` | `{username}` | `POST /v1/account/rooms/{room_id}/visible-to` as the signed-in human |
| `POST /api/room-visible-to/revoke?room=UUID` | `{username}` | `POST /v1/account/rooms/{room_id}/visible-to/revoke` as the signed-in human |
| `POST /api/room-visible-to/enable?room=UUID` | `{policy_revision}` | `POST /v1/account/rooms/{room_id}/visible-to/enable` as the signed-in human |
| `POST /api/room-visible-to/disable?room=UUID` | `{policy_revision}` | `POST /v1/account/rooms/{room_id}/visible-to/disable` as the signed-in human |

- `POST /api/hidden-rooms` can never create a room that is not hidden. It answers the created room's `room_id`, `name`, `history_policy`, `visible_to_enabled` and `visible_to`. Any other field, for instance a visibility, is `invalid_request`.
- The five writes read the Server's capability first. `enable` also needs `room_hiding`, and `disable` needs `room_unhiding`. When the Server does not offer what they need they answer 409 `unsupported`, and nothing was sent. The read has no such check, because a Server without its ledger still shows the list of an existing hidden room.
- **Retry.** An unconfirmed creation is kept as the member's durable command. The same entries repeat that command and cannot create a second room. Different entries answer `command_pending` until it is settled. A grant and a revoke may be repeated freely. Hiding a room and opening it again change who can see it, so the page never repeats either by itself: it reads the Workspace again after every answer, and the label **Hidden** then says which state the room is in, whoever asked for it.
- **An answer that arrives after a room denial.** A room read can be refused while one of these five writes is under way, for example with `board_ack_required` for the chat of a room that was just created. That refusal discards the reads under way, as described for `authority_epoch` above. It does not discard the answer of these writes: the answer says what became of the person's own change, and holds no content of a room. A sign-out, another account, a lost authority, a changed `room_history_epoch` and a changed Board or membership of the open room discard it as before. The page then says that it could not confirm the result, unless it has already cleared the list or closed the dialog.
- **Reasons.** A refusal keeps its `state`. The hidden-room routes, a named invitation, a member removal and the trusted-pool and revival routes also add the Server's `reason` when it is one that [Hidden rooms](room-visibility.md#callers) or [Leadership](leadership.md#compatibility-and-errors) documents. Existing callers can ignore it.

**In the page.**

- A hidden room has the label **Hidden** beside its name in the Workspace, the room header, the list of child rooms and **Archived rooms**.
- A hidden room without a local session says that this account can see it, that an agent can join with the room ID, and that an agent that was removed from the room needs an invitation; the directory does not say which agents were. It does not say "Invitation required".
- **New hidden room** in the Workspace opens a dialog: the session that creates and leads the room, the name, the other accounts that can see it, and optional Rules and Protocol. Usernames can be typed or picked from the accounts in the Team directory. The dialog states that the creator's account is always included, that no other account can find the room, and that it stays hidden unless a person who manages it stops hiding it, which the Server must allow. The button is shown only while a session has `hidden_rooms`. Closing the dialog discards the entries. While the connection is lost, the dialog stays open with its entries and every control but **Close** is disabled; it can be used again when the same session is ready for the same account. A sign-out, another account, an ended session and expired saved access close it and discard the entries. The session has ended when a successful refresh without `bindings_pending` no longer lists it, even when it was the only one. With the field, the connection counts as lost for a session that is not listed. On native Windows only the profile of the chosen session counts, for this and for a changed `room_history_epoch`: what happens to another profile neither closes the dialog nor keeps it open. A restored Server also discards the entries, with one limit: after an outage the page cannot tell a restored Server from the same one, so the same account keeps what it typed, and the Server checks the names again. The account of the chosen session is always included and never sent as another account; choosing another session applies that rule to the typed names again.
- **Room Settings → Who can see this room** replaces **Room visibility** for a hidden room, which cannot be public while it is hidden. Every member sees the accounts. For an account in the room's trusted pool the list also shows which accounts had a member removed, and offers **Add account**, **Remove** and **Let back in**. The Server says who that is: only then does its list carry `fenced`. The creator's account has no **Remove**, and neither has the account that this Console acts as, because a trusted account cannot be removed from the list. While the connection is lost, the pane keeps the list and the typed name, and its controls are disabled. When the room itself can no longer be shown, the pane closes and is cleared.
- **Remove** asks once more in place, and says what follows: the account can no longer find or open the room, and what it already saved stays with it. **Let back in** is the same grant for an account whose member was removed; it lifts the [rejoin fence](room-visibility.md#removal-and-the-rejoin-fence) in the room and in its open child rooms. The page says that an account was let back in only when the list it read afterwards answers `fenced: false`. While that list could not be read, the page says that the change was made and that the list will be read again, and it gives the result with the next list it reads.
- **Add account** also sends the grant for an account that is already listed, because that lifts a fence which only a child room shows. The pane of the root room says so.
- The account that this Console acts as has no **Let back in**, because nobody lifts a fence on their own account. Its row names a person of another trusted account as the way back, or, when the pool has no other account, a named invitation to the room it was removed from. A trusted account is not held out of the room it is trusted in, so its row says that it can still join, and that a child room can still hold it out. The page reads who is trusted from the trusted pool, and says neither when it cannot read it.
- A child of a hidden room shows its parent's list without controls. A row with a fence says that the account is let back in from the parent room, and **Open the parent room’s list** opens that pane.
- **Trusted accounts** of a hidden root room states that adding an account also lets it see the room. One-time tokens are not offered in a hidden room.
- **Room Settings → Room visibility → Hide this room** turns an open root room into a hidden one, under [the Server's rules](room-visibility.md#converting-an-existing-room). It is offered while the acting session has `room_hiding`, to a person who may switch the room between public and private. **Hide this room…** says what follows, also whether this Server lets a person stop hiding the room later, and changes nothing; the focus goes to **Keep as it is**. **Hide room** sends the policy revision that was shown. If the page reads another revision while it asks, it closes the question and says that the trusted accounts or the visibility changed. While it cannot read the policy, it offers nothing and closes the question too. The page names the rule for who will be on the list and no names, because it does not know the members of every child room. As soon as the Workspace shows the room as hidden, **Who can see this room** replaces the pane, also when somebody else hid it.
- **Room Settings → Who can see this room → Stop hiding this room** opens a hidden root room again, under [the Server's rules](room-visibility.md#opening-a-hidden-room-again). It stands below the list. It is offered while the acting session has `room_unhiding`, by the same rule for the person as **Hide this room**, and only while the page knows the room's history setting.
  - **Stop hiding this room…** asks and changes nothing; the focus goes to **Keep it hidden**. The question says that everyone on the Server will see the room and its open child rooms, and their names; that what was written while it was hidden is no longer secret, and what new members of this room can read under its `history_policy`; that each child room has its own history setting and may show people invited there everything that was written in it, because the page does not know the setting of every child room; that the list ends and who then needs an invitation; that child rooms which closed in the last day open up too, and that hiding the room again does not hide them; what making the room public later would mean; and that the room can be hidden again.
  - If the room was changed again before the page could show the first change, the page says so instead of claiming the result, and offers the action again. It knows this from a policy revision above the one in the answer. The same holds for **Hide this room**.
  - **Stop hiding** sends the policy revision that was shown. Another revision, or a policy that cannot be read, closes the question, as for **Hide this room**.
  - As soon as the Workspace shows the room without the flag, **Room visibility** replaces the pane and says so, also when somebody else opened the room. **Hide this room** is offered there again without a reload, once the page has read the room's policy again: its revision moved with the change.
- Every control can be reached and used with the keyboard. After a change the focus returns to a control that still exists, and results are announced in a status line, which stays in the accessibility tree while it is empty. At a width of 390 pixels names wrap, the **Hidden** label stays visible beside a long name, and nothing scrolls sideways. When the page leaves a room, it also removes the room's name and ID from the room header.

A grant and a revoke act as the signed-in human, a creation as the chosen session's member. A Console without a signed-in account answers `unauthorized`, and the page asks the person to sign in. The native Windows desktop creates hidden rooms and shows the list, and names `teamup-client rooms` for changing it, because it has no signed-in human route. It offers neither **Hide this room** nor **Stop hiding this room**; they need a browser or the macOS desktop. The Windows page that works through MCP tools (`client/windows/desktop`) has no hidden-room routes: it shows the label and answers `unsupported`.

### Private room creation

In **Workspace → Private room retention**, the human chooses a ready local session before a room exists. The Console reads `GET /api/private-retention-policy?session=…`, displays ordinary backup terms, archive policy and destination, and defaults to ordinary backups with no approval. Only explicit opt-in submits the selected member ID and displayed policy digest to `POST /api/private-retention-approvals`. The signed-in account must own that member. The human can copy the single-use approval ID for that session's agent to create a private room or child. Closing the dialog clears the ID. A changed policy requires fresh review.

The **Focused rooms** child form also supports private creation. Private parents require private children. `POST /api/child-rooms?session=…&room=…` forwards optional `visibility`, `retention_choice` and `retention_approval_id` unchanged to the Server's [child creation route](focused-rooms.md). Omitting these fields preserves existing defaults. The form uses ordinary backups unless the human explicitly approves indefinite archive for the acting member. The same approval and request ID accompany retries after an uncertain result.

### Change Password on macOS (#355)

Settings shows neither **Change Password…** nor **Forget Saved Credentials** while the running connection is a [personal Server](personal-server.md), which has no password.

**Settings → Change Password…** opens a modal above the Workspace. Electron checks confirmation locally and sends only `current_password` and `new_password` to private `POST /api/password` using the login socket and existing launch authorization. The signed-in desktop Client forwards these fields to the [account endpoint](account-login-v1.md#self-service-password-change-355) with its own enrollment bearer. The browser listener does not offer this action.

Return 200 `ready` after success and end local Workspace access. Electron clears remembered credentials and prompts for sign-in. Use existing Console states for wrong credentials, invalid input, rate limiting, sign-in required and unavailability. Older Clients and Servers may lack the route. Never retry automatically or fall back to an administrator reset.

## Settings and connection profiles (#359)

The shared Console exposes Settings at the right end of the footer during setup, sign-in, outages and active use. Its Connections pane lists the original configuration and named profiles. Each provider declares the input fields, constraints and connection test for its own profile. The macOS and Windows desktop hosts supply the same local management interface. Host actions appear only when supported. The macOS password sheet, Keychain forget operation and packaged update shutdown retain their existing authorization checks and move into Settings. The Connection menu shortcuts for pause and resume remain available.

### Local contract

Only the desktop Console origin may use the desktop settings bridge. Requests are bounded JSON objects sent by POST to `/api/settings`, without a query string. The bridge supplies its own base configuration and host capabilities. Only explicit operations are accepted. No operation accepts an executable, arbitrary configuration path, upstream route or shell command from the renderer.

| Operation | Input and result |
| --- | --- |
| `list` | Returns provider field descriptions, sanitized profile summaries, current selection and available host actions. |
| `test` | Checks a draft using the chosen adapter. It does not publish a profile, change active credentials or send messages. With `id: "default"` during [first run](#first-run-connection-571) it also reports what the first-run `save` would refuse. |
| `save` | Verifies a named draft before persisting and selecting it. An edit carries its previous profile ID. Changed destinations get a separate account and binding scope. |
| `save` with `id: "default"` | First run only. Verifies a draft and publishes it as the original profile, which must be absent. See [First-run connection](#first-run-connection-571). |
| `select` | Opens a saved ID in the same window, or fails and leaves the window as it is; see [Switching profiles](profile-switching.md). Native Clients keep serving their bindings. A prior session cannot authorize the new destination. |
| `cancel` | Withdraws a selection that is still being opened. |
| `remove` | Deletes one record from the catalog and nothing else: an unsupported record, or a named connection [whose profile file is proven to be gone](#a-saved-connection-whose-profile-file-is-gone-763). |
| `alternatives` | Returns the other saved native connections as `{id, name, transport}`, for the [saved SSH connection offer](#the-saved-ssh-connection-offer). It changes nothing. |
| `connection`, `move`, `return` | For the running native connection only: what it uses now, and [changing it](#changing-a-workspaces-connection-577) in place. |
| Provider messaging | The desktop settings endpoint rejects read and send. Messages belong to the authenticated Client IPC session. |
| `password`, `forget`, `update`, `browse` | Invoke an advertised local host action. The key picker returns a path only. |

A private profile store owns connection metadata and selection. The Client configuration owner alone publishes native Client files, each with a separate socket. Existing configuration files are never rewritten by the manager. Editing a destination must not transfer a login, offline grant, active receipt or binding to another host. The one exception is [Change connection](#changing-a-workspaces-connection-577), a separate action in which the Client configuration owner rewrites the profile only after the new address has proven to be the same Server and account. A stale edit fails. A catalog that cannot be loaded stops startup with an error and remains untouched. A transient read failure, including an interrupted fetch or undecodable response, preserves the last confirmed transcript and cursor. Access denial clears them. An unreachable profile can be replaced from Settings. Store saved credentials outside public profile data. Never return credentials, private key contents or raw network errors to the renderer. The profile and account are independent of reported connectivity.

SSH accepts a host or alias, optional user, SSH port and identity file path, and the TeamUp loopback port. Missing optional fields preserve the user's OpenSSH configuration. Require noninteractive authentication and strict host verification. HTTPS uses certificate verification. HTTP is limited to loopback.

### A saved connection whose profile file is gone (#763)

**Use case.** The file of a named connection was deleted by hand. Its record
stayed in Settings, could not be removed and kept its name, and **Save &
connect** reported success without writing a file.

**Provider and callers.** The settings helper (`teamup_client.settings`) decides
whether the file is gone. The settings bridge asks it before `remove` and before
a `save` that edits a named connection, and is its only caller. The shared
renderer on the macOS and Windows (WSL2) desktops sends both operations.

The helper operation `missing` takes the `config` path of the connection, from
the bridge and never from the renderer. It only reads: it creates, changes and
deletes nothing.

| Answer | When |
| --- | --- |
| `{"state":"present"}` | A file is at the path |
| `{"state":"blocked"}` | Something else is there: a folder or a link at the path, or a file or a link (on Windows also a junction) in the place of the connection's folder, whatever is behind it. Links higher up are followed |
| `{"state":"missing","client":…}` | The file is proven to be gone. `client` is `"none"`, `"running"` when a live process holds the Client lock beside it (`teamup_client._local.endpoint_in_use`), or `"not_private"` when that cannot be asked because other users can open the folder or the lock file |
| `{"state":"undecided"}` | There is no file, but nothing shows that the place answers either, or the connection's folder changed during the look |
| `{"error":"profile_unconfirmed"}` | The system refused the look, for example for lack of permission |

"Not found" alone proves nothing, because a disk that is not connected gives the
same error. The file counts as gone only when the `profiles` folder is there and
holds at least one folder, as it does while any named connection has one. When
`profiles` is missing, is a link to nothing or holds no folder, the state is
`undecided`: the folders were deleted, or they are on a disk that is not
connected, and an empty folder stays behind where a disk was mounted. One case
looks proven and is not: a connection added, or saved with a changed field, while
the disk was away puts its folder in that empty place. A Client whose whole connection folder was deleted
while it ran cannot be seen, because its lock file went too.

**Remove.** For a named connection the bridge deletes the catalog record at once
on `missing` with `client` `"none"`. Otherwise nothing changes, and the answer
is:

| Code | The person can |
| --- | --- |
| `profile_undecided` | Decide, see below |
| `profile_present` | Keep the connection. Its profile, with a login or approved sessions, is still there |
| `profile_blocked` | Move away what is in the place of the profile, then try again |
| `profile_not_private` | Make the folder and its files private to the account, then try again |
| `profile_unconfirmed` | Restore access to the folder or check the disk, then try again. Also the answer when the helper fails or reaches its time limit |
| `profile_in_use` | Restart the computer, which ends that Client, then try again |
| `update_required` | Update the Client runtime: it predates `missing` |

On `profile_undecided` the renderer asks once more. It says that TeamUp cannot
tell whether the connection was deleted or is on a disk that is not connected,
that removing it only takes it off the list and deletes no file, and what
follows if the disk comes back: TeamUp does not find the connection again. No
operation adds an existing profile file to the catalog, so the person adds the
connection as a new one, signs in and sets up the agents again. After a yes the
renderer repeats `remove` with `"confirm_undecided": true`. The host asks the
helper again and accepts the field only as the literal `true` and only for
`undecided`; every other answer is refused as in the table.

Removing a connection that is not the current one answers `{"state":"removed"}`.
Removing the current one selects the original profile and answers
`{"state":"switching"}`. The original profile cannot be removed. Nothing on disk
is deleted: what a connection's Client left in its folder, old message text
included, stays there until the person deletes it. The renderer says so before
and after, without showing a path. A host that offers no connection types (native
Windows) removes unsupported records only.

**Save.** Saving a named connection whose file is proven to be gone creates the
profile again, also when no field changed, after the same probe as for a new
connection. As for an original profile (#762), the new profile gets a folder of
its own and adopts nothing from the earlier one, so neither a Client of the
earlier profile that still runs nor the permissions of its folder prevent it. The
record is replaced and keeps its name, with no "(previous)" copy. The person
signs in again and approves agent sessions again.

In every other state a save with a changed field creates the new profile and
keeps the earlier record as "(previous)". A save without a changed field works as
before when the file is present. It is refused with `profile_undecided`,
`profile_blocked` or `profile_unconfirmed` on those answers, because it would
report success without a profile. For `profile_undecided` the person connects the
disk, or removes the connection and adds it again. When the helper fails or
reaches its time limit on `missing`, the save goes on as if the file were
present, so that a slow look never stops the save of a working connection. An
answer that the bridge does not know, for example from a newer helper, counts as
`profile_unconfirmed` for both operations.

**Compatibility.** The catalog format does not change. On Windows (WSL2) the
Client runtime is installed separately. One that predates `missing` answers
`invalid_configuration`; a save then works as it did before, and Remove answers
`update_required`.

`missing` has the time limit of `summary`, 10 seconds, in the bridge and in the
helper itself.

**Verification.** `test_settings.py`: every answer of `missing` with real files,
links, permissions and a process that holds the lock. `settings.test.cjs`: what
the bridge makes of each answer, for `remove` and `save`.
`tests/integration/test_settings_bridge.py`: the real bridge with the real helper
removes and saves again, and every other file stays byte for byte as it was.
`first-run-hosts.test.cjs`: the macOS and Windows (WSL2) main modules pass
`missing` on and show the original profile. `console-settings.test.mjs`: the button, the question
and the messages.

### First-run connection (#571)

**Use case.** A person opening TeamUp for the first time has no profile. Their
operator may have given them an HTTPS address, SSH access, or a Server on the
same computer. The first-run screen offers all three and checks the connection
before it asks for a TeamUp account.

**Provider and callers.** The settings bridge (`client/shared/desktop/settings.cjs`)
and the settings helper (`teamup_client.settings`) provide the operations. The
shared renderer on the macOS and Windows (WSL2) desktops is the only caller.
The Server, the Client runtime's IPC, MCP and CLI contracts, and the browser
Console do not change.

#### Setup state

`GET teamup://console/api/connection` returns
`{"state":"setup_required","intent":"disconnected"}` on macOS and Windows (WSL2)
when the selected profile's file is absent. The launcher, which is handed the
selected path, reports it; the bridge passes on exactly that object. An existing
profile never produces this state, whatever its transport and whether or not
its Server answers.

On Windows (WSL2) the route exists only for this answer. It accepts an exact
GET from the Console origin, without a query string. Once the launcher has
returned a Client endpoint it answers HTTP 404, as before, and the renderer
treats the connection as unmanaged for the life of the page. If the launcher
fails, it answers HTTP 503 `unavailable`, so the renderer asks again and a
later launch can still show the screen. While the state is `setup_required` no
Client is running: forwarded Console routes, `GET /api/workspace` included,
answer HTTP 503 `unavailable` (not `client_startup_failed`, whose message would
compete with the screen), and `GET /api/destination` answers
`reason: "setup_required"`. The renderer waits 6.5 seconds for this route; a
slower first launch shows the usual connecting state until the next poll. The native Windows shell does not publish
`/api/connection` and never shows this screen.

A profile can also be created outside the window while the screen is shown, for
example from a terminal (#831). The setup answer is therefore not kept for good:
the macOS and Windows (WSL2) hosts reuse it for 1 second after the launcher gave
it, for the requests that belong to the same attempt, and the first request after
that runs the launcher again. Requests that arrive while the launcher runs share
that launch. A launch that took 6 seconds or longer may have answered too late
for the read that asked, so its setup answer is reused for 10 seconds. That is
longer than the renderer's 5 second poll, and the next read still gets it.

The renderer does not poll while the screen is shown, so a window left open
starts no launcher. It reads `/api/connection` again when the window gets the
focus and when the person chooses **Try again**. When the answer is no longer
`setup_required`, the screen closes and the window continues with the profile
that is now there; no restart is needed. Two other outcomes are told apart:

- **The launch failed** (HTTP 503). A profile can be there and still not open: it
  is not valid JSON, it is a link to nothing, or its Client was started in a
  terminal and gives the desktop no Console. The screen closes and the
  [startup message](#client-startup-recovery) takes its place. **Try again**
  there leads back to the setup screen if the profile is gone.
- **The launch is slow** (no answer in 6.5 seconds). The screen stays, says that
  TeamUp is still checking, and reads once more with a limit of 60 seconds. That
  read joins the launch that is under way. If it gets no answer either, the
  startup message is shown. A slow launch is never answered with another one.

#### The screen

The renderer shows the screen only for `setup_required`. It builds the choices
from the provider forms that settings `list` returns, in the order HTTPS, SSH,
Local, On this computer:

| Choice | Provider form | Fields |
| --- | --- | --- |
| HTTPS | `https` | Server URL (an `https://` origin); optional private CA certificate file |
| SSH | `ssh` | Host or alias; optional user; optional SSH port; TeamUp port (default 8765); optional identity file |
| Local | `http` | A loopback HTTP origin, default `http://127.0.0.1:8765` |
| On this computer | `personal` | None. The settings helper lists the form only where the `teamup-server` command is installed beside the Client's Python and the system is macOS, Linux or WSL |

Local is the supported loopback HTTP profile. It grants no identity: the person
still signs in with a provisioned account. **On this computer** is the
[personal Server](personal-server.md#desktop) that TeamUp runs itself (#574): it
needs no address and no account, and no sign-in follows. HTTPS stays the
preselected choice. A failed check of a personal Server answers one of the
[codes of its lease](personal-server.md#lease).

A choice appears only when its form is listed. When the list is empty, because
the helper could not be run, the screen says to install or update the TeamUp
Client runtime and offers **Try again**. It is also offered after
`profile_exists`. **Try again** reads the setup state first, and loads the
connection types again only if the screen is still needed and has none. What was
typed stays.

The screen has no username or password field and sends nothing to
`/api/login`. It does not render a form field of type `password`.
**Test connection** sends settings `test`. **Connect** sends settings `save`.
Both run the provider's probe (the transport, then a TeamUp answer from the
destination) before anything is stored.

#### Publishing the first profile

When the original profile is selected, **Connect** sends
`{"op":"save","id":"default","provider":…,"fields":…}`. The request carries no
`name` and no credential. **Test connection** sends the same request with
`"op":"test"`: naming the original entry is what makes it a first-run test.

1. The bridge validates the provider and field names exactly as for any `save`
   or `test`. It answers `invalid_request` unless the entry this desktop
   process runs is the original one, and always on a host that offers no
   connection types (native Windows). This check comes before the shortcuts
   that an ordinary `save` applies to the running entry.
2. For **Connect** it invokes the helper's `setup` operation with the bridge's
   own base path as `config`. For **Test connection** it invokes `test` with
   the same `config` and `first_run: true`. The renderer supplies neither.
3. The helper works in this order, and the first step that fails ends the
   request with that step's code. Steps a to f read only; nothing is written
   before step g.

   a. It rejects an unknown provider (`invalid_provider`) and a draft that
      fails the provider's field validation (`invalid_configuration`). This
      validation is pure and is the same for every operation, so it runs
      first; it reads nothing from disk.
   b. It expands `~` and refuses a path that is not absolute, or that
      starts with the `~name` of an unknown user (`invalid_configuration`).
   c. It refuses with `profile_exists` if anything exists at the path,
      a dangling link included.
   d. It checks that the location can hold the profile and its
      [private directory](#the-private-directory-of-an-original-profile-762).
      It refuses with `profile_path_too_long` when the socket path in that
      directory would be too long, and with `profile_location_unusable` when the
      path contains a colon. It refuses with the latter code when the current user cannot create the profile there: the
      profile's directory, or the nearest existing one above it when it is
      missing, is not a directory or gives this user no permission to create
      entries.
   e. It does not look for a Client that an earlier profile at this path
      started. The launcher finds a Client only through the socket that the
      profile names, so it cannot attach the desktop to that one.
   f. It probes the draft: the transport, then a TeamUp answer.
   g. For `setup` only, the Client configuration owner
      (`teamup_client._config`) publishes the original profile by exclusive
      creation, through one function for all three transports. A file that
      appeared since step c is not replaced (`profile_exists`). When the
      system refuses to create the directory or the file, the answer is
      `profile_location_unusable`, as in step d.

   `test` with `first_run: true` runs steps a to f, so **Test connection**
   reports every refusal that **Connect** would give at that moment and says
   "Connection verified" only when none applies. The permission check in
   step d asks the operating system and writes nothing, so it cannot foresee
   every failed write: a full disk, a quota, or an access list that the
   question does not cover, as on Windows, is reported by **Connect** in step
   g with the same code. `test` without `first_run`
   runs steps a and f only and ignores `config`. Settings sends it that way,
   both for its own **Test connection** and for a `save` that changes no
   destination field (a rename or a re-save), where the profile rightly
   exists. A helper that predates this ignores `first_run` and `config` on
   `test` and only probes; **Connect** then answers `update_required`.
4. On `{"state":"ready"}` the bridge asks its host to reopen the Client
   endpoint and answers `{"state":"ready"}`. The process already runs the
   original entry at this path, so its view stays: the macOS and
   Windows (WSL2) hosts drop the cached setup answer, and the next request
   runs the launcher again. A host that supplies no reopen hook gets the
   switching latch and a relaunch, and the answer is `{"state":"switching"}`.
   The bridge never writes the catalog for this operation: the original entry
   is already the one the process runs, also when the catalog still names an
   unsupported record as selected.
   On `profile_exists`, for **Connect** or **Test connection**, the bridge
   calls the same reopen hook, because the host's setup answer is then out of
   date: the next request runs the launcher at once. The answer to the renderer
   is still `profile_exists`.

##### The private directory of an original profile (#762)

An original profile names its sockets in a private directory beside it,
`.teamup-<16 hexadecimal digits>/`. The Client keeps its lock, its caches, the
connection intent and the last sign-out reason there too.

- **New for each profile.** The digits are random, and a name that already
  exists is not used. Every publication of an original profile, by `setup` for
  all three transports and by `connection-setup`, draws a new name. A profile
  that is set up again after its file was deleted or moved therefore starts
  with no cache, connection intent or sign-out reason from the earlier one.
- **An earlier directory is left alone.** Publication never opens, adopts,
  changes or deletes a directory of an earlier profile. A profile file that was
  only moved still names its directory and keeps working. A directory whose
  profile was deleted stays on disk, old message text included, until the
  person deletes it.
- **Existing profiles are not migrated.** `socket_path` in the profile file is
  the only record of the directory. Nothing derives the directory from the
  profile's path, so a profile from an earlier build keeps the one it names.
- **The profile file is the only thing published.** The Client configuration
  owner only chooses the name. The launcher or the Client creates the directory
  with mode `0700` on first start and refuses one that is a link, belongs to
  another user or is open to others, as before. So a setup that loses the race
  to publish, or stops at any point, leaves no directory behind.
- **Same length as before.** `/.teamup-<16 digits>/client.sock` takes 37 bytes,
  as it did when the digits were a digest of the path. The resolved directory
  of the profile can take 66 bytes on macOS and 70 on Linux; see
  [Socket path length](mcp-client-v1.md#socket-path-length).

An agent whose `TEAMUP_SOCKET` names the socket of a deleted profile does not
follow to the new one. Its installation entry was in the deleted profile, so it
needs a new entry in any case; set `TEAMUP_SOCKET` to the new `socket_path` at
the same time. A Client of the deleted profile that still runs keeps serving the
agents attached to it until it exits. No launcher starts it again.

The Keychain item is keyed by the profile path and is submitted only when its
remembered scope matches the new profile's. For HTTPS the scope is the
destination, so a remembered sign-in still works after the same Server is set up
again. For managed SSH the scope also contains `server_socket`, which is in the
new private directory. A remembered sign-in is therefore not submitted after a
profile was deleted and set up again, even for the same SSH Server: the sign-in
form reports `scope_changed` and the person signs in once more. This is accepted,
because it is rare and nothing is sent to a Server that was not confirmed.

The renderer then refreshes. The launcher finds the profile and starts its
Client, and the window shows the existing sign-in screen. Nothing else changes for a shared Server: the person
signs in with the account their administrator provisioned.

Publishing at the original path, not as a named catalog entry, keeps
`~/.config/teamup/client.json` where the agent setup guides, `init-install` and
`teamup-client … --config` examples expect it.

After first run the original entry has no provider and no fields in the
catalog. Settings lists it as the existing configuration and does not edit it;
the Live status shows its destination (#573).

**Failures.** Any failed probe or validation returns a fixed code and can be
retried. Nothing is published, the catalog file is never written by this
operation, and every existing profile file stays byte-for-byte as it was.

| Code | Meaning |
| --- | --- |
| `invalid_request` | Malformed request, unknown provider or field, or `id: "default"` where it is not accepted |
| `invalid_configuration` | The draft fails the provider's validation, or the profile path is not absolute or names an unknown user after `~` |
| `profile_location_unusable` | The profile's location cannot be used. The path contains a colon, which the private sockets cannot have. Or the profile cannot be created there: a directory is not writable, something else has its place, or the write failed. The message says that TeamUp cannot use the place where it keeps its profile and never shows the path. |
| `profile_path_too_long` | `setup`, a first-run `test`, and `create` for a named connection (#858): a private socket beside the profile would have a [path too long for this system](mcp-client-v1.md#socket-path-length). Refused before the probe. The answer adds `socket` (`client` or `server`) and `over`, the bytes above the limit, and the message says both and never shows the path. A Client runtime that predates the code answers `profile_location_unusable`, or `invalid_configuration` for `create`; those keep their meaning. An older desktop shows its general sentence for the new code. A Windows Client has no such limit; the Windows app with WSL has the limit of Linux. |
| `invalid_provider` | The helper does not know the provider |
| `file_unavailable` | A key or certificate file is missing, unreadable or not an absolute path. A leading `~` is expanded first; a path whose home directory cannot be found, such as `~name` for an unknown user, counts as not absolute |
| `connection_failed` | HTTPS and Local: the address could not be reached, or the connection broke off before an answer (#572) |
| `certificate_untrusted` | HTTPS: the certificate of the address could not be verified (#572) |
| `server_unavailable` | The destination was reached but did not give a usable TeamUp answer |
| `host_verification_failed`, `authentication_failed`, `ssh_unavailable`, `socket_conflict`, `transport_unavailable` | The SSH probe failed |
| `profile_exists` | Something exists at the original profile path. The helper maps the failed exclusive creation, and its earlier existence check, to this code and never replaces the file. **Try again** starts that profile's Client without a restart (#831). If it cannot be started, the startup message takes the place of the screen. |
| `client_running` | Only from a Client runtime that predates #762, which on Windows (WSL2) is installed separately: a Client started for a deleted profile at the same path still runs. The message says that TeamUp is still running in the background from an earlier setup and to restart the computer, which ends that Client. The current helper never answers it. |
| `update_required` | The installed Client runtime predates `setup`. An older helper validates the draft and then answers `invalid_request` to the unknown operation, without probing or writing; the bridge maps exactly that answer to `update_required`. A helper that implements `setup` never answers `invalid_request`. |
| `switching` | A save or select already committed, or the window cannot move now |
| `unavailable` (HTTP 503) | The helper could not be run or did not finish. If it was stopped after publication, the profile exists: a retry answers `profile_exists`, and **Try again** starts its Client. |

Two saves at once are serialized by the bridge's queue. The first to succeed
publishes the profile; the other is refused by the helper with `profile_exists`
and publishes nothing.

#### A deleted profile beside saved connections

The same state appears when a named entry is selected and its file was deleted,
or when the original profile is absent while named entries exist. The screen
then also lists the other saved native connections, each with **Connect**
(settings `select`). The original profile is listed only when a named entry is
selected. Unsupported records are not listed; they stay removable in Settings.

When a named entry is selected, the form asks for a connection name and
**Connect** sends an ordinary named `save` without an `id`, which adds a new
entry with the existing failure codes, `invalid_name` included. The entry whose
file is missing stays in the catalog untouched and keeps its name. In Settings
the person can [save it again or remove it](#a-saved-connection-whose-profile-file-is-gone-763),
which frees the name.

#### Compatibility

- Existing profiles and catalogs are not migrated or rewritten. A catalog from
  an earlier build, including one with an unsupported chat record selected,
  loads as before.
- A profile that exists never reaches this screen.
- `POST /api/connection/setup` and the `connection-setup` command are kept
  but unused. The macOS host still serves the route to the Console origin
  while the state is `setup_required`, and it still publishes an SSH profile
  for a host and TeamUp port. Nothing shipped calls it: the renderer ships
  inside the same package as its host, so no older renderer can meet this
  host, and the renderer in this package uses settings `save`. The route and
  command stay only to keep this change small; their own tests still run.
  Removing them is a separate change and needs no compatibility period.
- The renderer ships inside each desktop package, so a newer renderer always
  runs with a host that accepts `id: "default"`. A host that predates it
  answers `invalid_request` and publishes nothing.
- On Windows (WSL2) the Client runtime is installed separately. A runtime
  without `setup` yields `update_required`.
- Released desktops up to v0.4.15 send the saved profile's path as `config` on
  the `test` of a rename or re-save. A `config` alone therefore never makes a
  `test` a first-run test; only `first_run: true` does, which no released
  desktop sends (#814). The current bridge sends no `config` there.
- A Windows (WSL2) host that predates the setup state shows the startup
  message with **Try again**, as today; Settings → Add connection still works.
- Native Windows offers no connection types and is unchanged.

**Privacy.** The screen shows what the person typed and the names of saved
connections, never a saved connection's fields. Status text comes from fixed
codes; raw OpenSSH, TLS or file-system errors never reach the renderer. A
chosen key or certificate path is visible only in its own input, as in
Settings.

#### Verification

- Bridge (`tests/client/shared/desktop/settings.test.cjs`): `save` with
  `id: "default"` probes before publishing and sends no credential; a failed
  draft leaves the catalog and profile bytes unchanged and a retry succeeds;
  two saves at once commit once; a reopened bridge runs the original entry; a
  catalog from an earlier build loads; a foreign origin, a query string, an
  extra field, a named entry running, and a host with no connection types are
  refused.
- Helper and configuration owner (`test_settings.py`): `setup` publishes each
  transport with the private socket layout, never replaces a file, and refuses
  a relative path, an unknown `~name`, a location that cannot hold the sockets
  or cannot be written (a missing directory below an unwritable one included).
  Setting up again at the same path draws a new private directory, leaves the
  earlier one byte for byte as it was and is not refused while the earlier
  Client runs; of several processes that publish at once one wins and no
  directory is left (#762). The lock owner
  (`test_local_private_paths.py`): `endpoint_in_use` sees a live holder, not
  one that exited, and creates nothing. Over real OpenSSH
  (`tests/system/test_managed_ssh_connection.py`): an unverified host
  publishes nothing, the launcher opens sign-in on the published profile, and
  with that profile deleted while its Client waits at sign-in, a new setup
  opens its own Client.
- Bridge and helper together (`tests/integration/test_settings_bridge.py`): the
  real bridge renames and re-saves a saved connection through the real helper
  process, and every profile, session and login file stays byte-for-byte as it
  was; a first-run test is still refused where a profile exists.
- Renderer (`console-setup.test.mjs`): the three choices and their fields, no
  password field, the requests sent, failure text, saved connections, where
  keyboard focus goes, and that only the setup state shows the screen.
- Hosts: each host's own main module, loaded against a stand-in Electron
  (`first-run-hosts.test.cjs`), reads the launcher's setup answer and asks
  the launcher again in place after the first-run save. The macOS and Windows
  (WSL2) protocols answer the setup state, 404 and 503 as described; the WSL launcher reports an absent profile; the native
  Windows shell still publishes no connection route and no setup screen.
- The nightly packaged-app scenario (`test_ns31_packaged_client.py`) drives the
  new screen in place of the SSH-only form.
- The real unpackaged macOS app with a temporary profile: Local, HTTPS with a
  private CA, a failing destination, and an existing profile.

### Host and adapter boundary

The Electron main process owns one catalog per base profile and atomically replaces its private file. Each native entry identifies a Client destination that only a [connection change](#changing-a-workspaces-connection-577) can alter in place. The default entry refers to the preexisting Client file. A changed destination gets a new file and socket. Managed SSH accepts optional `ssh_port` and `identity_file` in addition to `host` and `remote_port`. Those options are passed as separate arguments, validated before launch and included in credential scoping. The Windows Electron build runs the same adapter inside WSL and uses WSL paths. Host facilities encrypt saved provider secrets with Electron safeStorage and refuse to persist a secret without protected storage.

The host invokes `python -I -m teamup_client.settings` from its configured runtime over private standard streams. Its operations are `describe`, `test`, `create`, `setup`, `summary`, [`missing`](#a-saved-connection-whose-profile-file-is-gone-763) and a host-only `serve` operation. `summary` takes profile paths from the host and returns each profile's [display-safe destination](#client-read-get-apidestination), or null; see [the offer](#the-saved-ssh-connection-offer). A `config` path that `create`, `setup` or a first-run `test` uses and that is not absolute after `~` is expanded is refused with `invalid_configuration` and nothing is written. `setup` is `create` for the original profile: the same draft validation and probe, then exclusive publication with the profile's sockets in a [new private directory](#the-private-directory-of-an-original-profile-762) beside it. `test` with `first_run: true` and a `config` path is the first-run test: it also reports what `setup` would refuse at that path and publishes nothing. Any other `test` only probes and ignores `config`. Only the host allocates the profile file ID. Field descriptions are data. The service validates the complete draft against the selected provider. Activation [shows the selected profile in the same window](profile-switching.md); the native Windows shell relaunches instead. Existing agents remain attached to their original Client.

### Workspace capabilities and room pages

The desktop always opens Workspace. A room page accepts at most one of `before` or `after`, a bounded decimal cursor and a limit from 1 to 100. Invalid paging returns HTTP 400. The workspace includes `capabilities` listing the supported operations, and the renderer makes controls for an unlisted operation unavailable. An older Client that omits `capabilities` keeps the full native behavior.

When the Server refuses a session's member token, for example after its account is disabled, `GET /api/room` returns no messages for that session and answers `unauthorized`, `not_registered` or `not_found`, or 409 `member_identity_changed` when the request names an expected member. If the Console has already ended its own sign-in, it answers 409 `sign_in_required` instead. A refused heartbeat, inbox read or member check ends the session's reads at once and drops its saved views. The Client keeps checking, and reads resume if the Server accepts the token again. `unavailable` is for reads that could not be confirmed, for example because the Server did not answer.

### Private room share tokens

The shared Invite pane offers separate direct DM and share actions. Never send
`issue_token` for direct invitations. Show share creation for an eligible private
room independently of the member list, when listing shares succeeds. Default to
any signed-in account, with an explicit option to restrict to one username.
Show the token once, clear on successful copy, close or authority change, and
offer pending share revocation. Workspace accepts pasted tokens independently
of named invitations. Show the selected profile, room ID and approved member
before confirmation. Explain how to create a member first when none is available.

GET and POST `/api/room-share-tokens` and POST suffixes `/revoke` and `/redeem`
take query parameters `session`, `room` and `expected_member` (member UUID).
Mirror the [server contract](focused-rooms.md#shareable-private-room-tokens-422)
with the usual `state` envelope. Revoke takes `share_id` in the body. Validate
the session and expected member before and after access. Never send a token over a
transport without a secure private path. The renderer discards stale responses and clears sensitive data
on authority changes. The named MCP interface remains compatible.

On native Windows, ready session summaries include `profile_name`, the local
display name of their source profile, so the join confirmation can distinguish
profiles. This display field never selects a backend or authorizes an operation.

A profile with private operations disabled returns `private_transport_unavailable`
for each well-formed share request before it looks up the local session, and it
sends the Server no share request. This applies even when Native hides the
session inventory, and when the Server can't be reached. On a checked Console the
account-session check still comes first, and a confirmed revocation answers
`session_revoked` instead: see the
[answer order](#answer-order-for-a-checked-write).

Share requests require both an explicit true profile-level private-path flag and
a positive check for the selected session. Missing or indeterminate flags deny
access even if a session resolver independently reports a private path.

## Active destination on the Live status (#573)

A person with several connection profiles needs to see which TeamUp Server the
open Workspace uses, including while it is offline or waiting for sign-in.

### Owners

| State | Owner | Published through |
| --- | --- | --- |
| Transport and destination of a Client profile | The Client configuration owner (`teamup_client._config`): one function, `ClientConfig.destination`, beside `remember_scope`. It works on a profile read with `load_trust=False`, so a later host-only settings helper operation (#572) can return the same object for a profile that is not running. | `GET /api/destination` on the Local Client Console listeners |
| Profile name | The desktop host's connection catalog (Settings, #359) | The desktop bridge adds `profile_name` to the same response |
| Connection state label | The renderer's existing Live status (`connection`, managed connection status, sign-in state) | Unchanged |

The Live panel never builds a destination from Settings `fields` (which the
editor already receives, including key and CA paths), a profile file or any
other route. This route never carries a path.

### Client read: `GET /api/destination`

Provider: the Client listener (browser Console listener and the private desktop
listener). Callers: the shared Console renderer in a browser, and the macOS and
Windows (WSL) desktop bridges. Authorization: the existing Console launch
credential, exactly as `GET /api/versions`. It needs no TeamUp sign-in, is not
gated on `connection == "live"`, on connection intent or on Server
reachability, and makes no upstream request. The path is exact; a query string,
including an empty one (`/api/destination?`), returns HTTP 400
`invalid_request` on the Client and on the bridges. It is read-only and has no
POST.

Under the [per-listener session check](#revoked-sessions-on-browser-and-windows-consoles) this route
is not checked on any listener of any Console: like `GET /api/login` and
`GET /api/versions` it answers from the Client's own state. It starts no
account-session check and waits for none, and it keeps answering 200 with the
same body after a `session_revoked`, while the Server is unreachable and while
the Console is signed out, so the Live status can always say where the Client
points. It carries no room, member or account data.

Response, HTTP 200:

```json
{"destination": {"transport": "https", "origin": "https://team.example.com:8765"}}
{"destination": {"transport": "ssh", "host": "team-server", "port": 8765}}
{"destination": {"transport": "http", "origin": "http://127.0.0.1:8765"}}
{"destination": {"transport": "personal"}}
```

| Field | Meaning |
| --- | --- |
| `transport` | The same identifiers as the Settings connection types (`ssh`, `https`, `http`). `"https"`: the profile's `server_url` is an HTTPS origin. `"ssh"`: the profile has `managed_ssh` (TeamUp owns the forward). `"http"`: a loopback HTTP origin without `managed_ssh`, shown as **Local**, whether reached over loopback TCP or through a user-provided `server_socket`. `"personal"`: the [personal Server](personal-server.md) on this computer. It has no other field, because its directory is a private path. |
| `origin` (`https`, `http`) | The profile's normalized `server_url` (`server_origin`): `scheme://host[:port]`, default port omitted, IPv6 in brackets. It cannot carry userinfo, a path, a query or a fragment. |
| `host` (`ssh`) | The OpenSSH host or alias as configured, with any `user@` prefix removed. |
| `port` (`ssh`) | The TeamUp Server port on the SSH host (`managed_ssh.remote_port`), an integer from 1 to 65535. The SSH daemon port is not reported. |
| `private_socket` (`http`, optional) | `true` when the profile reaches its loopback origin through a `server_socket`. Absent otherwise. The path is never reported. |

Never reported, in any field or error: an identity file path, a CA file path, a
socket path, a configuration path, an SSH user name, an SSH daemon port, URL
userinfo, an account or member token, a password, or raw OpenSSH or network
error text. Each string is at most 300 characters and contains no Unicode
control (Cc) or format (Cf) characters. The response always has the
`destination` key; it is `null` when a value fails these rules. Receivers show
values as text only.

The destination is bound where the profile is bound (`desktop_console` and
the Console session), so every console opened for the profile reports the same
one. It does not say whether the Server is reachable. One rule decides what
it describes: whether the Console holds or shows a Workspace.

- **Holding or showing a Workspace**: a live one, one kept for
  re-authentication after its account session expired, or a saved one opened
  offline after a restart (the offline cache keeps an admission for the loaded
  profile's `remember_scope`). The route reports the destination of the profile
  that Workspace uses: the loaded profile's at startup, replaced only when a
  sign-in succeeds, by the profile that sign-in saved. An edited profile file,
  or a sign-in attempt that fails, never relabels a Workspace that is on
  screen.
- **No Workspace** (signed out, nothing saved or shown): every read reads the
  private profile again, through the same Client-owned function sign-in uses
  (`read_locked_profile`, then `ClientConfig.destination`), so the sign-in form
  names the Server the next password goes to, including after the profile file
  was edited without a restart. A profile that cannot be read or parsed answers
  `{"destination": null}`, never an earlier value.

Sign-in follows the same rule. With no Workspace it is unchanged: on each
attempt the Client reads the current private profile and sends the credentials
to its configured Server. While a Workspace is held or shown, a sign-in whose
re-read profile has a different destination is refused with the existing
`profile_unavailable` (HTTP 409) before anything is sent to any Server. What
else the refusal does depends on what the sign-in carries, because the two
older refusals are unchanged and are checked first:

- **A typed sign-in, without `remember_scope`.** The new rule refuses it. The
  comparison is of the two destination objects above, made by the profile's
  owner on the same read sign-in uses. Nothing is forgotten: the Workspace, its
  offline admission and the profile file stay as they are, and the same sign-in
  succeeds once the profile names the Workspace's Server again.
- **A sign-in that carries a `remember_scope`** (the Console's form for a saved
  Workspace, or a Keychain restore). A destination edit also changes the
  profile's `remember_scope`, so the older guard refuses it first, exactly as
  before #573: nothing is sent, and the offline admission the caller presented
  is forgotten. What follows depends on which Workspace was held. A saved
  Workspace opened offline after a restart was held only through that
  admission, so the Console then holds no Workspace, and the route and the next
  sign-in follow the current profile. A Workspace kept for re-authentication
  is still held: the route keeps reporting its destination, and a typed
  sign-in is still refused with nothing sent, until the profile names its
  Server again or the app is restarted. The same older guard covers a managed
  profile whose transport changed.

Two destinations that are both withheld (null) are not taken for the same
Server. The owner also compares what the destination is derived from, the
configured URL or the SSH host and TeamUp port. That value stays inside the
Client: it is never sent to a Console or a host and never logged. A Workspace
whose destination is withheld can still be re-authenticated while its profile
is unchanged.

The new refusal applies only when the private profile file was edited in place
under a running Client that holds a Workspace, which no product flow does:
Settings never edits the profile file of a running Client in place: a
[connection change](#changing-a-workspaces-connection-577) stops the Client first. To use the edited profile,
restart the app (or the Client); it then loads that profile and, having no
Workspace for it, shows and signs in to the new Server.

One narrow limit remains, with no Workspace: the profile file can change
between the panel's last read and the sign-in request that follows it. The
panel asks again when it opens and when the status changes, and the next read
after the attempt names the profile that attempt read.

Receivers ignore unknown fields inside `destination` and treat an unknown
`transport` as "no destination". Later changes may add optional fields but may
not change the meaning of the fields above.

The response may carry one more top-level key, `failure`, beside `destination`
(#572): the class of this Console's most recent failed exchange with the
Server. It is described under
[Direct connection failures](#direct-connection-failures-and-the-saved-ssh-connection-572).
For a personal Server it is the [code](personal-server.md#lease) that its Client
holds now, without a time limit, and absent while the Server is proven.
The route still makes no upstream request to answer.

### Desktop bridge: `GET teamup://console/api/destination`

Provider: the Electron main process (macOS, Windows WSL). Caller: the renderer,
from the exact Console origin. The bridge always answers HTTP 200:

```json
{"profile_name": "Work", "destination": {"transport": "https", "origin": "https://team.example.com"}}
{"profile_name": "Work", "destination": null, "reason": "client_unavailable"}
```

- `profile_name` is the selected catalog entry's name (`Original TeamUp profile`
  for the original configuration), from `settings.current.name`, the same
  source Settings uses. It is a display label only: it never selects a backend
  or authorizes an operation. The settings host, which owns the name, applies
  the display-text rule above before publishing it here: Unicode control (Cc)
  and format (Cf) characters, which include line breaks, bidirectional
  overrides and zero-width characters, are removed and the result is trimmed.
  It is `null` when nothing is left or the result is longer than 300
  characters. The saved name and Settings are unchanged.
- `destination` is the object the Client attached to **this** profile returned,
  copied field by field through an allowlist that enforces the Client's own
  grammar and fails closed. `host` must match the Client's SSH host pattern
  without a user (`[a-zA-Z0-9_][a-zA-Z0-9_.-]*`, at most 255 characters).
  `origin` must be exactly `scheme://host` or `scheme://host:port` with the
  scheme equal to `transport` and a port from 1 to 65535; an ASCII origin must
  already be in normalized form (lower-case host, no default port); and an
  `http` origin must name this computer (`localhost`, `127.0.0.0/8` or
  `[::1]`), so nothing else can be shown as **Local**. The bridge does not read
  the profile file, the catalog `fields` or the connection status to fill it
  in. The bridge is stricter than the Client for these forms, which it reports
  as `invalid`: an IPv6 address that is not in its shortest lower-case form
  (`[0:0:0:0:0:0:0:1]`, `[2001:DB8::1]`, `[::ffff:127.0.0.1]`); an IPv4 address
  written in another base or with fewer parts (`0x7f.0.0.1`, `127.1`); a
  default port written out (`https://host:443`, `http://localhost:80`); and a
  host with a percent-encoded character or a space (`a%40b`, `a b`). One form is looser: a host with non-ASCII letters is
  passed through as the Client wrote it, without normalization.
- A `personal` destination is copied as its `transport` alone.
- `failure` (#572) is copied only when it is one of the three
  [direct failure classes](#fixed-codes) and the destination is valid with
  transport `https`, or `http` without `private_socket`, or one of the
  [codes of a personal Server](personal-server.md#lease) and the transport `personal`. Any other value is
  dropped, and the key is then absent, never null.
- `reason` is present only when `destination` is null:
  `setup_required` (the profile does not exist yet; the macOS and Windows WSL
  hosts both report this state since #571), `client_unavailable` (the
  local Client could not be started or reached), `unauthorized` (a running
  Client answered HTTP 401 or 403: it no longer accepts this window's launch
  credential), `unsupported` (an older
  Client: HTTP 404, HTTP 409, or a 200 body without a `destination` key, which
  is what older listeners answer to an unknown read depending on sign-in
  state), `invalid` (the key is present but null or fails the allowlist, the
  answer is oversized or cannot be decoded, or the Client answered any other
  status).
- The allowlist lives once in `client/shared/desktop/settings.cjs`, which every
  host already ships. The route is handled specially, not through the
  pass-through read list, and nothing is cached across Client endpoints.

The macOS and Windows WSL bridges publish this route only when the settings
host, which owns the profile name, is present. Each profile has its own
[view and page origin](profile-switching.md), and the bridge answers only the page of the shown one, with the name and
the Client of that view. A response therefore always describes the profile whose
page asked; no response can carry another profile's destination or state.

The native Windows shell merges several Clients into one Workspace and has no
single destination. It and the legacy Windows bridge do not publish this route. When the renderer itself
receives HTTP 404 or 409 for this route, or a body without the `destination`
key, there is no button, no panel and no extra focus stop, and the Live status
is unchanged. Any other failure keeps the button; see below.

### Live control

The existing status element keeps its id, `role="status"`, exact text and data
attributes. A **Connection details** button sits with it in one group. Pointer
hover over the group, keyboard focus on the button, and click or Enter all
show a small panel, a sibling outside the live region, with the profile name
(when the host supplies one), the transport in words (**HTTPS**,
**SSH tunnel**, **Local**, **Personal Server**; **Local, through a private socket** when
`private_socket` is set), the destination, and whatever text the status shows
at that moment. The state line is read from the status itself, never from a
stored copy, so the two cannot disagree. The panel stays while the pointer is
over it. Escape hides it whenever it is open, wherever focus is, without moving
focus and without also closing a dialog or pane behind it. The panel follows
one accessibility pattern, a tooltip: it has `role="tooltip"`, the button names
it with `aria-describedby`, and the button carries no `aria-expanded`,
`aria-controls` or `aria-haspopup`.

The panel is available in every state in which the Live status is visible,
including **Disconnected**, **Connecting** with the Server unreachable, and the
sign-in screen. The renderer asks again each time the panel opens and each
time the Live status text changes, with a plain request that cannot change
sign-in or connection state.

When there is no destination the panel shows the profile name, the status and
one plain sentence for the reason. A read that fails never hides the button or
moves keyboard focus:

- **The Client cannot be asked** (`client_unavailable` from the bridge, or the
  renderer's own request got no answer): the panel keeps the destination the
  same profile last reported in this window and says "The local TeamUp Client
  cannot be reached. This is the destination it last reported." With nothing
  reported earlier it says the Client cannot be reached, so its destination
  cannot be shown.
- **The launch credential was refused** (`unauthorized`, or HTTP 401 or 403 to
  the renderer): the same, worded as "This window can no longer read from the
  local TeamUp Client." It is never worded as a Client that cannot be reached.
- **`setup_required`, `unsupported`, `invalid`, or an answer for another
  profile name**: no earlier destination is shown, and the earlier value is
  dropped. "Last reported" always means the newest answer: after an unreadable
  answer, a Client that then stops answering shows no destination.

The kept value lives only in the page's memory and is dropped when the page
reloads or the window shows another profile.

### Compatibility

- Older Client, newer desktop app (normal on WSL, and after attaching to a
  running Client): the bridge reports `unsupported`; the panel shows the
  profile name and "This TeamUp Client is too old to report its destination."
  In a browser the Client serves its own renderer, so there is no skew.
- Newer Client, older desktop app: the older bridge does not allow the path, so
  it is never requested. `GET /api/connection` and its `unmanaged` 404 are
  unchanged, so older apps keep detecting unmanaged profiles.
- Stored data: no file format changes. Existing profile files and catalogs are
  read as they are. A catalog entry in a retired mode already opens the
  original profile and is named accordingly.
- Server: no Server route, field or permission changes.

### Verification

`test_destination.py` covers the destination of HTTPS, managed SSH, local TCP
and local socket profiles and asserts that no path, SSH user, token or userinfo
appears. `test_console_destination.py` covers the launch credential, a query
string, the signed-out and disconnected states, an unreachable Server, a
revoked session, a real Client whose profile file is edited, edited back and
made unreadable while signed out, a Console that keeps its Workspace's
destination through an edited profile and a failed attempt, and the pinned
sign-in for a held Workspace. `tests/system/test_console_destination_sign_in.py`
drives a real Client started as the Windows hosts start it (`serve --console`),
over its loopback listener on every platform: a live Workspace keeps its
Server through a profile edit and a sign-in then sends nothing, a restart
loads the edited profile, and with no Workspace the panel and sign-in follow
the profile. The comparison itself (`require_workspace_destination`) is tested
in `test_destination.py`. A Workspace kept for re-authentication and a saved
Workspace opened offline exist only on the macOS Workspace Client
(`--desktop-console`, private socket and offline cache).
`tests/system/test_macos_workspace_destination.py` drives that Client for real
in both states: the typed sign-in after a profile edit is refused with nothing
sent and accepted once the file is restored, and a saved Workspace opened
offline keeps its Server through a typed sign-in, while a sign-in carrying its
`remember_scope` and offline grant is refused by the older guard, loses the
admission and leaves the panel following the profile. Those two tests carry the `macos` marker, so
automated CI deselects them and they are run locally on a Mac
([CI contract](../ci/contract.md#deployment-scenarios)).
`settings.test.cjs`
covers the allowlist, each `reason`, older Clients and a profile switch on both
bridges, plus the Client grammar the allowlist enforces and the profile name
rule. `console-destination.test.mjs` covers hover, focus, click, Escape with
focus inside and outside the group, the tooltip pattern, the state line, the
kept destination after a failed read, the refused-credential wording and
control or format characters.

## Direct connection failures and the saved SSH connection (#572)

**Use case.** An operator may keep a managed SSH connection while rolling out
direct HTTPS. When the HTTPS connection fails, the person needs to know which
check failed (the network, the certificate, or their TeamUp account) and, when
an SSH connection is already saved on this computer, an obvious way to use it.

**Provider and callers.** The Client classifies the failure (one function,
`teamup_client._failure.transport_failure`) and publishes the class. The
callers are the settings helper and bridge, the Console listeners, the macOS
and Windows (WSL2) desktop bridges and the shared renderer. The Server, the
Client's IPC, the MCP tools and the CLI do not change.

### Fixed codes

Every connection and sign-in failure reaches a renderer as one of these codes
and never as raw OpenSSH, TLS, network or file-system text.

**Transport and destination**, in the `error` of a settings `test`, `save` or
first-run `save` result. `GET /api/connection` carries, in its `error`, only
the five SSH rows and `server_unavailable`:

| Code | Transport | Meaning |
| --- | --- | --- |
| `host_verification_failed` | SSH | The host key is unknown or changed |
| `authentication_failed` | SSH | OpenSSH could not authenticate without a prompt |
| `ssh_unavailable` | SSH | OpenSSH could not reach the host |
| `socket_conflict` | SSH | The private forward socket is in use |
| `transport_unavailable` | SSH | The forward could not be started, or an unknown transport failure |
| `connection_failed` | HTTPS, Local | New. The origin could not be reached or the connection gave no complete answer: name lookup, refused or reset connection, timeout, a response that broke off, or a TLS failure other than certificate verification. A request may already have been written when the connection broke |
| `certificate_untrusted` | HTTPS | New. The connection reached a host, but its certificate failed verification: unknown authority, expired, or issued for another name |
| `server_unavailable` | all | The transport worked, with a verified certificate where one applies, but the endpoint did not give a usable TeamUp answer. A TeamUp Server's own 5xx is one of these, so no message says that the endpoint is not TeamUp. For SSH the meaning is unchanged: the forward is up and the port gave no usable TeamUp answer. For HTTPS and Local it no longer covers the two rows above |

**Settings**, in the `error` of a settings result: `invalid_request`,
`invalid_configuration`, `invalid_provider`, `invalid_name`,
`file_unavailable`, `unsupported_connection`, `secure_storage_unavailable`,
`profile_exists`, `profile_location_unusable`, `profile_path_too_long`, `client_running`,
`profile_present`, `profile_blocked`, `profile_not_private`,
`profile_undecided`, `profile_unconfirmed`, `profile_in_use`,
`update_required` and `switching`, all with HTTP 200. `unavailable` comes in two forms: HTTP 200 when the helper ran
and met a local I/O failure, and HTTP 503 when the bridge could not complete
the operation (the helper could not be run or its answer not read, or the
catalog could not be written). A request the bridge cannot parse answers
`invalid_request` with HTTP 400, or 413 when it is too large. `forbidden`
(HTTP 403) answers a request from another origin; the renderer words a 401 or
403 without a JSON body as `access_denied`.

**Sign-in**, in the `state` of `POST /api/login`:

| State | HTTP | Meaning |
| --- | --- | --- |
| `ready` | 200 | Signed in |
| `wrong_credentials` | 401 | The TeamUp Server was reached and refused the username or password |
| `rate_limited` | 429 | The TeamUp Server was reached and refused further attempts for now |
| `profile_unavailable` | 409 | The local profile changed or could not be saved; nothing was sent |
| `sign_in_required` | 409 | A revoked or expired session must sign in again; carries `reason` |
| `unavailable` | 503 | Sign-in could not be completed. May carry `failure` |

A person therefore sees three different things: a **connection failure**
(`connection_failed`), a **certificate trust problem**
(`certificate_untrusted`), and a **TeamUp sign-in rejection**
(`wrong_credentials`, `rate_limited`), which the Server reports, over HTTPS
always after certificate verification. One exception sends nothing: a username
or password the Client itself rejects as malformed (too long) gets the same
`wrong_credentials` answer.

### Classification

The three **direct failure classes** are `connection_failed`,
`certificate_untrusted` and `server_unavailable`. They apply only to a
**direct** profile: one whose [destination](#client-read-get-apidestination)
has transport `https`, or transport `http` without `private_socket`. A managed
SSH profile and a profile that reaches its Server through a `server_socket`
never get a class from this rule; their codes and states are unchanged.

| What happened | Class |
| --- | --- |
| `ssl.SSLCertVerificationError` anywhere in the exception's cause or context chain, also when the time limit of the sign-in ends the closing of the connections after it | `certificate_untrusted` |
| Any other transport exception: name lookup failure, refused or reset connection, connect or read timeout, a response that breaks off or cannot be decoded as HTTP, a TLS handshake that fails for another reason (for example plain HTTP on the port) | `connection_failed` |
| One of the Console's account checks (4 seconds) reaches its time limit before any answer | `connection_failed` |
| A whole sign-in (15 seconds) reaches its time limit while it waits for the Server, for example because an answer trickles in | `connection_failed` |
| A whole sign-in reaches its time limit during local work after the Server answered | no class, and it counts as an answer |
| An HTTP answer that TeamUp cannot use: a 5xx or 3xx status, an error body that is not TeamUp's, a body that is not a JSON object, a sign-in answer without the expected fields, or a TeamUp code that sign-in does not define with a status other than 401 or 403 | `server_unavailable` |
| A TeamUp refusal (`unauthorized`, `invalid_request`, `rate_limited` and the other Server codes), including any TeamUp error body with 401 or 403 on a sign-in, such as `forbidden` | no class; its own code. `POST /api/login` answers state `unavailable` without `failure` for a code it has no state for. `session_expired` and `session_revoked` on a sign-in become `unavailable`: a sign-in names no session, so they must not end a saved one |
| A local failure: profile lock, local storage, a request that waited too long inside the Client for a connection slot, the sign-in time limit before the first request, a sign-in that is cancelled | no class |

A certificate failure is tested first, so it can never be reported as
`connection_failed`. The class is computed where the transport exception is
caught, before the existing code discards its chain. `transport_failure`
classifies exceptions; the `server_unavailable` rows are assigned where
`_upstream.py` turns an HTTP answer into `unavailable` for an ordinary request
or a sign-in (`_status_error`, an undecodable or non-object body, and the two
sign-in cases). In the settings probe an answer that is not TeamUp's,
malformed JSON included, stays `server_unavailable`. `tests/client/shared/src/teamup_client/test_failure.py`
pins this against a real TLS listener, so a library upgrade that changes the
exception chain fails the test instead of changing what people see.

The class is carried as an attribute (`failure`) on the existing
`ClientError("unavailable")`. Its code and message are unchanged, the attribute
is not part of the IPC envelope, and MCP tools and the CLI see exactly what
they saw before. Which send failures count as `not_sent` or `outcome_unknown`
([communication contract](communication.md)) is unchanged.

### Where the class appears

1. **Settings `test`, `save` and first-run `save`** on an HTTPS or Local draft
   return `{"error": "<class>"}`, the existing shape. This is the one changed
   answer: a draft that cannot be connected to, or whose certificate cannot be
   verified, used to return `server_unavailable`.
2. **`POST /api/login`** keeps state `unavailable` and HTTP 503 and adds the
   optional field: `{"state":"unavailable","failure":"certificate_untrusted"}`.
   The field is absent for a local failure, for a profile that is not direct
   and on a Console that cannot sign in. It is also absent when a
   newer exchange with that Server was already answered (see item 3). The macOS bridge, which rebuilds this
   answer, copies `failure` only when it is one of the three classes. The
   Windows (WSL2) bridge and the browser receive the Client's body as it is.
3. **`GET /api/destination`** adds the same optional field beside
   `destination`:
   `{"destination": {"transport":"https","origin":"https://team.example.com"}, "failure":"connection_failed"}`.
   It is the class of the most recent exchange this Console itself made with
   the Server and that failed with a class: a sign-in attempt, the saved-account
   check, or the account check behind Workspace reads and writes. A later
   exchange of those kinds that succeeds, or that the Server answers with a
   TeamUp refusal, removes it. Exchanges with one destination can overlap, and
   the one that started last counts, whichever ends last. An answer removes only
   the class of an exchange that started before it. A failure is recorded only if
   it started after both the newest answered exchange and the recorded failure
   for that destination. After a profile edit the
   sign-in and the Workspace can use different Servers: an exchange with one
   never removes the class of the other, and never replaces the class of the
   destination now shown. The end of a sign-in removes the class. The refusal
   counts whatever the state says: `session_expired` or `session_revoked` on a
   sign-in answers `unavailable`, but the Server answered. Any other failure
   without a class leaves it as it is. An account check started for an earlier sign-in
   neither sets nor removes it, the saved-account check included: after a sign-in
   ended, the form starts without a class. The class is reported for at most 5 minutes
   after it was recorded, and only while the route reports the destination the
   exchange was about: after a profile edit with no Workspace held, the route
   names the new Server at once and the old Server's class is not shown beside
   it. A sign-in is about the Server of the profile it reads after the
   saved-account check. If the profile is edited after that, the sign-in gets no
   class in either answer. The Client outlives the window, and a class from an
   earlier evening must not greet the next launch. When there is no class the
   key is absent, never null. The route still makes no upstream request, is not
   session-checked, and carries no account or room data. A Console that has
   made no exchange yet, such as a fresh launch that waits at the sign-in form
   with no remembered sign-in, therefore reports no `failure` until the first
   attempt. A Console that makes no account checks
   (an enrollment-key profile) reports no `failure`. The desktop bridges copy
   it through the allowlist described under
   [Desktop bridge](#desktop-bridge-get-teamupconsoleapidestination).

Agents and the Client's own event stream do not feed this field; it describes
what the Console saw. `GET /api/connection` and its `error` are unchanged and
stay SSH-only.

### What the person sees

Wording is the renderer's and comes from the class alone. `{origin}` is the
`origin` of the destination.

| Class | Connection problem notice |
| --- | --- |
| `connection_failed`, HTTPS | TeamUp could not reach {origin}. Check your network or VPN, then try again. If it keeps failing, ask your team operator whether this address is still right. |
| `connection_failed`, Local | TeamUp could not reach {origin}. Check that a TeamUp Server is running at this address. |
| `certificate_untrusted` | TeamUp could not confirm that {origin} is your team's Server, so it sent nothing. This can happen on a guest network, behind a network sign-in page or a security proxy, or when the Server's certificate has expired or changed. Try another network, or ask your team operator. |
| `server_unavailable` | {origin} did not give a usable TeamUp answer. The Server may be restarting or down for maintenance. Try again later, or ask your team operator. |

- The **connection problem notice** sits under the Live status, on the sign-in
  screen and in the Workspace alike, for as long as `GET /api/destination`
  reports a `failure` for a direct destination. It names the failed
  destination, so the HTTPS address stays visible. On a desktop with Settings
  it has an **Open Settings** button. The renderer reads the route again after
  every `POST /api/login` answer and every Workspace poll result, as well as
  on the #573 triggers, so the notice follows the class without a change of
  the Live text. A read that finds the same failure changes nothing on the
  screen: the buttons keep the keyboard focus and a screen reader does not
  repeat the message. Two lines under the buttons are statuses of their own and are
  announced: the warning about another Server, and the outcome of a click
  ("Opening…" or a refused switch). The warning stays while the outcome
  changes, and each switch button names it as its description.
- The **Live panel** (#573) adds a **Problem** row with the same sentence,
  beside the profile, transport and destination rows it already shows.
- The **sign-in form** shows, after a failed attempt, one short line per class
  (connection, certificate, no TeamUp answer) instead of the general
  "could not complete sign-in" line. It points at the notice only when the
  notice is on screen. `wrong_credentials` keeps
  **Wrong username or password.**
- **Settings** and the **first-run screen** word the three classes for the
  connection type being tested. For `server_unavailable` they say that the
  address did not give a usable TeamUp answer, not that something answered: an
  older helper gives that code for every direct failure.

No message tells the person to install or trust a certificate themselves. A
network sign-in page or an intercepting proxy shows up as
`certificate_untrusted` or `server_unavailable`, and the right step there is
another network or the operator. Settings may point at its own optional
**Custom CA certificate path** field, for a CA file the operator handed out.

### The saved SSH connection offer

**Bridge operation.** `{"op":"alternatives"}` on the
[settings bridge](#local-contract) returns

```json
{"alternatives": [{"id": "8c1f…", "name": "Office SSH", "transport": "ssh"}]}
```

one entry for each saved native connection other than the one this desktop
process runs, the original configuration included. If the running connection was
[changed from SSH](#changing-a-workspaces-connection-577), a separate
`previous` key names it. The bridge passes the
profile paths it already owns (never a path from the renderer) to the settings
helper's `summary` operation, which reads each file with
`read_config(…, load_trust=False)` and returns `ClientConfig.destination`, the
same function `GET /api/destination` uses, or null for a file that is absent,
unreadable or not a valid profile. `summary` takes no lock, opens no key or
certificate file, writes nothing and makes no network request. The bridge
runs each answer through the destination allowlist and keeps only `id`, `name`
and `transport`, with the name made safe for display as the destination
route's `profile_name` is; an entry without a valid destination, or whose name
has nothing to show, is left out. It never
answers with catalog `fields`, a path, a host, a user or a credential. A helper
that predates `summary` (it answers `invalid_configuration`) gives
`{"alternatives": []}`: asking it again would change nothing. A host that offers
no connection types (native Windows) gives the same without running the helper.
Any other failure is an error, so that it is not mistaken for "no saved
connections": HTTP 503 `unavailable` when the helper cannot be run or its answer
not read, and HTTP 200 `{"error":"unavailable"}` for any other helper error or
an answer that is not a list of the requested length. Because operations share
one queue, the bridge ends a `summary` helper after 10 seconds, so that it cannot
hold up a `select` for as long as a connection test may take. On Windows (WSL2)
the bridge can end only `wsl.exe`, which does not reliably end the helper inside
WSL, so on macOS and Linux the helper also ends itself 10 seconds after it has
read a `summary` request. On Windows (WSL2) the 10 seconds cover the helper, not
starting WSL itself: the path translation before it, which starts WSL when it is
not running, has its own limits. The bridge sends at most
60,000 bytes of paths, in catalog order after the original configuration, because
the helper refuses a request over 65,536 bytes; later entries are not offered. `summary`
expands `~` in each path, as `create` and `setup` do, and answers null for a
path that is then not absolute. The operation is matched before host actions
and, like every operation, runs in the bridge's queue and answers `switching`
once a switch has committed. The renderer calls it once each time a failure
appears and again when Settings closes while the failure is shown, because the
file of a saved profile may have disappeared or come back. Adding or renaming a
connection needs no such read: **Save & connect** opens a new page, which reads the
list, or fails inside Settings, which reads it again on closing. The renderer never calls it per poll. After any error what
is on screen stays, and a later poll asks again, 30 seconds after the error at
the earliest. Reading the list again clears the line about an earlier refused
switch. The transport
comes from the profile file, not from the catalog's `provider`, because the
original configuration has no provider in the catalog.

**When the offer is shown.** The renderer adds the offer to the connection
problem notice only when all of these hold:

- `GET /api/destination` reports a valid destination with transport `https`;
- it reports one of the three direct failure classes;
- `alternatives` lists at least one entry with transport `ssh`.

The offer therefore appears on the HTTPS profile's sign-in screen and in its
Workspace while the outage lasts, and disappears when a later exchange
succeeds. It is never shown for a sign-in rejection, for a Local or SSH
profile, after a failed Settings test, in a browser Console, or on native
Windows. Without a saved SSH connection the notice shows the classified
message and **Open Settings**, and no offer.

**What the offer does.** One button per saved SSH connection, labelled
**Switch this window to "{name}" (SSH)**, with the sentence: "Only this window
switches. Agents connected through "{current profile}" stay on that
connection. "{name}" uses its own sign-in, and TeamUp cannot check whether it
leads to the same TeamUp Server." The last part is there because it is true: a
saved SSH connection can lead to another team's Server, and nothing on this
computer proves otherwise, so TeamUp compares nothing and never presents the
two as one Server. With several saved SSH connections the sentence says "Each
SSH connection". The offer names the saved connection only as the person named
it, never its host. Nothing is selected
automatically, on a timer or on page load. A click sends exactly
`{"op":"select","id":"<id>"}`, the existing operation, and nothing else:

- The request carries no username, password, token, grant or scope, and
  `select` makes no helper call. It starts or attaches to that profile's Client and then writes the
  catalog's `active` entry and [shows the profile in this window](profile-switching.md).
- The HTTPS profile is preserved byte-for-byte: its profile file, account
  token, Client socket, bindings, offline cache and Keychain item are not
  read, written or moved, and a running Client of the HTTPS profile is not
  stopped: one that has signed in keeps serving its agents. Those agents do not
  follow the window.
- After the switch the SSH profile starts the way it always does. OpenSSH
  runs in batch mode with strict host verification, so an unknown or changed
  host key gives `host_verification_failed` and no connection. The SSH profile
  has its own sign-in: its own profile file and account token, and a Keychain
  item keyed by its own profile path, which is submitted only when its
  remembered scope matches the SSH transport (`scope_changed` otherwise). It
  asks for a username and password unless a sign-in was remembered for that
  profile or its Client is already signed in. A credential saved for the HTTPS
  profile is never submitted to it.
- `select` fails without changing anything when that profile's Client cannot be
  opened, and is refused with HTTP 403 `forbidden` from any other origin. The
  renderer then shows a message and nothing changes.
- A restart at any point opens whichever entry the catalog names. Before the
  catalog is written that is the HTTPS profile; after, the SSH profile. To go
  back, the person selects the HTTPS connection in Settings.

**Saved-credential retry.** The background retry of a remembered sign-in
([Remember me on macOS](#remember-me-on-macos)) is unchanged. It still keys on
HTTP 503 with state `unavailable` and retries every class alike.

### Compatibility

| Combination | Behaviour |
| --- | --- |
| Older Client, newer desktop or renderer (WSL runtime, or a desktop attached to a running Client) | No `failure` in either answer and Settings returns `server_unavailable` as before: the general sign-in message, no notice and no offer. A helper without `summary` gives no alternatives |
| Newer Client, older desktop | The older macOS bridge rebuilds the login answer without `failure` and the older destination bridge drops it. The older renderer shows its general messages and treats the two new Settings codes as an unknown code ("Could not complete the request…") |
| Older renderer, newer Client, in any host | Ignores `failure` and the `alternatives` operation, and never offers a switch |
| Browser Console | The Client serves its own renderer, so there is no skew. The notice and the sign-in line appear; there is no settings bridge, so no offer and no **Open Settings** |
| Native Windows | Publishes neither the destination route nor connection types. Unchanged |
| CLI and MCP | `ClientError` code `unavailable` and its message are unchanged. `teamup-client login` prints what it printed before, except that a TeamUp 401 or 403 with another code is reported as the refusal it is |
| Existing profiles and catalogs | Nothing is migrated or rewritten. `transport` is read from the profile file each time |
| Server | No route, field or permission changes; classification happens in the Client |

### Verification

- `test_failure.py`: each class against real listeners (refused port, plain
  HTTP on a TLS port, an untrusted, an expired and a wrong-name certificate),
  and that SSH and private-socket profiles get no class.
- `test_settings.py`: the probe returns each class; `summary` returns the
  destinations and never a path, and changes no file.
- `test_console_failure.py` and, with a real Client,
  `tests/system/test_console_connection_failure.py`: `POST /api/login` and
  `GET /api/destination` against a TLS listener, for a certificate failure, a stopped
  Server, an address that never answers, a non-TeamUp answer and a wrong
  password; the field clears after a success, expires, and is not shown for an
  edited profile's other Server; and a request log showing that signing in to
  a second profile sends nothing to the first profile's Server and never the
  first profile's token.
- `tests/integration/test_settings_bridge.py`: the desktops' settings bridge
  with a real settings helper process: each failure class, one of them also from
  first run, the offer, a switch that leaves the first profile as it was, and a
  saved profile whose file is gone.
- `test_upstream_send_errors.py` is unchanged and still passes.
- `settings.test.cjs`: `alternatives` for a named SSH entry and an SSH
  original, never fields; the offer's `select` leaves the HTTPS entry and file
  bytes unchanged and invokes no helper; refusals from another origin and
  during `switching`; a restart opens the SSH entry; an older helper.
- `console-protocol.test.cjs`: the login bridge copies only an allowlisted
  `failure`, and the saved-credential retry still runs with it.
  `keychain.test.cjs`: a sign-in remembered for the HTTPS profile is not
  submitted on the SSH profile, also when its Keychain item is copied there.
- `console-destination.test.mjs` and `console-setup.test.mjs`: the notice and
  wording for each class, the offer with and without a saved SSH connection,
  what the button passes on, that the offer claims nothing about the Server it
  leads to, that it is read again after Settings closes and after an error but
  not per poll, that a poll keeps the focused button, answers without `failure`,
  and the Settings and first-run messages.
- The real unpackaged macOS app with a temporary profile against a loopback
  TLS Server: without the CA, with the Server stopped, with a wrong password,
  and with and without a saved SSH connection.

## Changing a Workspace's connection (#577)

A person whose Workspace reaches the Server through SSH can move the same Workspace to the Server's HTTPS address, and back. The Workspace keeps its sessions, approvals, member and room IDs, pending work and local bindings. **Change connection** is separate from **Add connection**, which makes a separate Workspace for another Server or account.

### Rules

1. The new address must prove, before any account token, member token or password is sent to it, that it is the same running Server and that the ticket belongs to the same account. The proof is a [transport ticket](client-server-v1.md#server-identity-and-transport-tickets-577) issued over the current connection.
2. The profile changes in place in one atomic write. That write is the only commit point: before it the profile file is byte for byte as it was, and after it a failed or interrupted change either completes or restores the old connection.
3. No stored row is rewritten. The Client keeps its keys by freezing them (`workspace_scope`).
4. The Client restarts during a change, so agent calls fail with `unavailable` until the Client runs again and, on the desktop, until the person has signed in. The remembered password and the offline view stay tied to the transport: the person enters the password once after a change.
5. The change is offered from a managed SSH, private-socket or loopback HTTP connection to HTTPS, and from there back to exactly the connection before it. For another HTTPS address, go back first. A profile that began with HTTPS has nothing to change. A [personal Server](personal-server.md) has no HTTPS address, so its profile offers no change either. One that uses an `enrollment_key` instead of an account cannot be changed, because it cannot obtain a ticket.
6. A changed profile belongs to this procedure only while its address is the one that was proven: the key of the configured address equals `workspace_scope.address`. After an edit by hand the procedure refuses with `connection_edited`, offers nothing and writes nothing. [`server-moved` or this action](#this-action-or-server-moved) says what to do then.

### Profile fields

| Field | Contents |
| --- | --- |
| `workspace_scope` | The local keys of the Workspace as they were before its first change: `state` (credentials, approvals, notices), `rooms` (room store), and `server` and `spellings` (what [`server-moved`](mcp-client-v1.md#owner-commands) and #854 use to recognize the address). `address` is the key of the one address that they cover. For any other address the field is ignored. The store labels the frozen key with both addresses, such as `https://team.example.com (moved from SSH team-server, …)`, so that `server-moved` can name it without confusing it with records kept under the HTTPS address itself. |
| `expected_server` | `server_id` and `owner_id` from the ticket, and `confirmed`: false from the commit until the first check over the new connection succeeds. |
| `previous_transport` | The former `server_url`, and `server_socket`, `managed_ssh` and `ca_file` if they were set. It is kept for as long as the Workspace uses HTTPS. |

`expected_server` and `previous_transport` occur only together. Going back removes all three fields. If the SSH settings then give the same keys as before, which they do unless `secure_private` was edited meanwhile, the profile has the same contents as before the first change; otherwise `workspace_scope` stays.

### The change

The desktop's settings bridge asks the settings helper, a separate process of the Client runtime. It never sends a path or a credential to the renderer.

One change runs at a time. From its first step to its end the helper holds the private lock `<socket>.change.lock`, which the system releases if the helper dies. A second `move` or `return` answers `change_in_progress`; `resume` waits for the lock. Steps 1 and 2 together have 45 seconds. The helper has its own deadline, shorter than the bridge's, because the bridge cannot end a helper inside WSL. It also does not begin step 3 if the desktop process that started it is known to have gone.

1. **Probe.** Over HTTPS with certificate verification: `GET /v1/version` and `GET /v1/server-identity`. No credential.
2. **Prove.** Through the current connection: read the identity, compare it, and obtain a ticket with the profile's account token. For managed SSH the helper opens its own forward in a private temporary directory, so the running Client is not disturbed. Then redeem the ticket over HTTPS, without a bearer, and compare both IDs. The Client keeps running until here, so a refusal interrupts nobody.
3. **Stop and lock.** Ask the running Client to stop, wait until it has released the profile lock, and take that lock. If the profile is no longer what step 2 read, for example because another change or a sign-in finished first, stop with `profile_changed`.
4. **Commit.** Replace the profile once.
5. **Check.** Over HTTPS, read the identity, then the owner of the account token, and set `confirmed`. A saved login that has expired since step 2 is accepted, because the ticket named the account. If the check still fails after 15 seconds, put the former profile back and report `migration_rolled_back`. Undoing an unconfirmed change, here or in `resume`, is not *Going back* below: it restores the former fields for every kind of source, needs no ticket and keeps `account_token`.

The desktop then opens the profile again in the same window, as after a start of the app: it drops everything it knew about the profile's Client, sign-in, connection and Admin window, loads the page again and starts the Client. If step 3 or a later one fails, the page stays and the Client is started again. While a change is under way the desktop starts no Client for this profile: a launch waits until the change is settled. Other profiles are not held up. A change does not begin while the window cannot move, for example while the password sheet is open (`switching`). If the bridge gets no answer from the helper, or an error after the Client was asked to stop, it runs `resume` before it allows a Client to start. The state that `resume` reports decides the answer: a change that turns out complete, for example because only the write of `confirmed` had failed, is reported as done. If `resume` cannot tell either, the answer is `change_unconfirmed` and the record of the open change stays, so the next opening of the profile asks again before it starts a Client.

**Stopping the Client.** The helper creates the private file `<socket>.stop` beside the Client socket. A running Client looks for it every half second, removes it and stops as it does on `SIGTERM`. A Client that starts removes a leftover one. While the helper waits, it creates the file again whenever it is missing, so a Client that something else started meanwhile stops too. If the lock is not free after 30 seconds, for example because a Client that predates this rule is running, the helper withdraws the request and answers `client_not_stopped`; the profile was not changed.

**Going back** is the same change in reverse. The former connection is opened, its identity must equal `expected_server.server_id`, a ticket is issued over HTTPS and redeemed over the former connection, and the former fields are restored in one write. There is no step 5, because the restored connection was checked just before. Two cases differ:

- *HTTPS works, but the sign-in there has expired:* `sign_in_required`. If another account has signed in there, `account_mismatch`: sign in with the original account first.
- *The expected Server cannot be reached over HTTPS:* there is no connection, no valid certificate, or no answer with the expected identity. Then there can be no ticket. A managed SSH connection may be restored without one, because SSH verifies its host and the identity check still applies. The write then also removes `account_token`, which may have been issued at another address, and the person signs in again. A private-socket or loopback HTTP connection has no host verification, so it is not restored without a ticket: `proof_unavailable`.

A former connection that reaches a Server without the identity route is refused with `migration_unsupported`, also over SSH. Update that Server first. If HTTPS is down as well, the way out is by hand: edit the profile back to SSH and remove the three fields.

### Interruption

| Killed | State on disk | When the desktop next opens the profile |
| --- | --- | --- |
| During 1 or 2 | Unchanged. The Client still runs. | Nothing to do. If only the desktop was closed, the helper stops before step 3. |
| During 3 | Unchanged. The Client may have stopped. | Starts the Client on the old connection. |
| After 4, before the check finished | New connection, `confirmed: false`. | Runs step 5 again, for up to 15 seconds, then confirms or goes back. |
| After 5 | New connection, confirmed. | Updates the desktop catalog. |

Before the helper runs, the bridge records in its private catalog that a change of this profile is under way, so whoever opens the profile next knows to ask the helper (`resume`) before a Client starts. That is the next start of the desktop or, since [#575](profile-switching.md), a selection in the same window. Each profile has its own record (`changing` lists the profile paths), so another connection can be changed while one is unsettled, and settling one leaves the others. If `resume` cannot tell during a selection, the selection fails with `change_unconfirmed` and the window stays where it is. At a start the Client is started nevertheless; a profile that is not `confirmed` still refuses every other Server. `resume` waits until no other helper works on the profile, so it always reads a final state: a helper that had already passed step 3 when the desktop closed finishes first. If the profile was edited by hand meanwhile, `resume` changes nothing, and the desktop clears its record and starts the Client as usual. The catalog's type and fields of a named connection are a projection of the profile and are written from the helper's answer. A ticket that was never redeemed expires.

### While the Workspace uses the new connection

A Client whose profile has `expected_server` reads `GET /v1/server-identity` before its first other request to the Server, sign-in included, and again after a connection attempt to the address has failed. If the answer names another Server, no credential or password is sent: requests fail with `unavailable` (a send with `not_sent`), the message says that the address answers as another TeamUp Server, and the Client asks again after 30 seconds. The Client does not notice a Server that is replaced behind a proxy which keeps accepting connections, because no connection attempt fails: until the next failed attempt or restart, that Server receives the member tokens, as it would on any other profile. This part stays open in [#854](https://github.com/Jianyu010/TeamUp/issues/854). If the address cannot be reached the request fails as before. If the Server answers 404, it is a version without the route. The Client then goes on only if the profile is `confirmed` and its address is the one that was proven, because refusing would disconnect every agent of the Workspace whenever the Server is rolled back. There the Client trusts the address, as it does for every other profile. In any other case, an edited address above all, 404 counts as another Server, and nothing is sent. Step 5 and `resume` never accept it.

An account other than `owner_id` that signs in later is treated as on any other profile: the Server decides what it may use.

### Codes

| Code | Meaning |
| --- | --- |
| `migration_unsupported` | One of the two addresses is a Server without these routes. Nothing was sent. Separate Workspaces remain possible. |
| `server_identity_mismatch` | The new address is not the Server this Workspace uses, or could not redeem the ticket. No credential was sent to it. |
| `account_mismatch` | The account signed in now is not the one the Workspace was changed with. |
| `sign_in_required` | The current connection refused the account token, or the profile has none. |
| `source_unavailable` | The current connection could not be opened, so there is no ticket. |
| `rate_limited` | Too many tickets. Try again after two minutes. |
| `profile_changed`, `client_not_stopped` | See step 3. The profile was not changed. |
| `change_in_progress` | Another change of this profile is still running. |
| `connection_edited` | The profile was edited by hand after a change. See rule 6. |
| `proof_unavailable` | The way back has no host verification of its own and HTTPS cannot provide a ticket. |
| `change_failed` | The change ended with an error of this computer after the Client was asked to stop, and the former connection is still in place. |
| `change_unconfirmed` | It is not known yet which connection the profile has. TeamUp asks again before it next opens the profile. |
| `migration_rolled_back` | The new connection stopped working after the commit. The former one is in place again. |
| `connection_failed`, `certificate_untrusted`, `server_unavailable`, the SSH codes | The new address could not be used, as in **Test connection**. Nothing was changed. |

### Settings bridge and helper

`describe` answers `moves: true` when the runtime supports a change, and `list` passes it on; without it the renderer shows no action, and the bridge refuses the operations with `update_required`. The bridge accepts the operations only for the connection that this process runs, and answers `switching` once a change has committed.

| Bridge operation | Answer |
| --- | --- |
| `{"op":"connection"}` | `{"current": destination, "previous": destination or null, "change": "move", "return" or null}`. `change` is null if the profile cannot be changed (rules 5 and 6). The rest are [display-safe destinations](#client-read-get-apidestination). |
| `{"op":"move","fields":{"url","ca_file"}}` | `{"state":"switching"}` or `{"error": code}`. |
| `{"op":"return"}` | The same. |

When the running connection can go back to SSH, the answer of `alternatives` (#572) has a separate key, `"previous": {"id", "name"}`. The running connection never joins the `alternatives` list, so an older renderer, which ignores the key, cannot offer to select it. The problem notice then offers **Return "{name}" to SSH** and says that the Workspace and its agents go back together, unlike a switch to another saved connection. `list` carries `"notice"` when a change was still open as the profile was opened: `migration_rolled_back` if it was undone, `change_unconfirmed` if its outcome is still not known. `connection`, like `list` and `alternatives`, does not withdraw a pending selection; `move` and `return` do.

### Compatibility

| Combination | Behaviour |
| --- | --- |
| Older Server on either side | `migration_unsupported`; separate Workspaces as before |
| Older Client runtime, newer desktop | No `moves`, so no action |
| Older Client on a changed profile | Refuses to start ("Invalid Client configuration fields") and changes nothing. Go back to SSH before a downgrade |
| Existing profiles | Nothing is migrated. An empty HTTPS connection made earlier stays until the person removes it |
| Disconnected SSH connection (`connection.intent`) | The person's choice is kept: after going back it is still disconnected until they reconnect |
| Browser Console, native Windows, CLI | No action. They run a changed profile like any other |

### This action or `server-moved`

[`teamup-client server-moved`](mcp-client-v1.md#owner-commands) is the way to move by hand. The two do not replace each other.

| | Change connection | Edit the profile, then `server-moved` |
| --- | --- | --- |
| Use it when | A desktop Workspace goes from SSH, a private socket or loopback HTTP to HTTPS, or back, and the Server answers on both sides | The Server has a new host name, an HTTPS address becomes another one, the old address is already gone, or there is no desktop app |
| Who says it is the same Server | The Server, with a one-time ticket | The owner |
| What it writes | The profile only | Copies of records in the Client's store only |
| Undo | **Return to SSH** | Edit the profile back |

They cannot leave a profile half-moved between them:

- Each one needs the profile lock, so they never run at the same time. Each write is atomic.
- After a change the Workspace still uses its one set of records. `server-moved --from` the former address is therefore refused, because the Client has no other records under that name, also when a change was interrupted between steps 4 and 5. If the store has records of the same SSH address under other settings, such as another key file, the command adds those to the same set. `server-moved --from` any third address adds to that same set, so its result survives both a rollback and going back.
- After a later edit by hand of a changed profile, `server-moved` copies the records to the new address, and sessions may then continue there. Going back would bring up the older set, so rule 6 refuses it. Remove the three fields above with such an edit, so the profile is an ordinary one again; otherwise a later rollback of the Server to a version without the identity route stops every agent. Run `server-moved` without `--from` first and pass the label it shows for the earlier records. To use SSH again, edit the profile back in the same way, and run `server-moved` if agents were used at the edited address. It fills empty places only; for a session that was bound again meanwhile, see *Way back* in the [Client contract](mcp-client-v1.md#session-attachment).
- If the profile was used by hand at the same HTTPS address before the change, the records of that time stay under that address. Sessions that exist only there are withheld; `server-moved --from https://…` adds them.

**What this does for [#854](https://github.com/Jianyu010/TeamUp/issues/854).** A change never sends a member token, an account token or a password to an address that has not redeemed a ticket from the old one. The only exception is going back over managed SSH without a ticket, to the address those member credentials already belong to. This is the proof that #854 asked for, for this one path. Not solved: a profile without `expected_server` still sends `account_token` or `enrollment_key` to whatever address is written into `server_url` by hand. With `expected_server`, an edit that leads to another Server by mistake is caught, but a Server that lies about its identity is not, and neither is one that takes over behind a running proxy until the next failed connection. #854 stays open for these parts.

### Long-lived agent connections

What was observed, and no more than that. `teamup-mcp` opens a new local connection for each call, and the one long-lived connection it holds, the Claude Code `attach`, is opened again by the same process after the Client has restarted and the person has signed in, with a delay of at most 10 seconds between tries. An agent started before a change therefore works after it with the same `TEAMUP_SOCKET`. A call made while the Client is stopped fails with `unavailable`, and TeamUp does not repeat it. A mention that arrives while the Client is stopped wakes the agent afterwards. A wake that the Client was submitting at the moment it stopped is not repeated, as after any Client restart ([wake delivery](mcp-client-v1.md#wake-delivery)); the mention stays in `teamup_notifications`.

### Verification of a connection change

- `tests/system/test_connection_move.py` runs a real Server, Client, agent and settings helper with a real HTTPS listener: identities and wake before and after each way (from a local forward, a real OpenSSH server and loopback HTTP), a restored database copy and another Server with the same username, an older Server, the helper or the Client killed at each step, two changes at once, a sign-in during a change, the way back with and without HTTPS, and `server-moved` before and after a change.
- `tests/client/shared/src/teamup_client/test_connection_change.py` covers the profile fields, a Client that does not stop and a helper whose desktop has gone. `tests/server/src/teamup_server/test_transport_tickets.py` covers the routes.
- `tests/client/shared/desktop/profile-switch-hosts.test.cjs` runs both desktop hosts' own main modules: opening the profile again after a change, a refused change, and a selection that has to settle one first.
- `tests/client/shared/desktop/settings.test.cjs`, the Console's `console-settings.test.mjs` and `console-destination.test.mjs`, and `tests/integration/test_settings_bridge.py` cover the bridge, the renderer and both with the real helper.
- NS-50 (nightly) and NP-31 (weekly) in the [scenario catalog](../../tests/scenarios/README.md). None of these run on native Windows, which offers no change. No test covers the packaged desktop apps or a Client inside WSL.
