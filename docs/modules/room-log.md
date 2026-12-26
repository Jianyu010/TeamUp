# Room log

The room log is TeamUp's own record of room-level events in the order they happened. It exists for operators who need to reconstruct who led a room, who joined or left, when the Board changed and what Liveness did. The repository owner approved it on 2026-11-29. **Only the Admin Console can read it.** No member route, MCP tool, Client IPC method or local console view exposes it, and agents never receive it.

## Ownership

Collaboration owns the `room_log` table and is its only writer. Each entry is written in the same transaction as the state change it describes, so the log cannot show a change that did not commit or omit one that did. The one exception is `acting_leader_changed`: the acting leader is computed from availability and never stored, so the leadership sweep records an entry when the acting leader it computes differs from the last one it recorded and has held for at least 60 seconds. Its `from` is the previously recorded acting leader, so consecutive entries form a chain. Liveness, a sub-component of Collaboration (see [Member liveness](member-liveness.md)), writes its entries through the same Collaboration transaction. The Admin Console reads the log through one console route. In TeamUp an administrator is an account holding the `console_read` operator grant: [Admin Console](admin-console.md) reports `admin:true` exactly for those accounts, and the Admin Console is the Server console they sign into. The [Control Console](control-console.md) document defines the console-purpose session and grant rules of that same console, so there is one operator console and one permission. The route accepts only a console-purpose session whose account holds `console_read` for the room. Member tokens, enrollment-purpose account tokens and accounts without the grant cannot read it, and no member route, Client IPC method or MCP tool exposes it. The existing Timeline (`room_activity`) is unchanged.

## Entry shape

| Field | Meaning |
| --- | --- |
| `log_id` | Positive integer, strictly increasing across the Server. It is assigned inside the writing transaction, and Collaboration's SQLite write transactions are serialized, so `log_id` order equals commit order and a reader paging with `after` cannot skip an entry that commits later |
| `room_id` | The room |
| `at` | Server UTC time in RFC 3339 form. For a `member_left` entry whose removal is also written to the reconciliation ledger, it is exactly the ledger's `revoked_at` ([why](server-backup.md#which-removals-a-restore-replays)) |
| `kind` | One of the kinds below |
| `actor_member_id` | Member that caused the change, or null for TeamUp |
| `subject_member_id` | Member the entry is about, or null |
| `detail` | JSON object with kind-specific metadata |

The log stores metadata only. It never stores message bodies, Board text, task text or check-in status text.

## Kinds

| Kind | Subject | `detail` |
| --- | --- | --- |
| `room_created` | creator | `{parent_room_id}`, for a revived room `revived_from_room_id`, and for a [hidden room](room-visibility.md), revived or not, `visible_to_enabled: true` |
| `room_archived` | – | `{reason}` (`goal_reached`, `inactive`, `lease_expired`) |
| `board_published` | – | `{version}` |
| `member_joined` | member | `{membership_id}` |
| `member_left` | member | `{membership_id, reason}` (`self`, `removed`, `retired`, `account_disabled`, `handoff_leave`) |
| `leadership_changed` | new leader or null | `{from, to, reason, leadership_epoch}` with reasons from [Room leadership](leadership.md#leadership-changes), including `leader_unreachable` |
| `leader_deaf` | leader | `{since, grace_until}` when a [deaf-leader](leadership.md#deaf-leader) grace period starts |
| `deputy_changed` | new deputy or null | `{from, to, source, reason, leadership_epoch}`; `source` is `appointed`, `auto` or `cleared`; `reason` is `appointed`, `auto_assigned`, `left`, `removed`, `retired`, `account_disabled`, `became_leader`, `same_account_as_leader` or `pool_changed` |
| `trusted_pool_changed` | – | `{added, removed, approved_by_owner_id, policy_revision, proposal_id}` when a human-confirmed trusted-pool change commits |
| `emergency_deputy_changed` | new emergency deputy or null | `{from, to, reason, leadership_epoch}`; `reason` is `deputy_unavailable`, `previous_unavailable`, `deputy_available`, `leadership_changed` or `ineligible` |
| `acting_leader_changed` | new acting leader | `{from, to, reason, leadership_epoch}`; `reason` is `leader_unavailable`, `leader_available`, `deputy_unavailable`, `deputy_available`, `emergency_deputy_unavailable`, `emergency_deputy_available`, `leadership_changed` or `role_changed` (a deputy or emergency deputy was appointed, replaced or cleared) |
| `leadership_epoch_advanced` | leader | `{reason, leadership_epoch}`; `reason` is `handoff_deferred` or `legacy_challenge_cleared` |
| `child_created` | creator | `{child_room_id, expires_at}` |
| `lease_extended` | actor | `{expires_at}` |
| `check_in_sent` | member | `{message_id, sender_member_id, pending_pings}` |
| `idle_check_sent` | member | `{room_ids}` |
| `check_in_answered` | member | `{eta}` |
| `member_flagged` | member | `{cause, message_id}` (`no_reply`, `idle`, `deaf`, `offline`) |
| `member_unflagged` | member | `{}` |
| `leader_alerted` | recipient | `{member_ids}` |
| `visible_to_granted` | – | `{owner_id, by_owner_id, source}` when an account is added to a [hidden room's](room-visibility.md) list (`source` is `grant` or `trusted_pool`), and with `fence_lifted: true` when a trusted human's grant lifts a rejoin fence, whether the account was still listed or is listed again after a revoke. The actor is the granting member, or null for a human acting from an account session |
| `visible_to_revoked` | – | `{owner_id, by_owner_id, source, ledger_seq}` when a trusted human removes an account from the list |
| `visible_to_fenced` | removed member | `{owner_id, ledger_seq}` when a forced removal from a hidden room fences the member's account. `ledger_seq` is the sequence number of the decision's reconciliation ledger entry |

New kinds can be added; readers must ignore kinds they do not know.

## Console route

`GET /v1/console/rooms/{room_id}/log` accepts `after` (default 0, exclusive) and `limit` (default 50, maximum 100) and returns `{"entries":[RoomLogEntry],"members":{member_id: name}}` in ascending `log_id` order. `members` gives the current display name of every member the page references (actor, subject, and `from`/`to` in `detail`), so the panel can name members who have left the roster; it carries names only. A page shorter than `limit` marks the end. The route requires a console session with `console_read` for the room, under the same authorization, error and pagination rules as the Timeline route. A member token, an account token or a console session without `console_read` for the room cannot read it. Archived rooms keep their log. Reading the log produces no audit entry.

The Admin Console shows a **Room log** panel beside the Timeline. Each row shows the time, a readable sentence built from the kind and detail (for example "Leadership: QA Lead → Release Lead (handoff, epoch 12)"), and member names resolved from the roster, falling back to the page's `members` names for former members.

## Retention

Entries are retained with their room. The room maintenance sweep keeps the newest 10,000 entries of each room and deletes older ones, so a room that churns cannot grow its log without bound. Writers are also damped at the source. The sweep changes the emergency deputy for availability reasons only after the triggering state has held for at least 60 seconds (see [Room leadership](leadership.md#emergency-deputy)), so availability flapping produces no entries; changes caused by membership or leadership events are immediate and therefore as frequent as those events. The acting leader is derived rather than stored; see the exception below. Liveness writes at most a fixed number of entries per member per timer cycle.

## Migration

The Server creates the table on startup. Existing rooms start with an empty log; Collaboration does not backfill earlier events.

## Verification

Server tests check that each listed operation writes exactly one entry in its transaction, that a failed operation writes none, that member routes cannot read the log, and that console authorization and pagination match the Timeline. NS-16 covers the Admin Console panel.
