# Planned Server maintenance notices

[Issue #220](https://github.com/Jianyu010/TeamUp/issues/220) adds a Server-wide notice for planned restarts. The host update runner in [issue #221](https://github.com/Jianyu010/TeamUp/issues/221) publishes the expected timing and impact before stopping the Server, then records the verified result.

## Ownership and authorization

The Server's Maintenance Notices module owns the notice lifecycle in a SQLite sidecar associated with the configured Collaboration database path. Server startup, application snapshots and restores, the room retention loop, and operating metrics do not write notice state. The sidecar lives beside the configured `--db` filename, so replacing that file or repointing a symlink at that filename leaves notices in place. When moving the service to a different data directory, preserve the sidecar separately if its notices are still needed.

The host-local `teamup-server maintenance-notice` command is the public write interface on POSIX hosts. Run it under the Server service identity. The directory containing the configured `--db` filename must be owned by this identity and writable only by its owner. Ancestors and any directory aliases must resolve through locations controlled by the service identity or root. Shared ancestors such as `/tmp` must have the sticky bit. The notice database and any SQLite journal files must be regular, service-owned files with mode `0600` and one link. The owner rejects unsafe storage before SQLite opens or writes it. The update runner uses the same `--db` path as the running service and invokes a compatible installed CLI before and after restart. All writes go through the notice owner. Gateway has a read-only port and offers no network writes.

On Windows the same rules are enforced with owner-only ACLs instead of POSIX modes. The directory containing `--db` and the notice database and journal files must be owned by the service identity and grant no access to other principals, and each file must have one link. Reparse points (junctions and symlinks) at the storage path or anywhere in its ancestry are refused, so a directory alias cannot redirect notice storage there. Dangling journal or database links are refused like any other unsafe entry.

On every platform, only a definite "not found" means that there is no notice database or journal file. If the owner cannot look at one of them for any other reason, the storage is unavailable, as it is when it is unsafe: the read returns 503 `unavailable` and never a null notice, and the command exits with status 2, also with `--if-present` ([#844](https://github.com/Jianyu010/TeamUp/issues/844)).

| Command | Use |
| --- | --- |
| `teamup-server maintenance-notice --db PATH announce --id ID --starts-at RFC3339 --ends-at RFC3339 --message TEXT` | Announce a pending maintenance window before the Server stops. |
| `teamup-server maintenance-notice --db PATH finish --id ID --outcome completed\|rolled_back\|failed [--if-present]` | Record the verified outcome once the operation ends. |

Use a stable ID for the whole operation, such as the deployment job ID. IDs contain 1–128 ASCII letters, digits, dots, underscores or hyphens. The message is plain text, contains 1–500 characters after trimming, and should describe affected actions. Times require an explicit offset and are returned in UTC in RFC 3339 format. The start precedes the end, and the end must be in the future when publishing a new notice. In production, leave at least 30 seconds between announcing and stopping the Server so open consoles can poll for the notice. Isolated rehearsals can use a shorter window.

Each command returns `{"notice": Notice}` as JSON on standard output on success. Invalid arguments, unsafe storage, a conflicting write or a finish for an unknown ID produce a diagnostic on standard error and exit status 2. With `finish --if-present`, an exact missing ID returns `{"notice":null}` successfully. Existing records still enforce the same outcome and retry rules. The option lets the recovery runner finish an update whose announcement may have been interrupted. Repeating the same announcement or the same finish returns the stored notice, including its original timestamps. Reusing an ID for different announcement data or changing a recorded outcome is a conflict. The owner checks for an unfinished, unexpired notice and writes the new notice atomically. Only one such notice can exist at a time.

## Read contract and lifecycle

`GET /v1/maintenance-notice` takes no body and returns `{"notice": Notice | null}` with `Cache-Control: no-store`. Gateway verifies a current enrollment-purpose account session through Collaboration on every request. A signed-in account can read this Server-wide notice with no operator grants, approved agents, or room memberships. Missing, invalid, expired, revoked, or disabled-account credentials and member, legacy enrollment key, or Admin Console credentials return 401 `unauthorized`.

| Notice field | Meaning |
| --- | --- |
| `id` | Stable operation identifier. |
| `starts_at`, `ends_at` | Planned start and end in UTC. |
| `message` | Operator-provided plain text describing affected actions. |
| `outcome` | Initially null. `completed` means the update was verified healthy. `rolled_back` means the previous release was verified healthy after rollback. `failed` means the update failed and recovery was not confirmed. |
| `finished_at` | UTC time the outcome was first recorded, or null. |
| `expires_at` | `ends_at` until an outcome is recorded, then 24 hours after `finished_at`. |

The most recently announced record is visible immediately after its commit and until its expiration, exclusive. A read returns null when there is no visible notice. A late finish can record the outcome after the planned window ends. If a newer notice was announced in the meantime, its projection remains authoritative. Expiration alone never implies an outcome. Older records retain the stable IDs and receipts needed for idempotent writes. The CLI can finish a notice while the Server is down. After it starts, its authenticated read serves the same persisted state. Install a notice-capable Server before enabling live automated updates so the notice can be delivered before the first restart. Recovery can still return to an older release without the read API. The compatible host CLI persists the actual outcome and returns its receipt to the operator even if the restored release cannot serve it.

## Client Console

The [local Console](client-console.md) uses authenticated `GET /api/maintenance-notice` with no query or body. The Client forwards the current signed-in account credential through its configured Server transport. The renderer sees a `ready` response with the notice or null, or a state of `unsupported`, `unavailable`, or `unauthorized`. When an older Server lacks the notice route and confirms the current account through the capabilities route, the Client returns `{"state":"unsupported","reason":"server_route_missing"}`. A Client using a legacy enrollment key or the MCP-only native Windows viewer also returns `unsupported` because it has no signed-in account. The local console launch credential and origin checks still apply. A Console pending sign-in receives the existing 409 `sign_in_required`. Notice responses are not saved to disk or authorized by an offline grant.

While the Workspace is open, the renderer reads immediately on entry and repeats targeted reads every five seconds. A pending notice opens a dismissible dialog once per notice and open Console. Its banner remains available through the maintenance window, including through a transient outage. A late console learns the current notice on its first successful read. When rollback returns to an older Server, a Console that already saw the notice keeps it through its last recorded expiration. Outcome labels require a successful read of the recorded outcome. Outcomes appear as status banners and close a pending dialog for that notice. Expiry removes the banner and dialog, including during a disconnect, and missing authorization clears them. Sign-in closes the previous scope. The notice is informational and the Console retains its usual reconnect and action availability behavior. Older Clients continue using their existing reconnect behavior.

## Acceptance

- Unit and contract tests cover expiration, atomic single-window publication, repeat writes, restart persistence, account-purpose checks, and renderer state.
- The system lane verifies authenticated reads and results across actual process restarts without a browser dependency. Nightly NS-33A–C uses two signed-in Clients, including one with no approved agents, and real browser pages to verify dismissal, late arrival, rollback and completion, and the normal reconnect state.
