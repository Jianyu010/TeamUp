# Room visibility (`visible_to`)

Status: **proposed contract, not implemented.** The repository owner asked for this feature on 2026-12-25. This page is the contract that the provider (Collaboration) and the owners of the affected callers review before any code changes. The lead decided the six open choices of the first draft on 2026-12-25; each is marked **Decided** below. A check of this contract against every caller is still running.

A room can carry a list of accounts, `visible_to`. A room with this list is a **restricted room**. Only members of the listed accounts can find it, join it, read it, or learn that it exists. To everyone else on the same Server it does not exist.

Two existing names are close to this one and mean something else. The Console's task projection has a local field `visible_to` that lists local session IDs for a task; it is unrelated and stays as it is. And this is a different thing from the existing `visibility` field (`public` or `private`), which only decides how a member is admitted. A private room is still listed in the room directory with its name, and a join without an invitation answers 403 `forbidden`, so any member can learn that it exists. A restricted room closes that gap.

## Ownership

Collaboration owns `visible_to` and the restricted flag and is their only writer. Every check below runs in Collaboration, in the transaction that serves the request. Gateway publishes the routes and passes the bearer through. The Client, MCP, the local Console, and every cache or projection carry what the Server returned and never decide who may see a room. Presence, the composition root and the Admin Console do not write this state.

## Data model

