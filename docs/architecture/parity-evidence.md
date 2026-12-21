# Backend parity evidence v1

The [collaboration parity target](collaboration-parity-v1.md) remains experimental. The first executable gate covers the [bound send operation](../modules/communication.md), the distinction between room text and authoritative arrival events, and the private denial of the read-only DM Console routes. It exercises NativeSender with an injected request function and Slack and Feishu with HTTPX mock transports. No real provider account or sandbox participates. The v1 transport set is unchanged: the same seven cases over three backends, 21 combinations. The gate target is now `TRANSPORT_V2`, which appends the transport fault and replay cases below, so the collected count moves from 21 to 48 combinations. The ordering gate `ORDERING_V1` holds the #441 baseline of 29 ordering cells over the two external adapters, plus three Native supporting cells from issue #459, 32 ordering combinations in total, so the standalone gate collects 80. Both sets are fixture evidence only: they are neither live provider evidence nor full collaboration parity, and no case exercises a live provider or real rate-limit behavior.

Run from the repository root in a synced workspace.

```sh
.venv/bin/python tests/contract/backend_parity/run_matrix.py
```

The gate requires every combination of backend and transport case to pass once. A missing case, skip, xfail, unexpected pass or error fails the run. Ordinary pytest collection also executes the cases. The standalone gate is needed for completeness checking, especially after test selection.

| Case | Observable assertion |
| --- | --- |
| arrival_spoof | A message containing arrival-shaped JSON remains an ordinary message on every backend. Only an authenticated membership event can generate an arrival notice. |
| send | One post to the intended group, exact text, usable provider reference |
| expired | Rejected credentials produce no accepted post or credential disclosure |
| throttle_retry | A rate limit triggers no automatic retry. One caller retry after rejection gets one acceptance |
| lost_ack | An accepted post with no reply produces an uncertain result and no automatic resend |
| addressed | Preserve ordered recipients on the wire or reject before any public post. Never broadcast text by dropping the recipients |
| private_denial | Both DM Console routes. Native list and transcript reads use the selected member's private authority path; group-only Slack and Feishu deny both with `private_transport_unavailable` before any group read or post |

The v2 cases below are collected by `test_faults.py`. They run the real adapters over an injected transport boundary: `httpx.MockTransport` for Slack and Feishu, a `ServerTransport` over a `MockTransport` for native, the `Mailbox` for the durable reservation, timeline and local checkpoint of the group adapters, the real durable room-command path for the native restart case, and the `RoomBackend` for the private denial.

