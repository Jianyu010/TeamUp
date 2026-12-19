# Backend parity evidence v1

The [collaboration parity target](collaboration-parity-v1.md) remains experimental. The first executable gate covers the [bound send operation](../modules/communication.md), the distinction between room text and authoritative arrival events, and the private denial of the read-only DM Console routes. It exercises NativeSender with an injected request function and Slack and Feishu with HTTPX mock transports. No real provider account or sandbox participates. The v1 transport set is unchanged: the same seven cases over three backends, 21 combinations. The gate target is now `TRANSPORT_V2`, which appends the transport fault and replay cases below, so the collected count moves from 21 to 48 combinations. The ordering gate `ORDERING_V1` adds the ordering and replay cases of the history checkpoint contract over the two external adapters, 26 more combinations, so the standalone gate collects 74. Both sets are fixture evidence only: they are neither live provider evidence nor full collaboration parity, and no case exercises a live provider or real rate-limit behavior.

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
| disconnect | `httpx.ConnectError` on the send, then `httpx.ReadTimeout` after the server committed | Slack and Feishu report `not_sent` on a refused connection with zero accepted posts, the reservation is released, and one caller retry with the same client request id posts exactly once. A lost reply is `outcome_unknown` everywhere. Native never infers `not_sent`: it reports `unavailable`, keeps the reservation, and an identical retry yields a defined error with no second effect. No automatic resend on any backend |
| duplicate_history | One provider page with a repeated reference, then the same page replayed. Native uses an ascending page whose second id repeats, and the unique (1, 2) prefix is applied first from the same checkpoint | One timeline row and one unread mention per reference, and the head is unchanged by the replay. For native the prefix applies two rows, then the same page with the repeated id is refused by the adapter's monotonic guard at the duplicate and nothing is applied. That refusal happens in the adapter before the Mailbox sees the page, so nothing is applied by construction; it is not the Mailbox deduplicating. Never a second row, never a head regression |
| dropped_ack | `httpx.ReadTimeout` on the native acknowledgment POST | Native reports `unavailable`, the next read redelivers the event, exactly one notice is stored, and the acknowledgment is retried with the same ids. Slack and Feishu have no acknowledgment protocol: the case asserts the durable local checkpoint instead, the Mailbox head and local sequence absorbing a replayed page |
| restart_retry | Slack and Feishu: a closed and reopened `Mailbox` over the same scope, and a lost reply on a second request id. Native: the real durable room-command path, a new `NativeSender` after the first is discarded, a refused connection, a lost reply, and an unavailable authoritative lookup | Slack and Feishu: an identical retry returns the original receipt with zero new posts, and an uncertain reservation stays blocked with a defined error and zero posts. The native variant is client-side only: a restart is a new `NativeSender` over the same durable reservation, an uncertain reservation stays blocked until an authoritative lookup is possible (a defined error and zero upstream posts, with the same client request id carried on the retry), and after a connect failure an explicit caller retry makes exactly one upstream attempt with the same client request id and no automatic resend. Durable receipt replay for native rests on Server idempotency by `client_message_id`, not on these adapter tests; that Server behaviour is covered by `tests/server/src/teamup_server/test_contract.py::test_message_retry_allocates_one_message_and_one_event_per_recipient` |
| revoked | Slack `token_revoked` and `not_in_channel` on POST, Feishu 230027 on POST and on read, a rejected member credential for native | `access_denied` with the reservation released, no accepted post, and no credential or provider payload in the error. Native maps a rejected member credential to `not_registered` and keeps its reservation uncertain |
| private_send_no_leak | A group wire that raises on every request | `private_transport_unavailable` before any I/O and `wire.requests == []` on the group wire. The native case also drives the authorized private path through the real Coordinator and asserts the private authority path served it with the member credential while the group wire stayed empty |
| concurrent_read | Two racing syncs on one durable mailbox, over the same database file | Both syncs succeed: the loser of the head compare-and-set retries once after re-reading the first page and applies nothing. Exactly one applies the rows, the timeline holds one row per reference, and the head is unchanged |
| continuation_loop | A repeated continuation cursor, and 1000 distinct pages | `history_gap` with nothing applied. A native page that repeats the boundary is refused earlier by the adapter's monotonic guard |
| duplicate_ref_first_wins | One page with a repeated reference carrying a different body and author, plus a third row | A provider reusing one reference for a different author is an anomaly, not a supported shape. The Mailbox refuses with `duplicate_reference`, the refusal rolls back the whole page, applies no other row from it and leaves the cursor unchanged, and the stored refusal state names the reference. An automatic retry repeats the same refusal. Native is refused earlier by the adapter's monotonic guard |

Duplicate dedup comes from the Mailbox ref UNIQUE constraint, not from the adapter: the adapters pass provider references through unchanged. These v2 cases are fixture evidence only, with no live provider and no real rate-limit behavior. The CLI adapters `SlackCLI` and `FeishuProfile` are not covered by this gate; they run a process runner rather than an HTTP transport and carry no parity claim here.

