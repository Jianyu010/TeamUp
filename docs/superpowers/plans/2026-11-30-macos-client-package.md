# macOS Client Package Implementation Plan

**Goal:** Give a teammate a single Client-only download for joining an existing pilot Server.

**Architecture:** Build the desktop, Client and local MCP from one source checkout. Keep writable profile and authorization state at the existing locations and put the executable runtime inside the signed application.

**Tech Stack:** Electron Packager, Python 3.12, uv lockfile, macOS codesign and ditto.

1. Record the [artifact contract](../../modules/macos-client-package.md). Cover the package version, runtime entry points, distribution contents, and manual replacement procedure.
2. Add failing Node tests in `tests/client/macos/desktop/packaging/` for artifact naming and rejection of mismatched or Server runtime content. Run `npm --prefix client/macos/desktop test`.
3. Stage a relocatable Python runtime, install locked dependencies of the MCP workspace package and the two first-party wheels, and add relative Client and MCP commands. Package the runtime with Electron and verify the signed payload before archiving it.
4. Add the bilingual teammate quickstart and link it from both editions of the repository README. Describe Mac first launch, SSH setup, MCP session approval and an update that leaves the profile in place.
5. Build and verify the ZIP on macOS. Launch the installed app and bundled MCP against a disposable SSH-connected Server and preserve local state across application replacement. Record the exact test environment and any unverified behavior.