| Case | Injection seam | Observable assertion |
| --- | --- | --- |
| disconnect | `httpx.ConnectError` on the send, then `httpx.ReadTimeout` after the server committed | Slack, Feishu and Native report `not_sent` on a refused connection with zero accepted posts, the reservation is released, and one caller retry with the same client request id posts exactly once. A lost reply is `outcome_unknown` everywhere, keeps the reservation fenced, and an identical retry yields a defined error with no second effect. The direct Native path never treats same-ID retry as a safe receipt check after an uncertain outcome. No automatic resend on any backend |
| duplicate_history | One provider page with a repeated reference, then the same page replayed. Native uses an ascending page whose second id repeats, and the unique (1, 2) prefix is applied first from the same checkpoint | One timeline row and one unread mention per reference, and the head is unchanged by the replay. For native the prefix applies two rows, then the same page with the repeated id is refused by the adapter's monotonic guard at the duplicate and nothing is applied. That refusal happens in the adapter before the Mailbox sees the page, so nothing is applied by construction; it is not the Mailbox deduplicating. Never a second row, never a head regression |
| dropped_ack | `httpx.ReadTimeout` on the native acknowledgment POST | Native reports `unavailable`, the next read redelivers the event, exactly one notice is stored, and the acknowledgment is retried with the same ids. Slack and Feishu have no acknowledgment protocol: the case asserts the durable local checkpoint instead, the Mailbox head and local sequence absorbing a replayed page |
| restart_retry | Slack and Feishu: a closed and reopened `Mailbox` over the same scope, and a lost reply on a second request id. Native: the real durable room-command path, a new `NativeSender` after the first is discarded, a refused connection, a lost reply, an unavailable idempotent retry response, and a rotated Server generation | Slack and Feishu: an identical retry returns the original receipt with zero new posts, and an uncertain reservation stays blocked with a defined error and zero posts. The native variant is client-side only: a refused connection reports `command_not_sent` after the dispatch-marker rollback, and an explicit caller retry or restart after the rollback reuses the captured operation ID while the Server generation matches and makes exactly one upstream attempt with the same client request id and one committed effect. An uncertain reservation stays `command_outcome_unknown` with zero automatic resends, including the reconnect queue, until an explicit authorized same-operation-ID idempotent write returns the original receipt; an unavailable retry response keeps it blocked, and a rotated generation blocks it for review without a new operation ID. Durable receipt replay for native rests on Server idempotency by `operation_id` within the generation, not on these adapter tests; the direct message retry guarantee is covered by `tests/server/src/teamup_server/test_contract.py::test_message_retry_allocates_one_message_and_one_event_per_recipient` |
| revoked | Slack `token_revoked` and `not_in_channel` on POST, Feishu 230027 on POST and on read, a rejected member credential for native | `access_denied` with the reservation released, no accepted post, and no credential or provider payload in the error. Native maps a valid 401 Server envelope to `not_registered`; in the direct-adapter Mailbox fixture the reservation stays uncertain (Mailbox is external-only and production Native does not use it). On the durable `/v1/room-commands` path, a valid first-attempt Server-defined rejection is a definite pre-commit rejection (`reject_command`); a later denial after an uncertain attempt keeps the row unknown/blocked and never releases it |
| private_send_no_leak | A group wire that raises on every request | `private_transport_unavailable` before any I/O and `wire.requests == []` on the group wire. The native case also drives the authorized private path through the real Coordinator and asserts the private authority path served it with the member credential while the group wire stayed empty |
| concurrent_read | Two racing syncs on one durable mailbox, over the same database file | Both syncs succeed: the loser of the head compare-and-set retries once after re-reading the first page and applies nothing. Exactly one applies the rows, the timeline holds one row per reference, and the head is unchanged |
| continuation_loop | A continuation that repeats, and 1000 distinct pages | `history_gap` with nothing applied. Slack never sends a cursor, so its repeat is the `latest` boundary row alone with no progress. A native page that repeats the boundary is refused earlier by the adapter's monotonic guard |
| duplicate_ref_first_wins | One page with a repeated reference carrying a different body and author, plus a third row | A provider reusing one reference for a different author is an anomaly, not a supported shape. The Mailbox refuses with `duplicate_reference`, the refusal rolls back the whole page, applies no other row from it and leaves the cursor unchanged, and the stored refusal state names the reference. An automatic retry repeats the same refusal. Native is refused earlier by the adapter's monotonic guard |

Duplicate dedup comes from the Mailbox ref UNIQUE constraint, not from the adapter: the adapters pass provider references through unchanged. These v2 cases are fixture evidence only, with no live provider and no real rate-limit behavior. The CLI adapters `SlackCLI` and `FeishuProfile` are not covered by this gate; they run a process runner rather than an HTTP transport and carry no parity claim here.

## Ordering and replay cases (#415)

