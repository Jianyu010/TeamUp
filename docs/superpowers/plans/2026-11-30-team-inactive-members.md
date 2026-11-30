# Team panel inactive members rollout

**Goal** — Keep the Team panel short. Sessions that end without retiring stay in the directory as Offline or Unknown, so the table grew with every finished session. Formally retired members were already omitted by the Server (`search_members` filters `retired = 0`); the long tail was inactive members. Owner decision (2026-11-30): list Online members and put the rest under a closed **Inactive members (N)** group, as local display only.

## Contracts

- [Client Console](../../modules/client-console.md) — the Team directory lists Online members and groups Offline and Unknown members under **Inactive members (N)**. The group starts closed, is hidden when empty, and keeps its open or closed state while the console stays open.
- Unchanged: the Team read (`GET /api/team`), its authorization, the Server member directory and presence.

## Delivered

| Issue | Change | PR |
| --- | --- | --- |
| #199 | Collapse inactive members in the Team panel | #200 |

Merged as `caf893f`, stamped `0.3.2.dev32`. The change touches the shared console assets only, so it reaches both the browser console and TeamUp.app. A member whose Online lease expires locally moves into the group and the count updates.

## Verification

- Console node suites: 66 passed. `pytest tests/client/shared tests/client/macos` passed.
- Merge gate on #200: lint, type check, architecture, Linux UT and ST, contract, install and the review check all green; the AI review reported no findings.
- Rendered the Team table with the real stylesheet and renderer in a browser: the closed group shows Online rows only, and the toggle expands the rest.
- Not confirmed by eye in the rebuilt TeamUp.app against the live pilot. The installed app bundle was checked to contain the new toggle instead.

## Pilot deployment on 2026-11-30

Deployed `caf893f` as `0.3.2.dev32` to the pilot host. The Team panel change is Client-only; the Server release was rolled forward at the owner's request so the host and the Client source archive match `main`.

### Server

1. Validated snapshot of the live database into `maintenance-backups/pre-dev32-20261130T083618Z/teamup-before.sqlite3` (19 rooms, 9,917 messages, schema 12).
2. Staged release built from the lock file for `x86_64-manylinux_2_28`, Python 3.14, in `releases/caf893fd1cbc`. Smoke-tested against a copy of the snapshot on a loopback port: `/v1/version` reported `0.3.2.dev32`, the console answered 200, `user_version` stayed 12 and the integrity check returned `ok`.
3. Switched `current` to the new release, wrote `REVISION`, and restarted `teamup-pilot.service` at 16:36:53 CST. The previous release `releases/29dc187bb042` (`0.3.2.dev25`) is recorded in `previous-release` for rollback.
4. `/v1/version` reported `0.3.2.dev32` on the host and through the SSH tunnel.

The only Server code change since `29dc187` is #193 (offer every due child lease across sweep batches). #200 and the other changes in the range (#191, #194, #197, #202) do not touch the Server.

Notes:

- `uv.lock` and the Server's dependency ranges did not change between `29dc187` and `caf893f`; both revisions lock `uvicorn` 0.54.0, and this release ships that version. The dev25 release directory (`releases/29dc187bb042`) holds `uvicorn` 0.55.0, so that build did not follow the lock file. The release before it (`94aa288`) holds 0.54.0, as this one does. The pilot is therefore back on the locked version; no repository change pinned or downgraded it. A rollback to `releases/29dc187bb042` returns to the unlocked 0.55.0.
- The liveness timers (`--liveness`) stay off, for the reason recorded in the [leadership and liveness rollout](2026-11-30-leadership-liveness.md).
- The service was restarted once more at 16:56:17 CST, outside this rollout. It came back on the same release and still reports `0.3.2.dev32`.

### Client source archive

`/opt/teamup-pilot/teamup-client-src.tar.gz` now holds `caf893f`, built with the `git archive` recipe in [Direct HTTPS access](../../modules/team-https.md) and stamped `0.3.2.dev32`.

- SHA-256: `d732e5b6331a3abb853ed1e29d00d0de4f7e5b29cb821db0aad41fcc19ebdac7`, verified on the host after upload.
- The archive that it replaced is kept beside it as `teamup-client-src.before-caf893fd1cbc.tar.gz`.

### Clients

The owner's Mac runs Client `0.3.2.dev32` with a rebuilt TeamUp.app. No other machine was updated.

## Follow-ups

- Teammates see the new Team panel only after they fetch the archive, reinstall the Client and rebuild their app, as described in the [pilot guide](../../modules/team-pilot.md#connect-and-install-the-client).
- Confirm the grouped Team view by eye in TeamUp.app against the live pilot.
