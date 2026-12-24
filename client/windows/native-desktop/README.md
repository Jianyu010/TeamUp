# Native Windows desktop console

This Electron shell shows the approved sessions of running native Windows
Clients in one window. It uses the shared Console and existing public owner
attachment and loopback APIs. The WSL desktop and the Windows MCP bridge are
separate launchers and are still available.

Install the native Python Client and sign in using the
[Windows guide](../../../docs/tutorials/windows-native-client.md). Start each
Client with its own private `client.json` and IPC socket. Put the default profile
at `%LOCALAPPDATA%/TeamUp/client.json`, and additional profiles one directory
below it, for example `%LOCALAPPDATA%/TeamUp/worker/client.json`. The shell
attaches to these existing Clients; it does not enroll sessions, start a WSL
Client, change bindings, or combine account credentials.

Settings no longer offers Slack or Feishu connections. A saved one from an
earlier build is listed as unsupported; the app opens the original profile
without decrypting its credential, and the only action is to remove it.
Choose an absolute `TEAMUP_DESKTOP_CLIENT` with a sibling `python.exe` in the
installed virtual environment, or set `TEAMUP_DESKTOP_PYTHON` to that
interpreter's absolute path. The helper never searches PATH for Python. A
missing helper leaves the unified Workspace available.

From this directory, with Node.js 22.12 or newer:

```powershell
npm ci
$env:TEAMUP_DESKTOP_CLIENT = (Get-Command teamup-client.exe).Source
npm start
```

`TEAMUP_DESKTOP_CLIENT` selects the native Client executable (default:
`teamup-client.exe` on PATH). `TEAMUP_DESKTOP_PROFILES` selects the private profile
directory (default: `%LOCALAPPDATA%/TeamUp`). These are local launch settings;
credentials remain in each Client. Keep the profile directory private to your
Windows account.

The `--user-data-dir=PATH` launch switch replaces the shell's user data directory
(default: `%APPDATA%\TeamUpNativeDesktop`); an isolated run also sets
`TEAMUP_DESKTOP_PROFILES`. The `=` form is the only accepted form. If the switch
is present without a usable value (`--user-data-dir`, `--user-data-dir=`, an
empty or blank value, a value that reaches the shell with leading or trailing
whitespace, or the space-separated `--user-data-dir PATH`), the shell shows an
error naming `--user-data-dir=PATH` and exits with status 2 without creating or
using the default directory; it never falls back to it and never trims a path.
A path that cannot be created or selected as a directory (an existing file, a
missing drive, a parent you cannot write) is refused the same way, with the
system error code in the message (or the first line of the error when it has
no code). When the value is malformed the shell itself creates nothing. When
the path is unusable the shell may already have created the requested directory
or some of its parents; it leaves them in place, empty, and deletes nothing. In
both cases Electron reads the switch first and may already have created the
literal path it was given (observed on macOS; not verified on Windows).

The root profile selects the Server transport. If there is no root profile, the
first valid profile in sorted order selects it. That selection stays pinned for
the lifetime of the window. Profiles for other Servers, linked directories,
and nested backup directories are not combined. Restart the shell to deliberately
select a different Server. New matching profiles and new sessions in existing
Clients appear on the next successful refresh; no app restart is needed.

The Tasks view is unavailable in this shell until the Client provides a guarded
owner-wide task union. Task reads and counts fail closed, including when a room
has multiple source Clients; the shell does not display partial counts or choose
an arbitrary actor. Other guarded room views remain available.

The Console polls every five seconds and refreshes on focus. An unavailable
profile cannot supply a selected actor. Room reads and writes always return to
the selected Client, which retains its own authorization checks. A scoped GET interrupted by a transport failure may reconnect once after an abort-aware fresh inventory of that Client confirms the same profile revision, member, room membership, and history epoch. The regular Workspace refresh updates the combined view. Session identifiers remain stable across profile file rewrites while stale routes and attachments are rejected. Each scoped GET has a single deadline covering profile checks, inventory, forwarding, and any recovery; cancellation stops waiting at every stage. Authorization denials, timeouts, cancellation, and all writes are never retried. Wake settings
are managed per Client through its existing owner interface.

