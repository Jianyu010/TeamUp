# macOS Client package

The macOS desktop packager under `client/macos/desktop/packaging/` provides the Client-only pilot artifact for [#217](https://github.com/Jianyu010/TeamUp/issues/217). It builds on the [local Client Console](client-console.md) and the existing [Client and local MCP](client-mcp.md) entry points. SSH setup and sign-in belong to the Console and Client.

## Artifact

`npm --prefix client/macos/desktop run package:mac` builds for the architecture of the native macOS build host. It produces `TeamUp-<version>-macos-<arm64|x64>.zip` and a matching `.zip.sha256` file in `client/macos/desktop/dist/`. The ZIP contains `TeamUp.app` at its root.

The bundle includes the locally signed Electron app, launcher, Keychain helper, relocatable Python, locked dependencies for the Client and MCP, and the TeamUp collaboration skill. `Contents/Resources/runtime/build.json` records the full TeamUp `version` and `architecture`, and the source `commit` when available from Git or the source export’s `GITHUB_SHA`. The About panel and bundled Client distribution report the same TeamUp build version. The local MCP distribution is built from the same source revision and keeps its independent Python package version. The bundle excludes the TeamUp Server, Server provisioning, and any user data.

Two stable entry points in `Contents/Resources/runtime/bin/` are `teamup-client` and `teamup-mcp`. The desktop uses the bundled runtime when installed and retains the runtime override for source development. Harnesses run the installed MCP command over stdio and pass the existing private socket and binding environment as described by the [MCP contract](mcp-client-v1.md#startup-and-binding).

## Profile and updates

A manual update replaces TeamUp.app at its existing path after the current packaged runtime stops. The Client profile, bindings, and local state stay at their existing paths outside the bundle. The macOS Keychain entry remains scoped to the profile. Updating does not stop an independently started Client. An active compatible external Client remains eligible for Console attachment.

The pilot app uses an ad hoc signature. The teammate checks the artifact against the operator-provided SHA-256 and may need to approve the app through macOS Privacy & Security.
