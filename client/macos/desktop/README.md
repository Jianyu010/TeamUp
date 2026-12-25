# TeamUp for macOS

For Windows, see [the Windows launcher over MCP](../../windows/desktop/README.md).

TeamUp.app opens a single desktop window for the local Client console. It can attach to an active Client for the same profile, including one started with plain `teamup-client serve`. A Client version predating attachment needs to be upgraded and started once before it can accept attachment requests. Sign in once and select **Remember me on this Mac** to use Keychain on future launches over HTTPS or a [private SSH forward](../../../docs/modules/team-pilot.md#connect-and-install-the-client). **Settings → Forget Saved Credentials** removes the saved sign-in. Signing in through the Console enables wake for approved sessions by default. Change it in Workspace.

When the Client runtime is installed and there is no profile, the app shows **Connect to TeamUp** and offers HTTPS, SSH and Local. HTTPS takes the Server address and an optional private CA certificate file. SSH takes the host or alias and the TeamUp port, which defaults to 8765 on the SSH host's loopback interface, with an optional username, SSH port and private key; your team operator provides SSH access and the host key for OpenSSH to verify. Local takes a loopback address for a Server on the same Mac. TeamUp checks the connection, saves it as `~/.config/teamup/client.json`, and only then opens sign-in. A failed check saves nothing and can be retried. With an SSH connection, **Connection → Disconnect** closes the managed forward and pauses Server activity while the local Client remains available. **Connection → Reconnect** resumes the same profile. Existing configured profiles keep their own transport.

## Build and open

Use the [teammate quickstart](../../../docs/tutorials/macos-teammate-quickstart.md)
to install a ready-built package and sign in to a pilot.

To build on a Mac, install Node.js 22.12 or newer, uv 0.11.14 or newer, and Xcode Command Line Tools.
Run the following from the repository root.

```sh
npm --prefix client/macos/desktop ci
npm --prefix client/macos/desktop test
npm --prefix client/macos/desktop run package:mac
```

Build from a clean checkout with tagged Git history or a source export with a `TEAMUP-VERSION` stamp.
The build creates a signed `TeamUp-<version>-macos-<arch>.zip` and a matching
`.zip.sha256` file under `client/macos/desktop/dist/`. It includes Electron, the
console UI, Python, the Client, and local MCP. The installed app uses the
existing `~/.config/teamup/client.json` profile location.

Verify a built archive by passing its path to:

```sh
node client/macos/desktop/packaging/verify-package.mjs PATH_TO_PACKAGE.zip
```

For development, build the Keychain helper and use the workspace's environment with a private test profile.

```sh
uv sync --locked --all-packages
npm --prefix client/macos/desktop run build:keychain
TEAMUP_DESKTOP_RUNTIME="$PWD/.venv/bin" \
TEAMUP_DESKTOP_CONFIG="/absolute/path/to/client.json" \
npm --prefix client/macos/desktop start
```

The development app honors `TEAMUP_DESKTOP_STATE_DIR` for a separate launcher state directory. The packaged app uses the current OS user’s standard profile and state directory, and the runtime in the app bundle. Startup logs are stored in a private profile directory under `~/Library/Application Support/TeamUp Launcher` by default.

## Verify

Open **TeamUp → About TeamUp** and verify the full build version, including `.devN` on a development build. The **Client** footer should show the same version when TeamUp starts its bundled Client.

Open TeamUp.app twice and confirm the existing window comes forward. In a profile with approved sessions, open a joined room and check its transcript and Tasks tab. Close and reopen the window to verify it can reconnect to the same running Client. The [console contract](../../../docs/modules/client-console.md) describes the API and session authorization.

With a separate test profile, start `teamup-client serve --config PATH` in a terminal and record its PID. Open the development app using the same profile. Confirm that Workspace opens, the Client retains its original PID, and the terminal Client continues running after the window closes.


After a workspace setup with `uv sync --locked --all-packages`, the automated
macOS package system check signs into a disposable pilot through
an SSH forward, approves a model-free MCP session, and checks its member
identity after replacing the app at the same path. Pass absolute paths to the
current and previous signed ZIPs to test a version upgrade.

```sh
TEAMUP_MACOS_PACKAGE="/absolute/path/to/current.zip" \
TEAMUP_MACOS_PREVIOUS_PACKAGE="/absolute/path/to/previous.zip" \
uv run --no-sync pytest -q tests/system/test_macos_client_package.py
```
