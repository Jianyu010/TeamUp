# External history checkpoint and replay (#415, #398)

This contract extends [Client communication interfaces](communication.md) for the external room pilot and settles the ordering and replay decisions the core ordering fix implements (issue #415, task #30). See [Collaboration parity v1](../architecture/collaboration-parity-v1.md) and [Backend parity evidence](../architecture/parity-evidence.md). This change is documentation only: it carries no production code and no test change.

## Scope and constraints

The contract covers external providers only, that is the `Mailbox` composition in [_external.py](../../client/shared/src/teamup_client/_external.py) over a `HistoryRoom` adapter from [communication.py](../../client/shared/src/teamup_client/communication.py). Native keeps its own adapter-level conformance cases and no `monotonic_sequence` evidence kind is added. Issue #459 adds three Native supporting cells, recorded under the Native provider declaration below, for Native event-ID monotonicity and drain coverage with `order none`; they are not a Native ordering parity claim. Moving the native repeated-id refusal from `unavailable` to a defined history code changes a production error code, is out of scope here, and needs #417 coordination and a compatibility note, because `unavailable` is retried and a history code is terminal.

Three constraints hold across every decision below.

- Existing group-only profiles stay functional. Registration, binding, posting, receipts and reads keep working on the adapters as configured.
- An adapter that cannot support ordered incremental sync makes no ordering claim. It keeps today's best-effort behaviour and the status output reports `ordering: unsupported`, so no adapter presents page position as evidence the provider does not promise.
- Native errors are unchanged. This contract adds no native error code and removes none.

## Contract paths

These paths are the implementation boundary for task #30. The fix implements this contract and nothing outside it.

| Path | Role |
| --- | --- |
| `docs/modules/history-checkpoint.md` | This contract: checkpoint, evidence, head, window, late rows, duplicates, refusals, `order none`, concurrency and display order |
| `docs/modules/communication.md` | Public-interface change: the evidence declaration is a property of the read call on `Page`, each `Change` carries an optional `ordered_at`, and the declaration defaults to `order none` for any adapter that does not declare it |
| `docs/architecture/collaboration-parity-v1.md` | Verification note for the ordering and replay cases |
| `docs/architecture/parity-evidence.md` | Gate evidence note, including the `concurrent_read` row that changes with the implementation |
| `docs/modules/README.md` and `docs/modules/README.zh-CN.md` | Module index rows for this contract |

The implementation these paths govern is the `Mailbox` and the Slack and Feishu adapters named above. The lead, as delegated lead for the affected adapter and Mailbox contracts, recorded the agreement to the public-interface change in room msg-62336 and to the refusal wording in room msg-62395.

## Checkpoint

The checkpoint is one opaque provider reference normalized to text, plus a local sequence, per conversation. References are never compared for ordering.

The adapter normalizes the provider reference to text, so the Slack `ts`, the Feishu `message_id` and a native event id all persist as text. The local sequence is the ascending integer the `Mailbox` assigns when a row is stored. The reference is an identity only: no code compares two references to decide which row is newer.

## Ordering evidence

The evidence declaration is a property of the read call: each `Page` carries `order`, one of `contract_newest_first`, `timestamp` or `none`, and each `Change` carries an optional `ordered_at` only where the provider guarantees one; page position is evidence only under `contract_newest_first`, and a call that declares nothing defaults to `none`.

- `contract_newest_first` means the provider contract promises that each page is newest first. Only then is the position of a row inside a page evidence.
- `timestamp` means the provider guarantees a per-row timestamp and the adapter normalizes it into `ordered_at`, an integer number of microseconds. The shared core compares integers and never compares reference strings.
- `none` means the call declares no evidence. It is the default for any adapter that does not declare evidence.

## Head

For a call that declares evidence, the head moves only to a row that is newer by evidence, never regresses, and an `order none` row cannot move it. The head compare-and-set stays, and a non-TeamUp row can still move it, as today.

The compare-and-set is the existing check that the stored head still equals the value read at the start of the scan before the rows and the new head are written together. A row that does not parse as a TeamUp envelope is still eligible to move the head, which preserves current behavior. An `order none` row here is a row that carries no evidence inside a call that declares evidence, for example a row whose timestamp is missing. An adapter that declares no evidence is outside this rule and keeps today's best-effort head, as the `order none` section states.

## Lookback window

Each adapter declares a lookback window as a row count, defaulting to one provider page; the scan reads at most that many rows behind the stored head, and rows behind the window are not seen, which is a documented limit rather than an error.

A window-edge test pins the boundary: a row just inside the window is inserted, and a row just outside it is not.

## Late rows

Within the window the scan continues past the stored head. A row older by evidence is inserted without moving the head and its mention is recorded, so late mentions are never lost. A row newer by evidence positioned behind the boundary is a detectable regression: refuse with `history_gap` and leave the cursor unchanged.

## Missing timestamps

A missing timestamp is not an error. The row carries no `ordered_at`, so it cannot move the head unless the call declares `contract_newest_first`.

## Ties

Equal evidence with different references orders by the adapter's declared tiebreak and does not move the head.

## Duplicates and edits

The first stored row wins: a repeated reference with a different author is an anomaly and is refused, while a repeated reference with the same author and different content is an edit that keeps the first-stored content, records an edit counter, and refuses nothing.

Content refresh is out of scope. The stored body is never replaced after the first insert, and the edit counter is local bookkeeping rather than a new delivery.

## Refusal state and re-baseline

A refusal stores a state of code, reference and time that the status output surfaces, nothing auto-rebaselines, and the owner has exactly one explicit re-baseline action, which is itself tested.

The re-baseline action clears the refusal state and then rescans from the stored head, so every mention since the old head is delivered. For `duplicate_reference` and for a row newer by evidence positioned behind the boundary, it acknowledges the anomalous reference, so later scans skip it. For a stored head that is no longer found, the owner chooses the explicit skip mode, which moves to the provider's current newest row and records the skipped range in the status output. Skip is a parameter of this one action, not a second action.

The status output shows the acknowledged references, and that is how a sticky duplicate refusal ends: the refusal holds until the owner acts.

An invalid_page refusal that carries a reference is an adapter defect. The status output reports requires: adapter_fix. Re-baselining before the adapter is fixed re-refuses on the same row and stores a fresh refusal. After an adapter fix, the owner's single re-baseline action clears it as usual. The reference is not acknowledged, because the row is malformed, not anomalous. The lead, as delegated lead for the affected adapter and Mailbox contracts, recorded the agreement to this sentence in room msg-62395.

A page is applied atomically. A refusal rolls back the whole page, applies no other row from it, and leaves the cursor unchanged. The refusal state is written in its own transaction after the rollback, so the state survives it.

Display order follows the same decision. The Console shows the timeline by local sequence, which is arrival order and not chronological, and a late mention is delivered once and an earlier cursor does not mark it delivered. Because a late row receives a new, higher local sequence, a cursor already returned to a caller can never cover it, and the mention is delivered on the next read.

## `order none`

For an adapter that declares no evidence, the contract keeps today's head-based incremental behaviour, explicitly labelled best-effort with no ordering claim, and the status output reports `ordering: unsupported`. The `Mailbox` stores the first row of the first page as its head, exactly as it does today. The scan reads that page and stores the rows it has already read behind the head on the head's page, so a duplicate or an edit among them is handled by the duplicate and edit rules; it does not continue past the stored head, so rows on later pages are not seen. That is not an ordering claim. Rows that arrive behind that head on a later page may be missed, which is the documented limitation of `order none` and the reason the late-row, head-regression and window rules do not apply to it. The lead, as delegated lead for the affected adapter and Mailbox contracts, recorded the agreement to this amended text in room msg-62415.

## Provider declarations

### Slack

Slack declares `contract_newest_first` for the `oldest`/`latest` form, which the adapter reads; the plain cursor form is not used and stays `order none`.

The vendor page is <https://docs.slack.dev/reference/methods/conversations.history>, fetched 2026-12-19. Under **Pagination by time** it states: "The `messages` array contains up to 100 messages between the `oldest` and `latest` timestamps. The most recent messages in the time range are returned first." Under **Message types** it states: "All messages have both a `type` and a sortable `ts`". Under **Retrieving a single message** it states: "You'll need a message's `ts` value, uniquely identifying it within a conversation."

The `oldest`/`latest` form carries a boundary fixture. With `latest` set at the stored head and `inclusive` true, the provider returns the head row itself, as the page's typical response with `latest` and `inclusive` specified shows, so the adapter must drop or dedupe that row. Switching the adapter requires a fixture that pins this inclusive-boundary behavior and shows that the head row is not inserted twice and that the head does not move.

The adapter walks by `latest` alone with `inclusive` true: the first page omits `latest` and lets the provider apply its own default, every continuation sends `latest` at the boundary the previous page ended on, and the boundary row the provider returns again is dropped or deduped. No request ever carries a `cursor`: the provider's `next_cursor` is never stored, never returned and never sent, and the continuation token stays the boundary `ts`. A page that makes no progress behind the boundary it asked for is refused with `history_gap`. The lead, as delegated lead for the affected adapter and Mailbox contracts, recorded the agreement to this paragraph and to the decision table below in room msg-62617, with the corrections in room msg-62618 and room msg-62624.

| Page or walk condition | Decision |
| --- | --- |
| `has_more` is the boolean `true` | The walk continues, whatever `next_cursor` holds |
| `has_more` is the boolean `false` | The walk ends, even with a non-empty `next_cursor` |
| `has_more` is absent or null | It is read as absent, and the two hints below decide |
| `has_more` is present and not a boolean, for example the string `"true"`, `0` or `1` | `invalid_page`, cursor unchanged |
| `next_cursor` is absent, null, an empty string or a non-string non-null value | It never vetoes `has_more` true and never refuses a page |
| `response_metadata` is absent, null or not an object | It carries no hint and never refuses a page |
| `has_more` is absent and `next_cursor` is a valid non-blank string | A hint that more history exists, so the walk continues. The hint is never stored, never returned and never sent |
| `has_more` is absent and the raw row count is at the requested limit | A full raw page, counted before the inclusive duplicate row is dropped, so the walk continues |
| Not more, and the stored head was not seen | `history_gap`, head unchanged. The one exception is a first baseline with no stored head |
| A boundary-only page that advertises more | `history_gap` |
| A walked `ts` that is not strictly older than the asked boundary, or a page that does not advance | `history_gap`, head and references unchanged. The comparison reads integer microseconds and never a float |
| A stored head not found within the page cap | `history_gap` |
| A malformed page or row shape | `invalid_page`, cursor unchanged |
| A page advertising more whose last `ts` is not decimal seconds | `invalid_page`, cursor unchanged. An unvalidated reference is never sent as `latest` |
| A required continuation `ts`, or a supplied `latest`, that is not valid decimal seconds | `invalid_page`, cursor unchanged. An unvalidated reference is never sent as `latest` |

Slack `ts` is declared as timestamp evidence, normalized in the adapter to an integer number of microseconds from its decimal seconds with microsecond digits. The shared core never compares the reference strings. An edited Slack message keeps its `ts`, so a repeated reference with the same author is an edit under the duplicate rule and must not be refused.

### Feishu

Feishu declares `order none`, so the status output reports `ordering: unsupported` and no ordering claim is made. The adapter sends `sort_type=ByCreateTimeDesc`, but the guarantee, the tie order and the `create_time` resolution are unverified, and the reference page could not be read; [Backend parity evidence](../architecture/parity-evidence.md) records what would change that.

### Native event-ID monotonicity and drain coverage, `order none`

Native declares `order none`. The Server `/inbox` contract returns strictly increasing event IDs, and `NativeInbox` enforces `event_id > after` on every row: a repeated, non-increasing or malformed `event_id` is refused with `unavailable`, and the read returns nothing. `Page.order` stays `none` and `Change.ordered_at` stays `None`; no `monotonic_sequence` evidence kind is added and no Native production error code changes.

The production consumer is the `main.py` wiring: `build_coordinator` builds the `Coordinator` with `NativeInbox` as its `inbox_reader`, and `Coordinator.watching_inboxes()` starts the drain. Native does not use the `Mailbox` composition. Issue #459 adds three supporting cells: the production-path drain cell `test_ordering.py::test_v1[native-late_row]`, the adapter-level duplicate-refusal cell `test_ordering.py::test_v1[native-duplicate_reference]`, and the strict adapter-level twin `test_reordered_history.py::test_v1[native-reordered_history]`. Their only fixture seams are `httpx.MockTransport` at the HTTP transport layer and a temporary notice store; they substitute neither `inbox_reader` nor `NativeInbox`. They support the verdict `n/a by declaration`, like Feishu, and make no Native ordering parity claim.

Residual: `unavailable` is retryable. In the production watch loop a permanent Server ordering violation therefore retries with the coordinator's backoff, capped at 5 seconds, until the Server state changes or the process/profile restarts. Moving the guard to a terminal history code is a separate compatibility change and is not part of this contract.

## Concurrency

Syncs are serialized per mailbox with a lock timeout and cancellation safety, the loser retries once after re-reading the first page, the cross-process guard (`BEGIN IMMEDIATE` plus the head compare-and-set) stays, and `concurrent_read` remains when the retry cannot proceed.

The merged gate case `concurrent_read` changes to: both syncs succeed, exactly one applies the rows, the timeline holds one row per reference, and the head is unchanged. Its evidence row in [Backend parity evidence](../architecture/parity-evidence.md) changes in the same implementation change.

## Adapter responsibilities

| Responsibility | Requirement |
| --- | --- |
| Reference type and normalization | The adapter states the provider reference type and normalizes it to text. The reference is opaque and is never compared for ordering. |
| Newest-first promise | The adapter declares, per call, whether the provider contract promises newest-first pages. Silence means `none`. |
| Timestamp normalization | Where the provider guarantees a timestamp, the adapter normalizes it into `ordered_at`, an integer number of microseconds. The shared core never parses a reference. |
| Page size and continuation meaning | The adapter states its page size and what a continuation token means, including whether a token can repeat or expire. |
| Lookback window | The adapter declares the row count read behind the stored head, defaulting to one provider page. |
| Authorization | Every read and post re-checks current authorization at the provider. Authorization is never inferred from a checkpoint, a display name or room content. |
| Row validation and refusal codes | The adapter validates each row and raises only the codes below. It never exposes provider payloads or credentials. |

## Error codes

The new code `duplicate_reference` is agreed: the lead, as delegated lead for the affected adapter and Mailbox contracts, recorded that agreement in room msg-62336 to the defaulted page `order` and change `ordered_at` fields and to the external `duplicate_reference` refusal, with no Native error change. The status field `ordering: unsupported` is not an error code; it never fails a sync.

| Code | Raised when | Terminal or retried |
| --- | --- | --- |
| `history_gap` | The stored head is not found within the page cap and continuation, a continuation repeats or exceeds the page cap, or a row newer by evidence is positioned behind the boundary | Terminal. The page is rolled back, the cursor is unchanged and the refusal state is stored. An automatic retry repeats the same gap. |
| `invalid_page` | A page is malformed, including a row for another conversation, or contradicts the declared evidence. A missing or unusable hint field is not a malformed page. | Terminal. The page is rolled back, the cursor is unchanged and the refusal state is stored. |
| `duplicate_reference` | A stored reference reappears with a different author | Terminal and sticky. It is an anomaly that needs the owner's re-baseline, not a retry. |
| `concurrent_read` | The head compare-and-set fails after the loser's single retry | Retried once by the loser after re-reading the first page, then terminal for that call. |

A history code is terminal while `unavailable` is retried, which is why moving the native repeated-id refusal needs #417 coordination and a compatibility note.

## Tests

The preserved strict regression `tests/contract/backend_parity/test_reordered_history.py`, held on branch `feat/415-reordered-history-regression`, joins the gate with the fix. It must never be marked skip, xfail or expected-failure. Issue #459 adds the three Native supporting cells recorded under the Native provider declaration above; they are gate-counted under `ORDERING_V1` and make no parity claim.

New cases:

- A late row after the boundary is inserted without moving the head, and its mention is recorded.
- A row newer by evidence behind the boundary is refused with `history_gap`, and the cursor is unchanged.
- A head-regression attempt leaves the head where it was.
- A burst larger than one page still finds the head.
- A missing-timestamp row carries no `ordered_at` and is not an error.
- Two Slack `ts` values that differ only in the last digit order correctly as integers.
- A tie with different content orders by the declared tiebreak and does not move the head.
- A duplicate reference with a different author is refused, and the refusal rolls back the whole page, applies no other row and leaves the cursor unchanged.
- An edited row inside the window, on both providers, keeps the first-stored content, records an edit counter and refuses nothing.
- The window edge: a row just inside is inserted and a row just outside is not.
- The refusal-then-rebaseline path: the refusal state is stored and surfaced, and the single owner action clears it, rescans from the stored head, records the anomalous reference as acknowledged and shows it in the status output.
- The explicit skip mode of that same action: for a stored head that is no longer found, it moves to the provider's current newest row and records the skipped range in the status output.
- The refusal state is written in its own transaction after the rollback and persists across a restart.
- An `order none` provider keeps today's best-effort head, claims no ordering and reports `ordering: unsupported`.
- The concurrent-read retry: both syncs succeed, exactly one applies, one row per reference, head unchanged.
- The Slack inclusive-boundary fixture: with `latest` at the stored head and `inclusive` true, the head row is not inserted twice and the head does not move.

Existing cases that must stay green are the v1 transport set (`send`, `expired`, `throttle_retry`, `lost_ack`, `addressed`, `arrival_spoof`, `private_denial`) and the v2 fault cases that do not depend on ordering (`disconnect`, `duplicate_history`, `dropped_ack`, `restart_retry`, `revoked`, `private_send_no_leak`, `continuation_loop`). Two cases change with the implementation: `concurrent_read` changes as stated above, and `duplicate_ref_first_wins` changes because a different author is now refused rather than tolerated; the changed case must assert that the refusal rolls back the whole page, applies no other row and leaves the cursor unchanged. The native variants of the duplicate and continuation cases stay on the adapter's own guard.

## Limitations

- Slack newest-first is uncontracted for the plain cursor form, and cursor stability across reads is unknown.
- The Feishu `sort_type` guarantee, tie order and `create_time` resolution are unverified, and the reference page could not be read.
- The Slack adapter normalizes `ts` into `ordered_at` as an integer number of microseconds; the Feishu adapter declares `order none` and carries no timestamp.
- The native `Mailbox` composition used by the parity fixtures is a fixture, not production native.
- An `order none` adapter may miss rows that arrive behind its best-effort head.
- The preserved regression asserts a final local order that is chronological after a late row, which this contract does not promise, because local sequence is arrival order. When the case joins the gate, that chronological-order assertion is replaced by an assertion that the late row's local sequence is greater than the head row's, while the no-duplicate, late-row-inserted and no-head-regression assertions stay.
- The preserved regression now has a Native cell (`test_reordered_history.py::test_v1[native-reordered_history]`, issue #459) on `NativeInbox.read_changes` directly: an ascending page is returned in event-ID order with `order none` and no `ordered_at`, and a reordered or repeated event ID is refused with `unavailable` with no partial changes. It adds no `monotonic_sequence` evidence kind and makes no Mailbox `history_gap` or `invalid_page` claim; it is supporting evidence for the `n/a by declaration` verdict.