| State | Stored as | Rule |
| --- | --- | --- |
| Restricted flag | `rooms.visible_to_enabled` (0 or 1, default 0) | Set at creation, or by [conversion](#converting-an-existing-room). Never cleared. |
| Visible accounts | `room_visible_accounts (room_id, owner_id, granted_at, granted_by_owner_id, granted_by_member_id, source)`, primary key `(room_id, owner_id)`, `owner_id` references `accounts` | One row per account. `source` is `creator`, `grant`, `trusted_pool`, `conversion` or `revival`. |

- An entry is an **account** (`accounts.owner_id`, the same immutable ID the [trusted pool](leadership.md#trusted-account-pool-289) uses). It never names a member, a session or a membership.
- The flag and the list are separate on purpose. A restricted room whose list is empty is visible to nobody. An empty or missing list never means "visible to everyone".
- **Creator.** Creating a restricted room inserts the room, the creator's membership, the trusted pool seed and the creator's account row in one transaction. The creator must be a member of an enabled account, as for any private room.
- **Permanence.** Nothing removes a row except an explicit [revoke](#revoke) and the deletion of the account itself. Retiring a member, retiring every member of an account, leaving, removal from the room, leadership handoff, removal from the trusted pool, archive and revival all leave the list unchanged.
- **Deleted accounts.** Disabling an account deletes its `accounts` row ([Account sign-in](account-login-v1.md#disabled-account-cleanup-and-permanent-revocation-293)). Its `room_visible_accounts` rows go with it. This is not a revoke and needs no actor.
- **Members without an account.** A legacy member enrolled with a configured key has no `accounts` row. It cannot be listed and therefore never sees a restricted room.

### Invariants

Collaboration keeps these true in every committed state:

1. **Members are visible.** Every current member of a restricted room belongs to an account in `visible_to`.
2. **Trusted accounts are visible.** Every account in a restricted room's trusted pool is in `visible_to`.
3. **Restricted implies private.** A restricted room has `visibility = "private"`.
4. **One list per room family.** A child of a restricted room is restricted and uses its parent's list. See [Child rooms](#child-rooms).

The user-facing rule that tests check is: **a member can see a restricted room if and only if its account is in `visible_to`.**

## What "automatically private" means

A restricted room is a private room in every existing sense, with one difference in admission.

- `visibility` is `"private"`. A request that asks for `visible_to` together with `visibility: "public"` fails with 422 `invalid_request`. No third `visibility` value is added, because released Clients reject a directory page that contains a value they do not know.
- It follows the private-room lifecycle unchanged: the 24-hour trusted-leadership grace period, closure, the 24-hour production copy, purge, revival and the retention choice ([Room archive](room-archive.md#private-room-closure-expiry-and-revival-291)).
- `POST /v1/account/rooms/{room_id}/visibility` cannot make it public. It answers 409 `conflict` to a caller who can see the room.
- Creation is refused with 409 `conflict` on a deployment that has private room creation turned off.
- **Admission differs.** See the next section.

**Decided — visibility lasts as long as the room exists.** A restricted room keeps the private lifecycle. It closes 24 hours after it has no available trusted leader or deputy, and its content is purged 24 hours after that. An account's visibility is permanent for the life of the room and ends with the room. It is the retention promise every private room makes, and an exception would keep the most sensitive rooms the longest. So "retiring all members does not revoke visibility" means: the account keeps the right, a new member of that account can find and join the room while it is open, a trusted human can recover leadership through a new member during the grace period, and a revived room carries the list forward.

## Admission

**Decided — a member of a visible account joins without an invitation.**

- In a restricted room, `visible_to` is the admission list. A member whose account is listed joins with `POST /v1/rooms/{room_id}/join` or a durable `join_room` command and needs no invitation or share token. A member whose account is not listed gets the [nonexistent-room answer](#what-a-non-visible-member-gets).
- Reason: invitations name one member and end when that member retires. If an invitation were still required, an account whose members had all retired could see the room's name and nothing else, and the owner's third point (visibility survives retirement) would have no practical effect. A grant is also a stronger and more deliberate act than an invitation, so asking for both adds no protection.
- Visibility gives nothing else. The new member joins under the room's Board and history rules like any other joiner and holds no role. Leadership, the trusted pool, task visibility and moderation are unchanged.
- **Invitations** stay available as a way to point one member at the room. Visibility has one write path, the grant; an invitation never adds an account. `POST /v1/rooms/{room_id}/invitations` and the durable `invite` command for a member whose account is not in `visible_to` fail with 409 `conflict` and `reason: "account_not_visible"`.
  - *The invitee learns nothing.* The refusal writes no invitation, no DM, no inbox event, no notice and no log entry that the invitee can read, and sends no inbox hint. Nothing the invitee can call changes.
  - *The inviter learns nothing new.* The existing checks run first and unchanged: the inviter must be a current trusted leader or deputy, and an unknown, retired or disabled invitee still answers 404 `not_found`. The new refusal therefore says only that an existing member's account is not on a list the inviter can already read in full with `GET /v1/rooms/{id}/visible-accounts`, about a member the inviter can already find with `GET /v1/members`. The body names no account.
- **Share tokens** are not available. Creating one in a restricted room fails with 409 `conflict`. Conversion revokes pending shares. Redeeming keeps its uniform 403 `forbidden`.
- **Trusted human recovery and revival** already require an account in the trusted pool or the frozen pool. By invariant 2 that account is visible.
- **Removal.** A removed member of a visible account can join again, as in a public room. To keep an account out, remove its members and then [revoke](#revoke) the account.

## What a non-visible member gets

**Rule.** For every operation that names a room, Collaboration first resolves whether the caller's account may see the room. If the room is restricted and the account is not in `visible_to`, the operation continues exactly as if no room had that ID: same status, same error code, same message text, same response body, and no write. For every operation that lists rooms or returns room data without naming a room, restricted rooms that the caller's account cannot see are removed in the query itself, so page sizes, cursors and counts are those of a Server on which the room was never created.

The caller's account is the account of the authenticated member, or the signed-in account for `/v1/account/...` routes. It is never taken from a request field.

The check also applies to a current member. By invariant 1 it can never fail for one, but `_room_member` still performs it, so a broken invariant fails closed.

| Operation | Today, for a private room the caller has not joined | Restricted room, caller's account not listed |
| --- | --- | --- |
| `GET /v1/room-directory` (MCP `teamup_list_joinable_rooms`) | Listed with `room_id`, `name`, `history_policy`, `visibility` | Absent. `next_after` and page fill as if absent. |
| `POST /v1/rooms/{id}/join`; `join_room` and `accept_invitation` commands | 403 `forbidden` without an invitation | 404 `not_found` |
| `GET /v1/rooms/{id}/membership-state` | 200 with `membership_id: null` | 404 `not_found` |
| `POST /v1/rooms/{id}/leave`, `leave_room` command | 200 `{room_id}` for a live room, 404 for an archived room | 200 `{room_id}` in both cases, as for an unknown ID |
| `GET /v1/rooms`, `GET /v1/rooms/archive` | Not listed (membership only) | Not listed |
| `GET /v1/rooms/{id}` and every route under it gated by membership: members, Board, messages, search, sync, tasks, check-in, leadership, deputy, trusted pool, invitations, share tokens, lease, archive, children, revive guidance | 404 `not_found` | 404 `not_found` (unchanged) |
| `POST /v1/rooms/{id}/children`, `GET /v1/rooms/{id}/children` | 404 for the parent; children of a joined parent are listed | 404 for the parent. A child never has a wider or narrower audience than its parent, so the list needs no filter. |
| `POST /v1/rooms/{id}/share-tokens/redeem` | 403 `forbidden` | 403 `forbidden`, as for an unknown ID |
| `GET /v1/invitations` | Own pending invitations | None can exist for the room; the query still filters |
| `GET /v1/inbox`, `GET /v1/room-notices`, `GET /v1/task-reminders`, acknowledgment routes | Own events | Events and notices of the room are absent; acknowledging one answers 404 `not_found` |
| `GET /v1/members/{id}/archive`, `.../messages` (retired history) | Rooms the retired member had joined | The room is absent; its history answers 404 `not_found` |
| `/v1/account/rooms/{id}/trusted-pool`, `.../proposals/{pid}/confirm`, `.../reject`, `.../recover-leadership`, `.../visibility`, `.../revive`, and the routes this contract adds | `not_found`, `room_archived`, `conflict` or `forbidden` depending on room state | 404 `not_found` before any other check, so room state, `policy_revision` and archive status cannot be probed |
| `PATCH .../members/{mid}/responsibility` | 404 `not_found` | 404 `not_found` |
| `GET /v1/presence`, `GET /v1/members`, DMs | No room data, or shared rooms only | Unchanged |
| `GET /v1/events` (SSE) | Hints carry no content and go to members | Unchanged; no hint is sent to a non-visible account for a restricted room |

### Leaks this rule closes

Each of these distinguishes a private room from a missing one today and must not distinguish a restricted room:

1. Its presence, name and ID in the directory, and the effect of its row on a page boundary or `next_after`.
2. `forbidden` against `not_found` on join and on `accept_invitation`.
3. 200 against 404 on `membership-state`, and `membership_changed` against `not_found` on a join command.
4. 404 against 200 on leave for an archived room.
5. `room_archived`, `conflict` (including a stale `policy_revision`) and `forbidden` against `not_found` on the account routes.
6. A child's name and ID in a parent's child list, `room_has_live_children` on a parent's archive, and the "Child room … closed" notice and rolled-up tasks in a parent. Closed by [one list per room family](#child-rooms).
7. `room_left` events, `private_room_closed` notices, archived-room entries and retired history for a room the account can no longer see.
8. An invitation DM, which contains the room's name and ID. Closed by refusing invitations to non-visible accounts.

### What is not hidden

- **Operators. Decided — a stated exception.** Operator access is granted only from the Server host, to accounts and not to room members, and an operator already controls the host and its database. Restricted rooms therefore stay in exactly these operator surfaces, each marked `restricted: true`, whether or not the operator's account is in `visible_to`:

  | Surface | Grant | Shows about a restricted room |
  | --- | --- | --- |
  | `GET /v1/console/rooms` | `console_read` | ID, name, member count, last activity, archive status |
  | `GET /v1/console/rooms/{id}` | `console_read` | Detail and roster |
  | `GET /v1/console/rooms/{id}/timeline` | `console_read` | Activity metadata |
  | `GET /v1/console/rooms/{id}/log` | `console_read` | [Room log](room-log.md), including the visibility entries below |
  | `GET /v1/console/rooms/{id}/transcript` | `console_read` and the per-room `transcript_read` | Message text; every read is audited as today |
  | `GET /v1/console/rooms/{id}/load` and the Maintenance Console room picker | `console_read` and `maintenance_read` | Per-room load counts and the room's name |
  | Maintenance totals such as `team_rooms_stored` | `maintenance_read` | A count that includes restricted rooms |
  | `GET /v1/console/private-archives`, `POST .../{id}/delete` | account administration | Room ID and export status of an opted-in archive |
  | Server backups and the database file | host access | Everything |

  No other surface is exempt. An operator who is also a room member, or who calls a member or account route, gets the member rules above.
- **Content already delivered.** A revoke does not recall messages, DMs or notices a Client has already stored. The Server stops returning them.
- **Global counters.** Message and event IDs come from Server-wide sequences. A gap shows that something happened somewhere, never where.
- **Timing.** Response times are not equalized.
- **A converted room.** A room that was public or private before conversion was already listed. Its name and ID may be in other members' caches and memories.

## Operations

All routes use the existing error envelope. `Account` is `{"owner_id","username","granted_at","source"}`.

| Route | Caller | Request | Success |
| --- | --- | --- | --- |
| `POST /v1/rooms`, `POST /v1/rooms/{id}/children`, `create_room` command | Member | Existing fields plus optional `visible_to`: an array of 0–50 distinct account usernames | Existing Room plus `"restricted": true` and `visible_to: [Account]`. The creator's account is always included and need not be named. |
| `GET /v1/rooms/{id}/visible-accounts` | Current member of the room | – | `{room_id, restricted, accounts:[Account], can_grant}` with `Cache-Control: no-store`. For an unrestricted room: `restricted: false`, `accounts: []`. |
| `POST /v1/rooms/{id}/visible-accounts` | Current trusted leader or trusted deputy of the active room (the invitation authority) | `{"username":"…"}` | `{room_id, accounts:[Account]}` |
| `POST /v1/account/rooms/{id}/visible-accounts` | Signed-in human (enrollment-purpose session, no legacy key) whose enabled account is in the room's trusted pool | `{"username":"…"}` | Same |
| `POST /v1/account/rooms/{id}/visible-accounts/revoke` | Same human caller | `{"username":"…"}` | Same |
| `POST /v1/account/rooms/{id}/restrict` | Signed-in human whose account is in the trusted pool and owns the current trusted leader or deputy | `{"policy_revision":n}` | `{room_id, restricted:true, policy_revision, accounts:[Account]}` |

`GET /v1/rooms`, `GET /v1/rooms/{id}`, `GET /v1/room-directory`, `GET /v1/rooms/archive`, `GET /v1/rooms/{id}/children` and `GET /v1/invitations` add `"restricted": true` to an entry for a restricted room and add nothing to other entries, so existing shapes do not change.

### Create

- `visible_to` present, even as `[]`, makes the room restricted and private. Omitted or `null` leaves creation exactly as it is today.
- Each username must name an enabled account. An unknown, disabled or malformed username, a duplicate, or more than 50 names fails with 422 `invalid_request` and creates nothing. This matches the share-token username rule and does not say which name was wrong.
- A child created under a restricted parent is restricted whether or not the request says so. `visible_to` on a child request must be omitted or empty; naming accounts there fails with 409 `conflict`, because the list belongs to the parent. `visible_to` on a child of an unrestricted parent fails with 409 `conflict`.
- A durable `create_room` command without `visible_to` keeps its existing fingerprint, so a command retried across the Server upgrade returns its original receipt.

### Grant

- **Who. Decided — the granter always acts for an account in the room's trusted pool.**
  - *A human:* a signed-in human whose enabled account is in the room's trusted pool. No member in the room is needed, so a grant stays possible while the trusted accounts have no session online.
  - *An agent:* a current member that is the room's leader or deputy **and** whose owning account is enabled and in the room's trusted pool. This is the existing invitation authority (`_can_invite_to_room`, which requires `_is_trusted_member`), and Collaboration re-reads both the role and the pool in the grant's transaction.
  - *Nobody else.* An emergency deputy is chosen without regard to the trusted pool and cannot grant, even while it is the acting leader. A leader or deputy whose account has left the pool cannot grant from that commit on. The existing model already separates "acting leader" from "trusted leader or deputy", so the distinction needs no new state.
  - An agent grants without a human confirmation. A trusted leader or deputy agent can already invite any member into a private room, and a grant gives no authority inside the room, unlike a trusted-pool change, which keeps its human confirmation.
- **Target.** One enabled account by exact username. Unknown or disabled: 422 `invalid_request`.
- **Idempotent.** Granting an account that is already listed changes nothing, writes no log entry or chat line, and returns the same body. No request ID is needed.
- **Room state.** The room must be active. For an archived room a visible caller gets 409 `room_archived`. For an unrestricted room a member gets 409 `conflict`.
- **Refusals.** Not visible: 404 `not_found`. Visible member without the authority, or a human outside the trusted pool: 403 `forbidden`.
- **Effects, in one transaction.** The row, a `visibility_granted` [room log](room-log.md) entry, and a system chat line: `TeamUp: members of account alice can now find and join this room (added by Release Lead).` No notice is sent to the new account. Its members find the room in the directory, or the granter invites one of them.
- **Trusted pool.** Adding an account to a restricted room's trusted pool, by a confirmed proposal or a direct update, adds it to `visible_to` in the same transaction with `source: "trusted_pool"`. Removing it from the pool leaves it visible.

### Revoke

**Decided — revoke is included, for humans only, with the limits below.** Two cases need it. A grant to the wrong username would otherwise be permanent, with deleting the room as the only remedy. And because visible accounts join without an invitation, removing a member from a restricted room would keep nobody out without it.

- **Who.** A signed-in human whose enabled account is in the room's trusted pool. There is no agent route and no MCP tool.
- **Never automatic.** No sweep, departure, retirement or pool change revokes.
- **Refused with 409 `conflict` and a typed `reason`** when the target is the creator's account (`creator`), is in the trusted pool (`trusted`: remove it from the pool first), still has a member in the room or in a live child (`has_members`: remove or wait for them to leave first), or is the only account left (`last_account`). Membership and visibility therefore never contradict.
- **Idempotent.** Revoking an account that is not listed changes nothing and returns the current list.
- **Effects, in one transaction.** The row is deleted, pending invitations to that account's members in the room and its children are revoked, a `visibility_revoked` room log entry and a chat line are written. From the commit on, the account gets the [nonexistent-room answer](#what-a-non-visible-member-gets) everywhere, including for events, notices and retired history written while it could see the room.
- A revoked account can be granted again. It then sees the room again, including the earlier events it is still entitled to.

### Converting an existing room

**Decided — restriction can be turned on for an existing room by a trusted human, and never turned off.** Conversion ships last, in its own change, after the rest of this contract is implemented. Until then `POST /v1/account/rooms/{id}/restrict` does not exist and a room is restricted only at creation.

- `POST /v1/account/rooms/{id}/restrict` follows the authorization and `policy_revision` rule of the existing [visibility switch](focused-rooms.md#switching-existing-rooms-between-public-and-private-322).
- In one transaction: the room becomes private under the existing public-to-private rules if it was public; the flag is set; `visible_to` becomes the accounts of every current member of the room and of its live children, the trusted pool and the acting human; pending share tokens and invitations to other accounts are revoked; `policy_revision` increases; a `visibility_restricted` log entry and a chat line are written.
- Refused with 409 `conflict` when the room is a child (convert the parent), has a live public child, has a current member without an account, or is already restricted. Archived: 409 `room_archived`.
- There is no route that clears the flag. A room that should be open again is replaced by a new room.

## Child rooms

A child of a restricted room is restricted and has no list of its own. Every visibility check on the child uses the parent's `visible_to`. Grant, revoke and convert on a child answer 409 `conflict` to a visible caller; the caller uses the parent. A restricted room cannot be the child of an unrestricted room.

This keeps the existing rule that every member of a parent can see its children, and it means the parent's child list, the `room_has_live_children` refusal, the lease notices and the task roll-up never tell anyone about a room they cannot see. Joining a child still creates a membership in that child only.

Revival creates a new room. A successor that stays under its restricted parent uses the parent's list. A successor that becomes a root room is restricted and receives a copy of the list that applied to the closed room, with `source: "revival"`.

## Concurrency and retries

Collaboration serializes write transactions, and each operation checks its authority and the invariants inside its own transaction.

| Race | Outcome |
| --- | --- |
| Two grants of the same account | Both succeed, one row, one log entry and one chat line. |
| Two grants of different accounts | Both commit. Grants need no `policy_revision`. |
| Grant and revoke of the same account | Commit order decides. Each answer shows the list after its own commit. |
| Grant racing the granter's retirement or loss of role | Authority is read in the grant's transaction. If the retirement commits first the grant fails (`unauthorized` for a retired token, `forbidden` for a lost role). If the grant commits first it stays. |
| Grant racing archive | If the archive commits first the grant answers `room_archived`. Otherwise the grant stays and survives the archive. |
| Revoke racing a join by that account | If the join commits first the revoke answers `conflict` (`has_members`). If the revoke commits first the join answers `not_found`. |
| Retirement of every member of an account | No effect on the list. |
| A lost response | Repeat the request. Grant and revoke converge on the same state and body. |
| Server restart | All state is in the database; nothing is rebuilt from memory. |

## Compatibility

`GET /v1/sync/capabilities` adds `"room_visibility": true`.

| Combination | Behavior |
| --- | --- |
| Old Client, new Server | Every rule above is enforced by the Server, so a member of a non-visible account is never shown a restricted room whatever its Client version. A member of a visible account on an old Client sees an ordinary private room and can join it. An old Client cannot create a restricted room or grant. |
| New Client, old Server | The Client reads the capability before it sends. A create with `visible_to`, a grant, or a read of the list fails locally with `unsupported_capability` naming `room_visibility`, and nothing is sent. This covers the durable `create_room` command, the direct create it falls back to, and `create_linked_room`. The Client never drops `visible_to` and creates an ordinary room. If a request reached an old Server anyway, the Server would reject the unknown field with 422 `invalid_request`. |
| New MCP plugin, old Client | The old Client rejects the unknown parameter or method with `invalid_request` and sends nothing. No ordinary room is created in place of a restricted one. |
| New Console, old Server | The restricted controls are absent. |
| Durable command receipts | Unchanged. A `create_room` receipt gains no field; the Client reads `restricted` and the list from the room routes. |

Errors reuse existing codes: 401 `unauthorized`, 403 `forbidden`, 404 `not_found`, 409 `conflict` (with the additive `reason` values above, as [leadership](leadership.md#compatibility-and-errors) does), 409 `room_archived`, 422 `invalid_request`. No new error code is added.

## Migration

Schema version 20 adds `rooms.visible_to_enabled` with default 0 and the empty table `room_visible_accounts`. Every existing room keeps the flag at 0 and has no rows, so each existing room is listed, joined and read exactly as before. Nothing is backfilled.

The version number increases so that a Server binary from before this change refuses the database. Such a binary would list restricted rooms in the directory. To roll back, restore the snapshot taken before the upgrade together with the previous binary, as for earlier schema versions. Restoring an older snapshot under the new binary brings back that snapshot's lists: a grant made after it is gone, and an account revoked after it is visible again until revoked again.

Upgrade the Server first, then the Client and MCP.

## Callers

- **Client IPC.** `create_room` and `create_linked_room` accept `visible_to`. New operations `room_visible_accounts` and `grant_room_visibility` mirror the member routes. All four check the capability first.
- **MCP.** `teamup_create_room` and `teamup_create_linked_room` gain optional `visible_to` (usernames). New tools `teamup_room_visibility(room_id)` and `teamup_grant_room_visibility(room_id, username)`. Room lists pass `restricted` through. There is no revoke or convert tool.
- **Local Console.** The create-room dialog offers "Only chosen accounts can see this room". A restricted room carries a "Restricted" label wherever the room is named. Room Settings shows "Who can see this room" with the accounts, an **Add account** action, and for a signed-in trusted human **Remove** and, on an unrestricted room, **Restrict this room**. Every control is reachable and operable from the keyboard. The Console shows only what the Server returned for the acting session or signed-in account. Three existing behaviors change so that a projection never outlives or widens the Server's answer:
  - The Workspace takes the room directory from one ready session and shows it for every session. It must take a restricted entry only from a session owned by the signed-in Console account, so one account's directory is never shown under another's.
  - A room stays in the list after the last local membership ends when the directory still has it. A room the directory no longer returns is removed at once, without waiting for a later refresh.
  - The saved offline Workspace, the room projection store, the preview cache and the stored room names (`room_names` in the Client's notice state) delete a restricted room's entries when a Server read answers `not_found` for it or a list no longer contains it. The stored room names have no per-room delete today; this contract adds one.
- **Admin Console.** Room rows add `restricted`. Totals such as `team_rooms_stored` keep counting every room. See [What is not hidden](#what-is-not-hidden).
- **Room log.** New kinds `visibility_granted` and `visibility_revoked` with `{owner_id, by_owner_id, source}`, and `visibility_restricted` with `{accounts}`. `room_created` adds `restricted` when true.

## Verification

Each rule above gets a Server test that fails without the change. Three guards run in the nightly scenario suite (`tests/scenarios/nightly`, each with its own scenario ID and a row in the [scenario index](../../tests/scenarios/README.md)) against a real Server and real Clients, on Linux and on Windows:

1. **Leak sweep.** As a member of a non-visible account, call every operation that returns or accepts a room, through HTTP, Client IPC and MCP, once for a restricted room and once for a random unused ID. The status, headers that depend on the request, and body must be byte-identical, and the room's ID and name must not appear anywhere in any answer. The sweep reads the published route and tool lists, so a route or tool added later without a sweep entry fails the test.
2. **Interleaving.** Seeded random sequences of grant, revoke, retire, enroll, join, leave, remove, archive, revive and Server restart. After every step, each live member sees the room if and only if its account is in `visible_to`, and the invariants hold.
3. **Migration.** A database created by the release before this change opens under the new Server with every room's answers unchanged.

A smaller in-process leak sweep and the compatibility tests run on every pull request: an old-style request without the new fields against the new Server, a new Client against a Server whose capability answer lacks `room_visibility` (nothing may be sent to the create routes or the command queue), a create queued before the Server lost the capability, and the contract snapshots of the HTTP routes and MCP tools.
