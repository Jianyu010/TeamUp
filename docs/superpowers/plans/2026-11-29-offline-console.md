# Offline Console implementation plan

**Goal** — Access previously viewed Workspace, Chats, and Tasks on macOS during a cold restart before the tunnel is available.

**Architecture** — Electron supplies a Keychain-held grant to the private Local Console. The Client owns the grant, cached views, and connection state. Existing Server routes revalidate the account and room access.

- [ ] Add Client tests for a bounded profile-scoped cache, expiry, forgetting, and Server rejection. Implement the store and wire it through the private Console.
- [ ] Add desktop bridge tests for background restoration and private grant forwarding. Render Connecting and Updating with read-only navigation, then clear cached UI and render current data after reconnect.
- [ ] Add installed nightly scenarios for delayed transport and read-only access. Add a weekly recovery workload for renewal, revocation and synchronization. Run the focused suites on a disposable Server.
- [ ] Run project verification and review, then publish the branch through the existing PR gate. Install the merged Client and macOS bundle, verify them on the pilot profile, and clean up the task's branch and checkout.

## Nightly guards for the review findings

| Guard | Condition | Required outcome |
| --- | --- | --- |
| NS-23 | A short connection verifies the account, then drops before the Workspace commits. The old grant expires. | The original deadline holds and old chats and tasks disappear at expiry. A later full sync can renew access. |
| NS-24A–B | The profile signs in as someone else or Forget runs before the desktop has loaded its grant. | The old grant cannot open the saved Workspace. Forget removes the Client-side admission as well as the Keychain copy. |
| NS-25 | A successful task read is held while a membership leaves and the Workspace revalidates. | Releasing the old response cannot show or repopulate its tasks, including after another disconnect. |
| NS-26A | The native restore cycle exhausts its first deadline while a valid offline grant is available. | A later Workspace poll starts a new cycle. An expired grant or definitive rejection does not keep starting cycles. |
| NS-26B | A saved transcript has no live delta pages, a task page is missing, or the selected room is slow to refresh. | Cached content stays visible, pagination ends at the saved boundary, and Updating stays until the current pane refreshes successfully or returns a definitive access denial. |
| NS-27 | A write waits for an account check while another request observes account revocation. | The late check cannot dispatch the write or reopen the cache. |
| NS-28 | The app quits after Server revocation and the previously active Client still owns IPC. | Reopen the same pending sign-in endpoint without starting a competing Client. |
