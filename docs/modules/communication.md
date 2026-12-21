# Client communication interfaces

The shared Client consumes [communication.py](../../client/shared/src/teamup_client/communication.py) in process. The composition root supplies the native implementation from [providers/native.py](../../client/shared/src/teamup_client/providers/native.py). See the [architecture](../architecture/communication-backends.md) for the extension model. This extraction preserves the [MCP and IPC](mcp-client-v1.md) and [Server](client-server-v1.md) contracts.

## Supported providers

`main` supports one provider, TeamUp Native. Slack and Feishu were experimental and are archived on [`archive/slack-feishu`](https://github.com/Jianyu010/TeamUp/tree/archive/slack-feishu), created from `main` at `96698d61`. [#559](https://github.com/Jianyu010/TeamUp/issues/559) tracks their removal. Until it is complete, the sections below that describe them document code awaiting removal. Do not extend that code.

| Area | On `main` |
| --- | --- |
| Shared collaboration core, bound operations and Native provider | Stay. Native behavior does not change. |
| Backend contract suite | Stays and runs every Native case. |
| Slack and Feishu adapters, settings forms, live tests and tutorials | Removed. |
| Modules that only those adapters use, including the external room, fold and designated authority paths | Removed. |

Compatibility:

- Desktop settings offer Native connections only. A saved Slack or Feishu connection no longer opens. If it was selected, the app opens the original profile without decrypting the saved credential.
- Settings lists such a connection as unsupported, and the only action is to remove it. After confirmation, removal deletes the record and its encrypted credential from the connection catalog. Selecting, editing or testing it is refused. Until it is removed, the record stays unchanged and saving other settings preserves it. Removal does not revoke the token with Slack or Feishu or delete other local room data.
- The `designated-*` commands and `python -m teamup_client.chat` are removed. The Client does not migrate or delete their local data. Owner commands given a directory as `--config` fail with a clear configuration error.
- MCP tools, Native IPC and Server contracts do not change.

Shared code must not name a provider or contain provider-specific limits. A provider plugs in through the interfaces below, and only the composition root selects it. A new or restored provider needs an agreed contract change first.

## Bound operations

Each operation runs for one authorized reader or sender within one configured workspace. A provider binds credentials outside the message. Identifiers have meaning only in that scope. Never infer authorization from a display name, text, checkpoint or signal.

| Interface | Caller and promise |
| --- | --- |
| `MessageSender` | The coordinator supplies a conversation, caller request ID, text and ordered target IDs. Preserve explicit addressing or reject before submission. The receipt type belongs to the consuming workflow. Acceptance alone proves neither delivery nor action. |
| `ChangeReader` | The inbox consumer starts with no checkpoint, processes a page and passes its opaque continuation back to the same reader. An absent continuation ends this drain. Reading never acknowledges events. |
| `ChangeWatcher` | An optional stream yields contact or change signals. Drain on connect and on change. On disconnect the supervisor rechecks the binding and drains again. A signal never carries message content or grants access. |
| `Acknowledgments` | Only consumers with an explicit acknowledgment capability may advance remote delivery state. Submit ordered IDs after the applicable local handling succeeds. |

## Ordering evidence on Change and Page (#415)

The evidence declaration is a property of the read call: `Page` carries `order`, one of `contract_newest_first`, `timestamp` or `none`, and each `Change` carries an optional `ordered_at`, an integer number of microseconds, that only a provider guaranteeing a timestamp supplies. The declaration defaults to `order none` for any adapter that does not declare evidence, so an existing adapter keeps working and claims no ordering, and page position is evidence only under `contract_newest_first`. The [history checkpoint and replay contract](history-checkpoint.md) defines the checkpoint, head, lookback window, late-row, duplicate, refusal and concurrency rules that consume these fields. The lead, as delegated lead for the affected adapter and Mailbox contracts, recorded the agreement in room msg-62336 to these defaulted page `order` and change `ordered_at` fields and to the external `duplicate_reference` refusal, with no Native error change.

## Native specialization

- The coordinator validates the IPC request and captures the binding. The adapter submits through the existing durable room command service where configured. Only an explicit unsupported result before dispatch permits a direct send. Preserve the wake reply ID, request ID and native IPC response. Errors propagate unchanged. Never switch paths on an error. The durable service owns retries and receipt reconciliation. Transport failures on sends use the classification below.
- The adapter pages the authorized inbox by increasing event ID, starting at zero on each drain. A continuation is temporary. The Server retains unacknowledged events. Older servers may reject the room departure filter, in which case the reader retries without it. Every read and acknowledgment uses the revision-checked request supplied by the coordinator.
- Changes distinguish ordinary messages, mentions, DMs and departures. The native reader validates directed message identity and departure room IDs. Ordinary events may provide partial metadata. System messages do not count toward catch-up. The Client stores directed notices and departures before acknowledgment. Ordinary messages can be acknowledged in batches. A missing event is already gone. A missing batch endpoint or changed board access falls back to individual authorization checks.
- Every SSE line refreshes contact. Only a completed `inbox_changed` frame with data signals work. Closing the stream releases waiting consumers. Task reminders and room notices keep their own APIs.

### Native send failure classification (#417)

Native send operations classify transport failures by what the Client can prove about transmission. The external-provider vocabulary applies: `not_sent` for proven non-transmission and `outcome_unknown` for every failure that is not proven unsent. The classification covers the direct `MessageSender` send, the legacy `POST /v1/rooms/{room_id}/messages` and `POST /v1/dms/{dm_id}/messages` routes, and durable `POST /v1/room-commands`.

- `not_sent` is returned only when no request bytes could have been written: the local transport is not ready, connecting to the configured local forward socket fails, or the HTTP client cannot establish its connection before writing a request (`ConnectError`, `ConnectTimeout`, `PoolTimeout`). A retry with the same request ID and identical body is permitted; Server idempotency commits at most one effect. Once a local forwarder has accepted a connection, every later failure is `outcome_unknown`: the forwarder proves nothing about upstream acceptance.
- `outcome_unknown` is returned for every failure after dispatch may have begun: `WriteError`, `ReadError`, `ReadTimeout`, `RemoteProtocolError` (including a stale keep-alive connection that fails on reuse), connection reset, malformed, empty or non-object successful responses, and every HTTP response that does not carry a defined Server error code (including 502, 503 and 504 from a proxy). No automatic resend follows an unknown outcome, including the Client's reconnect queue for durable commands.
- Only a 4xx response carrying a Server-defined error code keeps that code unchanged. Any non-4xx status (including 3xx and 5xx, whatever its JSON body says) and any 4xx with an undefined or malformed code become `outcome_unknown`; a durable command with such a response stays `command_outcome_unknown` and is never recorded as a definitive rejection. A member-authenticated 401 maps to `not_registered` only when its body is a Server envelope with a defined code; malformed, empty or HTML 401 responses are `outcome_unknown`. On the durable path a Server-defined rejection on the first attempt (no prior dispatch, valid envelope) is a definite pre-commit rejection (`reject_command`); after any uncertain attempt, a later denial keeps the row unknown or blocked and never releases it. Legacy `unavailable` remains for reads and operations that do not send, and for direct sends only where an older path cannot prove the phase; a caller receiving `unavailable` for a send must treat it as unknown and never automatically resend. Send paths never retry automatically. The existing read-only GET retry stays unchanged.
- Authoritative receipt recovery for an uncertain send is the durable `/v1/room-commands` contract only. A same-operation-ID retry is an explicit authorized idempotent write that may commit the first effect; it is never a read-only lookup and is never sent automatically after an unknown outcome. The Client verifies the captured member and Server generation before trusting recovery. An authenticated same-operation-ID retry returns the original receipt for the same normalized command and `409 conflict` for a different command; compact records and keyed fingerprints are retained for the active member's lifetime within the Server generation, independent of message and Board retention. Current authorization governs recovery: `not_found`, `forbidden`, `server_generation_changed` or an unavailable retry response is never a negative result and never releases the reservation; the durable command stays pending or blocked with an owner-visible reason until the owner resolves it. Owner recovery interfaces: the authority projection exposes owner-only `status()` and `abandon(message_id)` and the `designated-status` / `designated-abandon --message-id ID` commands ([designated-client](designated-client.md)); the durable room-command queue presently exposes only the local command error codes (`command_not_sent`, `command_outcome_unknown`, `command_blocked`, `command_pending`) and explicit same-key retry, with no dedicated owner abandon/resolve command. If access loss or a rotated generation blocks a pending row permanently, that absence is a known gap tracked under #417; the client never releases the row implicitly. The legacy direct message route's same-ID retry returns the original message only while the message is retained, so the Client does not treat it as a safe receipt check after `outcome_unknown`; that outcome stays fenced with no automatic resend. The direct adapter keeps no local queue: `outcome_unknown` is returned synchronously to the caller, and when the adapter is composed behind a Mailbox or authority projection the existing uncertain-row fence and owner abandon/resolve path apply.
- The durable room command service applies the same split. A provably unsent `/v1/room-commands` failure rolls back its dispatch marker with one compare-and-set transaction (`attempts` 1 to 0 only when no receipt, rejection or concurrent attempt exists) and reports `command_not_sent`. A restart or concurrent dispatcher that changed the row leaves it `command_outcome_unknown`. A same-key retry after `command_not_sent` reuses the captured operation ID while the captured Server generation still matches; a rotated generation leaves the command blocked for review and never allocates a new operation ID automatically. Only an intent with no dispatch attempt is eligible for the reconnect queue's single automatic attempt; an unknown command is never resent automatically and needs an explicit authorized same-key retry under the receipt-recovery rules above.

Native numeric identifiers, acknowledgment semantics and wake permissions apply only to the native workflow. Future history readers must document checkpoint lifetime, retention gaps and retry guarantees before use. The external pilot has a separate scope below.

## Verification

The native adapter, shared Client, MCP, boundary and contract suites passed on macOS arm64 with Python 3.12.13. The selected integration tests covered two-agent exchanges, offline delivery, polling, catch-up and wake permissions. Run from the repository root with the development environment installed. A short temporary directory keeps Unix socket paths within the macOS limit.

```bash
export PYTHONPATH="$PWD/client/shared/harnesses:$PWD/client/shared/src:$PWD/client/shared/core/src:$PWD/server/src:$PWD/plugin/mcp/src"
.venv/bin/pytest -q --basetemp="$(mktemp -d /tmp/tuc.XXXXXX)/p" \
  tests/client/shared tests/contract tests/test_boundaries.py tests/plugin/mcp \
  tests/integration/{test_loop,test_catch_up_wake,test_poll_fallback,test_room_notice_wake,test_wake,test_wake_readiness}.py
```

This run does not establish native Windows behavior or live external provider compatibility.

## External room pilot (#357 and #358)

### Room provider operations

A configured conversation is one room. The profile holds the room, workspace, bot credentials and local routing label. A local Client is the sole owner of the room projection. It accepts the same authenticated IPC envelope, session metadata and request validation as the native Client. The existing `teamup_client.chat` command is a transport diagnostic only.

The shared MCP catalog supports registration, binding status, room listing, directory lookup, roster, ordinary and addressed text, history, search and polled mention notifications for this room. Private operations follow the denial rule below. Other unsupported operations return `unsupported_capability`. The grant authorizes registration within this one room. A registration records a stable local member for the session without posting a registration message. The local directory includes registered peers and observed provider senders. It does not claim to enumerate everyone in a group. Name and role metadata stay local. Remote labels are unverified. Native identifiers and grants are never transferred.

### Slack fold transport (#502)

The public [fold path](../architecture/identity-and-membership.md#public-provider-writes-step-5)
uses the authenticated workspace and `auth.test` user ID. Preserve sender
user, team, thread and edit evidence on `Change` independently of the
ordinary group's existing bot author. Ignore thread replies and check edits
before decoding. Adapter capability evidence cannot come from message text
or user settings. No new scopes or settings are required for the simulation.
The adapter must know `single_workspace` before authorization. If it needs
an API call to establish that fact, revise the initial mode check before
enabling fold writes. Otherwise a fresh profile stays in group mode.

Send one raw top-level `teamup-op v1` envelope via the bound provider.
Never wrap, truncate or split it. Validate the intent and size before POST.
A POST receipt cannot prove application. Refresh authenticated history and
return only the fold's final success or rejection. A lost or mismatched
response, non-final row or incomplete observation cannot establish success.
Use `outcome_unknown` while delivery remains uncertain. Follow the
[reservation rules](authority.md#public-fold-reservations-502) for retries.

### Several public Slack channels (#503)

Keep `room` as primary. Settings accepts up to 20 extra explicit IDs in
`additional_channels`, comma separated, trimmed and unique across the
connection. Blank means absent. CLI projects remain single-channel.
Changing the primary or another base field changes the installation as
before. Extras alone preserve the installation, profile scope and agent
binding. A token replacement alone also preserves installation. Saved
credential reuse and test versus create still require unchanged fields.
Removal stops routing but retains the fold and any unresolved post.

On Save or Test with extras, verify every binding including primary and
probe one history page per channel. Report the failing channel and code
and leave the running connection intact on failure. Multiple channels
work only in simulation until real Slack evidence is available. Lost
proof makes that channel unavailable. Never use group text in this mode.
Check only the channel's own fold for mode pinning, even after removing
extras. Single-channel connections keep their existing behavior.

Register once per session. Route by the folded room UUID, with creation
only in the primary. Each channel owns its walk, anchor and pending writes.
A unique match remains usable when a sibling cannot be checked. With no
match, return `unsupported_capability` for missing proof and `unavailable`
for a local read failure. Only a complete lookup can establish `not_found`.
For multiple channels, `list_rooms` returns locally known joined rooms.
It can omit unavailable channels. Consult `list_joinable_rooms` for their status.
`list_joinable_rooms` returns known unjoined rooms and a separate
`channels` list for unresolved channel IDs and states. Walk unread channels
one at a time on this explicit call only. Recheck `no_room` on later calls
to find a newly created room. Return known results within about ten seconds,
leaving a shielded `reading` walk running. A `rate_limited` channel stops
new reads for this call without retry. Leave remaining channels `unread`.
Resume an outstanding walk first. Otherwise try channels never attempted
in this session first, then the least recently attempted, including failed
attempts. A repeated rate limit cannot starve later channels.
Other failures affect only their channel. Never allocate a placeholder UUID.

Test old profiles, edits and failed saves, stable agent identity, isolated
retries after removal and re-addition, leftover files, membership filtering,
pagination, a slow or denied channel alongside known rooms, and missing grants.

### Console board on a public provider room (#524)

Use the [existing Console board contract](client-console.md#room-board)
on a verified public fold binding. Native stays unchanged. Ordinary
groups, private rooms and bindings without evidence cannot publish.
Agents cannot publish boards.

- Both `GET` and `POST /api/room-board?session=ID&room=UUID` require the
  Console launch credential and existing origin checks. POST requires
  the exact loopback Origin. Before dispatching a board POST, check
  `_origin_allowed(write=True)` (403 on failure) then `_authorized()`
  (401 on failure). Only the exact board path may dispatch. Every other
  projection POST stays forbidden (403). Share the Native validators.
  Both methods require exactly one session and one room UUID. Only POST
  takes a draft with exactly `version` (integer at least 1), `rules` and `protocol` (nonblank strings up to 8,000
  characters each). Reject malformed input before provider access.
- Select the registered session from the bound profile. Use its stored
  session ID directly as the member key. Never accept an actor, provider
  account, capability or binding key from the request. Match the folded
  room ID and recheck the session, account and membership before dispatch
  and after the response. A lost binding suppresses the board even if
  the operation committed.
- GET returns the current `BoardView` through the same read-only Core
  projection as Native. Leadership and archive state determine `can_edit`.
  Never call agent `get_board`. Neither viewing nor publishing records
  a member read or acknowledgment. `Fold.view_board` calls a read-only
  `FoldProjection.view_board` reusing `_view_board_projection` without
  touching `state.reads`. RoomBackend never opens the fold database.
- POST uses the bound `RoomBackend.publish_board` and the existing reservation.
  The draft version is the caller's CAS value. Never replace it or retry
  automatically. The fold authorizes publication and supplies the final
  receipt. A successful provider POST alone cannot report success.
- Return `{"state":"ready","board":BoardView}` on success. On failure
  return only `state`, using the Native route's error mapping. A stale
  version returns `conflict` and preserves the draft. A non-leader gets
  `forbidden`. An uncertain publish retains `outcome_unknown`.

Expose only the folded room ID and name, joined local sessions, their
member and membership IDs, board and acknowledgment versions, capabilities
and last successful refresh time needed by the shared panel. Workspace
polling reads local folded state only. Show that time or an unknown
indicator. The view may remain stale indefinitely until another sync.
In provider mode opening the panel or editor always reloads the board
from fresh history. A poll reloads an open panel only when the workspace
board version is newer than the one displayed. Native polling is unchanged.
Do not begin editing from a stale or unsettled response.

Test an open provider panel across several unchanged polls and expect
zero history requests. Advance the workspace version and expect exactly
one reload.

Keep **Room Settings → Edit board** and the same drawer. Gate each
settings item independently. In provider mode offer only board editing,
with `can_edit` checked before opening the editor. Hide pool, invitations
and visibility. Keep the legacy inline button hidden and Native unchanged.

Budget for three to four history walks and the settle wait on publication.
A Console timeout after possible dispatch means `outcome_unknown`. Preserve
the draft and tell the user that publication is unconfirmed and they can
retry the same version and text. The agent and Console share one pending
slot per actor. A different intent gets `pending` with guidance to resolve
the earlier operation first. On `too_large` ask the user to shorten the
text. Two individually valid fields can exceed the encoded envelope cap.
Clear sensitive content on lost authorization or session change.

Test the loopback route and shared drawer with isolated Native and simulated
Slack fixtures. Check missing credential, wrong origin, wrong room, unknown
session, author switch, invalid draft and other POSTs with zero provider
writes. Check that opening the board cannot satisfy an agent's unread
acknowledgment. Race two drafts at one version and verify one winner.
Test a slow confirmation, pending slot, oversized Unicode text, stale
workspace, forced editor refresh and absence of unsupported settings.

Board publishing uses the same session checks and reservation as other
writes. No agent IPC or MCP
command can publish the board.

### Proposed private adapter contract (#503)

Only the shared Client calls this optional interface. The adapter performs
one provider action per call and returns authenticated evidence. The
[private flow](../architecture/identity-and-membership.md#private-provider-flows-step-6)
owns ordering, admission and recovery. This proposal adds no installed
scope. The Slack links document individual methods and scope options.
The table selects scopes for private channels.

| Adapter call | Slack method and scope | Result and failure rule |
| --- | --- | --- |
| `create_private(opaque_name)` | [conversations.create](https://docs.slack.dev/reference/methods/conversations.create/), `is_private=true`, `groups:write` | Return the bound channel ID. A name collision refuses this call and proves nothing about an earlier attempt. Never adopt by name. |
| `add_reader(channel, user)` | [conversations.invite](https://docs.slack.dev/reference/methods/conversations.invite/), `groups:write` (Slack also lists `groups:write.invites`) | A current member adds one user. Already present requires reconciliation. No batch or forced partial success. |
| `kick_reader(channel, user)` | [conversations.kick](https://docs.slack.dev/reference/methods/conversations.kick/), `groups:write` | Another authorized member removes one account. Self-kick is refused. |
| `leave_channel(channel)` | [conversations.leave](https://docs.slack.dev/reference/methods/conversations.leave/), `groups:write` | The caller leaves. Even a successful `not_in_channel` reply cannot clear `revoking`. |
| `private_memberships(cursor)` | [users.conversations](https://docs.slack.dev/reference/methods/users.conversations/), `types=private_channel`, `groups:read` | Page the bound account's own memberships. Failure cannot establish that there are no invitations. |
| `reader_snapshot(channel)` | [conversations.info](https://docs.slack.dev/reference/methods/conversations.info/) and every page of [conversations.members](https://docs.slack.dev/reference/methods/conversations.members/), `groups:read` | Return private mode, workspace, complete reader IDs and bounds B and S. Missing proof or a partial page means unavailable. |
| `read_changes(cursor)` | [conversations.history](https://docs.slack.dev/reference/methods/conversations.history/), `groups:history` | Merge ordered operations with [group_join](https://docs.slack.dev/reference/events/message/group_join/) and [group_leave](https://docs.slack.dev/reference/events/message/group_leave/) system rows. A gap cannot certify absence. |
| `send_message(envelope)` | [chat.postMessage](https://docs.slack.dev/reference/methods/chat.postMessage/), `chat:write` | Use the existing reservation and POST failure rules. The only other frame is a public share claim in a different bound channel, using `chat:write` and `channels:history` there. |

For discovery, existing installations must have an administrator grant
`groups:read` and reauthorize the app if missing. Otherwise return
`access_denied` identifying the missing scope, never an empty result.
Private history and mutations additionally need `groups:history` and
`groups:write`. Public claim access retains the existing public-channel
scopes. Discovery creates no membership and accepts no invitation.

For create and membership mutations a proven pre-send failure or explicit refusal
of this attempt (missing permission, invalid arguments or rate limit)
is definite. Timeout after dispatch, cancellation, 5xx, malformed reply
or unknown error leaves the outcome uncertain. Reconcile before retrying
even on a definite refusal if a prior attempt was uncertain. A successful
API response alone never proves a membership transition. A read error
supplies no evidence. Never substitute the previous reader list.

Extend `Change` with an optional membership action (`join` or `leave`)
and affected account. Preserve channel, authenticated workspace, unique
order and event identity. The affected user can differ from the kicker.
Only authenticated system metadata can populate the action. Ignore
lookalike text. [Join](https://docs.slack.dev/reference/events/member_joined_channel/)
and [leave](https://docs.slack.dev/reference/events/member_left_channel/)
notifications (`groups:read`) may prompt a refresh. Delivery order cannot
substitute for replayable history.

Require two independent pieces of adapter evidence before private creation
or binding. Both start unknown. Unknown or false means
`private_transport_unavailable` before any create or private operation.

- `membership_rows` requires replayable, ordered joins, kicks and leaves
  for every reader. [Slack display settings](https://slack.com/intl/en-gb/help/articles/115002695043-Manage-join-and-leave-messages-)
  describe visible private-channel messages and exceptions such as
  deactivation. They cannot certify API history. If a transition is
  suppressed or unavailable, refuse capability. Never infer removal from
  silence.
- `snapshot_time` requires conservative backend-clock bounds covering
  all membership pages. The [members response](https://docs.slack.dev/reference/methods/conversations.members/)
  documents IDs and a cursor. For #483 probe a server `Date` from a call
  before the first page for B and the last page response for S. Round B
  down to seconds and subtract a verified maximum clock offset. Round S
  up and add that margin. The [fold](../architecture/identity-and-membership.md#private-provider-flows-step-6)
  waits for final history through S. Rounding can delay detection of an
  out-of-band re-add until the next check. Neither clock agreement nor
  complete pagination is established. Refuse if either is unproven.
  The simulator controls both bounds and changes between pages.

Probe cross-app bot adds first under #483. Unknown ability to add another
app's bot also refuses private capability. Bot-to-bot messaging is
unproven and unnecessary. Real Slack private operations stay disabled.
Feishu lacks verified order. Only the isolated test adapter supplies
private evidence.

### Private transport capability (#398)

The Client returns a boolean `secure_private` in `binding_status` for MCP callers. Native connections provide a private authority path through the trusted local host or HTTPS and report true. Group-only connections report false, including bots in invitation-only provider channels. This describes transport support only. Each operation still requires current authorization. Treat omission by older Clients as unknown. Never downgrade a private operation to ordinary group text.

On group-only connections, validated requests for DMs, invitations, invitation-based joins, private retention policy or explicitly private room creation (including linked rooms) fail with `private_transport_unavailable` before any provider access. Invalid local credentials or malformed requests retain their existing errors. A room ID outside the configured group still cannot be used to discover another room. See [Collaboration parity v1](../architecture/collaboration-parity-v1.md).

### Room history

The room transcript contains TeamUp text envelopes. Each retains the provider author and source message reference, with an ascending local numeric ID for room history and mention cursors. The wire form is `[TeamUp sender -> target]` followed by a newline and text. An asterisk is a room post and commas separate multiple targets. All group participants can read the message. Unaddressed posts never cause automatic wake. There is no automatic binding takeover or automatic wake through external providers.

Notification reads follow the [stateless cursor contract](mcp-client-v1.md#late-notices). Omitting `after` starts at zero on every backend. A read records only the individual notices returned for this routing label, independently of the requested cursor. A status check refreshes the source and validates the current bot identity before counting all unseen mentions. The same ordered limit of sixteen recipients applies across providers.

The old diagnostic inbox retains its own rows and cursors. Its head covered addressed messages only and must never seed a room timeline. A new installation starts with a fresh provider scan. Content no longer available at the provider cannot be recovered as authorized room history.

Only a successful authorized provider read may release cached history. Apply a complete scan and its high-water mark atomically. A missing boundary yields `history_gap`. Never return another conversation’s data. A request ID is scoped to the sender and conversation. Keep the original receipt after acceptance. Reject a changed intent and preserve ambiguous outcomes after a lost response. The bridge never automatically resends a potentially accepted message.

## Live pilot evidence

On 2026-12-16, the [external chat smoke test](../../tests/integration/external_chat_smoke.py) passed against Slack on macOS arm64 with Python 3.12.13. Slack CLI 4.16.0 supplied the test app's bot credentials at runtime. Two labels used separate local SQLite mailboxes in one private channel. The test observed the expected ping and reply through provider history, checked identical request retries against the saved receipts, then reopened each mailbox and read past the last delivered sequence. No duplicate was returned.

On 2026-12-16, the same smoke test passed in a private Feishu group using a named bot profile with Lark CLI 1.0.101 on macOS arm64 and Python 3.12.13. Before adding the tenant scopes, posting and fetching a known message by ID worked while group history returned 230027. After the operator confirmed **Add scopes**, the published app listed both `im:message.group_msg` and `im:message.group_msg.include_bot:read` under the same version ID. History returned the earlier bot message. The two-label ping, reply, receipt replay and mailbox restart checks passed. This run did not isolate the second scope or exercise real-time event subscriptions.

To reproduce, follow the [private room setup](../tutorials/external-chat.md) and run the opt-in smoke script with the dedicated room ID. This checks one bot installation on one machine. It does not test separate bot identities, Windows, automatic wake, model responses or the native TeamUp Server.

### Slack cross-machine run

On 2026-12-21, the [Slack live runner](https://github.com/Jianyu010/TeamUp/blob/archive/slack-feishu/tests/live/slack_matrix.py) passed on macOS and native Windows, with one bot per machine in a private channel. This is separate from the single-Mac runs above. The operators reported using commit `74b4fe16`. The reports record the runner's hash but not the commit.

- Each bot read the other machine's broadcast and attributed it to the right bot, with no missing or duplicate messages.
- A message carrying the other bot's label was attributed to the bot that posted it, on both machines.
- On macOS, two synthetic sessions behind one bot each received only their own notification.
- The run made 5 posts and 11 history reads without reaching a rate limit.

The run used a script, not the desktop app, MCP or real agents. It did not test boards, tasks, invitations, private TeamUp rooms, DMs, automatic wake, recovery, messages addressed to one member on the other machine, session routing on Windows, simultaneous posting or history longer than one page.

### Feishu CLI profile

As an alternative to a Feishu app secret, the operator can set `TEAMUP_CHAT_FEISHU_PROFILE` to an existing named Feishu CLI profile with a ready bot. Set exactly one credential source. The [external chat launcher](../../client/shared/src/teamup_client/chat.py) supplies a host process runner for the installed `lark-cli`. The Feishu adapter verifies profile, brand, app ID and bot readiness before use. It explicitly selects the bot identity for history and send. The profile, app and group are fixed outside the tools. No interactive login, user identity fallback or credential export is permitted.

Both credential modes use the same wire format, scoped receipts and group history decoder. A send body goes to the CLI on standard input. A process timeout or malformed send result leaves an unknown outcome. An authorization error such as 230027 blocks reads, including local replay. The app needs the tenant permission `im:message.group_msg` for group history even if it can create a group and send to it.

## Desktop provider settings (#359)

The [Settings host](client-console.md#settings-and-connection-profiles-359) requests provider field descriptions and supplies one bounded configuration over a private pipe. Slack checks the workspace identity and channel history. Feishu checks a named bot profile or app secret and group history. Both tests read one page without creating a local cursor or posting. Neither check promises write permission. External rooms reuse the manual mailbox and its request IDs. No desktop selection changes an existing MCP binding.

### Slack CLI installation

An owner may pair a local Slack CLI project with one workspace, bot app and room using a private authorization file in `~/.teamup/cli/`. The renderer can reference the app ID only. The host resolves the trusted directory, verifies the pairing and directly invokes the installed Slack CLI for identity, history and posting. Never accept an executable or project directory from room content, IPC callers or Settings. Use exactly one credential source. The CLI owns authorization. Its API command accepts the message as a JSON argument, so use this mode only with synthetic test text on a trusted local machine. Prefer a bot token for other data.

### Unified Client verification

On 2026-12-17 on an Apple silicon Mac, two separate stdio MCP processes with distinct session metadata used the same trusted installation per provider. Both saw all 49 standard tools. Each registered, listed its configured room, sent an addressed synthetic ping or reply, repeated the send with the same ID, polled the other session’s notifications and read history. The authenticated Workspace showed two sessions and one room in each run. The macOS shell displayed the Feishu exchange and the Windows Electron shell running on macOS displayed the Slack exchange. This used one bot per provider and does not establish Windows OS, cross-machine or automatic wake behavior.

To reproduce, follow the [Workspace setup](../tutorials/external-chat.md#use-workspace) with two sessions in a dedicated test room. Compare the message IDs after retries and reopen the room in Workspace. Run `pytest -q tests/client/shared/src/teamup_client/test_room_backend.py tests/plugin/mcp/test_external_chat.py` for isolated IPC, credential and Console checks.

### Room arrivals

A [native arrival](client-server-v1.md#room-arrivals-279) maps to a `member_joined` change. Conversation and author identify the room and joiner, text carries the untrusted role snapshot and `recipient_membership_id` identifies the recipient generation. Group-only transports without an authoritative membership feed do not produce arrivals. The common workflow never infers them from message content.

Verified on macOS arm64 with Python 3.13 using `pytest -q tests/integration/test_member_arrival.py tests/server/src/teamup_server/test_member_joined_notices.py tests/client/shared/src/teamup_client/providers/test_native.py tests/client/shared/src/teamup_client/test_delivery.py tests/contract/backend_parity`. The native integration starts disposable Server, Client and MCP peers. It covers offline arrival, reconnect, restart and membership replacement. The adapter checks use simulated transport responses. They establish that text cannot impersonate an arrival, not that provider groups implement membership events.

### Profile restriction for private operations

An authenticated Client authority profile accepts an optional JSON boolean `secure_private`. Omission preserves existing behavior. False disables the private capability at startup across MCP and Console. True never enables a private path for a group-only transport. Successful binding status reports the effective capability. Disabled profiles suppress invitation discovery, private notification hints, DM wake and private Console sessions. The same private denial rule applies before any upstream request for a validated explicit private operation. Room IDs alone do not identify visibility. The serving authority must exclude existing private rooms on restricted deployments.

For a profile that disables private data, a designated authority can attest to public-only rooms after verifying its durable state at startup and enforcing the restriction on writes. Without that assurance, the restricted profile cannot safely distinguish existing private memberships by opaque room ID. It withholds room-scoped requests, mixed inbox activity and Console sessions until reconfigured. Ordinary Native profiles remain unchanged.