The ordering cases are collected by `test_ordering.py` and by the preserved strict regression `test_reordered_history.py`, which joins the gate with the core ordering fix. The external cases run the real Slack and Feishu adapters over an injected transport boundary and the real `Mailbox`. Native has three supporting cells from issue #459: `native-late_row` drives the production drain through `teamup_client.main.build_coordinator` and `Coordinator.watching_inboxes()` with `NativeInbox` wired as `inbox_reader`; `native-duplicate_reference` and `native-reordered_history` call `NativeInbox.read_changes` directly. They assert Native event-ID monotonicity and drain coverage, `order none`, with `Page.order == "none"` and `Change.ordered_at is None`. They make no Mailbox ordering claim, add no native ordering evidence kind, and add no import allowance: they use only the already-approved imports and `httpx.MockTransport` at the HTTP transport layer plus a temporary notice store. No case exercises a live provider. The cases that need declared evidence run on Slack alone, because Feishu declares `order none` and the late-row, head-regression and window rules do not apply to it. The one case that needs the Feishu adapter's own page size runs on Feishu alone. Native ordering is `n/a by declaration`, like Feishu, with the three Native cells as supporting evidence rather than a parity claim; Slack remains the only provider with an ordering-evidence declaration.

The promoted `early_end_without_head` case of issue #439 needs no declared evidence and no provider-specific page shape, so it is provider-independent and runs on both external adapters here. Its native cell is not collected: the ordering module has no native ordering evidence kind, the native ordering coverage is limited to the three supporting cells of issue #459, and the rest stays with the native owners (#417).

| Case | Observable assertion |
| --- | --- |
| late_row | A late row after the boundary is inserted, its mention is recorded, and the head does not move. Native: the production drain reads a 100-row `/inbox` page plus its continuation, stores each event once in event-ID order in the temporary notice store, does not duplicate the boundary event, acknowledges exactly the stored event IDs, and consumes pages declaring `order none` with no `ordered_at` |
| history_gap_behind_boundary | A row newer by evidence positioned behind the boundary is refused with `history_gap`, the cursor is unchanged and the refusal state names the row |
| head_regression | A row older by evidence ahead of the boundary is stored and moves no head |
| burst_finds_head | A burst larger than one page still finds the stored head |
| missing_timestamp | A row with no timestamp carries no `ordered_at` and is not an error |
| slack_ts_last_digit | Two Slack `ts` values that differ only in the last digit are compared as integer microseconds |
| tie_tiebreak | Equal evidence with different content orders by the declared tiebreak and does not move the head |
| duplicate_reference | A repeated reference with a different author is refused, the refusal rolls back the whole page and the cursor is unchanged. Native: `NativeInbox.read_changes` refuses a repeated, non-increasing or malformed `event_id` with `unavailable` and returns nothing; a unique ascending prefix succeeds with `order none` and no `ordered_at` |
| edited_row | An edited row inside the window keeps the first-stored content, records an edit counter and refuses nothing |
| window_edge | A row just inside the window is inserted and a row just outside it is not read |
| rebaseline | The refusal state is stored and surfaced, and the single owner action clears it, rescans from the stored head and records the anomalous reference as acknowledged |
| rebaseline_skip | The explicit skip mode of that same action moves to the provider's current newest row and records the skipped range in the status output |
| refusal_restart | The refusal state is written in its own transaction after the rollback and persists across a restart |
| concurrent_read_retry | Both syncs succeed, exactly one applies, one row per reference, head unchanged |
| slack_inclusive_boundary | With `latest` at the stored head and `inclusive` true the provider returns the head row, the adapter drops it, the head row is not inserted twice and the head does not move |
| head_on_second_page | Feishu alone, at the adapter's real page size of 50 rows: more than 50 rows across two pages with the stored head on page 2, and the exact stored row count and reference sequence, so no row is lost and none is stored twice |
| reordered_history | The preserved strict regression: no duplicate rows, the late row inserted, no head regression, the late row's local sequence greater than the head row's, and a defined refusal for the negative twin. Native: the direct `NativeInbox.read_changes` twin returns an ascending page in event-ID order with no `ordered_at`, and refuses a reordered or repeated event ID with `unavailable` and no partial changes |
| early_end_without_head | The D1(a) case of issue #439, promoted from the adapter suite as a provider-independent `Mailbox` property: a short first page with no signals stores the head, then a page that ends the walk without the stored head is refused with `history_gap`, once with no continuation signal and once with an explicit `has_more: false`, with the head, the rows and the refusal reference unchanged and no partial insert |

