# Managed SSH Connection Implementation Plan

**Goal**. Open the macOS console through a verified app-owned SSH forward and control it through the existing private desktop listener.

**Architecture**. The desktop transport provider owns the OpenSSH child and its private endpoint. The shared Client owns profile settings, connection intent, and network admission. Electron publishes named setup and connection actions using the existing console principal.

1. Define the profile, transport lease, and private HTTP control in `docs/modules/client-console.md`.
2. Add lifecycle and disposable SSH tests before implementing the provider and Client owner. Verify an absent implementation fails the lifecycle tests and the test Server is reachable through the real SSH fixture.
3. Add the managed profile writer and wire the runtime. Confirm unmanaged profiles retain the existing Console and IPC behavior.
4. Add the desktop setup and control tests, then wire the renderer and Connection menu through the named desktop protocol.
5. Run the managed SSH unit and system suites, macOS launcher and bridge suites, and Client regression tests.