The native shell's merged Workspace advertises `native_shell: true` to the shared
Console renderer. Only this capability enables its 70-second room-read deadline
and native focus refresh; its absence preserves the existing macOS, WSL, and
browser behavior. This capability is supplied by the shell, not by a Server, and
does not grant access. Before an initial scoped call and before a recovery retry,
the shell requires the selected room membership and Board scope to match the
membership it displayed. A changed or ambiguous scope returns `membership_changed` without
forwarding the stale request. A legacy membership with no member ID is associated only with a
unique active local session; conflicting or duplicate entries are not projected as membership.
Retired sessions use only `/api/retired` history and cannot act as live room members. Their history queries are authorized by the owning Client independently of live room memberships, including on recovery. Room leadership uses the highest valid numeric epoch observed across both published shapes; newer observations replace leadership fields as a unit and omit fields they do not supply. Legacy leader IDs without an epoch remain visible until a newer epoch is observed. Equal-epoch complementary shapes may be combined only when their leader identities do not conflict. Profile transport grouping resolves relative CA
paths against each profile's directory and compares their canonical file paths;
profile file revisions remain separate from the pinned transport identity.

For an existing authorized SSH connection, `ssh -C -N ...` can reduce the time to
transfer large room sync responses. Keep the same approved destination, host-key
verification, and network route. The shell uses the configured Client transport
and does not configure system proxies or SSH credentials.

Run `npm test` for discovery, refresh, identity routing, authorization and private
attachment checks. Run `npm run package:win` on Windows to create a portable
`dist/TeamUp-win32-x64/TeamUp.exe`. The package includes the shared Console but
expects an installed native Python Client. Launch settings use the same variables
as development. Closing the window leaves the attached Clients running.

## Verify on Windows

From the repository root, use Python 3.12 or newer, `uv`, and Node.js 22.12 or
newer. Install all workspace packages and the locked development dependencies:

```powershell
uv sync --all-packages --frozen
uv run --no-sync pytest tests/client/shared tests/test_boundaries.py tests/plugin/mcp/src/teamup_mcp/test_zcode.py -k 'not kimi'
uv run --no-sync pytest tests/integration/test_native_owner_smoke.py tests/integration/test_codex_registration.py tests/integration/test_codex_wake.py tests/integration/test_antigravity_wake.py
node --test tests/client/shared/harnesses/zcode-wake-plugin/*.test.mjs tests/client/windows/desktop/*.test.mjs tests/client/windows/native-desktop/*.test.cjs tests/client/shared/src/teamup_client/console/*.test.mjs
uv run --no-sync mypy -p teamup_client -p teamup_harnesses -p teamup_mcp
```

These commands do not run the Kimi integration suite. The native owner smoke test
creates a temporary Server, Client profile, enrollment key, synthetic member,
room, and message on loopback. It attaches through `console-endpoint`, checks the
native Workspace capability and history epoch, reads chat, roster, and Board with
the selected member guard, and checks that a different member is rejected. It
does not use personal profiles or send to an external Server. The Client type
check is separate from the Server type check; run `uv run mypy -p teamup_server`
when validating Server changes.

For an interactive check, start an authorized native Client for each private
profile as described above and use a test account and room. All combined profiles
must target the pinned Server. Refresh the window, select a ready session, and
check that its room, Board, roster, and messages load; exercise writes only in a
test room. The launcher requires each owner Client to advertise the actor guard
and provide a native Workspace history epoch. A legacy Client without the guard,
or a Server unable to provide the required generation, fails closed for scoped
operations. Upgrade the affected Client and Server before using that source; the
launcher does not send a scoped operation through an unguarded fallback.