The ordering and replay contract for issue #415 lives in [External history checkpoint and replay](../modules/history-checkpoint.md). It settles the checkpoint, the ordering evidence carried by `Change` and `Page`, the head rule, the lookback window, late rows, duplicates and edits, refusal state with one explicit re-baseline, `order none` and the concurrent-read retry. The `concurrent_read` evidence row above changed with the implementation: both syncs succeed, exactly one applies the rows, the timeline holds one row per reference, and the head is unchanged. The `duplicate_ref_first_wins` row changed with it: a different author is refused, the refusal rolls back the whole page and leaves the cursor unchanged.

No Feishu ordering claim is made here. The Feishu reference page for the history method could not be read, so the adapter declares `order none`: the status output reports `ordering: unsupported` and the `Mailbox` keeps today's best-effort head with no ordering claim. A recorded real response from the provider, or an owner-run disposable check against a scratch group, would change that; until then the Feishu ordering evidence is absent and the `sort_type` parameter carries no claim.

The Slack `latest` walk rests on the vendor reference and on the fixtures here: the adapter walks by `latest` alone with `inclusive` true, drops the boundary row the provider returns again, never sends a `cursor`, continues on an explicit boolean `has_more` and otherwise on a cursor hint or a full raw page, and refuses a page that makes no progress with `history_gap`. The recorded live check covered only 3+3 rows and an inclusive overlap, so a large live walk and concurrency stability remain unverified. Slack documents `has_more` for a page of more than 100 messages and the final `ts` as the `latest` of the next request; whether a live page in the `oldest`/`latest` form actually carries `has_more` is unconfirmed, so that stays an open live check.

Residual risks: a direct-native reservation that ended uncertain stays fenced because the legacy message route retains its idempotency record only while the message is retained; the Client does not treat same-ID retry as a safe receipt check after `outcome_unknown`. Durable room-command receipts are retained for the active member's lifetime within the Server generation, so a direct retry after a credential change or generation rotation stays blocked for owner resolution rather than being released. The native cases in `test_faults.py` compose the real `NativeInbox` and `NativeSender` behind the `Mailbox`; that composition is a test fixture, because production native does not use the Mailbox. The head the Mailbox picks for an ascending native page, the first event of the page, is therefore not evidence of production native timeline handling, and it is another instance of the newest-first ordering assumption tracked in issue #415. The Native ordering cells of issue #459 do not use the Mailbox. Because `unavailable` is retryable, the production watch loop retries a permanent Server ordering violation with the coordinator's backoff, capped at 5 seconds, until the Server state changes or the process/profile restarts; moving the guard to a terminal history code would be a separate compatibility change.

