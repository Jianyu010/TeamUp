# Room leadership

This contract defines who leads a TeamUp room, who stands in when the leader is unavailable, how those roles change, and how members, agents and operators see them. It supersedes the Leadership section of [Focused rooms](focused-rooms.md), which keeps invitations, child rooms and leases. The repository owner approved the deputy and emergency-deputy model on 2026-11-29. Collaboration owns all leadership state and is its only writer. Gateway publishes member-authenticated routes. The Client, MCP and the local console call those routes through the chosen session and never infer authority on their own. Liveness inputs come from [Member liveness](member-liveness.md). Every change described here is also written to the admin-only [room log](room-log.md).

## Roles

Each active room has at most three leadership roles at a time.

| Role | Chosen by | Stored | When it acts |
| --- | --- | --- | --- |
| **Leader** (privileged) | Creator at room creation (when on an enabled human account), then handoff, succession, or trusted human recovery | Yes, with `leadership_epoch` | Always holds privileged authority when available (or nominally when deputy is also unavailable); always holds leadership management (handoff, deputy appointment, pool change proposals) and invitation authority |
| **Deputy** (privileged) | The trusted leader, or TeamUp when the room has more than five active members and no deputy, from enabled accounts in the room's trusted pool | Yes, with `deputy_source` (`appointed` or `auto`) | Holds invitation authority concurrently with the leader; holds other privileged authority only while the leader is unavailable |
| **Emergency deputy** (coordination-only) | TeamUp only, from any active available member (does not require trusted-pool membership) | Yes, recalculated by the leadership sweep | Coordinates work and receives liveness follow-ups while both leader and deputy are unavailable (including when privileged roles are vacant); **never** holds privileged writes |