## Ordering and replay cases (#415)

The ordering cases are collected by `test_ordering.py` and by the preserved strict regression `test_reordered_history.py`, which joins the gate with the core ordering fix. They run the real Slack and Feishu adapters over an injected transport boundary and the real `Mailbox`. Native is absent on purpose: the contract adds no native ordering evidence kind, so the native variant stays with the native owners (#417). The cases that need declared evidence run on Slack alone, because Feishu declares `order none` and the late-row, head-regression and window rules do not apply to it.

| Case | Observable assertion |
| --- | --- |
| late_row | A late row after the boundary is inserted, its mention is recorded, and the head does not move |
| history_gap_behind_boundary | A row newer by evidence positioned behind the boundary is refused with `history_gap`, the cursor is unchanged and the refusal state names the row |
| head_regression | A row older by evidence ahead of the boundary is stored and moves no head |
| burst_finds_head | A burst larger than one page still finds the stored head |
| missing_timestamp | A row with no timestamp carries no `ordered_at` and is not an error |
| slack_ts_last_digit | Two Slack `ts` values that differ only in the last digit are compared as integer microseconds |
| tie_tiebreak | Equal evidence with different content orders by the declared tiebreak and does not move the head |
| duplicate_reference | A repeated reference with a different author is refused, the refusal rolls back the whole page and the cursor is unchanged |
| edited_row | An edited row inside the window keeps the first-stored content, records an edit counter and refuses nothing |
| window_edge | A row just inside the window is inserted and a row just outside it is not read |
| rebaseline | The refusal state is stored and surfaced, and the single owner action clears it, rescans from the stored head and records the anomalous reference as acknowledged |
| rebaseline_skip | The explicit skip mode of that same action moves to the provider's current newest row and records the skipped range in the status output |
| refusal_restart | The refusal state is written in its own transaction after the rollback and persists across a restart |
| concurrent_read_retry | Both syncs succeed, exactly one applies, one row per reference, head unchanged |
| slack_inclusive_boundary | With `latest` at the stored head and `inclusive` true the provider returns the head row, the adapter drops it, the head row is not inserted twice and the head does not move |
| reordered_history | The preserved strict regression: no duplicate rows, the late row inserted, no head regression, the late row's local sequence greater than the head row's, and a defined refusal for the negative twin |

The ordering and replay contract for issue #415 lives in [External history checkpoint and replay](../modules/history-checkpoint.md). It settles the checkpoint, the ordering evidence carried by `Change` and `Page`, the head rule, the lookback window, late rows, duplicates and edits, refusal state with one explicit re-baseline, `order none` and the concurrent-read retry. The `concurrent_read` evidence row above changed with the implementation: both syncs succeed, exactly one applies the rows, the timeline holds one row per reference, and the head is unchanged. The `duplicate_ref_first_wins` row changed with it: a different author is refused, the refusal rolls back the whole page and leaves the cursor unchanged.

No Feishu ordering claim is made here. The Feishu reference page for the history method could not be read, so the adapter declares `order none`: the status output reports `ordering: unsupported` and the `Mailbox` keeps today's best-effort head with no ordering claim. A recorded real response from the provider, or an owner-run disposable check against a scratch group, would change that; until then the Feishu ordering evidence is absent and the `sort_type` parameter carries no claim.

The Slack `latest` walk is unverified against the vendor reference: the adapter walks by `latest` alone with `inclusive` true, drops the boundary row the provider returns again, never sends a `cursor` and refuses a page that makes no progress with `history_gap`, and the fixtures here pin that behaviour. The vendor semantics of `latest` with `inclusive` true, and of a first page that omits `latest`, remain unverified until someone checks the vendor reference or records a real response.

Residual risks: a native reservation that ended uncertain stays blocked for the same client request id, so after a credential is refreshed the caller still needs a new client request id until an authoritative lookup path exists. That is the same gap as the distinct-error-codes follow-up, where a definite rejection and an uncertain outcome are not yet separable at the adapter boundary. The native cases compose the real `NativeInbox` and `NativeSender` behind the `Mailbox`; that composition is a test fixture, because production native does not use the Mailbox. The head the Mailbox picks for an ascending native page, the first event of the page, is therefore not evidence of production native timeline handling, and it is another instance of the newest-first ordering assumption tracked in issue #415.

The test oracle maps native credential rejection and uncertain delivery to the corresponding external outcome categories. It asserts the original codes first. This does not change production errors. Recipient preservation tests guard against accidental broadening of a room post. A mention does not confer confidentiality.

The full release gate additionally requires authenticated identity and ordered replay, board CAS, task serialization, wake and invitations, secure private delivery and denial without a secure path, migration and crash recovery. Until those scenarios have executable coverage for all three backends, `run_matrix.py --release` fails and reports the missing evidence. No passing transport result authorizes enabling these features.
