# Console-managed SSH connection

Status: proposed contract for [#216](https://github.com/Jianyu010/TeamUp/issues/216).

## User flow

A teammate opens the macOS console, chooses the SSH host or alias supplied by the team operator, and signs in to the existing TeamUp Server. The team operator provisions SSH access, the verified host key, the remote listener target, and a TeamUp account. First launch with an empty profile shows setup before starting a Client. Setup uses the person's OpenSSH configuration and available SSH credentials. The app shows a specific setup error when host verification or noninteractive authentication fails. TeamUp account sign-in starts after the forward is reachable.

A successful launch leaves one local Client and one TeamUp-managed SSH forward for the profile. Closing the window leaves both active. Reopening it attaches to the existing Client and uses the same forward. If a tunnel drops, the managed connection retries in the background while the user wants to be connected. The console uses its existing read-only cache rules while connectivity and authorization are restored.

On macOS, **Connection → Disconnect** pauses TeamUp network activity, suspends agent wake delivery, closes Admin connections for the profile, and stops the app-owned forward. The Client process keeps its local console and existing agent IPC available. A Server-dependent request reports unavailable while disconnected. TeamUp keeps the sign-in and agent bindings so **Connection → Reconnect** can resume them. Opening another console after an explicit disconnect presents **Disconnected** until the user reconnects. As with an unexpected outage, any eligible cached presentation remains subject to its existing expiry and authorization rules.

## Owners and interfaces

| Owner | Proposed responsibility |
| --- | --- |
| macOS connection support under `client/macos/desktop/connection/` | Bootstrap and supervise a private forward. Start and stop only the SSH process created for the selected profile. Report transport readiness and sanitized setup failures. Reuse the verified transport on attachment and keep process ownership after the window closes. |
| Shared Client connection lifecycle under `client/shared/src/teamup_client/_connection/` | Write and reconcile the durable connection intent for the profile. Coordinate transport lifecycle, gate upstream work, and publish local connection status. |
| Shared console renderer under `client/shared/src/teamup_client/console/` | Present setup and connection status. Use named desktop bridge calls for setup and owner actions. |
| macOS shell | Register the native Connection menu, close the profile's Admin window on disconnect, and wire the Client and transport interfaces. |

The transport integration uses a narrow start, stop, and observe interface scoped to one profile. The transport provider keeps process and socket identity private. The shared Client can report the desired connection state without knowing about OpenSSH process internals. Neither process IDs nor credentials cross the renderer bridge.

The desktop-only local control proposes a connection status operation and an idempotent set-intent operation. The private bridge validates the current profile and owner before forwarding an action. The same control is used by the macOS menu and any in-window action.

- Status reports a persisted intent of `connected` or `disconnected`, a connection state of `setup_required`, `connecting`, `ready`, or `disconnected`, and an optional actionable error when setup cannot proceed. Transport readiness allows sign-in. The existing Workspace **Live** indication still requires account and workspace validation.
- Set intent takes the desired value. An acknowledged disconnect means the Client has persisted the user's choice, blocked new upstream calls and retries, and closed the managed forward or verified it has already stopped. The completion path also closes the profile's Admin window. An acknowledged reconnect means the Client has persisted permission to reconnect. The connection can then move from `connecting` to `ready`.
- Serialize ownership and connection-intent changes per canonical profile. On ambiguous completion, query current intent and transport ownership before repeating a process effect. A request sent to the Server before disconnect may already have taken effect. Reconnection uses the existing command recovery behavior and does not replay a request solely because the connection was interrupted.

SSH host verification uses OpenSSH trust for the configured host. Use a private, user-owned Unix socket and a dedicated SSH process. The configuration path stores the transport settings through the Client profile owner. OpenSSH remains responsible for SSH credential handling. Existing preconfigured private forwards and active unmanaged Clients stay usable. TeamUp will only stop a verified app-owned forward. An older Client without the new owner control does not expose management actions for that connection.

## Verification

- Unit tests cover connection intent across restarts, failed verification, a repeated or concurrent launch, stopping only the owned forward, and a lost or failed transport during reconnect. Verify that the desktop bridge exposes only scoped actions and sanitized status.
- System tests launch the real Client and an isolated SSH forward to a test Server. Verify first sign-in, attachment to the same processes, continued agent reachability after closing the window, explicit disconnect with no background reconnect, and an unexpected outage that does retry. Exercise a preexisting external forward and an older Client.
- The installed macOS package is exercised by the model-free Nightly tracked in [#223](https://github.com/Jianyu010/TeamUp/issues/223). It uses the real desktop and disposable Server, SSH, and release fixtures.