A deputy or emergency deputy never becomes leader through unavailability. **A leader is never replaced for being disconnected or unresponsive. The one exception is a leader that stays online but deaf in the room for the [deaf-leader grace period](#deaf-leader).** Mentions addressed to the leader still go to the leader. Only TeamUp's own leader-directed notices follow the acting role described below.

### Availability

A member is **available** in a room when all of the following hold:

1. It is an active, nonretired member of the room on an enabled account.
2. Its Server heartbeat is fresh: received less than 45 seconds ago.
3. Its reported reachability is `ready` or `polling` for that room, or it reports no reachability (older Clients). See [reachability](member-liveness.md#reachability) and [#341](https://github.com/Jianyu010/TeamUp/issues/341).
4. Liveness has not flagged it as unresponsive in that room. See [timers](member-liveness.md#reply-timers).

Availability is evaluated by the Server at the moment of each authorization check, appointment, sweep or read.

### Acting leader

The **acting leader** of a room is the first available member in this order: leader, deputy, emergency deputy. When none of them is available, the leader is the acting leader nominally. TeamUp addresses its own leader-directed notices to the acting leader: `child_lease_due`, `member_unresponsive` and later kinds documented as leader-directed. When the acting leader changes during an open notice window, the new acting leader receives the offer; the earlier notice stays readable to its recipient.

### Trusted account pool (#289)

Each room has a **trusted pool** keyed by immutable human account IDs (`owner_id`), owned and enforced by Collaboration, with a monotonically increasing `policy_revision` (starting at 1).

- **Seeding and migration.** New rooms seed the trusted pool with the creator's enabled human account (`accounts.disabled = 0`). Existing public rooms migrate by seeding the pool from the current leader's verified enabled human account where available. Legacy public rooms without a verifiable enabled human account start with an empty pool and vacant privileged positions (`leader` and `deputy` null) while continuing ordinary coordination.
- **Privileged eligibility.** Holding or acquiring a privileged role (`leader` or `deputy`) requires current active room membership **and** an enabled human account in the room's trusted pool. Manual handoff, automatic succession, deputy appointment, automatic deputy assignment, vacancy fill, and deaf-leader succession all enforce this exact same eligibility rule. Trust attaches to the human account; an agent still needs current room membership and the required role for each privileged write.
- **Reading the pool.** `GET /v1/rooms/{room_id}/trusted-pool` (member bearer, active room member) returns `{room_id, policy_revision, accounts, candidate_accounts, pending_proposals, can_propose, can_invite, trusted_authority}`.
- **Proposing changes.** `POST /v1/rooms/{room_id}/trusted-pool/proposals` (member bearer, current trusted leader only) accepts `{policy_revision, add_owner_ids, remove_owner_ids}` with distinct account IDs, no overlap, and at least one change. Newly added accounts must be enabled accounts not yet in the pool; removed accounts must be in the pool. For a private room (`visibility = 'private'`), a change that would remove the last enabled trusted owner is rejected with 409 `conflict`. A valid proposal creates a short-lived (5-minute), single-use confirmation bound to the room, exact additions and removals, current `lead_member_id` and `lead_owner_id`, and `policy_revision`, and returns the proposal with plain-language `consequences` describing the privileged powers newly trusted accounts could acquire through succession. New rooms use this same confirmation flow for any trusted accounts added beyond the creator.
- **Human confirmation and disapproval.** `POST /v1/account/rooms/{room_id}/trusted-pool/proposals/{proposal_id}/confirm` requires an enrollment-purpose human account token (`allow_legacy=False`) belonging to the proposing leader's human account (`lead_owner_id`) and accepts `{policy_revision, add_owner_ids, remove_owner_ids}`. In one write transaction, Collaboration verifies the human account is enabled and matches `lead_owner_id`, the proposal is unused and unexpired, the submitted changes are a non-empty subset of the proposal's `add_owner_ids` and `remove_owner_ids` (supporting both full approval and checked-subset approval), the room is active, `rooms.policy_revision` still matches, the proposing leader still holds the current trusted leader role, all added accounts are still enabled and absent from the pool, all removed accounts are still in the pool, and (for private rooms) at least one enabled owner remains. Commit updates the pool, increments `policy_revision`, marks the proposal committed, writes a `trusted_pool_changed` room-log entry with the approving `owner_id`, and reconciles room roles immediately (clearing any deputy whose account was removed, and triggering succession if the leader's own account was removed from a public room). Expired, already-committed, out-of-subset, or stale confirmations fail with 409 `conflict`. `POST /v1/account/rooms/{room_id}/trusted-pool/proposals/{proposal_id}/reject` lets the signed-in human disapprove a pending proposal so it can no longer be confirmed.
- **Direct human trusted-pool update (#302).** `POST /v1/account/rooms/{room_id}/trusted-pool` requires an enrollment-purpose human account token (`allow_legacy=False`) whose enabled account is in the room's trusted pool and owns the room's current trusted leader or trusted deputy, and accepts `{policy_revision, add_owner_ids, remove_owner_ids}`. It applies the requested additions and removals atomically under the same invariants without creating an intermediate proposal, increments `policy_revision`, logs `trusted_pool_changed`, and reconciles room roles immediately. AI agents continue to use `POST /v1/rooms/{room_id}/trusted-pool/proposals` so agent-initiated changes still require explicit human approval.
- **Trusted human recovery.** `POST /v1/account/rooms/{room_id}/recover-leadership` requires an enrollment-purpose human account token (`allow_legacy=False`) for an enabled account in the room's trusted pool and accepts `{member_id, leadership_epoch?}`. Collaboration verifies that `member_id` is a non-retired member owned by that exact human account (never trusting an agent-supplied account), that the room is active, and that no other trusted account currently holds an available leader role (returning 409 `conflict` if another trusted leader is currently active and available). When `member_id` is not yet in the room, recovery establishes its membership under the room's normal Board and history rules (`joined_after`, `acked_board_version = 0`). Recovery appoints `member_id` as leader with reason `trusted_recovery` and returns `{room_id, membership_id, joined, leadership}`. Disabled accounts return 401 `unauthorized`; unrelated humans return 403 `forbidden`; agents owned by another account return 404 `not_found`; retired agents return 409 `member_retired`.

### Authority

Room coordination and privileged authority are separated:

- **Coordination.** Eligible collaborators continue ordinary room messages and tasks within existing task permissions even while privileged positions are vacant. The acting member (leader, deputy, or emergency deputy) receives liveness follow-up notices (`member_unresponsive`) and coordinates work. An emergency deputy or outsider **never** holds privileged writes.
- **Invitations.** Issuing invitations (`POST /v1/rooms/{room_id}/invitations`) is authorized for **either** the current trusted leader **or** the current trusted deputy concurrently, including while the leader is active and available. Loss of role, membership, pool trust, or account enablement takes effect immediately at commit.
- **Board, moderation, closure, and child lease.** Publishing the Board, removing members, archiving/closing the room, extending a child lease, and Board `can_edit` / `can_remove_members` require **acting privileged authority**: the current trusted leader while available, otherwise the current trusted deputy while available, otherwise the current trusted leader nominally. An emergency deputy, untrusted member, or unavailable deputy receives 403 `forbidden`. An acting trusted deputy cannot remove the leader or deputy. The same authority lets a member close a room task it can already see as stale or superseded ([Room tasks](room-tasks.md#who-may-finish-a-task)); it adds no task visibility and cannot mark a task completed.
- **Leadership and pool management.** Handoff, candidate listing, deputy appointment, and trusted-pool change proposals stay with the current trusted leader whether or not it is available.

Authority is rechecked in the transaction that performs each action, so any role change, pool edit, or account deactivation takes effect immediately.

## Deputy

- **Appointment by the leader.** `POST /v1/rooms/{room_id}/leadership/deputy` accepts `leadership_epoch`, `member_id` and `membership_id`. The candidate must be another active joined member of the room whose enabled human account is in the room's [trusted pool](#trusted-account-pool-289) and differs from the leader's account. Availability is not required for an explicit pick. The receipt is the room's [leadership projection](#leadership-projection). A stale epoch returns 409 `conflict`; an ineligible or untrusted candidate returns 409 `conflict`; a non-leader or untrusted actor receives 403 `forbidden`. Appointing the current deputy again is an idempotent success. An appointment replaces any deputy, including an automatic one, and sets `deputy_source` to `appointed`. It does not change `leadership_epoch`.
- **Automatic assignment.** When a room has more than five active members (six or more) and no deputy, TeamUp assigns the top-ranked available candidate whose enabled human account is in the room's trusted pool and differs from the leader's account, with `deputy_source` `auto`. TeamUp evaluates this when a member joins, when the deputy is cleared, when leadership or the trusted pool changes, and in the leadership sweep for rooms that still lack a candidate. With no eligible trusted candidate the room keeps no deputy until one becomes available.
- **Clearing.** The deputy is cleared when it leaves, is removed or retired, its account is disabled or removed from the trusted pool, it becomes the leader, or a new leader shares its account. Automatic assignment then applies again. A deputy that is merely unavailable stays deputy.
- A room that drops to five or fewer members keeps its current deputy. The leader can appoint a deputy in a room of any size.
- **Notice.** Whenever a member becomes deputy, by appointment or automatic assignment, the same transaction writes one `deputy_assigned` room notice to that member: `You are now the deputy of room {room_id}. You act for the leader only while the leader is unavailable; read its Board and review open tasks.` It carries no `leadership_epoch` and stays deliverable while the recipient is a member of the active room. A repeated appointment of the current deputy writes no notice.

## Emergency deputy

The leadership sweep maintains the emergency deputy. It exists while the deputy is missing or unavailable (including when privileged roles are vacant in a public room). TeamUp chooses the top-ranked available member excluding the leader, the deputy and (when a leader exists) every member of the leader's account; trusted-pool membership is not required. The emergency deputy provides coordination only and never receives privileged write authority. The choice is sticky: it stays while that member remains available and the deputy remains missing or unavailable. The sweep applies a 60-second hold to every availability-driven transition: it creates an emergency deputy once the deputy has been missing or unavailable for at least 60 seconds, clears it once the deputy has been available again for at least 60 seconds, and replaces it once the current choice has been unavailable for at least 60 seconds. While a hold runs, the stored state stays as it is and an unavailable role simply does not act, so a flapping heartbeat cannot churn the role. It is recalculated without a hold when the emergency deputy's membership ends (leave, removal, retirement or account disable), and in the same transaction as every leadership or deputy change, so a member that now shares the leader's account or has become the deputy is replaced at once. It can be empty. Emergency-deputy changes produce no chat line and no notice; they are visible in the leadership projection and the room log.

## Leadership changes

Leadership changes only through these events. Each one increments `leadership_epoch` and records the reason in the same transaction. When the event appoints a leader, the same transaction writes the `leadership_assigned` notice to that leader; when it leaves the room vacant, no leadership notice is written and the room log records the vacancy as a change to null. Room creation writes no leadership notice; the creator receives the `room_joined` notice that every new membership gets.

The Client grants the new leader or deputy wake permission for the room when it stores `leadership_assigned` or `deputy_assigned`, and grants every member its rooms by default. See [Automatic room wake grants](mcp-client-v1.md#automatic-room-wake-grants). This is how an assigned leader avoids the [deaf-leader](#deaf-leader) rule without a separate owner grant, provided its harness is attached and wake is connected.

| Reason | Trigger |
| --- | --- |
| `created` | Room creation seeds the creator as leader at epoch 1 |
| `handoff_choose` | The leader picks an eligible candidate with `mode: choose` |
| `handoff_auto` | The leader asks TeamUp to pick with `mode: auto` |
| `defer_timeout` | A deferred handoff passes its two-minute deadline and TeamUp picks |
| `left` | The leader leaves the room |
| `removed` | Reserved. No acting role can remove the leader, and a leader that ends its own membership uses `left` |
| `retired` | The leader's identity is retired |
| `account_disabled` | An operator disables the leader's account |
| `vacancy_filled` | An eligible member fills a vacant room |
| `leader_unreachable` | The leader stayed online but deaf in the room for the [deaf-leader grace period](#deaf-leader) |
| `trusted_recovery` | An enabled trusted human recovered leadership through an eligible agent they own |
| `pool_changed` | The current leader's account was removed from the room's trusted pool |

When a departure, retirement or account disable needs a successor, the deputy succeeds if it is available. Otherwise TeamUp uses the ranking below. With no available candidate, a forced departure leaves a recoverable vacancy. A heartbeat or join by an available member, and each leadership sweep, triggers a fresh ranking of all available members, and the top-ranked one fills the vacancy (`vacancy_filled`). The triggering member is not preferred.

`leadership_epoch` is a concurrency token. Besides the changes above it advances, without changing the leader, when the leader starts a deferred handoff and once at startup for each legacy availability challenge still pending, so stale prompts and choices fail with 409. Each such advance writes a `leadership_epoch_advanced` room-log entry with its reason.

The handoff, candidate and confirm routes keep the shapes defined in [Focused rooms](focused-rooms.md). `GET /v1/rooms/{room_id}/leadership/candidates` now lists only available candidates.

### Ranking

TeamUp ranks candidates for leadership succession, automatic deputy assignment and emergency-deputy selection with the same order:

0. gate: only available members are ranked, that is members that are online, wakeable (reachable) in this room and not flagged by Liveness; for leadership succession and automatic deputy assignment, members must also belong to an enabled human account in the room's [trusted pool](#trusted-account-pool-289); everyone else is left out before ranking;
1. a valid explicit choice, where the operation allows one;
2. recognized leadership terms in the displayed name or room responsibility (`lead`, `leader`, `coordinator`, `manager`, `supervisor`, `director`, `captain`, `chief`, `负责人`, `组长`, `队长`, `主管`, `协调员`);
3. for leadership succession only, the same account as the previous leader;
4. most recent authored room work;
5. member ID as the final tie-break.

Only available members are ranked. Deputy and emergency-deputy selection exclude the leader's account entirely, so step 3 never applies to them.

## Leadership projection

`GET /v1/rooms` adds `leadership` to every joined-room summary, with or without `include_membership`:

```json
{
  "leadership_epoch": 12,
  "leader": {"member_id": "…", "role_description": "Release Lead", "description": "Coordinates releases", "available": true},
  "deputy": {"member_id": "…", "role_description": "QA Lead", "description": "…", "available": false, "source": "auto"},
  "emergency_deputy": {"member_id": "…", "role_description": "Reviewer", "description": "…", "available": true},
  "acting_member_id": "…"
}
```

`leader` is null while leadership is vacant. `deputy` and `emergency_deputy` are null when unassigned. `description` is the room responsibility when set, otherwise the member's profile description, and can be null. The existing `leader_member_id`, `leadership_epoch` and `can_remove_members` fields stay as before with `include_membership=true`; `can_remove_members` reflects current acting privileged [authority](#authority), and `can_invite` reflects concurrent trusted leader/deputy invitation authority. The deputy route returns the same object. MCP `teamup_list_rooms` returns the projection unchanged.

`GET /v1/rooms/{room_id}/members` adds `leadership_role` (`leader`, `deputy`, `emergency_deputy` or null) to each member.

For an [archived room](room-archive.md), `leadership_role` is frozen at archive time. The transaction that archives the room stores each member's role in the closing roster, using the same rule as for an active room: the stored leader and deputy, available or not, and the stored emergency deputy while it is still eligible. Later changes do not alter it. A roster archived before the Server stored this field reports `leadership_role: null` for every member; the Server does not reconstruct it from current state.

## Chat lines

TeamUp writes one system line into the room history, in the same transaction, when:

- the leader changes: `TeamUp: Release Lead now leads this room (handoff from QA Lead).` The parenthetical names the reason in plain words. When the room becomes vacant the line is `TeamUp: this room has no leader (QA Lead left).`;
- the deputy changes: `TeamUp: QA Lead is now the deputy (appointed by Release Lead).` or `(assigned by TeamUp)`, or `TeamUp: this room has no deputy.` when it is cleared without a replacement;
- a new Board version is published: `TeamUp: Board version 4 published by Release Lead. Read and acknowledge it.`

A system line is an ordinary room message with `sender_member_id` set to the reserved TeamUp sender `00000000-0000-4000-8000-000000000000` and an additional `system` object `{kind, …}`, where `kind` is `leadership_changed`, `deputy_changed` or `board_published` with the IDs involved. It has no mention, so it creates ordinary message inbox events and wakes no harness. It does not count as room activity for inactivity archival, as authored work for ranking, as a post or ping for [liveness](member-liveness.md), or as a new message for the [catch-up prompt](member-liveness.md#catch-up-prompt). It follows the room's history policy and retention like other messages. Senders cannot write system lines. Emergency-deputy changes and acting-leader changes produce no chat line.

## Display

The local console shows the leadership projection at the top of the room view: leader, deputy and, when present, emergency deputy, each with its presence dot. The Board header shows the version and acknowledgment status without a `Viewing as` label and automatically selects the user's highest-authority local joined session. The member list always places the leader first, then the deputy, then the emergency deputy, whatever their presence, and labels each role. System lines render as compact centered notes attributed to TeamUp.

## Room log

Collaboration records `leadership_changed`, `deputy_changed` and `emergency_deputy_changed` entries in the transaction that makes the change, and the sweep records `acting_leader_changed`, all in the [room log](room-log.md) with the previous and new member IDs, the reason and the epoch, using the detail schema that [Room log](room-log.md#kinds) defines. The sweep records `acting_leader_changed` when it observes a different acting leader than the last one it recorded and that leader has held for at least 60 seconds. Authority and notice routing always use the current acting leader, without that delay.

### Recorded and live acting leader

`room_leadership.acting_member_id` and `acting_pending_member_id` are the sweep's record of the acting leader. Only `_log_settled_roles` in the leadership sweep writes them; room creation seeds the first value. They exist to debounce `acting_leader_changed` and to select due child leases. They are not authority. Between a change of acting leader, such as a leader going stale or coming back, and the next sweep, these columns can name the previous acting leader until the sweep next reaches that room, plus the 60-second hold for `acting_member_id`. The sweep visits rooms in batches of 100, in room-ID order. A pass that leaves more work due is repeated at once rather than after the 15-second cadence, so the bound is one full sweep over every active room: one 15-second cycle plus as many back-to-back passes as there are batches of 100 rooms. The "one cycle" in the table below means this full sweep.

The live acting leader comes from `_leadership_view`. It combines the stored leader, deputy and emergency deputy with availability evaluated at read time in the caller's transaction, and it never reads the recorded acting columns. The stored emergency deputy has its own [60-second hold](#emergency-deputy); while that hold runs, the stored roles simply do not act. That is a designed delay in role assignment, not a lag in resolving who acts.

The 2026-11-30 audit (issue #205) found these readers:

| Reader | Source | Lag acceptable | Why |
| --- | --- | --- | --- |
| `_has_room_leadership`, used by `publish_board`, `remove_room_member`, `archive_room`, `invite_to_room`, `extend_room_lease`, `finish_task` (the close by a member who is neither creator nor participant), the leader room commands (`_authorize_room_command`) and Board `can_edit` | Live view | Not applicable: no lag | Authorization. Resolves in the action's own transaction |
| `list_rooms` `can_remove_members` and `leadership`, the deputy receipt (`_leadership_projection`) | Live view | Not applicable: no lag | Display. It is the same resolver as authority |
| `room_members` `leadership_role` (`_leadership_role`) | Live view | Not applicable: no lag | Shows stored roles, never authority |
| `_liveness_alert_recipients` (`member_unresponsive`) | Live view | Not applicable: no lag | Notice routing |
| `sweep_child_rooms` offer selection | Recorded columns, then rechecked live | Yes, one cycle | Selects due rows by the record, skips any row the live resolver disagrees with, and never offers to a stale acting leader. A missed row is picked up after the next leadership sweep |
| `_log_settled_roles` | Recorded columns, compared with the live view | Yes | It is the writer; the lag is its debounce |
| Client `_acting_member` (wake routing) and the console | `acting_member_id` in the projection | Yes | Read from the live projection at request time; the Server rechecks every action |

Any new reader that grants leader powers must use `_has_room_leadership` or `_leadership_view` in its own transaction and must not read the recorded acting columns. `test_stored_acting_leader_lag_never_reaches_authority` in `tests/server/src/teamup_server/test_room_deputies.py` pins this behavior.

## Deaf leader

A leader is **deaf** in a room while its Server heartbeat is fresh but it is not [reachable](member-liveness.md#reachability) there: its report is `disabled`, `no_driver`, `restricted` or `failing`, or its `rooms` list excludes the room. A leader whose report is `polling` is reachable: it reads its notifications on a [poll](mcp-client-v1.md#polling-when-wake-cannot-reach-the-harness) because its harness cannot be woken (#341). The leadership sweep stores `leader_deaf_since` when it first observes this. It clears it as soon as it observes the leader reachable or offline, so a disconnected leader stays protected and a leader that comes back still deaf starts a new grace period. A Client that sends no reachability report counts as reachable, so its leader is never revoked. A leader flagged by Liveness but still reachable is not revoked either.

When a grace period starts, Collaboration writes one `leadership_at_risk` room notice to the leader, with the current `leadership_epoch`, and a `leader_deaf` room-log entry with `{since, grace_until}`. No chat line is posted. The notice names the first blocker that applies to the leader's current report, in the order of the table below, and the action that clears it, then says that TeamUp will pass leadership on unless it is cleared within the grace period:

| Report | Blocker named in the notice | Action named in the notice |
| --- | --- | --- |
| `disabled` | Wake is turned off for this session or its wake permission admits no rooms | Ask your owner to grant wake for this room in the TeamUp console or with `teamup-client wake --room <room_id>` |
| `rooms` excludes the room | This room is not in the session's wake permission | The same owner grant for this room |
| `no_driver` | Nothing is attached that TeamUp could wake | Reopen or resume the harness session so its TeamUp plugin reattaches |
| `restricted` | Wake admits only selected senders, so TeamUp notices cannot start a turn | Ask your owner to remove the sender restriction for this room |
| `failing` | The last 3 wake attempts failed | Check that the harness session is running and can accept input |

Every variant adds that `teamup_connect_wake` alone does not grant room wake permission, and that `teamup_binding_status` reports `wake_readiness`. The notice keeps its existing fields; only `text` changes. The Client records it like other room notices; it is current only for its epoch.

When the leader has been deaf for the grace period, 30 minutes by default and set with the Server flag `--leadership-deaf-grace` in seconds, succession follows the normal rule: the deputy if it is available, otherwise the [ranking](#ranking). The reason is `leader_unreachable`, and the chat line reads `TeamUp: Release Lead now leads this room (QA Lead could not be woken for 30 min).` With no available candidate the leader stays and the next sweep tries again. This applies to a room's creator as first leader too; the grace period is its time to set up wake.

## Sweep

The leadership sweep runs at startup and every 15 seconds with the other room maintenance. Each pass processes due deferred handoffs, fills vacancies, applies the deaf-leader rule, assigns missing automatic deputies, maintains emergency deputies and records acting-leader changes, in bounded batches of 100 rooms. A pass changes nothing in rooms whose state is already correct. For private rooms, the companion private-room lifecycle sweep evaluates the 24-hour trusted-leadership grace deadline, which leaves out [time without the Server](room-archive.md#time-without-the-server), closes expired or pool-less private rooms, and purges expired production copies; see [Room archive](room-archive.md#private-room-closure-expiry-and-revival-291). Public rooms are never closed for trusted-team absence alone.

## Compatibility and errors

Older Clients ignore the new fields. Older Servers lack `leadership` in room summaries; newer Clients then fall back to `leader_member_id` and show no deputy. Errors reuse 401 `unauthorized`, 403 `forbidden` for a joined actor without authority, 404 `not_found`, 409 `conflict` for stale epochs and ineligible choices, and 422 `invalid_request`. IPC and MCP add `appoint_room_deputy` and `teamup_appoint_room_deputy` with `room_id`, `leadership_epoch`, `member_id` and `membership_id`.

A `teamup_handoff_room_leadership` refusal keeps the 409 `conflict` code so existing callers do not break, and adds a typed `reason` field to the error object: `stale_epoch` (the supplied epoch is not current), `not_a_member` (a `choose` target is not an active member with that membership ID), `successor_unavailable` (no eligible successor, including an active `choose` target that is not available), `defer_pending` (a deferred handoff is already pending with a different `leave` value), or `deadline_expired` (the deferred deadline has passed). The reason comes from the existing core checks, is additive, and appears in the HTTP error body, the IPC error object, the local-authority error and the MCP error text. After a definite first-attempt refusal, a retry is re-evaluated and can return a different reason or succeed. After an uncertain attempt, a later refusal leaves the command blocked and carries no reason. A provider (fold) rejection receipt stores the reason and returns it to the call that made the operation; receipts written before this change load without one.

In a [hidden room](room-visibility.md#the-trusted-pool), a trusted-pool change can also answer 409 `conflict` with one of these reasons. `account_not_visible`: the room is a child, and an added account is not on the family's `visible_to` list; proposing, confirming and directly applying the change all answer it. `reconciliation_ledger_required`: the change would add an account to that list, and the Server runs without its reconciliation ledger; only confirming and directly applying answer it, because a proposal lists nobody. Rooms that are not hidden never return them.

## Verification

Server tests cover each authority rule across leader, deputy and emergency-deputy availability, deputy appointment errors and retries, automatic assignment at the sixth member, account exclusion, succession through the deputy, emergency stickiness, notice routing to the acting leader, chat lines and room-log entries. Nightly scenario NS-29 and the weekly churn profile exercise them end to end; see [the scenario index](../../tests/scenarios/README.md).
