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
| NS-23 | A short connection verifies the account, then drops before the Workspace commits. The old grant expires. | The original deadline holds and saved chats and tasks disappear at expiry. The Client records the cutoff and waits for a deliberate sign-in. |
| NS-24A–B | The profile signs in as someone else or Forget runs before the desktop has loaded its grant. | The old grant cannot open the saved Workspace. Forget removes the Client-side admission as well as the Keychain copy. |
| NS-25 | A successful task read is held while a membership leaves and the Workspace revalidates. | Releasing the old response cannot show or repopulate its tasks, including after another disconnect. |
| NS-26A | The native restore cycle exhausts its first deadline while a valid offline grant is available. | A later Workspace poll starts a new cycle. An expired grant or definitive rejection does not keep starting cycles. |
| NS-26B | A saved transcript has no live delta pages, a task page is missing, or the selected room is slow to refresh. | Cached content stays visible, pagination ends at the saved boundary, and Updating stays until the current pane refreshes successfully or returns a definitive access denial. |
| NS-27 | A write waits for an account check while another request observes account revocation. | The late check cannot dispatch the write or reopen the cache. |
| NS-28 | The app quits after Server revocation and the previously active Client still owns IPC. | Reopen the same pending sign-in endpoint without starting a competing Client. |


## Three-day outage policy

The [Client Console contract](../../modules/client-console.md#offline-workspace-on-macos) defines the rolling 72-hour deadline, read-only access during an interruption, and durable sign-out. The [account login contract](../../modules/account-login-v1.md#session-status-for-the-macos-workspace) defines the Server's opt-in expiry and revocation responses.

### Server rollout rehearsal

On macOS, the deployed Server reported `0.2.5.dev5`. Its source corresponds to `8cb2e1f`, the fifth first-parent commit after `v0.2.4`. The rehearsal started that Server from a source export on a disposable loopback port and used its SQLite database for both the upgrade and rollback. The test left two existing Client processes running, one from `8cb2e1f` and one from `b069e6e`.

The test created accounts and registered active room members before stopping the previous Server. After starting the upgraded Server on the same port and database, the existing enrollment tokens returned the original capabilities response. Both Clients continued the same room conversation and delivered notifications. The SQLite schema stayed at version 12. The previous Server also reopened that database and both Clients passed the same checks after rollback. The rehearsal measured approximately 1.5 seconds to restore the listener, including a deliberate one-second outage. That timing applies to the test host.

The regression checks include `tests/client/shared/src/teamup_client/test_console_cache.py`, nightly NS-21, NS-23, NS-26, and NS-28, and `python -m tests.scenarios.perf --suite weekly --only NP-18 --quick`. The HTTP contract golden records the optional Server query field. The tests confirm that ordinary credential expiry preserves the cache and that confirmed revocation or the offline deadline requires deliberate sign-in.

## Pilot deployment on 2026-11-29

The pilot Server and macOS app and Client runtime were deployed from `5633592` as `0.3.2.dev10`. Before the Server restart, the snapshot command captured and validated the live SQLite database. The staged release started on Linux using a private copy and matched schema version 12. The previous release and validated snapshot remain on the Server.

The newly restarted Server returned its version 1.66 seconds after the release switch. All five older Client services with established connections before the restart opened connections again with the same process IDs. The pre-update Mac Client also returned to a Live Workspace on the same process before its app and runtime were updated. The previous Mac bundle and runtime pointer were kept together for rollback.

On the installed `0.3.2.dev10` Mac app, a bounded 10.59-second interruption of the Mac's dedicated TeamUp tunnel produced Live, Connecting, Updating, and Live. The rendered Workspace kept 11 saved rooms visible read-only while Connecting. The sign-in form stayed hidden throughout, and the Client kept its process ID. Opening the app normally after the check returned to a Live Workspace on the upgraded Server.
