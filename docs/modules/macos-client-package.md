# macOS Client package

The macOS desktop packager under `client/macos/desktop/packaging/` provides the Client-only pilot artifact for [#217](https://github.com/Jianyu010/TeamUp/issues/217). It builds on the [local Client Console](client-console.md) and the existing [Client and local MCP](client-mcp.md) entry points. Connection setup and sign-in belong to the Console and Client.

## Artifact

`npm --prefix client/macos/desktop run package:mac` builds for the architecture of the native macOS build host. It produces `TeamUp-<version>-macos-<arm64|x64>.zip` and a matching `.zip.sha256` file in `client/macos/desktop/dist/`. The ZIP contains `TeamUp.app` at its root.

The bundle includes the locally signed Electron app, launcher, Keychain helper, relocatable Python, locked dependencies for the Client and MCP, and the TeamUp collaboration skill. `Contents/Resources/runtime/build.json` records the full TeamUp `version` and `architecture`, and the source `commit` when available from Git or the source export’s `GITHUB_SHA`. Git builds require a clean checkout and package committed inputs. Stamped source exports remain supported. The About panel and bundled Client distribution report the same TeamUp build version. The local MCP distribution is built from the same source revision and keeps its independent Python package version. The bundle excludes the TeamUp Server, Server provisioning, and any user data.

Two stable entry points in `Contents/Resources/runtime/bin/` are `teamup-client` and `teamup-mcp`. The desktop uses the bundled runtime when installed and retains the runtime override for source development. Harnesses run the installed MCP command over stdio and pass the existing private socket and binding environment as described by the [MCP contract](mcp-client-v1.md#startup-and-binding).

## Profile and updates

A manual update replaces TeamUp.app at its existing path after the current packaged runtime stops. The Client profile, bindings, and local state stay at their existing paths outside the bundle. The macOS Keychain entry remains scoped to the profile. Updating does not stop an independently started Client. An active compatible external Client remains eligible for Console attachment.

The pilot app uses an ad hoc signature. The teammate checks the artifact against the operator-provided SHA-256 and may need to approve the app through macOS Privacy & Security.

### Signing continuity

The pilot remains available for local testing. An ad hoc signature can change its designated requirement on every build. A stable bundle ID or an unchanged helper alone does not preserve access to Electron’s encryption key. The first transition to a trusted signer can require a manual sign-in and a new explicit **Remember me** selection. Do not delete the old item on a timeout or copy decrypted records between profiles.

For distribution, set `TEAMUP_MACOS_SIGN_IDENTITY` to a trusted Developer ID Application identity. Use the same signer for the app and helper. For each subsequent build set `TEAMUP_MACOS_PREVIOUS_APP` to the previous verified distribution bundle. Packaging checks both signed bundles and both helpers before archiving. The candidate app stays in disposable staging so a failed continuity check does not replace the comparison bundle or publish an archive. A missing Team ID, a different Team ID or a changed designated requirement for either component rejects that continuity check. Omit the previous bundle only on the first signed build or a deliberate signing transition. See [Apple’s signing guidance](https://developer.apple.com/library/archive/technotes/tn2206/_index.html) and [Electron safeStorage](https://www.electronjs.org/docs/latest/api/safe-storage).

### Prepare for Update

**Settings → Prepare for Update** uses `POST /api/connection/stop-for-update`
over the selected Client's existing private owner socket. The Electron main
process holds the launch credential and sends an empty request with the
required loopback Origin. The desktop Settings action requests the existing main-process shutdown flow. Agent MCP and browser listeners have no stop-for-update operation.
Packaged Electron opts in when its launcher starts a new desktop Client. An
attached Client keeps its original capabilities. The request authenticates to
the same live Client endpoint and does not transfer ownership.

A Client with managed SSH gates upstream operations and waits for its transport
owner to close the forward without changing saved connection intent. An
app-owned Client using an external forward stops its own runtime and leaves
the external forward in place. It replies with
`200 {"state":"stopping"}` before beginning local shutdown. The Client closes its
agent IPC, releases the profile lock, and then removes its private Console endpoint. The
desktop waits for the private endpoint to disappear before it quits so the
teammate can replace the app at its existing path.

A Client that returns `404` is left to its original owner. If the response is interrupted, the desktop checks the same private endpoint for shutdown. A retry checks that generation before sending another request. While shutdown remains unconfirmed, the desktop does not start a new Client for the update. No PID or socket from another profile is signalled.
