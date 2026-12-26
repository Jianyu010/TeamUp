# Room visibility (`visible_to`)

Status: **agreed contract. The Server, the Client IPC, the MCP tools and the Client Console implement everything on this page except [conversion of an existing room](#converting-an-existing-room).** Conversion lands in a follow-up change. A person uses the [Client Console](client-console.md#hidden-rooms-795) or `teamup-client rooms`; an agent uses the MCP tools, which cannot remove an account. The repository owner asked for this feature on 2026-12-25. The lead decided the open choices of the first draft and an independent check compared the draft with every caller on the same day; this page includes both.

A room can carry a list of accounts, `visible_to`. A room with this list is a **hidden room**. Only members of the listed accounts can find it, join it, read it, or learn that it exists. To an account that was never listed, it does not exist.

## Names

- **`visible_to`** is the room field on the wire. It has one shape wherever it appears: a JSON array of account usernames, sorted, without duplicates. The Server stores immutable account IDs and returns the current usernames.
- **Hidden room** is the term in prose. In code, routes, tables, log kinds and capability names the identifier is `visible_to` or `visible_to_enabled`. The word "restricted" is not used for this feature, because it already names addressee-restricted tasks, `room_shares.restricted_owner` and the reachability state `"restricted"`.
- The Console's task projection has an unrelated local field `visible_to` that lists local session IDs for a task. A room object never carries a task-shaped `visible_to` and a task object never carries a room-shaped one.
- The existing room field `visibility` (`public` or `private`) only decides how a member is admitted. A private room is still listed in the room directory with its name, and a join without an invitation answers 403 `forbidden`, so any member can learn that it exists. A hidden room closes that gap. No third `visibility` value is added, because released Clients reject a directory page that contains a value they do not know.
- Visibility never travels in a query string. Older Servers ignore unknown query parameters, so a query parameter could be dropped silently. It travels only in JSON bodies, which older Servers reject when they contain an unknown field.

## Ownership

Collaboration owns `visible_to`, the enabled flag and the rejoin fence, and is their only writer. Every check below runs in Collaboration, in the transaction that serves the request. Gateway publishes the routes and passes the bearer through. The Client, MCP, the local Console, and every cache or projection carry what the Server returned and never decide who may see a room.

## Data model

| State | Stored as | Rule |
| --- | --- | --- |
| Enabled flag | `rooms.visible_to_enabled` (0 or 1, default 0) | Set at creation or by [conversion](#converting-an-existing-room). Never cleared. A child of a hidden room has the flag set. |
| Listed accounts | `room_visible_to (room_id, owner_id, granted_at, granted_by_owner_id, granted_by_member_id, source)`, primary key `(room_id, owner_id)` | Rows exist only for a root room. `source` is `creator`, `grant`, `trusted_pool`, `conversion` or `revival`. |
| List at closure | `rooms.frozen_visible_to` (JSON array of account IDs) | Written by the transaction that archives the room, next to `frozen_trusted_pool`. |
| Rejoin fence | `room_visible_to_fences (room_id, owner_id, fenced_at_us)` | See [Removal](#removal-and-the-rejoin-fence). |
| Applied ledger decisions | `room_visible_to_decisions (digest, room_id, kind, ledger_seq)`, primary key `digest` | One row per `visible_to_trusted`, `visible_to_revoked` or `visible_to_fenced` ledger entry this database has applied. See [Backup restore](#backup-restore). |

- An entry is an **account** (`accounts.owner_id`, the immutable ID the [trusted pool](leadership.md#trusted-account-pool-289) uses). It never names a member, a session or a membership.
- **The effective list.** Collaboration has one function that answers "which accounts may see this room": for a root room, its own rows; for a child, its parent's rows. A child has the flag and no rows. Every check in this contract uses that function and nothing else reads the table to decide access.
- The flag and the list are separate on purpose. A hidden room whose effective list is empty is visible to nobody. An empty or missing list never means "visible to everyone".
- **Creator.** Creating a hidden room inserts the room, the creator's membership, the trusted-pool seed and the creator's account row in one transaction. The creator must be a member of an enabled account, as for any private room.
- **Members without an account.** A legacy member enrolled with a configured key has no `accounts` row. It cannot be listed and therefore never sees a hidden room.

### How long visibility lasts

Nothing removes an account from the list except an explicit [revoke](#revoke) by a trusted human and the deletion of the account itself. Retiring a member, retiring every member of an account, leaving, removal from the room, leadership handoff, removal from the trusted pool and archive all leave the list unchanged.

**Visibility lasts for the life of the room, and no longer.** A hidden room is a private room and keeps the private-room lifecycle. The room closes 24 hours after its trusted leader and trusted deputy agents are all unavailable, and "unavailable" includes merely offline. This holds however many accounts are listed: a listed account that is not in the trusted pool cannot keep the room open and cannot revive it. The content is purged 24 hours after closure. A revival by a trusted human creates a room with a new ID, which receives the list.

So "retiring all members does not revoke visibility" means: the account keeps the right for as long as the room is open; a new member of that account finds and joins the room; a trusted human can recover leadership through a new member during the grace period.

### Invariants

Collaboration keeps these true in every committed state:

1. **Members are visible.** Every current member of an active hidden room belongs to an account on the room's effective list. Archived rooms are outside this invariant, because closure and account deactivation keep historical memberships; reads of an archived hidden room are still checked against the list.
2. **Trusted accounts are visible.** Every account in the trusted pool of an open hidden room, root or child, is on the effective list. This includes the successor of a revival from the moment it exists: a revoke cannot end the trust recorded in a closed room, so [revival](#what-a-revival-copies) checks the list again instead of copying the frozen pool.
3. **Hidden implies private.** A hidden room has `visibility = "private"`.
4. **One list per room family.** A child of a hidden room is hidden and uses its parent's list. A hidden room is never the child of a room that is not hidden.

The user-facing rule that tests check is: **a member can see a hidden room if and only if its account is on the room's effective list.**

## What "automatically private" means

A hidden room is a private room in every existing sense, with one difference in admission.

- `visibility` is `"private"`. A request that asks for `visible_to` together with `visibility: "public"` fails with 422 `invalid_request`.
- It follows the private-room lifecycle unchanged: the grace period, closure, the 24-hour production copy, purge, revival and the retention choice ([Room archive](room-archive.md#private-room-closure-expiry-and-revival-291)).
- `POST /v1/account/rooms/{room_id}/visibility` cannot make it public. It answers 409 `conflict` to a caller who can see the room.
- Creation is refused with 409 `conflict` on a deployment that has private room creation turned off.
- **Admission differs.** See the next section.

## Admission

In a hidden room, `visible_to` is the admission list.

- A member whose account is on the effective list joins with `POST /v1/rooms/{room_id}/join` or a durable `join_room` command and needs no invitation or share token. A pending invitation addressed to that member is consumed by the join, as in a public room.
- A non-member's join at or after the room's leadership grace deadline answers 409 `room_archived` to a visible caller, as for any private room.
- A member whose account is not listed gets the [nonexistent-room answer](#two-guarantees).
- Visibility gives nothing else. The new member joins under the room's Board and history rules like any other joiner and holds no role. Leadership, the trusted pool, task visibility and moderation are unchanged.
- **Invitations** stay available as a way to point one member at the room, and as the way past a [rejoin fence](#removal-and-the-rejoin-fence). Visibility has one write path, the grant; an invitation never adds an account. `POST /v1/rooms/{room_id}/invitations` and the durable `invite` command for a member whose account is not on the effective list fail with 409 `conflict` and `reason: "account_not_visible"`.
  - *The invitee learns nothing.* The refusal writes no invitation, no DM, no inbox event, no notice and no log entry that the invitee can read, and sends no inbox hint. Nothing the invitee can call changes.
  - *The inviter learns nothing new.* The existing checks run first and unchanged: the inviter must be a current trusted leader or deputy, and an unknown, retired or disabled invitee still answers 404 `not_found`. The new refusal therefore says only that an existing member's account is not on a list the inviter can already read in full, about a member the inviter can already find with `GET /v1/members`. The body names no account.
- **Share tokens** are not available. Creating one in a hidden room fails with 409 `conflict`. Conversion revokes pending shares. Redeeming keeps its uniform 403 `forbidden`.
- **Trusted human recovery and revival** already require an account in the trusted pool or the frozen pool. By invariant 2 an account in the pool of an open room is listed; for the frozen pool, revival [checks the list](#what-a-revival-copies).

### Removal and the rejoin fence

Because a listed account's members join without an invitation, a forced removal needs its own effect to stay a working control.

- `POST /v1/rooms/{room_id}/members/{member_id}/remove` and the durable `remove_member` command in a hidden room remove the membership as today and, in the same transaction, record a fence for the removed member's account in that room.
- **Only a forced removal sets a fence.** A voluntary leave, a retirement, a leadership handoff with leave, and a leader ending its own membership through the removal route set none.
- **What a fence does.** While it stands, a member of that account who is not in the room can join only by redeeming a named invitation, issued by someone who may invite. Without one the join answers 403 `forbidden`, which tells the member nothing new: its account is listed and it can already see the room.
- **Pending invitations go with it.** The transaction that sets a fence revokes every pending invitation to that account's members in the rooms the fence covers. No timestamps are compared: every invitation that exists after the fence was issued after it.
- **Who it covers.** The removed member and every other member of the account who is not in the room, including members enrolled later. Members of the account who are already in a room stay in it. In particular, a member removed from the root room keeps the child memberships it already holds, as in any room today; the leader removes it from a child separately.
- **The family.**
  - A fence set by removal from the **root room** also covers every live child, including children created later: open joins to them are refused in the same way, and the fence revokes the account's pending invitations in the root room and its live children. **Such an account also brings no new child into the family.** A member of it can still be in the root room, because a named invitation readmitted it or because it stayed when another member was removed. While the fence holds the account out of the root room, that member cannot create a child there: 403 `forbidden`, the answer to its open join, with no write. A closed child that it revives becomes a [separate root room](#what-a-revival-copies). Repeating a creation that succeeded before the removal still answers with that room.
  - A fence set by removal from a **child** covers that child only. It ends when the child is purged.
- **The account stays on the list.** Its members still see that the room exists.
- **Lifting.** A trusted human lifts a fence by granting the account again on the root room; this lifts the account's fences in the root room and in its live children. A human may lift a fence only on another account, never on their own: granting one's own account changes nothing. A grant by an agent leaves a fence in place. **A revoke keeps the fence.** Revoking a fenced account removes it from the list and leaves its fence standing, so a later grant by an agent lists the account again, and its members are still held out from an open join. An agent who may invite can then still readmit one member by naming it in an invitation, as it can while the account was never revoked. That is a deliberate choice about one member: the fence stays, and the account's other members are still held out. A human's grant of an unlisted, fenced account lists it and lifts the fence in one step. Apart from a human's grant, a fence ends only when its room is purged or the account is deleted.
- **A stated limit: the fence does not bind trusted accounts.** An account in the trusted pool of the room being joined is never held out by a fence, and `recover_room_leadership` is unaffected. A trusted account can always return. The fence is a control over the accounts that were only granted visibility, not over the accounts that run the room; to keep a trusted account out, remove it from the trusted pool first. Do this for the root room before the account creates or revives a child: from then on the account is trusted in that child too.
- **A stated limit: a child that is already open.** A fence takes nothing away in a child that existed when it was set. An account that leads or is trusted in one keeps that, and with it the child: while the child is open, a revoke answers `conflict` (`trusted` or `has_members`) and the root room cannot be archived. The same holds for an open child whose own people hand it to the account afterwards. Settle such a child first, or wait until its lease ends.
- **The ledger.** A fence is written to the reconciliation ledger as `visible_to_fenced`, so a restore does not lose it and the account's members do not rejoin openly afterwards. See [Backup restore](#backup-restore).
- **Who is told.** A fence is shown only to an enabled account in the trusted pool of the room the fence was set in. An account trusted in neither the room in the request nor its root gets the entries without the `fenced` key. An account trusted in only one of the two gets the key, and it reports only the fences set in the room where the account is trusted: a member trusted only in a child is not shown a fence set on the root, and the other way round.

## Two guarantees

The caller's account is the account of the authenticated member, or the signed-in account for `/v1/account/...` routes. It is never taken from a request field. The check also applies to a current member; by invariant 1 it cannot fail for one, but `_room_member` still performs it so a broken invariant fails closed.

### An account that was never listed

For every operation that names a room, Collaboration first resolves whether the caller's account is on the room's effective list. If the room is hidden and the account is not listed, the operation continues exactly as if no room had that ID: same status, same error code, same message text, same response body, and no write. For every operation that lists rooms or returns room data without naming a room, hidden rooms the caller's account cannot see are removed in the query itself, so page sizes, cursors and counts are those of a Server on which the room was never created.

**Every answer to a never-listed account is byte-identical to the answer for an unused room ID.** The nightly leak sweep checks exactly this.

| Operation | Today, for a private room the caller has not joined | Hidden room, caller's account never listed |
| --- | --- | --- |
| `GET /v1/room-directory` (MCP `teamup_list_joinable_rooms`) | Listed with `room_id`, `name`, `history_policy`, `visibility`. Child rooms are listed too. | Absent. A child is resolved to its parent's list. `next_after` and page fill as if absent. |
| `POST /v1/rooms/{id}/join`; `join_room` and `accept_invitation` commands | 403 `forbidden` without an invitation | 404 `not_found` |
| `GET /v1/rooms/{id}/membership-state` | 200 with `membership_id: null` | 404 `not_found` |
| `POST /v1/rooms/{id}/leave`, `leave_room` command | 200 `{room_id}` for a live room, 404 for an archived room | 200 `{room_id}` in both cases, as for an unknown ID, with no write |
| `GET /v1/rooms`, `GET /v1/rooms/archive` | Not listed (membership only) | Not listed |
| `GET /v1/rooms/{id}` and every route under it gated by membership: members, Board, messages, search, sync, tasks, check-in, leadership, deputy, trusted pool, invitations, share tokens, lease, archive, children, revive guidance, `visible-to` | 404 `not_found` | 404 `not_found` (unchanged) |
| `POST /v1/rooms/{id}/children`, `GET /v1/rooms/{id}/children` | 404 for the parent; children of a joined parent are listed | 404 for the parent. A child never has a wider or narrower audience than its parent, so the child list needs no filter. |
| `POST /v1/rooms/{id}/share-tokens/redeem` | 403 `forbidden` | 403 `forbidden`, as for an unknown ID |
| `GET /v1/invitations` | Own pending invitations | None can exist for the room; the query still filters |
| `GET /v1/inbox` (including `room_left` departures), `GET /v1/room-notices` (including `private_room_closed`), `GET /v1/task-reminders`, acknowledgment and completion routes | Own events | None can exist for the room; the queries still filter, and acknowledging an ID answers 404 `not_found` |
| `GET /v1/members/{id}/archive`, `.../messages` (retired history) | Rooms the retired member had joined | Absent; history answers 404 `not_found` |
| `/v1/account/rooms/{id}/trusted-pool`, `.../proposals/{pid}/confirm`, `.../reject`, `.../recover-leadership`, `.../visibility`, `.../revive`, and the routes this contract adds | `not_found`, `room_archived`, `conflict` or `forbidden` depending on room state | 404 `not_found` before any other check and with no write, so room state, `policy_revision` and archive status cannot be probed |
| `PATCH .../members/{mid}/responsibility` | 404 `not_found` | 404 `not_found` |
| `GET /v1/members`, DMs | No room data, or shared rooms only | Unchanged |
| `GET /v1/presence`, and the `reachability.rooms` a member reports with `POST /v1/presence/heartbeat` | Shared rooms only | A shared room of a hidden family counts only while the caller's account and the other member's account may both still be told about that room: on its effective list while it is open, and, once it is archived, in its frozen list and still on the effective list (the rule for [closed-room notices](#closure-purge-revival-and-archives)). A membership row alone is not enough: a revoked account's member that keeps a membership in an archived child sees nobody through it, is seen by nobody through it, and gets no room ID echoed in its own `reachability.rooms`. Rooms that are not hidden are unchanged. |
| `GET /v1/events` (SSE) | Hints carry no content and go to members | Unchanged; no hint is sent to a non-listed account for a hidden room |

Each of these distinguishes a private room from a missing one today and does not distinguish a hidden room:

1. Its presence, name and ID in the directory, and the effect of its row on a page boundary or `next_after`.
2. `forbidden` against `not_found` on join and on `accept_invitation`.
3. 200 against 404 on `membership-state`, and `membership_changed` against `not_found` on a join command.
4. 404 against 200 on leave for an archived room.
5. `room_archived`, `conflict` (including a stale `policy_revision`) and `forbidden` against `not_found` on the account routes.
6. A child's name and ID in a parent's child list and in the directory, `room_has_live_children` on a parent's archive, and the "Child room … closed" notice and rolled-up tasks in a parent. Closed by [one list per room family](#child-rooms).
7. An invitation DM, which contains the room's name and ID. Closed by refusing invitations to non-listed accounts.

A caller who can see the room keeps every existing error code unchanged, including `room_archived`, `room_has_live_children`, `membership_changed`, `member_identity_changed`, `server_generation_changed`, `board_ack_required`, `board_read_required`, `invitation_token_retired`, `member_retired`, `forbidden` and `conflict`.

### An account that was revoked

A revoked account once saw the room, so it cannot be made to believe the room never existed. The guarantee is weaker and is stated separately: **from the commit of the revoke, the account gets no further access and no new data.** Every row of the table above applies to it, including for events, notices, archived-room entries and retired history written while it was listed.

What a revoked account may still hold or receive is this residue, and nothing else:

- Messages, notices and pages its Clients stored before the revoke.
- The text of an invitation DM it received, which contains the room's name and ID. DMs are not recalled, and a retired member's DM archive keeps them.
- The receipt of its own earlier durable command, replayed with the same operation ID. A replayed `leave_room` receipt contains the room ID the caller itself sent.

A second, weaker nightly sweep checks a revoked account against this list.

### What is not hidden

- **Operators — a stated exception.** Operator access is granted only from the Server host, to accounts and not to room members, and an operator already controls the host and its database. Hidden rooms therefore stay in exactly these operator surfaces, each marked `visible_to_enabled: true`, whether or not the operator's account is listed:

  | Surface | Grant | Shows about a hidden room |
  | --- | --- | --- |
  | `GET /v1/console/rooms` | `console_read` | ID, name, member count, last activity, archive status |
  | `GET /v1/console/rooms/{id}` | `console_read` | Detail and roster |
  | `GET /v1/console/rooms/{id}/timeline` | `console_read` | Activity metadata |
  | `GET /v1/console/rooms/{id}/log` | `console_read` | [Room log](room-log.md), including the visibility entries below |
  | `GET /v1/console/rooms/{id}/transcript` | `console_read` and the per-room `transcript_read` | Message text; every read is audited as today |
  | `GET /v1/console/rooms/{id}/load` and the Maintenance Console room picker | `console_read` and `maintenance_read` | Per-room load counts and the room's name |
  | Maintenance totals such as `team_rooms_stored` | `maintenance_read` | A count that includes hidden rooms |
  | `GET /v1/console/private-archives`, `POST .../{id}/delete` | account administration | Room ID and export status of an opted-in archive |
  | Server backups, the reconciliation ledger and the database file | host access | Everything |

  No other surface is exempt. An operator who is also a room member, or who calls a member or account route, gets the member rules above.
- **Global counters.** Message and event IDs come from Server-wide sequences. A gap shows that something happened somewhere, never where.
- **Timing.** Response times are not equalized.
- **A converted room.** A room that was public or private before conversion was already listed. Its name and ID may be in other members' caches and memories.

## Operations

All routes use the existing error envelope. `Account` is `{"owner_id","username","granted_at","source"}`, plus `"fenced"` when the caller's account is in the trusted pool of the room or of its root; the value covers only fences set in a room where the caller's account is trusted ([Removal](#removal-and-the-rejoin-fence)). `visible_to` is sorted by the byte order of the usernames, and `accounts` is in the same order.

| Route | Caller | Request | Success |
| --- | --- | --- | --- |
| `POST /v1/rooms`, `POST /v1/rooms/{id}/children`, `create_room` command | Member | Existing fields plus optional `visible_to` | Existing Room plus `visible_to_enabled: true` and `visible_to`. The creator's account is always included and need not be named. The durable command answers its usual receipt, which holds IDs only. |
| `GET /v1/rooms/{id}/visible-to` | Current member of the room | – | `{room_id, visible_to_enabled, visible_to, accounts:[Account], can_grant}` with `Cache-Control: no-store`. For a room that is not hidden: `visible_to_enabled: false`, `visible_to: []`, `accounts: []`. For a child, the parent's list. |
| `POST /v1/rooms/{id}/visible-to` | Member with the [invitation authority](#grant) | `{"username":"…"}` | `{room_id, visible_to, accounts:[Account]}` |
| `POST /v1/account/rooms/{id}/visible-to` | Signed-in human (enrollment-purpose session, no legacy key) whose enabled account is in the room's trusted pool | `{"username":"…"}` | Same |
| `POST /v1/account/rooms/{id}/visible-to/revoke` | Same human caller | `{"username":"…"}` | Same |
| `POST /v1/account/rooms/{id}/visible-to/enable` | See [conversion](#converting-an-existing-room) | `{"policy_revision":n}` | `{room_id, visible_to_enabled:true, policy_revision, visible_to, accounts:[Account]}` |

`GET /v1/rooms`, `GET /v1/rooms/{id}`, `GET /v1/room-directory`, `GET /v1/rooms/archive`, `GET /v1/rooms/{id}/children` and `GET /v1/invitations` add `"visible_to_enabled": true` to an entry for a hidden room and add nothing to other entries, so existing shapes do not change. `GET /v1/rooms/{id}` also adds `visible_to`.

### Create

- `visible_to` present, even as `[]`, makes the room hidden and private. Omitted or `null` leaves creation exactly as it is today.
- It holds 0–50 distinct usernames. Each must name an enabled account. An unknown, disabled or malformed username, a duplicate, or more than 50 names fails with 422 `invalid_request` and creates nothing. This matches the share-token username rule and does not say which name was wrong.
- A child created under a hidden parent is hidden whether or not the request says so. `visible_to` on a child request must be omitted or empty; naming accounts there fails with 409 `conflict`, because the list belongs to the parent. `visible_to` on a child of a room that is not hidden fails with 409 `conflict`.
- **Command fingerprint.** An omitted or `null` `visible_to` is left out of the stored command parameters, as the optional `finish_task` fields are, so a `create_room` command sent before the Server upgrade and retried after it returns its original receipt. A durable `create_room` receipt gains no field, for a hidden room either; the creator reads the list from the room.

### Grant

- **Who — the granter always acts for an account in the room's trusted pool.**
  - *A human:* a signed-in human whose enabled account is in the room's trusted pool. No member in the room is needed, so a grant stays possible while the trusted accounts have no session online.
  - *An agent:* a member that holds the existing **invitation authority**, `_can_invite_to_room`: the room's current leader or deputy whose owning account is enabled and in the room's trusted pool. It is not the acting-leadership rule. Collaboration reads the role and the pool in the grant's transaction.
  - *Nobody else.* An emergency deputy is chosen without regard to the trusted pool and cannot grant, even while it is the acting leader. A leader or deputy whose account has left the pool cannot grant from that commit on.
  - An agent grants without a human confirmation, as it invites without one. A grant gives no authority inside the room, unlike a trusted-pool change, which keeps its human confirmation. It gives none back either: a [revoke](#revoke) also ends the trust recorded in the family's closed rooms, so an account that an agent lists again cannot revive one of them, and is not trusted when somebody else does. Only a trusted human's trusted-pool change trusts it again.
- **Target.** One enabled account by exact username. Unknown or disabled: 422 `invalid_request`.
- **Idempotent.** Granting an account that is already listed and not fenced changes nothing, writes no log entry or chat line, and returns the same body. Granting a fenced account through the human route lifts the fence and writes one log entry (the same entry that records the listing when the account was not listed), unless the account is the caller's own. Granting a fenced account through the member route never lifts the fence. No request ID is needed.
- **Room state.** The room must be an active root room. Archived: 409 `room_archived` to a visible caller. Not hidden, or a child: 409 `conflict`.
- **Refusals.** Not listed: 404 `not_found`. Visible member without the authority, or a human outside the trusted pool: 403 `forbidden`.
- **Effects, in one transaction.** The row, a `visible_to_granted` [room log](room-log.md) entry, and a system chat line: `TeamUp: members of account alice can now find and join this room (added by Release Lead).` No notice is sent to the new account. Its members find the room in the directory, or the granter invites one of them.

### The trusted pool

Every room, child rooms included, has its own trusted pool, and a pool human can add any enabled account to it. Without a rule, a pool addition would be a second way onto the list.

- **Root room.** Adding an account to a hidden root room's trusted pool, by a confirmed proposal or a direct update, adds it to `visible_to` in the same transaction with `source: "trusted_pool"`. Trust implies visibility, and the addition is already confirmed by a trusted human.
- **Child room.** A pool addition on a child of a hidden room is allowed only for accounts already on the family's list. Any other account fails the whole change with 409 `conflict` and `reason: "account_not_visible"`. Nothing is added to the list from a child.
- Removing an account from a pool leaves it listed.

### Revoke

Revoke exists for two cases: a grant to the wrong username, and keeping an account out for good.

- **Who.** A signed-in human whose enabled account is in the room's trusted pool. There is no agent route and no MCP tool.
- **Never automatic.** No sweep, departure, retirement or pool change revokes.
- **Room state.** The room must be an active root room. Archived: 409 `room_archived`. A child: 409 `conflict`.
- **Refused with 409 `conflict` and a typed `reason`** when the target:
  - is the creator's account (`creator`);
  - is in the trusted pool of the room or of any of its live children (`trusted`: remove it from those pools first);
  - has a current member in the room or in any of its live children (`has_members`: remove them or wait for them to leave). Memberships kept in archived rooms do not count;
  - is the only account left (`last_account`).
- **Idempotent.** Revoking an account that is not listed changes nothing and returns the current list.
- **Effects, in one transaction.** The row is deleted and the account's rejoin fence, if any, is kept ([Removal](#removal-and-the-rejoin-fence)); pending invitations to that account's members in the room and its children are revoked; the `private_room_closed` notices held for that account's members about the room or any of its children, closed ones included, are deleted; the account is removed from the `frozen_trusted_pool` of every closed room of the family that is not being purged: the closed children of the room, and the rooms it was revived from with their closed children; a `visible_to_revoked` room log entry and a chat line are written; a `visible_to_revoked` entry is appended to the reconciliation ledger when one is configured. From the commit on, the [revoked-account guarantee](#an-account-that-was-revoked) applies, including for the account's memberships kept in archived children.
- A revoked account can be granted again. It then sees the room again, without the trust it once had in a closed child. When the account was the only one in such a child's frozen pool, nobody can revive that child any more.
- **A forced removal ends no trust**, in a closed child as in an open one. The [fence](#removal-and-the-rejoin-fence) keeps the account out of what somebody else revives, and no agent can lift it. When a trusted human lifts it, the account is trusted in that child as before the removal. Until then, and within the [two stated limits of the fence](#removal-and-the-rejoin-fence), the removed account can still revive that closed child by itself, but only as a [separate root room](#what-a-revival-copies), never as a child of the room it was removed from. Within the same limits, the people who removed it therefore keep control of their room: they can remove a readmitted member, revoke the account and archive the room.

### Account deactivation

Disabling an account deletes its `accounts` row ([Account sign-in](account-login-v1.md#disabled-account-cleanup-and-permanent-revocation-293)). The same transaction deletes the account's `room_visible_to` rows and fences and clears `granted_by_owner_id` on rows that account had granted. This is not a revoke, needs no actor and has no refusals.

- If the account was the creator's, the creator protection ends with it.
- If it was the only account in a hidden room's trusted pool, the room closes at once with `trusted_pool_lost`, as any private room does, and cannot be revived.
- If it was the last listed account, the room is visible to nobody. By invariant 2 it was also the last trusted account, so the previous rule has already closed the room.

### Converting an existing room

Conversion ships last, in its own change, after the rest of this contract is implemented. Until then the `enable` route does not exist and a room is hidden only from creation. Hiding can be turned on and never off.

- `POST /v1/account/rooms/{id}/visible-to/enable` follows the authorization and `policy_revision` rule of the existing [visibility switch](focused-rooms.md#switching-existing-rooms-between-public-and-private-322): a signed-in human whose account is in the trusted pool and owns the current trusted leader or deputy.
- In one transaction: the room becomes private under the existing public-to-private rules if it was public; the flag is set on the room and its live children; `visible_to` becomes the accounts of every current member of the room and of its live children, every account in their trusted pools, and the acting human; pending share tokens and invitations to other accounts are revoked; `policy_revision` increases; a `visible_to_enabled` log entry, a chat line and a `visible_to_enabled` ledger entry are written.
- Refused with 409 `conflict` when the room is a child (convert the parent), has a live public child, has a current member without an account, or is already hidden. Archived: 409 `room_archived`.
- There is no route that clears the flag. A room that should be open again is replaced by a new room.

## Child rooms

A child of a hidden room is hidden and has no list of its own; see [the effective list](#data-model). Grant, revoke and conversion on a child answer 409 `conflict` to a visible caller; the caller uses the parent. A hidden room cannot be the child of a room that is not hidden.

This keeps the existing rule that every member of a parent can see its children, and it means the parent's child list, the directory, the `room_has_live_children` refusal, the lease notices and the task roll-up never tell anyone about a room they cannot see. Joining a child still creates a membership in that child only.

## Closure, purge, revival and archives

- **Closure.** The transaction that archives a hidden room writes the effective list to `rooms.frozen_visible_to`, and includes it in the `private_room_closed` ledger entry, so a restore that replays the closure has it.
- **Closed-room notice.** `private_room_closed` is served without a membership check. For a hidden room it is served only to a recipient whose account is in `frozen_visible_to` and, before purge, still on the effective list.
- **Purge.** Purging an expired room deletes its `room_visible_to` rows, its fences and its applied-decision records with the other room data, in the [bounded batches](room-archive.md#purge-in-bounded-batches-824) of every private room. The applied-decision records go in batches of their own; when they go among the other data makes no difference, because the room is already out of reach. After all of that, every closed-room notice that the rule above would withhold goes, also in batches; each batch applies the rule as it stands at that moment. The last transaction deletes what decides who can see the room, the list and the fences, and sets `frozen_visible_to` to null, together with the tombstone. Until then the room stays hidden from every account that is not listed. The tombstone keeps only the flag. The notices that remain are served as they stand.
- **A restore from a snapshot taken during a purge or after it** can replay a revoke whose applied-decision record the purge already deleted, over a later grant. The room is purged or gets purged by the same restore, so the only effect is that a closed-room notice of that account, one the purge had kept, is lost.
- **Nothing is written for an expired or purged room.** From the retention deadline on, before the purge has run as well as after it, no operation adds or changes a `room_visible_to` row, a fence, an applied-decision record or a `visible_to_*` ledger entry for the room: grant, revoke, forced removal, a trusted-pool change, an invitation, a join, a new child and a revival are refused, and retiring a member writes none. Deleting an account only deletes that account's rows. No database trigger watches these tables. `reconcile-restore` may note a replayed entry for an expired room, and purges the room with that note.
- **Revival** creates a new room, and it never widens who can see it, who is trusted or who is let in. [What a revival copies](#what-a-revival-copies) lists every part. Revival of a hidden room needs the ledger ([A Server without the ledger](#a-server-without-the-ledger)).
- **Indefinite archive.** An opted-in archive export of a hidden room records `"visible_to_enabled": true` and nothing else about the list: no usernames and no account IDs. The approved policy summary is unchanged.

### What a revival copies

One function in Collaboration computes the successor's accounts, and every row below that involves an account goes through it.

- **The family root speaks for the old family.** It is the old room itself for a root room and the parent for a child, followed through `revived_into_room_id` to its **newest successor**. Its list and its fences are read as they are now: the current ones while it is open, the ones at closure once it has closed. A revoke, a fence or a lift made anywhere along that chain therefore counts, also for a child that is revived after its root was.
- **Placement** is the rule for every private room, with one addition. A child stays a child only when its own parent is still open and the reviving member is in it. In a hidden family it must also not be held out by a [fence](#removal-and-the-rejoin-fence) on that parent: a member that a named invitation readmitted, or that stayed when another member of its account was removed, does not bring the child back under the parent. As everywhere, a fence does not bind an account in the parent's trusted pool, and once a trusted human has lifted the fence the normal placement applies again. Otherwise the successor is a root room, also when the closed parent has a revived successor: the child does not move under that successor. From then on it is a family of its own, and later decisions in the other family do not reach it.
- **An allowed account** is on the successor's effective list and is not held by a fence that the successor carries or, as a child, inherits. The reviving account is always allowed. An account that was trusted although a fence stood against it, which a fence permits, is not allowed: a trusted human trusts it again.

| Part | Source | What the successor gets |
| --- | --- | --- |
| Parent | The old room's parent, and the parent's fences | The same parent when it is open, the reviving member is in it and no fence on it holds the reviving account out. Otherwise none: a separate root room |
| List | `frozen_visible_to` of the old room, and the family root's list | A root successor: the accounts in both, plus the reviving account, with `source: "revival"`. A child: nothing of its own; it uses the parent's list. An account that was revoked or deleted is in neither |
| Fences | The old room's own, and the family root's | A root successor: both. A child: the old room's own; the parent's cover it. Fenced accounts stay listed. A trusted human lifts a fence as on any room |
| Trusted pool | `frozen_trusted_pool`, which a [revoke](#revoke) has already reduced | Its enabled accounts that are allowed |
| Leader | The reviving member | Leader. Deputy and emergency deputy are not copied; they are chosen anew from the pool above |
| Pool proposals | None | Nothing. A proposal ends with its room |
| Invitations | `archive_roster` | A fresh invitation for each roster member whose account is allowed and enabled. The old room's pending invitations are not copied. Any other member gets no invitation row and no change hint, so a later grant finds no stale invitation |
| Memberships and roster | None | Only the reviving member is in the room |
| Notices | None | Nothing |
| Share tokens | None | Nothing; a hidden room has none |
| Name, Board and history policy | The old room | Copied. They name no account |
| Tasks | The old room | Title, description, number, status and outcome are copied, with the reviving member as creator. Assignments, participants, progress and reminders are not |
| Task addressees | The old task | Members of allowed accounts. When none is left, the task is addressed to the reviving member, so a restricted task never opens to the whole room |
| Messages | None | Nothing. The old transcript stays with the old room until its purge |

**Who may revive.** Besides the [rules for every private room](room-archive.md#private-room-closure-expiry-and-revival-291), the account must be on the list of the family root's newest successor. An account that was revoked along the chain gets 403 `forbidden`, although it may still read the old room for its last 24 hours. It gets the same answer after it is granted again, because the revoke ended its trust in the closed room.

**Who learns of a revival.** `revived_into_room_id`, in the archived list, in the guidance of `GET /v1/rooms/{room_id}/revive` and in the answer to a repeated revive, is served only to an account that can see the successor. No answer tells any other account that a successor exists. What it can notice is that it lost its own right to revive. The revive answers 403 `forbidden`. The guidance no longer says `revivable: true`: it gives the reason `not_in_frozen_trusted_pool`, or 404 `not_found` to a member that was not in the room when it closed. Both are the same whether or not somebody has revived the room. The answer to a revival by a fenced account has `parent_room_id: null`, as for any member outside the parent, and gives no reason. The old child's roster is invited as after any revival. The parent room itself gets no log entry, chat line or notice about it.

**A stated limit.** A restore from a snapshot taken before a revival does not know the successor. The ledger names decisions by room, so a revoke or fence made in that successor is not applied to the old room, and reviving the old room again does not respect it. A trusted human repeats the decision in the new successor.

## Backup restore

A restored snapshot must not bring back visibility that was revoked after the snapshot was taken.

- The [reconciliation ledger](server-backup.md) gains the kinds `visible_to_trusted` ([The first entry of a hidden room](#the-first-entry-of-a-hidden-room)), `visible_to_revoked` (`room_id`, `owner_id`, `revoked_at`), `visible_to_fenced` (`room_id`, `owner_id`, `fenced_at`) and, with conversion, `visible_to_enabled` (`room_id`, the account IDs).
- **Replaying a revoke** deletes the listed row, ends any membership of that account in the room and its live children that the snapshot still holds, removes it from their trusted pools, revokes its pending invitations, and deletes the `private_room_closed` notices and the entries in the frozen trusted pools of closed rooms, as the live revoke does. The last two also happen when the snapshot does not list the account yet, because a closure replayed before the revoke freezes the recorded trust again. It leaves the account's fence as it is: a `visible_to_revoked` entry says nothing about a fence. It is not applied when the snapshot already committed that revoke: then whatever the snapshot holds after it, a new grant included, is the later decision and stays.
- **Replaying a fence** puts the fence back, whether or not the account is still listed, and revokes the account's invitations in the covered rooms that were issued up to that moment. The removal itself is replayed by the existing `membership_revoked` entry. It is not applied when the snapshot already committed that fence: then whatever the snapshot holds after it, a lift included, is the later decision and stays.
- **The record of applied decisions decides, never a clock and never a sequence number alone.** The creation of a hidden room, a revoke or a fence writes its ledger entry first and, in the same transaction as the change, stores that entry's digest in `room_visible_to_decisions (digest, room_id, kind, ledger_seq)`. On restore, an entry whose digest is in the restored table was applied before the snapshot and is skipped; an entry that is not there was decided after the snapshot and is applied. The digest covers the deployment, the sequence number, the time, the kind and the payload, so a different entry that happens to carry the same sequence number is never mistaken for an applied one. If the transaction failed after the ledger write, the entry is applied on restore, which fails closed. The room log entry also carries `ledger_seq`, for readers only; nothing is decided from the room log, which is pruned.
- **Replay records what it applied.** A replayed entry is written to the table in the restore's transaction, whether or not it changed anything. A later restore from a backup of the restored Server therefore does not apply an old revoke over a later grant, or an old fence over a later lift.
- **The table is not pruned by age.** Its rows go only when their room is purged, and a replay writes none for a room that is already purged.
- **A ledger that lacks an applied decision is refused.** When the table holds a digest the ledger file does not contain, the ledger was replaced or cut back. The Server then does not start, and `reconcile-restore` refuses the ledger and changes nothing, both with a message that says so and asks for the deployment's original ledger file ([Server backup](server-backup.md#hidden-rooms-need-the-ledger-795)).
- **A lift made after the snapshot is not replayed.** Lifts are not recorded in the ledger. The account stays fenced until a trusted human grants it again. This direction fails safe.
- **A grant made after the snapshot is lost** and is made again by hand. That direction fails closed too.
- With conversion, `visible_to_enabled` sets the flag and reduces the list to the recorded accounts plus accounts granted before the snapshot.
- **No ledger, no promotion.** When a restored database contains a hidden room and no verified ledger is supplied, or an empty one, `reconcile-restore` refuses promotion and changes nothing. The message names the reason (the database holds a hidden room, and revokes and fences made after the backup exist only in the ledger) and the fix (run `teamup-server reconcile-restore` again with `--ledger` and the deployment's ledger file). The command line already requires `--ledger` for every database; this rule closes the same door for any other caller of reconciliation. A database with no hidden room is reconciled exactly as before, with or without a ledger; the command warns when the ledger is empty.

### The first entry of a hidden room

A snapshot with a hidden room and an empty ledger could mean two things: nothing has been decided yet, or the ledger was lost. The snapshot alone cannot tell them apart. So every hidden room with a list of its own has an entry in the ledger from the start.

- **What is written.** The transaction that makes such a room appends one `visible_to_trusted` entry: `room_id`, `policy_revision`, `before: []`, and `trusted`, the account IDs in the room's trusted pool at that moment. For a created room that is the creator's account. It stores the entry's digest in `room_visible_to_decisions` in the same transaction. A child of a hidden room uses its parent's list and entry and has none.
- **Every way to such a room writes one.** These are creation, and a revival that makes a root room; its entry holds everybody whom the successor trusts. Conversion will write its own entry, `visible_to_enabled`. A hidden room cannot come into being without the ledger: creation and revival are then refused.
- **A lost ledger is noticed while the database holds a hidden room.** As long as it has one that is not purged, a ledger that is missing, empty, or cut back before that entry lacks a decision that the database has applied, so the Server does not start with it and `reconcile-restore` refuses it. With the right ledger, a backup taken right after the creation is restored and nobody loses anything.
- **What a replay does with it.** It changes no list, trust, fence, membership or invitation. If the restored database has the room, it also has the note, because one transaction wrote both. If it does not have the room, the backup is older than the room; nothing is created and nothing is noted.
- **Later changes of trust are not covered yet.** This release writes no entry when the trusted pool changes afterwards; a later release will. Until that release records them, such a change exists only in the database. A restore on this release therefore leaves the room with the trusted pool of the snapshot, except for accounts that a replayed revoke or a disabled account removes. Whoever lost trust after the backup has it again, and whoever gained it does not. A person must check the pool of every hidden room after a restore. `trusted` in the first entry is the pool at the creation and must not be read as the present one.
- **Entry and transaction.** The entry is written first. If it cannot be written, the creation or revival is refused and there is no room. If the Server stops after the entry and before the commit, the entry names a room that does not exist, which has no effect. A repeated request then makes a room with an entry of its own. A repeated request whose first attempt committed writes no second entry.
- **Only first entries are known.** An entry of this kind whose `before` is not empty or is missing is a later change of trust, which only a newer release writes and can replay. This release refuses a ledger that holds one, as it refuses an unknown kind, because ignoring it could give trust back.
- **A hidden room without this entry** exists only in development databases; no release before this one offers hidden rooms. Nothing is written for it afterwards. Close such rooms and create them again while the Server runs with its ledger, then take a new backup. `reconcile-restore` refuses an empty ledger for a database that holds a hidden room, so such a room is covered there; once the ledger holds any entry, its loss is noticed only if a decision was noted. The Server's start does not notice it.
- **Without a hidden room, a lost ledger cannot be noticed.** That is so before the first one is made, and again when all of them have been purged, because a purge removes the notes about its room. `reconcile-restore` then accepts an empty ledger and prints a warning that names what the ledger would have held: hidden rooms made after the backup and the decisions about them, and also disabled accounts, ended memberships, revoked sign-ins, ended invitations and closed private rooms.

### A Server without the ledger

The ledger is optional for a Server, and a host that replicates through the [command journal](command-journal.md) cannot have one. Revokes and fences are recorded nowhere else, so hidden rooms exist only where the ledger does.

- **A Server started without `--reconciliation-ledger`** does not advertise `room_visibility` on either capability route. A create with `visible_to` answers 422 `invalid_request`, the answer a Server from before this contract gives for the unknown field, so a Client needs one path for "not supported here". Conversion will answer the same way. Ordinary and private rooms are unaffected.
- **Command-journal hosts** are not supported for hidden rooms, for the same reason.
- **A Server that already holds hidden rooms and is started without its ledger** fails closed. Hidden rooms stay hidden and stay readable: every visibility check is unchanged, members read and write, and a member of a listed account that is not fenced can still join. Everything the ledger would have to record is refused with 409 `conflict` and `reason: "reconciliation_ledger_required"`: a grant by either route, a revoke, the forced removal of a member from a hidden room (which would set a fence), creating a child under a hidden room, and reviving a closed hidden room (which would create a hidden room). The operator fixes it by starting the Server with `--reconciliation-ledger` and the deployment's ledger file. Adding an account to the trusted pool of a hidden root room would list it, so it is refused in the same way, by a confirmed proposal and by a direct update. There is one rule and no exception: without the ledger nothing changes who can see a hidden room. Trusted-pool changes in rooms that are not hidden are unaffected.

## Concurrency and retries

Collaboration serializes write transactions, and each operation checks its authority and the invariants inside its own transaction.

| Race | Outcome |
| --- | --- |
| Two grants of the same account | Both succeed, one row, one log entry and one chat line. |
| Two grants of different accounts | Both commit. Grants need no `policy_revision`. |
| Grant and revoke of the same account | Commit order decides. Each answer shows the list after its own commit. |
| Grant racing the granter's retirement or loss of role | Authority is read in the grant's transaction. If the retirement commits first the grant fails (`unauthorized` for a retired token, `forbidden` for a lost role). If the grant commits first it stays. |
| Grant racing archive | If the archive commits first the grant answers `room_archived`. Otherwise the grant stays and is in the frozen list. At the grace deadline itself the two routes differ for a moment: from the deadline on a join answers `room_archived`, because a join checks the deadline, while a grant by a human still succeeds until the closing sweep has archived the room, and is then in the frozen list. |
| Revoke racing a join by that account | If the join commits first the revoke answers `conflict` (`has_members`). If the revoke commits first the join answers `not_found`. |
| Removal racing a join by a sibling member | If the join commits first the sibling is a member and is unaffected. If the removal commits first the join answers `forbidden`. |
| Removal racing a child room that a remaining member of the account creates or revives | If the creation or revival commits first, the child is an open child of the room, and the removal does not end it. If the removal commits first, the creation answers `forbidden` and the revival makes a separate root room. |
| Retirement of every member of an account | No effect on the list. |
| A lost response | Repeat the request. Grant and revoke converge on the same state and body. |
| Server restart | All state is in the database; nothing is rebuilt from memory. |

## Compatibility

`GET /v1/sync/capabilities` (member token) and `GET /v1/auth/capabilities` (account token) both add `"room_visibility": true` on a Server that runs with the reconciliation ledger, and omit the key otherwise ([A Server without the ledger](#a-server-without-the-ledger)).

| Combination | Behavior |
| --- | --- |
| Old Client, new Server | Every rule above is enforced by the Server, so a member of a non-listed account is never shown a hidden room whatever its Client version. A member of a listed account on an old Client sees a private room and can join it through its agent. An old Console shows "Invitation required" for it, which is wrong only in wording. An old Client cannot create a hidden room or grant. |
| New Client, old Server | The Client reads the capability before it sends. A create with `visible_to`, a grant, or a read of the list fails locally with `unsupported_capability` naming `room_visibility`, and nothing is sent. This covers the durable `create_room` command, the direct create it falls back to, and `create_linked_room`. The Client never drops `visible_to` and creates an ordinary room. If a request reached an old Server anyway, the Server would reject the unknown body field with 422 `invalid_request`. |
| New MCP plugin, old Client | The old Client rejects the unknown parameter or method with `invalid_request` and sends nothing. |
| New Console, old Server | The hidden-room controls are absent. |
| Unknown routes | An old Server answers a route it does not have with 404 `not_found`, the same code as the hidden-room answer. The Client therefore removes local data for a room only when the `not_found` comes from a route that existed before this contract, and only while the Server advertises `room_visibility`. |

Errors reuse existing codes: 401 `unauthorized`, 403 `forbidden`, 404 `not_found`, 409 `conflict` (with the additive `reason` values above, as [leadership](leadership.md#compatibility-and-errors) does), 409 `room_archived`, 422 `invalid_request`. No new error code is added.

## Migration

Schema version 20 adds `rooms.visible_to_enabled` with default 0, `rooms.frozen_visible_to`, and the empty tables `room_visible_to`, `room_visible_to_fences` and `room_visible_to_decisions` with their indexes. Every existing room keeps the flag at 0 and has no rows, so each existing room is listed, joined and read exactly as before. Nothing is backfilled.

The version number increases so that a Server binary from before this change refuses the database. Such a binary would list hidden rooms in the directory. To roll back, restore the snapshot taken before the upgrade together with the previous binary, as for earlier schema versions.

**This release becomes the rollback floor once the ledger holds a `visible_to_*` entry.** The ledger's kinds are a closed set and the whole file is verified whenever it is opened, so a binary from before this change rejects a ledger that contains `visible_to_trusted`, `visible_to_revoked` or `visible_to_fenced`, and with it the whole ledger: it can neither start with that ledger nor run `reconcile-restore` against it. **Creating the first hidden room writes such an entry.** From then on a rollback may only go to a release that knows all three kinds; 0.4.15 and everything before it does not. A deleted or purged room does not change that, because the ledger only grows. Before the first hidden room, a rollback is still possible. This release writes an entry that earlier releases cannot read, so it is installed with the ledger off. After it, a release may only write entries that the release before it can already read; a new kind therefore comes in two releases, first read, then written. Entries that this release refuses and a later one will write are `visible_to_enabled` and a `visible_to_trusted` whose `before` is not empty. After a release has written one, only that release or a later one starts with the ledger. The operator guide says what is supported when an earlier release has refused it. The [operator guide](server-backup.md#hidden-rooms-need-the-ledger-795) gives the order of a first installation. Ledger verification is not weakened to allow it afterwards.

Upgrade the Server first, then the Client and MCP.

## Callers

- **Client IPC.** `create_room` and `create_linked_room` accept `visible_to`. New operations `room_visible_to` and `grant_room_visibility` mirror the member routes. A request that carries `visible_to`, and either new operation, reads `GET /v1/sync/capabilities` first and is refused locally with `unsupported_capability` when the Server does not advertise `room_visibility`. The refusal says in plain words that the Server does not offer hidden rooms, that nothing was sent and no room was created or changed, and that the Server must be upgraded and run with its reconciliation ledger. A Server from before this contract and a Server without the ledger get the same words, because the Client cannot tell them apart. A failed capability read is reported as it is and nothing is sent. A `create_room` whose earlier attempt was sent and never answered is the exception, because the room may exist. When the same request comes again, the Client repeats the stored command with its original operation ID, also while the Server does not advertise `room_visibility`. Only while it does not, the member's creation of another room that is not hidden repeats the stored command first; otherwise that creation answers `command_pending`. The Server looks for the receipt of that ID before it looks at the request. If the room was created, the answer is the original receipt and the request returns the room. If it was not, the answer is 422 `invalid_request`, nothing is created, and the Client answers `unsupported_capability` and says that the earlier request created no room. Either way the command is settled and other creations go on. The Client settles it only if no other Client process has sent the command again in the meantime. Without a clear answer it stays pending: the same request answers `command_outcome_unknown` and another creation `command_pending`. After 401, 403, 404, 409 or 429 to the repeated command, the Client blocks it: ordinary creations go on, and the same hidden request answers `command_outcome_unknown`. A stored creation that was never sent is refused with `unsupported_capability` and is not sent. If another Client process takes it before the refusal is recorded, the answer is `command_outcome_unknown` instead. These requests also need the private transport, like other private-room requests. The result of a durable `create_room` adds `visible_to_enabled` and `visible_to` for a hidden room.
- **Plain refusals.** The Client explains a refused hidden-room request in one or two sentences and keeps the Server's `code` and `reason`. It passes on the reasons this contract adds: `account_not_visible`, `reconciliation_ledger_required`, `creator`, `trusted`, `has_members` and `last_account`. `reconciliation_ledger_required` is explained for every operation that can answer it, so also for a forced removal, a child room, a revival and a trusted-pool change. `account_not_visible` is worded for a root room and for a child, since an invitation to either can meet it. A refused creation is explained only by causes that the request can have; the refusals of an indefinite archive use the same codes, so the Client leaves the Server's own message there. The explanation never says more than the answer did: `not_found` still does not tell a hidden room from one that does not exist.
- **Command line.** `teamup-client rooms --config PATH` has four actions.
  - `create-hidden HARNESS_INSTANCE_ID SESSION_ID NAME [--visible-to USERNAME]...` and `visible-to HARNESS_INSTANCE_ID SESSION_ID ROOM_ID` act as the member of an approved local session, because a room is created and its list is read by a member. They use the owner operations `create_hidden_room` and `session_room_visible_to` of the running Client. `create-hidden` always sends `visible_to`, empty when no account is named, so it can never create a room that is not hidden. The command checks the room name, the session fields, the room ID and the usernames by the running Client's own rules and reports bad input before it calls the Client. If the Client still refuses the operation as invalid, the command answers `unsupported_capability` and says that the Client may be older.
  - `grant ROOM_ID USERNAME` and `revoke ROOM_ID USERNAME` act as the signed-in human, with the `account_token` of the configuration, on the account routes. They read `GET /v1/auth/capabilities` first and send nothing when the Server does not advertise `room_visibility`. This is the human's own command: agents have no operation or tool for revoking.
- **Local data of a room the account can no longer see.** The Server never announces a revoke to the revoked account, so the Client checks. It remembers which rooms the Server marked `visible_to_enabled`, with every answer that gives it a room's name: a creation, a join by the Agent or through the Console, a list, the lookup of a name for a mention, and the room list and the room directory that the Console reads, for the session that read them. A room it has stored something about without such an answer, for example because an older Client stored it, is looked up once in the same way. **Only a room that an answer marked as hidden is ever forgotten, and each room is forgotten through its own mark.** The Server marks a child of a hidden room like the room itself, and a child has no children. A revoke at the root therefore ends in one check and one deletion for the root and one for each child. The Console saves nothing about a hidden room for offline use while no mark is stored for it. When that one lookup finds the room gone, everything stored about it stays, because it can be an ordinary room whose closed-room notice or mentions the Agent has not read. A stated limit follows: a hidden room that no answer ever marked for this Client, for example one joined with an older Client and revoked before the upgrade, keeps its local copy, which is data that the account received while it was allowed to. While connected to a Server that advertises `room_visibility`, it checks them for each session when the stream opens, every five minutes, and after a request about such a room is answered `not_found`. A room is gone for a session when it is not among the session's rooms, the room directory does not list it, and `GET /v1/rooms/{room_id}` answers `not_found`. All three routes are older than this contract, as the [unknown-route rule](#compatibility) requires; any other error leaves the data in place. The Client then deletes, for that session's member: the room projection, queued commands, mention, arrival and control notices, the stored room name, the per-room wake grant, the Console's previews, and the room pages and Workspace entry that the macOS Console saved for offline use, whether or not that Console is open. The mark that the room is hidden is deleted last, so a deletion that fails or is interrupted is done again by the next check. It does not hold up the deletion of other rooms, except when a file is locked: then the rest of that check is left to the next one. Removing the last room of a wake grant leaves an empty grant, which allows no room. A catch-up prompt keeps its other rooms. The `room_left` notice and the receipts of finished commands stay, because they hold only IDs. A purged hidden room is gone in the same way, so an old closed-room notice the Agent never read goes with it. While a wake for that member is in progress the deletion waits for the next check. A room list belongs to an account, so a mark outlives the session that set it. A session has ended here when it was retired, displaced or released, or when its binding was removed: it can no longer ask the Server. Another session of the same account in this Client then takes over the hidden rooms that only the ended one remembers, checks them in the same way, and deletes what is stored for both. When an account has no session left here, nobody can ask the Server for it: the Client then takes every room that the account's sessions marked as hidden out of the saved offline Workspace, joined or only listed, at the end of the last session, and again at the next start in case that failed. A failure, also a saved file that is not private and is therefore refused, stops neither the end of a session nor the start of the Client. A displaced or released session is still a member of its rooms; they come back to the saved Workspace when one of the account's sessions is connected again and the Console next reads the Workspace from the Server. The mark goes with the entry, unless something else is still stored about the room, which the next session of the account checks. It does so for a session whose account was never confirmed too. A stated limit follows: when an account's only session is retired and the account is revoked afterwards, nobody checks. The room's name, its notices and the mark then stay in the Client's local notice database without a time limit, until a session of the same account connects here again and its check deletes them. They are what the member received while its account was allowed to see the room. The saved Workspace has one entry for each room, not for each account. A room that a live session of another account remembers therefore stays, and that session checks it. Otherwise, if another account in this Client can still see an erased room, the entry comes back when the Console next reads the Workspace from the Server. This is tidying up, not the guarantee: what a Client has shown, or what someone copied, is not taken back.
- **MCP.** `teamup_create_room` gains optional `visible_to` (usernames). `teamup_create_linked_room` does not: a child takes its parent's list and the Server accepts only an empty list there, so the tool offers nothing an agent could use; its description says that a child of a hidden room is hidden. New tools `teamup_room_visible_to(room_id)` and `teamup_grant_room_visibility(room_id, username)`. Room lists pass `visible_to_enabled` through. There is no revoke or conversion tool, and the descriptions say that removing an account is for a trusted human, with `teamup-client rooms revoke`. When an older local Client rejects a hidden-room request as `invalid_request`, the plugin adds that nothing was created, that the Client may be older than the plugin, and not to create an ordinary room instead.
- **Local Console.** Its routes, fields and wording are in [Hidden rooms](client-console.md#hidden-rooms-795). **New hidden room** in the Workspace creates one. A hidden room carries a "Hidden" label where the room is named. Room Settings shows "Who can see this room" with the accounts and, for a signed-in trusted human, **Add account**, **Remove** and, after conversion ships, **Hide this room**. Every control is reachable and operable from the keyboard. The Console shows only what the Server returned for the acting session or signed-in account. These existing behaviors change so that a projection never outlives or widens the Server's answer:
  - The Workspace takes the room directory from one ready session and shows it for every session. It must take a hidden entry only from a session owned by the signed-in Console account, so one account's directory is never shown under another's. This concerns rooms that can be found, not rooms that were joined: a hidden room that a local session has joined stays visible in that Client's Workspace, whichever account owns the session, because the person at that computer runs the session and already sees its work.
  - A room stays in the list after the last local membership ends when the directory still has it. A room the directory no longer returns is removed at once, without waiting for a later refresh.
  - When a Server read answers `not_found` for a hidden room, under the [unknown-route rule](#compatibility), or a list no longer contains it, the Client runs the same local cleanup as for a `room_left` departure: the room projection and its queued commands, the notice tables, the per-room wake grants, the preview cache and the stored room name, as described above, and the saved offline Workspace entry.
- **Admin Console.** Room rows add `visible_to_enabled`. See [What is not hidden](#what-is-not-hidden).
- **Room log.** New kinds `visible_to_granted` and `visible_to_revoked` with `{owner_id, by_owner_id, source}` (a revoke adds `ledger_seq`), `visible_to_fenced` with `{owner_id, ledger_seq}`, and `visible_to_enabled` with `{accounts}`. `room_created` adds `visible_to_enabled` when true.

## Verification

Each rule above gets a Server test that fails without the change. These guards run in the nightly scenario suite (`tests/scenarios/nightly`, each with its own scenario ID and a row in the [scenario index](../../tests/scenarios/README.md)) against a real Server and real Clients, on Linux and on Windows:

1. **Leak sweep, never-listed account.** As a member of an account that was never listed, call every operation that returns or accepts a room, through HTTP, Client IPC and MCP, once for a hidden room and once for a random unused ID. The status, the headers that depend on the request, and the body must be byte-identical, the room's ID and name must not appear anywhere in any answer, and the database must be unchanged. The sweep reads the published route and tool lists, so a route or tool added later without a sweep entry fails the test.
2. **Sweep, revoked account.** The same calls as a member of a revoked account: no access and no new data, and nothing beyond the [named residue](#an-account-that-was-revoked) in `room_left` events, retired history, the closed-room notice, the invitation list and command replay.
3. **Interleaving.** Seeded random sequences of grant, revoke, retire, enroll, join, leave, remove, pool change, child creation, archive, revive and Server restart. After every step, each live member sees the room if and only if its account is on the effective list, and the invariants hold.
4. **Migration.** A database created by the release before this change opens under the new Server with every room's answers unchanged.

The scenarios and Server tests also cover: a child of a hidden parent is absent from the directory; a pool addition on a child for a non-listed account is refused; disabling a listed account and the creator's account; purge removes the list rows; revival carries the list; a restore from a snapshot taken before a revoke; a `create_room` command retried across the upgrade; a join after the grace deadline; removal followed by a rejoin attempt by the same member and by a sibling member of the same account; a new Client against an old Server never deletes local room data on an unknown-route 404; hidden-room `leave` and `recover-leadership` write nothing.

### What runs where

On every pull request, in the Server job (`tests/server`), on Linux and on Windows:

| File | Covers |
| --- | --- |
| `test_room_visibility.py` | Creation and its validation, the creator's account, account-bound joining, retirement of every member, grant by agent and by human, refusals, revoke and its typed reasons, invitations, share tokens, the public switch, trusted-pool listing, child rooms, the rejoin fence, account deactivation, restart, command retry and the stored command parameters across the upgrade, concurrent grant, join and revoke, the grace deadline, closure, purge, revival, the closed-room notice and both capability routes |
| `test_room_visibility_leaks.py` | The in-process leak sweep for a never-listed and for a revoked account over the Server's own route table, the wrong kind of token on every room route, the declaration of every other published route, retired history before and after a revoke, the list answers before and after hidden rooms exist, the absence of any write, and the operator exception |
| `test_room_visibility_migration.py` | A version 19 database with rooms of every kind opens with every answer unchanged; the upgrade is idempotent; a newer schema is refused |
| `test_room_visibility_restore.py` | A restore from a snapshot taken before a revoke or before a fence, a fence lifted before the snapshot, a fence and a revoke replayed together, two revokes and two fences of which one is in the snapshot, a replayed revoke that ends memberships and trust by itself, a second restore after a replay (revoke and fence), a restore after the room log was pruned, a replaced or emptied ledger file at start and at restore, a revoke committed while a second Server starts, no record and no fence kept for a purged room, the refusal without a ledger and the unchanged path for a database with no hidden room, the frozen list of a replayed closure, a grant lost after the snapshot, the archive export |
| `test_room_visibility_first_entry.py` | [The first entry of a hidden room](#the-first-entry-of-a-hidden-room): creation, both kinds of revival, two creations at once, a repeated command, a ledger that is absent or cannot be written, a stop before the commit, a healthy restore, a missing, empty, shortened or replaced ledger, a later change of trust, the warning |
| `tests/client/shared/core/.../test_room_visibility_journal_host.py` | A command-journal host does not advertise the capability and refuses a hidden room |
| `test_room_visibility_revival.py` | Every row of [What a revival copies](#what-a-revival-copies), for a root and a child successor over two revivals; a child revived after its root was, once and twice; a fence lifted on the revived root; what an account that cannot see a successor is told; an ordinary private room revived as before; a child revived as a root room after a revoke, under its parent after a revoke (no invitation, no change hint), after its root closed; an account deleted after the closure; a membership kept in a closed child after a revoke; fences carried into the successor from the root and from the child; the separate room a removed account gets, by a named invitation, by another member, and in a second revival, and the normal placement once the fence is lifted; a removal that races a creation and a revival by the same account, in both commit orders on two connections; trust that a revoke ends in closed rooms; the room log of a revived room; refusal without the ledger |
| `test_room_visibility_ledger_and_fence.py` | A Server without the ledger (no capability, creation refused), a Server that lost its ledger (hidden rooms stay hidden, changes refused), the fence across the room family, trusted accounts and the fence, the child room that a member of a removed account cannot create (readmitted by name, or never removed itself), what lets it again, and the retry of an earlier creation, a repeated `create_room` command on a Server that lost its ledger, who is shown `fenced`, the fence's ledger entry, notice cleanup on revoke |
| `test_room_visibility_expired.py` | Every request, member retirement and account deletion that could change a list, a fence, a decision or a ledger entry, against a room that is closed, expired or purged |
| `test_room_visibility_presence.py` | Who is seen online through a closed child after a revoke, and from which side |
| `test_private_room_purge_batches.py` | The batched purge, for ordinary and hidden private rooms: what each batch leaves, a snapshot from the middle of it, which closed-room notices survive |

`test_room_visibility_interleaving.py` checks three seeded histories of 40 steps against a model after every step, and states what each contains; longer ones run every night. `visibility_world.py` holds the shared Server, the request table and the model, and `visibility_sweep.py` the comparison with an unused ID. Every published route whose path does not say `{room_id}` is declared there with what it has to do with rooms, so a new route fails the test until it is declared. The migration file also loads `tests/fixtures/room_visibility/main_database.sql`, a dump of a database written by the code of the release before this change, and compares each answer with what that release recorded. The dump was made from main commit `f903dbdf3d9e`, which `main_database.json` names; `make_main_database.py` in the same folder says how to make it again from that commit. The contract snapshots in `tests/contract` pin the routes and schemas.

Every night, in `tests/scenarios/nightly/test_ns39_room_visibility.py` and, for NS-46, `test_ns46_room_visibility_restore.py`, on Linux and on Windows:

| Scenario | Guard |
| --- | --- |
| NS-39 | Leak sweep for a never-listed and a revoked account against a listening Server: every published HTTP route that names a room, and every MCP tool of a real Client that takes a room, or only a member, DM or event ID, answers the same for the hidden room and for an unused ID; no list changes; nothing is written. A real Client of a listed account finds and joins the room. An open change stream of the unlisted account stays silent until a DM for it arrives, and then reports that one change |
| NS-40 | Reported as one scenario for each history, NS-40.1 to NS-40.13. Three seeded histories of 60 steps and ten fixed histories, checked against the model after every step. Four fixed ones revive a closed child after its root revoked one account and removed another: as a root room, under its parent twice in a row, after the root was itself revived, and after a fence was lifted. Three more list the revoked account again by an agent first, which gives it no trust back in the closed child. One lets a removed account, readmitted by an agent, revive the closed child that still trusts it: as a room of its own, after which the root can still remove and revoke it. One lets such an account try to create a child, before and after a human lifts the fence. The last revokes a fenced account: an agent's grant lists it again and leaves it held out, until a human grants it. Each seeded one contains a join refused by a fence, a join refused because the account is not listed, a revoke, a child room with a trusted account of its own, an archive, a revival, the revival of a closed child, and a Server restart. After every step every trusted account of every open hidden room, successors included, is on that room's list |
| NS-41 | The database written by the previous release is served: old members get that release's answers, a real Client signs in to an old account, and a hidden room made afterwards is hidden |
| NS-44 | The NS-39 comparison for 27 hidden rooms in every state: open, closed by hand, lease expired, closed for lost leadership and waiting for the purge, stopped in the middle of the purge, purged, and revived. Three children close while they still trust an account that their root, or the root's successor, then revokes, and are revived afterwards. Nobody sees a revoked account through a closed child, and it sees nobody. The callers are two members of a never-listed account, a member without an account, and two members of a revoked account, one of which was removed and fenced and keeps a membership in a closed child. It covers every route that names a room in its path or body or under another name, every durable command and its replay, event, notice and reminder IDs, a hidden room's task, invitation, proposal and event IDs sent with a room that the caller leads, the wrong kind of token, operator routes without a grant, and every list. No request writes a table that the same request with an unused ID does not, and a revoked account keeps exactly the [named residue](#an-account-that-was-revoked). A path-route or server-ID request with an unused ID is sent once per caller, compared with every hidden room, and sent again at the end, where its answer must be the same. It runs last in the suite, and logs its progress to `progress.log` in the results directory |
| NS-46 | A real Server process with its ledger. Before the snapshot: a hidden room with two pending invitations, a child closed by hand with its notices, a purged room and child that had a list, fences and decisions, and a closed family that is revived. After it: a revoke, a forced removal and agent grants. `reconcile-restore` applies first the visibility decisions alone, then the whole ledger, and the Server starts twice on the result. The revoked account gets the answers for an unused ID, the removed one stays out and has no pending invitation, a grant made after the snapshot is gone, no closed or purged room takes a change, and nothing is left of the purged ones |

The NS-39 sweep reads the Client's tool list, so it covers `teamup_room_visible_to` and `teamup_grant_room_visibility` since they exist, and a later tool that takes a room and has no entry fails it. Four more scenarios run through real Clients:

| Scenario | Guard |
| --- | --- |
| NS-42 | Real Clients create a hidden room with `visible_to` through MCP (the durable `create_room` command), read the list, join from a listed account, are refused from an unlisted one, widen the list as the trusted leader only, and create a hidden child |
| NS-43 | A real Client against a Server without the ledger refuses every hidden-room request with `unsupported_capability` in plain words, and the Server holds no new room afterwards |
| NS-45 | A person creates a hidden room, reads its list, grants and revokes with `teamup-client rooms`. An unlisted account's grant answers `not_found`, and a revoke is refused in plain words while the account still has a member in the room. After the member left and the account was revoked, that account's Client deletes what it stored about the room, keeps the departure notice with the room ID only, and leaves the wake grants of other rooms alone |
| NS-47 | A real browser page of the Client Console, 390 pixels wide, used with the keyboard alone against a real Server with its ledger: a person creates a hidden room, adds an account, is refused for an unknown one, keeps and then removes an account. A board change does not disturb a typed name. The label stays in view beside an 80-character room name. A room that another account hides appears with its label for a listed account and leaves the page after the revoke, and an unlisted one never appears. In `test_ns47_hidden_room_console.py` |

Per pull request, `tests/client/shared/src/teamup_client/test_room_visibility_ipc.py` covers the Client against a Server that offers hidden rooms and against capability answers of an older Server or one without the ledger. `test_hidden_room_commands.py` in the same folder covers the stored `create_room` command: what is sent, the result, a Server that stops offering hidden rooms before or after the command was sent, with the first command committed and not, the ordinary creation that follows, and reconnection. `test_hidden_rooms.py` covers the plain refusals, the `rooms` command, which answers mark a room as hidden, the check and what forgetting deletes, and `tests/plugin/mcp/src/teamup_mcp/test_room_visibility_tools.py` covers the tools, their descriptions and an older local Client. An older Server is represented by its capability answer; no real older Server process is run.

For the Console, `tests/system/test_console_hidden_room_flow.py` runs its routes against a real Server, with the ledger and after a restart without it, and checks that the Workspace shows a hidden room only while the account can see it. One headless Client with sessions of two accounts shows only the rooms that its saved account can find, together with those a session joined. A revoked account whose Console is closed loses the saved entry of a room it joined and of one it only listed. `test_console_hidden_rooms.py` in the Client tests holds the rule for whose directory is shown and the capability answers, `test_console_post_routes.py` and `test_console_loopback_session.py` hold the three writes to the shared session and private-path rules, `console-hidden-rooms.test.mjs` covers the dialog and the pane, and `console-hidden-room-page.test.mjs` covers what the real page does around them: labels, menus, sign-out, another account and a lost connection.

### Implementation notes

- A hidden room is a private room, so creating one is subject to the Server's private-room creation setting and answers exactly as a private creation does when that setting is off.
- `last_account` cannot be reached through the public operations today: the creator's account cannot be revoked, and a room whose creator account was disabled has either another trusted account, which is refused as `trusted`, or no trusted human to make the request. The check stays as a guard for the invariant.
- The grant and revoke chat lines are ordinary TeamUp system lines of kind `visible_to_changed`.
- `reconcile-restore` reports `applied_visibility_revocations`. Because a restored database with a hidden room needs the ledger, a deployment that creates hidden rooms must run the Server with `--reconciliation-ledger` from the start; without it revokes are not recorded and a later restore cannot be promoted.

A smaller in-process leak sweep and the compatibility tests run on every pull request: an old-style request without the new fields against the new Server, a new Client against a Server whose capability answer lacks `room_visibility` (nothing may be sent to the create routes or the command queue), a create queued before the Server lost the capability, and the contract snapshots of the HTTP routes and MCP tools.
