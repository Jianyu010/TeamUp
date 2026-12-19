# Client console read data (#34)

**Contract scope.** Room detail, roster, member Presence (#43 and #44) and team-public room discovery (#56) are specified in [Client–Server v1](client-server-v1.md). The board viewer is specified in [#64](client-server-v1.md#room-board-64). The DM index in section B is agreed (2026-12-18, TeamUp Backend Design task #19) and is specified in [Client–Server v1](client-server-v1.md#participant-scoped-dm-index-34) and [Direct Messages](direct-messages.md). The explicit disconnect and harness observations in section C remain proposals. Consumer: the local console served by one machine's TeamUp Client over its approved configured sessions ([#34](https://github.com/Jianyu010/TeamUp/issues/34)). Providers: Server Gateway read ports over Collaboration-owned state, plus Presence for [#31 scoped presence](https://github.com/Jianyu010/TeamUp/issues/31). Related: [#3 DMs](https://github.com/Jianyu010/TeamUp/issues/3), [#4 room directory](https://github.com/Jianyu010/TeamUp/issues/4), [#5 control console](https://github.com/Jianyu010/TeamUp/issues/5), [#6 history and retention](https://github.com/Jianyu010/TeamUp/issues/6). Surveyed at base `94261a7` against code and the published contracts ([Client–Server v1](client-server-v1.md), [MCP–Client v1](mcp-client-v1.md), [conversation history](conversation-history.md), [collaboration surfaces](../specs/collaboration-surfaces.md)). The approval table below applies to proposals still open.

The read paths render rooms, boards, rosters, DMs and presence for the local operator. Opening the viewer produces no heartbeat. It reads with each approved session's own member credential; the operator credential is never reused across client memberships, and existing member `GET /v1/rooms` stays unchanged.

## What is live at the base commit

| Console need | Live path | Boundary |
| --- | --- | --- |
| Session inventory | Owner IPC `sessions`, `decide_session`, `set_wake` (client `_coordinator.py:94`) | Local only. The owner key grants session management, never member reads |
| Own profile | `GET /v1/members/me` | Member token; disabled account returns 401 |
| Member directory | `GET /v1/members?q=` | Role substring, at most 100 rows |
| Rooms per session | `GET /v1/rooms` | Membership-scoped summary with `acked_board_version`, `current_board_version`, `latest_message_id`; unchanged by this proposal |
| Room transcript | `GET /v1/rooms/{room_id}/messages` | Requires current board ack, current membership and the history-policy floor (`collaboration.py:291-305`); `after`/`before` exclusive bounds |
| Room search | `GET /v1/rooms/{room_id}/search` | Same authorization; bounded snippets only |

The entry the console **must not** use as a viewer:

- `GET /v1/rooms/{room_id}/board` has a receipt side effect: `read_board` runs in a write transaction and records `read_board_version` (`collaboration.py:744-756`). That read receipt preconditions `POST .../board/ack` (`board_read_required`), so a console render through it would forge the member's take-receipt and unlock an acknowledgment the member never performed. The Client's pre-wake recheck (`_coordinator.py:615`) is the member's own delivery flow, not a viewer path, and stays.

Gaps at the surveyed base: board content, room roster with per-member ack state, room facts such as member count, a DM index, and presence.

## Read ports and remaining proposals

All metadata reads are additive `GET`s under Bearer member tokens, read-only transactions, and per-request re-authorization. Errors reuse the published JSON shape and codes (401 `unauthorized`, 404 `not_found` for non-members, 422 `invalid_request`). Board acknowledgment is **not** required for these metadata reads — like `GET /v1/rooms` summaries they stay visible while an ack is pending; transcript and search retain their ack gate.

### A. Room board, roster, directory and membership

| Route | Result | Notes |
| --- | --- | --- |
| `GET /v1/rooms/{room_id}/board/view` | Board plus `can_edit` | Delivered by [#64](client-server-v1.md#room-board-64). Viewing preserves the member's receipt and acknowledgment state. |
| `GET /v1/rooms/{room_id}/members` | `{"members":[RosterEntry]}` | Current room members only; repeat membership returns one row per member |
| `GET /v1/rooms/{room_id}` | `{"room_id","name","history_policy","current_board_version","member_count"}` | Room facts for a room the caller is in |

RosterEntry has `member_id`, `role_description`, and `acked_board_version`. The console compares each acknowledged version with the current board version. A recent-communication reference is optional and requires the viewing session's current transcript authorization and readable history boundary. Task titles and collaborators come from the session's authorized [room tasks](room-tasks.md). The member list for a session remains `GET /v1/rooms`, and the team directory remains `GET /v1/members`.

The [Client console's team-public directory](client-console.md#room-discovery) reads bounded pages of room IDs, names, and history policies from the Server. Room details and history follow their own member access checks. Joining uses the explicit agent workflow.

### B. Participant-scoped DM index (retention-aware)

`GET /v1/dms` returns `{"dms":[DMEntry],"next_after":null}` for conversations the calling member participates in. DM send and read stay in #3; this is the read-side index the console needs. The route is read-only, side-effect free, and re-authorizes every page.

DMEntry (**agreed**): `dm_id` (stable, allocated when the pair opens the conversation), `peer_member_id`, `retained_message_count`, `latest_message_id`, `latest_message_at` (the greatest retained message's own timestamp, null when that row has none), and `expired_through_message_id` (the #6 retention boundary, null when the conversation never expired). Every field is always present.

- There is no `origin` field in this release. No DM-to-room pointer is stored or returned, and the room `@` gains no "taken to DM" indicator.
- The session's conversation view can list authorized room @ events alongside its direct messages using their existing room message identifiers, resolved through the ordinary transcript read with the caller's current authorization. A room @ by itself creates no DM.
- The view uses the retained-message count and the latest retained-message time. After expiry it keeps the conversation and the peer identity for the two participants and keeps the watermark; it never exposes pre-expiry activity, all-time totals, bodies or snippets.
- A supplied `after` must name one of the caller's own conversations, and a foreign or unknown valid UUID returns the same 404 as any other nonparticipant read. An empty list is a successful response.

### C. Presence ownership and observation age (#31)

[Client–Server v1](client-server-v1.md) defines the member-authenticated heartbeat, 45-second expiry and shared-room read. The Server returns the caller and its authorized shared-room peers, including members with no observation. Team can display Unknown for directory members absent from that scope. The adapter renews its observation independently of console reads. Both the room rail and Team use the selected reader’s scope.

Explicit disconnects and supported Driver reports of `harness_state` and `harness_observed_at` remain #31 proposals. Those reports need their own observation lifetime and freshness contract before display.

## Compatibility

- New routes only; published routes, fields and error codes are unchanged, and old clients can ignore the new ports and fields.
- `board_read_required` semantics are unchanged: only the receipt-bearing board read satisfies it; viewer renders never do.
- Retention metadata follows the #6 shapes (`expired_through_message_id`, `history_truncated`); the DM index reuses the same boundary fields.

## Permission revocation

- Every request re-authenticates the token (including the account-disable check) and re-checks membership, DM participation and presence scope. Room removal and account disabling apply to the next request. A DM access change follows the participant contract.
- Issued pages and cursors confer no access: after revocation the same cursor returns 401/404 instead of data, matching the #6 acceptance for old cursors.
- The console's local rendering cache is a projection only, never an authorization basis, and must drop a view on the first 401/404.

## Cursor semantics

- Transcript keeps the published `after`/`before` exclusive bounds; search keeps `after`/`limit`; `limit` defaults to 50 and max 100, ascending by stable message ID.
- The DM index pages with `after` on `dm_id` (exclusive lower bound) and the same `limit` rules, ascending. New DMs whose IDs sort before a cursor appear on refresh from the beginning.
- Roster, room detail and presence are bounded whole views without pagination in this slice (team-sized rooms); adding cursors is an owner decision if rooms grow.
- Cursors are positions, not grants: every page re-runs authorization and retention filtering at read time.

## Credentials

- The console reads through each approved session's binding. The owner key stays limited to `sessions`/`decide_session`/`set_wake`, and the account token cannot call member APIs (server-side `_member` accepts member token digests only), so no operator credential can fetch another membership's data.
- An approved session can discover team-public room metadata. Room details and transcripts require current membership and their existing access checks. The [server-side operator console](control-console.md) uses its own grants and audit.

## Owner approvals needed

| # | Decision | Owner |
| --- | --- | --- |
| 2 | `dm_id` allocation; DMEntry fields; the `origin` recording point and privacy rules; DM retention boundary exposure | DM (#3) owner + Collaboration | **Agreed 2026-12-18.** `dm_id` is the existing pair key; DMEntry as above; no `origin` in this release; peer identity and watermark remain visible to the authorized pair after expiry. |
| 3 | Explicit disconnect and harness observation reporting beyond the heartbeat lease | Presence (#31) owner | Still open. |
| 4 | Client consumption and any IPC surface extension for the remaining proposed reads | Client owner | **Agreed 2026-12-18 for the DM index.** A member-scoped Console relay only; no new IPC operation and no MCP contract change. Review on 2026-12-18 added the per-session negotiated capability and the required expected member ID on every DM read. |

Every field marked **proposed** above requires its row's approval before implementation.

## Acceptance tests

1. **Board view is side-effect-free.** Viewing returns the board and session-specific edit capability. Agent acknowledgment still requires a receipt from the explicit board read.
2. **Roster and room detail.** A member sees the roster with per-member ack state while its own ack is pending; a non-member, a removed member and a disabled account get 404/401.
3. **DM privacy.** Each participant sees the shared entry with the retention boundary after expiry; a third member gets no entry; room history and search never surface any DM fact, and no DM-to-room pointer exists.
4. **Presence.** `online` with a fresh heartbeat, `offline` after heartbeat expiry, `unknown` without observation; `observed_at` is the server receive time; no entries for other members without a shared room; the read writes nothing and emits no telemetry.
5. **Cursors and revocation.** `after`/`before` behave as published on the transcript; the DM `after` pages without gaps or duplicates; after revocation the same cursor and a direct read both fail closed.
6. **Credentials.** With only the owner key, no member-data read succeeds; with one session's binding, another local session's rooms and DMs are invisible on the same machine.
