# Offline Console implementation plan

**Goal** — Access previously viewed Workspace, Chats, and Tasks on macOS during a cold restart before the tunnel is available.

**Architecture** — Electron supplies a Keychain-held grant to the private Local Console. The Client owns the grant, cached views, and connection state. Existing Server routes revalidate the account and room access.

- [ ] Add Client tests for a bounded profile-scoped cache, expiry, forgetting, and Server rejection. Implement the store and wire it through the private Console.
- [ ] Add desktop bridge tests for background restoration and private grant forwarding. Render Connecting and Updating with read-only navigation, then clear cached UI and render current data after reconnect.
- [ ] Add installed nightly scenarios for delayed transport and read-only access. Add a weekly recovery workload for renewal, revocation and synchronization. Run the focused suites on a disposable Server.
- [ ] Run project verification and review, then publish the branch through the existing PR gate. Install the merged Client and macOS bundle, verify them on the pilot profile, and clean up the task's branch and checkout.
