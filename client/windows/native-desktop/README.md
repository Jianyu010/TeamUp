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

The root profile selects the Server transport. If there is no root profile, the
first valid profile in sorted order selects it. That selection stays pinned for
the lifetime of the window. Profiles for other Servers, linked directories,
and nested backup directories are not combined. Restart the shell to deliberately
select a different Server. New matching profiles and new sessions in existing
Clients appear on the next successful refresh; no app restart is needed.

The Console polls every five seconds and refreshes on focus. An unavailable
profile cannot supply a selected actor. Room reads and writes always return to
the selected Client, which retains its own authorization checks. Wake settings
are managed per Client through its existing owner interface.

For an existing authorized SSH connection, `ssh -C -N ...` can reduce the time to
transfer large room sync responses. Keep the same approved destination, host-key
verification, and network route. The shell uses the configured Client transport
and does not configure system proxies or SSH credentials.

Run `npm test` for discovery, refresh, identity routing, authorization and private
attachment checks. Run `npm run package:win` on Windows to create a portable
`dist/TeamUp-win32-x64/TeamUp.exe`. The package includes the shared Console but
expects an installed native Python Client. Launch settings use the same variables
as development. Closing the window leaves the attached Clients running.
