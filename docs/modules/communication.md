# Client communication interfaces

The shared Client consumes [communication.py](../../client/shared/src/teamup_client/communication.py) in process. The composition root supplies the native implementation from [providers/native.py](../../client/shared/src/teamup_client/providers/native.py). See the [architecture](../architecture/communication-backends.md) for the extension model. This extraction preserves the [MCP and IPC](mcp-client-v1.md) and [Server](client-server-v1.md) contracts.

## Supported providers

`main` supports one provider, TeamUp Native. Slack and Feishu were experimental. The owner paused them, and their code is archived on [`archive/slack-feishu`](https://github.com/Jianyu010/TeamUp/tree/archive/slack-feishu), created from `main` at `96698d61`. The Client no longer contains them.

| Area | On `main` |
| --- | --- |
| Shared collaboration core, bound operations and Native provider | Stay. Native behavior does not change. |
| Backend contract suite | Stays and runs every Native case. |
| Slack and Feishu adapters, settings forms, live tests and tutorials | Removed. |
| Modules that only those adapters used, including the external room, fold and designated authority paths | Removed. |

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

The evidence declaration is a property of the read call: `Page` carries `order`, one of `contract_newest_first`, `timestamp` or `none`, and each `Change` carries an optional `ordered_at`, an integer number of microseconds, that only a provider guaranteeing a timestamp supplies. The declaration defaults to `none` for any reader that does not declare evidence, so such a reader claims no ordering, and page position is evidence only under `contract_newest_first`. A shared consumer never compares opaque references to decide which change is newer. Native declares `none`. Its event IDs are ordered by the Server, as the next section describes.

## Native specialization

- The coordinator validates the IPC request and captures the binding. The adapter submits through the existing durable room command service where configured. Only an explicit unsupported result before dispatch permits a direct send. Preserve the wake reply ID, request ID and native IPC response. Errors propagate unchanged. Never switch paths on an error. The durable service owns retries and receipt reconciliation. Transport failures on sends use the classification below.
- The adapter pages the authorized inbox by increasing event ID, starting at zero on each drain. A continuation is temporary. The Server retains unacknowledged events. Older servers may reject the room departure filter, in which case the reader retries without it. Every read and acknowledgment uses the revision-checked request supplied by the coordinator. The Server's `/inbox` returns strictly increasing event IDs, and the reader enforces `event_id > after` on every row. A repeated, non-increasing or malformed event ID is refused with `unavailable` and the read returns nothing. `unavailable` is retryable, so in the production watch loop a permanent Server ordering violation retries with the coordinator's backoff, capped at 5 seconds, until the Server state changes or the process restarts. Moving this guard to a terminal history code would be a separate compatibility change.
- The inbox consumer handles one drain in slices of at most 10 pages, which is 1,000 events at the Native page size (#578). The bound exists because the watch loop does its other duties only between runs of reading: it notices a closed signal stream, reconnects after a task reminder or room notice watcher fails, and gives cancellation, shutdown and other sessions a turn. Without a bound, a Server or fault that keeps returning full pages kept one run going without end and those duties never ran. The limit bounds one uninterrupted run and never the size of a backlog.
- A slice that ends on a page with a continuation is followed by the next slice at once, without waiting for a signal, after the consumer has given other tasks a turn. The next slice passes that continuation back to the same reader, so it continues after the last event the consumer handled and acknowledged. Within a drain, events are handled in increasing event ID order, none is read twice and none is skipped, and the `event_id > after` guard applies across slices exactly as it does across pages. The continuation only ever covers handled events: a slice ends after its last page is stored and acknowledged, and a failure inside a slice discards the continuation, so the next drain starts at zero and rereads whatever the Server still retains. A drain is complete only when a page arrives without a continuation.
- A change signal that arrives while a drain is still continuing is kept, not consumed by the next slice. It can announce events below the continuation, for example events the Server reveals when the member acknowledges a room's board, and only a drain from zero reads those. So after the last slice, a kept signal starts a new drain from zero.
- A Server that never stops returning full, advancing pages is not an error. The Client keeps reading it slice by slice, at the speed its requests complete and with no added delay, for as long as the stream stays open, and it performs the duties above between slices. There is no limit on the total.
- The catch-up step runs once per connection, after the first drain reaches its last page, and never after a slice that leaves events unread. If the stream closes, a request fails or the task is cancelled before that, no catch-up is recorded on that connection and the catch-up owner keeps what was counted so far. The first drain of the next connection continues that count, as [Catch-up prompt](member-liveness.md#catch-up-prompt) describes.
- Compatibility: slicing changes no public interface, wire request, acknowledgment or checkpoint format, and needs no Server change. A backlog that fits in one slice is handled exactly as before. A larger backlog is delivered in the same order with the same acknowledgments; the only visible differences are the turns between slices and that a stream which closes during a larger backlog returns to the supervisor at the first slice boundary at which the close has been observed, normally the end of the current slice, instead of after the whole backlog. The consumer checks before and after the turn it gives other tasks; a close that is still being processed at that point is seen at a later boundary.
- Changes distinguish ordinary messages, mentions, DMs and departures. The native reader validates directed message identity and departure room IDs. Ordinary events may provide partial metadata. System messages do not count toward catch-up. The Client stores directed notices and departures before acknowledgment. Ordinary messages can be acknowledged in batches. A missing event is already gone. A missing batch endpoint or changed board access falls back to individual authorization checks.
- Every SSE line refreshes contact. Only a completed `inbox_changed` frame with data signals work. Closing the stream releases waiting consumers. Task reminders and room notices keep their own APIs.

### Native send failure classification (#417)

Native send operations classify transport failures by what the Client can prove about transmission: `not_sent` for proven non-transmission and `outcome_unknown` for every failure that is not proven unsent. The classification covers the direct `MessageSender` send, the legacy `POST /v1/rooms/{room_id}/messages` and `POST /v1/dms/{dm_id}/messages` routes, and durable `POST /v1/room-commands`.

- `not_sent` is returned only when no request bytes could have been written: the local transport is not ready, connecting to the configured local forward socket fails, the request is waiting for a pooled connection and none becomes free for 4 seconds (`PoolTimeout`), or the HTTP client cannot establish its connection before writing a request (`ConnectError`, `ConnectTimeout`). A retry with the same request ID and identical body is permitted; Server idempotency commits at most one effect. Once a local forwarder has accepted a connection, every later failure is `outcome_unknown`: the forwarder proves nothing about upstream acceptance.
- `outcome_unknown` is returned for every failure after dispatch may have begun: `WriteError`, `ReadError`, `ReadTimeout`, `RemoteProtocolError` (including a stale keep-alive connection that fails on reuse), connection reset, malformed, empty or non-object successful responses, and every HTTP response that does not carry a defined Server error code (including 502, 503 and 504 from a proxy). No automatic resend follows an unknown outcome, including the Client's reconnect queue for durable commands.
- Only a 4xx response carrying a Server-defined error code keeps that code unchanged. Any non-4xx status (including 3xx and 5xx, whatever its JSON body says) and any 4xx with an undefined or malformed code become `outcome_unknown`; a durable command with such a response stays `command_outcome_unknown` and is never recorded as a definitive rejection. A member-authenticated 401 maps to `not_registered` only when its body is a Server envelope with a defined code; malformed, empty or HTML 401 responses are `outcome_unknown`. On the durable path a Server-defined rejection on the first attempt (no prior dispatch, valid envelope) is a definite pre-commit rejection (`reject_command`); after any uncertain attempt, a later denial keeps the row unknown or blocked and never releases it. Legacy `unavailable` remains for reads and operations that do not send, and for direct sends only where an older path cannot prove the phase; a caller receiving `unavailable` for a send must treat it as unknown and never automatically resend. Send paths never retry automatically. The existing read-only GET retry stays unchanged.
- Authoritative receipt recovery for an uncertain send is the durable `/v1/room-commands` contract only. A same-operation-ID retry is an explicit authorized idempotent write that may commit the first effect; it is never a read-only lookup and is never sent automatically after an unknown outcome. The Client verifies the captured member and Server generation before trusting recovery. An authenticated same-operation-ID retry returns the original receipt for the same normalized command and `409 conflict` for a different command; compact records and keyed fingerprints are retained for the active member's lifetime within the Server generation, independent of message and Board retention. Current authorization governs recovery: `not_found`, `forbidden`, `server_generation_changed` or an unavailable retry response is never a negative result and never releases the reservation; the durable command stays pending or blocked with an owner-visible reason until the owner resolves it. The durable room-command queue exposes only the local command error codes (`command_not_sent`, `command_outcome_unknown`, `command_blocked`, `command_pending`) and explicit same-key retry. It has no owner abandon or resolve command. If access loss or a rotated generation blocks a pending row permanently, that absence is a known gap tracked under #417; the Client never releases the row implicitly. The legacy direct message route's same-ID retry returns the original message only while the message is retained, so the Client does not treat it as a safe receipt check after `outcome_unknown`; that outcome stays fenced with no automatic resend. The direct adapter keeps no local queue: `outcome_unknown` is returned synchronously to the caller.
- The durable room command service applies the same split. A provably unsent `/v1/room-commands` failure rolls back its dispatch marker with one compare-and-set transaction (`attempts` 1 to 0 only when no receipt, rejection or concurrent attempt exists) and reports `command_not_sent`. A restart or concurrent dispatcher that changed the row leaves it `command_outcome_unknown`. A same-key retry after `command_not_sent` reuses the captured operation ID while the captured Server generation still matches; a rotated generation leaves the command blocked for review and never allocates a new operation ID automatically. Only an intent with no dispatch attempt is eligible for the reconnect queue's single automatic attempt; an unknown command is never resent automatically and needs an explicit authorized same-key retry under the receipt-recovery rules above.

Native numeric identifiers, acknowledgment semantics and wake permissions apply only to the native workflow. A future history reader must document checkpoint lifetime, retention gaps and retry guarantees before use.

## Verification

The native adapter, shared Client, MCP, boundary and contract suites passed on macOS arm64 with Python 3.12.13. The selected integration tests covered two-agent exchanges, offline delivery, polling, catch-up and wake permissions. Run from the repository root with the development environment installed. A short temporary directory keeps Unix socket paths within the macOS limit.

```bash
export PYTHONPATH="$PWD/client/shared/harnesses:$PWD/client/shared/src:$PWD/client/shared/core/src:$PWD/server/src:$PWD/plugin/mcp/src"
.venv/bin/pytest -q --basetemp="$(mktemp -d /tmp/tuc.XXXXXX)/p" \
  tests/client/shared tests/contract tests/test_boundaries.py tests/plugin/mcp \
  tests/integration/{test_loop,test_catch_up_wake,test_poll_fallback,test_room_notice_wake,test_wake,test_wake_readiness}.py
```

This run does not establish native Windows behavior.

## Private transport capability (#398)

The Client returns a boolean `secure_private` in `binding_status` for MCP callers. Native connections provide a private authority path through the trusted local host or HTTPS and report true. This describes transport support only. Each operation still requires current authorization. Treat omission by older Clients as unknown. Never downgrade a private operation to ordinary room text.

When a profile disables private operations (see [Profile restriction](#profile-restriction-for-private-operations)), validated requests for DMs, invitations, invitation-based joins, private retention policy or explicitly private room creation (including linked rooms) fail with `private_transport_unavailable` before any upstream request. Invalid local credentials or malformed requests retain their existing errors. See [Collaboration requirements v1](../architecture/collaboration-parity-v1.md).

## Room arrivals

A [native arrival](client-server-v1.md#room-arrivals-279) maps to a `member_joined` change. Conversation and author identify the room and joiner, text carries the untrusted role snapshot and `recipient_membership_id` identifies the recipient generation. The common workflow never infers an arrival from message content.

Verified on macOS arm64 with Python 3.13 using `pytest -q tests/integration/test_member_arrival.py tests/server/src/teamup_server/test_member_joined_notices.py tests/client/shared/src/teamup_client/providers/test_native.py tests/client/shared/src/teamup_client/test_delivery.py tests/contract/backend_parity`. The native integration starts disposable Server, Client and MCP peers. It covers offline arrival, reconnect, restart and membership replacement.  The adapter checks use simulated transport responses. They establish that message text cannot impersonate an arrival.

## Profile restriction for private operations

An authenticated Client profile accepts an optional JSON boolean `secure_private`. Omission preserves existing behavior. False disables the private capability at startup across MCP and Console. True is the default. It cannot create a private path that the connection does not already provide. Successful binding status reports the effective capability. Disabled profiles suppress invitation discovery, private notification hints, DM wake and private Console sessions. The same private denial rule applies before any upstream request for a validated explicit private operation.

A Native profile that disables private data cannot reach any room. The Client cannot tell a private room from a public one by its opaque room ID, and nothing attests which rooms are public. It therefore withholds room-scoped requests, mixed inbox activity and Console sessions until the profile is reconfigured. Profiles that leave `secure_private` unset are unchanged.