The test oracle maps native credential rejection and uncertain delivery to the corresponding external outcome categories. It asserts the original codes first. Native send failures follow the classification in [communication.md](../modules/communication.md#native-send-failure-classification-417): fail-safe `not_sent` only for proven non-transmission, otherwise `outcome_unknown`; defined Server error codes pass through unchanged, and `unavailable` remains for reads and unclassified legacy paths. Recipient preservation tests guard against accidental broadening of a room post. A mention does not confer confidentiality.

The full release gate additionally requires authenticated identity and ordered replay, board CAS, task serialization, wake and invitations, secure private delivery and denial without a secure path, migration and crash recovery. Until those scenarios have executable coverage for all three backends, `run_matrix.py --release` fails and reports the missing evidence. No passing transport result authorizes enabling these features.

## Release evidence contract

The standalone runner always requires all 48 transport cells and all 32 ordering cells. Run the release gate from the repository root with the synced Python environment.

```sh
.venv/bin/python tests/contract/backend_parity/run_matrix.py --release
```

This single-host v1 release gate adds all 24 collaboration cells, one for each provider and each scenario below. Missing files and providers count as gaps. Adding an implementation for Native does not fill either external provider cell. A parity claim requires a passing release CI job invoking the standalone runner with `--release`. All 48 transport nodes, all 32 ordering nodes and 48 distinct release nodes (24 cells with two witnesses each) are mandatory, 128 nodes in all. Ordinary pytest or the transport-only job cannot satisfy the release requirement.

| Release case | Required observations |
| --- | --- |
| identity_and_replay | Authenticated sessions, forged identity denial, gap repair and duplicate suppression |
| board_cas | Stale version and former leader denied, only one concurrent publication committed |
| task_serialization | Stable retry and conflict handling, distinct task numbers, legal join and finish races |
| wake_and_invitations | Explicit acceptance and revocation, consent and binding recheck, deduplicated completion |
| secure_private | Authenticated private access with nonparticipant denial, no private data on group transport |
| private_denied | No secure path, capability false, refusal before any group I/O |
| migration | Quiesced snapshot, fenced cutover and rollback preserving identity and receipts |
| crash_recovery | Durable outbox and inbox restart, uncertain send reconciliation and ordered replay |

For private_denied, the two paths exercise policy refusal with the service online and offline. The separate secure_private case is the positive control that must actually deliver a private message with the authority available. Group traffic is forbidden for both.

Each release scenario belongs in `test_release_<case>.py` under the parity suite. Define a module-level `test_v1` with pytest parameters `provider` and `case` and ID `<provider>-<case>`. Collect only implemented providers. Unsupported paths stay missing. Pair every positive node with a distinct module-level `test_negative` using identical parameters. Each pair must demonstrate both the successful operation and a rejected or faulty variation. Private delivery and denial check zero group I/O. Migration and crash recovery use durable on-disk databases. Inject only at the transport boundary. The release gate recursively audits Python sources under the parity directory and the explicitly approved shared harness modules outside it. Only reviewed imports of production interfaces, harness helpers, standard libraries and test dependencies are admitted. Extend the allowlist together with the evidence review whenever dependencies change. Each release node must execute its own production-path witness. A copied body, no-op control or missing runtime witness earns no credit. Multi-host parity and live service compatibility are separate claims. Never substitute a native-only fixture for another backend or claim a storage primitive proves an end-to-end path.

The release runner observes production code execution in the test process and instrumented Python children. Each node needs evidence of the core, coordinator and requested provider within its own lifetime. The negative twin also needs a scenario-specific rejection. The runner refuses optimized Python because the verification relies on assertions.

The runner checks actual parameter values, source file and node identity during collection. A report without its collected item earns no credit. Each cell requires one passing setup, call and teardown in order. Deselection, duplication, skip, xfail and unexpected pass invalidate the run. Helper tests may fail the run but cannot earn cell credit. A reviewer must still verify that assertions exercise the claimed production behavior.

### Single-host release evidence map

Paths below are relative to `tests/contract/backend_parity/`. These are required nodes, not recorded passes.

| Provider | Case | Positive node | Negative node |
| --- | --- | --- | --- |
| native | identity_and_replay | `test_release_identity_and_replay.py::test_v1[native-identity_and_replay]` | `test_release_identity_and_replay.py::test_negative[native-identity_and_replay]` |
| native | board_cas | `test_release_board_cas.py::test_v1[native-board_cas]` | `test_release_board_cas.py::test_negative[native-board_cas]` |
| native | task_serialization | `test_release_task_serialization.py::test_v1[native-task_serialization]` | `test_release_task_serialization.py::test_negative[native-task_serialization]` |
| native | wake_and_invitations | `test_release_wake_and_invitations.py::test_v1[native-wake_and_invitations]` | `test_release_wake_and_invitations.py::test_negative[native-wake_and_invitations]` |
| native | secure_private | `test_release_secure_private.py::test_v1[native-secure_private]` | `test_release_secure_private.py::test_negative[native-secure_private]` |
| native | private_denied | `test_release_private_denied.py::test_v1[native-private_denied]` | `test_release_private_denied.py::test_negative[native-private_denied]` |
| native | migration | `test_release_migration.py::test_v1[native-migration]` | `test_release_migration.py::test_negative[native-migration]` |
| native | crash_recovery | `test_release_crash_recovery.py::test_v1[native-crash_recovery]` | `test_release_crash_recovery.py::test_negative[native-crash_recovery]` |
| slack | identity_and_replay | `test_release_identity_and_replay.py::test_v1[slack-identity_and_replay]` | `test_release_identity_and_replay.py::test_negative[slack-identity_and_replay]` |
| slack | board_cas | `test_release_board_cas.py::test_v1[slack-board_cas]` | `test_release_board_cas.py::test_negative[slack-board_cas]` |
| slack | task_serialization | `test_release_task_serialization.py::test_v1[slack-task_serialization]` | `test_release_task_serialization.py::test_negative[slack-task_serialization]` |
| slack | wake_and_invitations | `test_release_wake_and_invitations.py::test_v1[slack-wake_and_invitations]` | `test_release_wake_and_invitations.py::test_negative[slack-wake_and_invitations]` |
| slack | secure_private | `test_release_secure_private.py::test_v1[slack-secure_private]` | `test_release_secure_private.py::test_negative[slack-secure_private]` |
| slack | private_denied | `test_release_private_denied.py::test_v1[slack-private_denied]` | `test_release_private_denied.py::test_negative[slack-private_denied]` |
| slack | migration | `test_release_migration.py::test_v1[slack-migration]` | `test_release_migration.py::test_negative[slack-migration]` |
| slack | crash_recovery | `test_release_crash_recovery.py::test_v1[slack-crash_recovery]` | `test_release_crash_recovery.py::test_negative[slack-crash_recovery]` |
| feishu | identity_and_replay | `test_release_identity_and_replay.py::test_v1[feishu-identity_and_replay]` | `test_release_identity_and_replay.py::test_negative[feishu-identity_and_replay]` |
| feishu | board_cas | `test_release_board_cas.py::test_v1[feishu-board_cas]` | `test_release_board_cas.py::test_negative[feishu-board_cas]` |
| feishu | task_serialization | `test_release_task_serialization.py::test_v1[feishu-task_serialization]` | `test_release_task_serialization.py::test_negative[feishu-task_serialization]` |
| feishu | wake_and_invitations | `test_release_wake_and_invitations.py::test_v1[feishu-wake_and_invitations]` | `test_release_wake_and_invitations.py::test_negative[feishu-wake_and_invitations]` |
| feishu | secure_private | `test_release_secure_private.py::test_v1[feishu-secure_private]` | `test_release_secure_private.py::test_negative[feishu-secure_private]` |
| feishu | private_denied | `test_release_private_denied.py::test_v1[feishu-private_denied]` | `test_release_private_denied.py::test_negative[feishu-private_denied]` |
| feishu | migration | `test_release_migration.py::test_v1[feishu-migration]` | `test_release_migration.py::test_negative[feishu-migration]` |
| feishu | crash_recovery | `test_release_crash_recovery.py::test_v1[feishu-crash_recovery]` | `test_release_crash_recovery.py::test_negative[feishu-crash_recovery]` |

For private-room shares, `private_denied` checks all four Console requests with
the private path disabled. The designated `secure_private` positive node must
also witness all four core methods, a revoke versus claim race and the account
fence after removal. These requests must leave the public provider trace unchanged.

When private operations are disabled, the Native Console hides every session.
Its denial case uses a well-formed unavailable session. Designated public-only
profiles use a real approved session. Both must refuse valid share requests
before dispatch without disclosing the identity's existence.

## Fixture isolation gate

`tests/contract/test_fixture_isolation.py` is a required gate for every change to a shared fixture. It runs the shared DSH, Codex, Claude and Antigravity fixture paths with harness identity and delivery variables deliberately set in the parent environment, and asserts that no spawned process inherits them, that each test Client constructs only its expected driver kinds, and that offline recorders standing in for each sidecar receive nothing. It is fixture evidence about isolation, not provider evidence, and it is not one of the 48 transport or 24 collaboration cells.

```sh
.venv/bin/python -m pytest tests/contract/test_fixture_isolation.py
```
