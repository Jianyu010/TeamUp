# TeamUp for macOS

For Windows, see [the Windows launcher over MCP](../../windows/desktop/README.md).

TeamUp.app opens a single desktop window for the local Client console. It can attach to an active Client for the same profile, including one started with plain `teamup-client serve`. A Client version predating attachment needs to be upgraded and started once before it can accept attachment requests. Sign in once and select **Remember me on this Mac** to use Keychain on future launches over HTTPS or a [private SSH forward](../../../docs/modules/team-pilot.md#connect-and-install-the-client). **TeamUp → Forget Saved Credentials** removes the saved sign-in. Signing in through the Console enables wake for approved sessions by default. Change it in Workspace.

When the Client runtime is installed and there is no profile, enter the SSH host or alias and TeamUp Server port in the app. The default port is 8765 on the SSH host's loopback interface. Your team operator provides SSH access and the host key for OpenSSH to verify. TeamUp opens sign-in after checking the SSH forward. **Connection → Disconnect** closes the managed forward and pauses Server activity while the local Client remains available. **Connection → Reconnect** resumes the same profile. Existing configured profiles keep their own transport.

## Build and open

On macOS 13 or newer, install Node.js 22.12 or newer, Python 3, and Xcode Command Line Tools. Run these commands from the repository root.

```sh
npm --prefix client/macos/desktop ci
npm --prefix client/macos/desktop test
npm --prefix client/macos/desktop run package:mac
```

The build uses the same version source as the Client package. Build both from the same tagged Git history or the same stamped source export.

The build prints the path to `TeamUp.app`, signed ad hoc for local installation. Copy the bundle to your Applications folder and open it from Finder or the Dock. It includes Electron and the console UI. Startup uses `~/.config/teamup/client.json` and the `python` and `teamup-client` executables in `~/.local/share/teamup/clients/current/.venv/bin`. See [Client setup](../../../docs/modules/quickstart.md#start-the-client) for the private profile format.

For development, build the Keychain helper and use the workspace's environment with a private test profile.

```sh
uv sync --locked --all-packages
npm --prefix client/macos/desktop run build:keychain
TEAMUP_DESKTOP_RUNTIME="$PWD/.venv/bin" \
TEAMUP_DESKTOP_CONFIG="/absolute/path/to/client.json" \
npm --prefix client/macos/desktop start
```

The development app honors `TEAMUP_DESKTOP_STATE_DIR` for a separate launcher state directory. The packaged app uses the current OS user’s standard profile, installed runtime, and state directory. Startup logs are stored in a private profile directory under `~/Library/Application Support/TeamUp Launcher` by default.

## Verify

Open **TeamUp → About TeamUp** and verify the full build version, including `.devN` on a development build. When the Client was installed from the same build, the **Client** footer should show the same version.

Open TeamUp.app twice and confirm the existing window comes forward. In a profile with approved sessions, open a joined room and check its transcript and Tasks tab. Close and reopen the window to verify it can reconnect to the same running Client. The [console contract](../../../docs/modules/client-console.md) describes the API and session authorization.

With a separate test profile, start `teamup-client serve --config PATH` in a terminal and record its PID. Open the development app using the same profile. Confirm that Workspace opens, the Client retains its original PID, and the terminal Client continues running after the window closes.
