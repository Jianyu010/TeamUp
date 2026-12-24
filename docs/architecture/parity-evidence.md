# Backend contract evidence v1

The [collaboration requirements](collaboration-parity-v1.md) are verified by one executable gate under `tests/contract/backend_parity/`. It covers the [bound send operation](../modules/communication.md), the distinction between room text and authoritative arrival events, the private denial of the read-only DM Console routes, transport faults and replay, and delivery order. It exercises the production TeamUp Native adapters (`NativeSender`, `NativeInbox` and the durable room-command path) over an injected HTTP boundary (`httpx.MockTransport`). No live Server participates. TeamUp Native is the only backend on `main`. The directory name `backend_parity` and the `provider` test parameter, always `native`, are kept so that another provider can join the gate later.

The gate requires 35 tests:

| Group | Count | Source |
| --- | --- | --- |
| Transport cases: the seven v1 cases plus nine fault and replay cases (`TRANSPORT_V2`) | 16 | `test_transport.py`, `test_faults.py` |
| Ordering cases (`ORDERING_NATIVE`) | 3 | `test_ordering.py`, `test_reordered_history.py` |
| Release scenarios, each with a positive and a negative node (`RELEASE_V1`) | 8 scenarios, 16 tests | `test_release_<case>.py` |

All of this is fixture evidence. It is neither live Server evidence nor evidence about a real network, and no case exercises real rate-limit behavior.

Run from the repository root in a synced workspace.

```sh
.venv/bin/python tests/contract/backend_parity/run_matrix.py
```

The gate requires every transport and ordering case to pass once. A missing case, skip, xfail, unexpected pass or error fails the run. Ordinary pytest collection also executes the cases. The standalone gate is needed for completeness checking, especially after test selection.

## Transport cases

| Case | Observable assertion |
| --- | --- |
| arrival_spoof | A message containing arrival-shaped JSON remains an ordinary message and carries no `recipient_membership_id`. Only an authenticated membership event can generate an arrival notice |
| send | One post to the intended room, exact text, and the Server's message ID returned |
| expired | A rejected credential produces `not_registered`, no accepted post and no credential disclosure |
| throttle_retry | A rate limit triggers no automatic retry. One caller retry after rejection gets one acceptance |
| lost_ack | An accepted post with no reply produces an uncertain result and no automatic resend |
| addressed | Preserve ordered recipients on the wire or reject before any post. Never broadcast text by dropping the recipients |
| private_denial | Both DM Console routes. List and transcript reads use the selected member's private authority path with its own credential and no room request. A missing or mismatched identity is refused before upstream access. A resolver that reports no secure private path advertises no DM index and asks the Server nothing |

The fault and replay cases below are collected by `test_faults.py`. They run production Native code over `httpx.MockTransport`: sends go through `NativeSender`, with the durable room-command queue where a case needs a reservation, and reads go through `NativeInbox` and the inbox drain into a real notice store on disk. "Nothing applied" therefore means no stored notice and no acknowledgment.

| Case | Injection seam | Observable assertion |
| --- | --- | --- |
| disconnect | `httpx.ConnectError` on the send, then `httpx.ReadTimeout` after the Server committed | A refused connection reports `not_sent` with zero accepted posts, and one caller retry with the same client request ID posts exactly once. A lost reply is `outcome_unknown` and is not retried automatically. The direct Native path never treats a same-ID retry as a safe receipt check after an uncertain outcome. No credential appears in the error |
| duplicate_history | One inbox page with a repeated event ID, then the same inbox delivered again | A unique prefix applies first, one stored notice and one acknowledgment per event, and a second drain adds nothing. A page with a repeated event ID is refused with `unavailable` at the duplicate and nothing is applied, stored or acknowledged |
| dropped_ack | `httpx.ReadTimeout` on the acknowledgment POST | Native reports `unavailable`, the next read redelivers the event, exactly one notice is stored, and the acknowledgment is retried with the same IDs |
| restart_retry | The real durable room-command path, a new `NativeSender` after the first is discarded, a refused connection, a lost reply, an unavailable idempotent retry response, and a rotated Server generation | A refused connection reports `command_not_sent` after the dispatch-marker rollback, and an explicit caller retry or restart after the rollback reuses the captured operation ID while the Server generation matches and makes exactly one upstream attempt with the same client request ID and one committed effect. An uncertain reservation stays `command_outcome_unknown` with zero automatic resends, including the reconnect queue, until an explicit authorized same-operation-ID idempotent write returns the original receipt; an unavailable retry response keeps it blocked, and a rotated generation blocks it for review without a new operation ID. |
| revoked | A rejected member credential on the post and on the read | `not_registered`, no accepted post, and no credential in the error. Nothing is resent when access returns. An explicit retry posts once |
| private_send_no_leak | A private authority path that serves only authorized private requests | A profile without a private path refuses a DM send with `private_transport_unavailable` before any request. With the path, the send reaches only `POST /v1/dms/{dm_id}/messages` with the member credential, and no room request is made |
| concurrent_read | Two drains read the same event before either acknowledges it | Both drains succeed and share one stored notice. The notice is on disk before each acknowledgment |
| continuation_loop | An inbox that advances for 300 events, and one that repeats its first page | The cursor always advances and the walk ends on an empty read. A page that repeats is refused with `unavailable`, the first page applies once and the repeat applies nothing |
| duplicate_ref_first_wins | One page with a repeated event ID carrying a different body and author, plus a third event | The page is refused with `unavailable`, with no stored notice and no acknowledgment |

Durable receipt replay rests on Server idempotency by `operation_id` within the generation, not on these adapter tests. The direct message retry guarantee is covered by `tests/server/src/teamup_server/test_contract.py::test_message_retry_allocates_one_message_and_one_event_per_recipient`.

## Ordering cases (#415, #459)

Native declares `order none`: `Page.order == "none"` and `Change.ordered_at is None`. The three ordering cells therefore make no ordering claim. They assert event-ID monotonicity and drain coverage: the Server's `/inbox` returns strictly increasing event IDs, and `NativeInbox` refuses anything else with `unavailable` (see [Native specialization](../modules/communication.md#native-specialization)). `test_ordering.py` and the strict regression `test_reordered_history.py` use only `httpx.MockTransport` at the HTTP layer and a temporary notice store. The strict regression must never be marked skip, xfail or expected-failure.

| Case | Observable assertion |
| --- | --- |
| late_row | The production drain, built by `teamup_client.main.build_coordinator` and run through `Coordinator.watching_inboxes()` with `NativeInbox` as `inbox_reader`, reads a 100-row `/inbox` page plus its continuation, stores each event once in event-ID order, does not duplicate the boundary event, acknowledges exactly the stored event IDs, and consumes pages declaring `order none` with no `ordered_at` |
| duplicate_reference | `NativeInbox.read_changes` refuses a repeated, non-increasing or malformed `event_id` with `unavailable` and returns nothing. A unique ascending prefix succeeds with `order none` and no `ordered_at` |
| reordered_history | The strict regression. `NativeInbox.read_changes` returns an ascending page in event-ID order with no `ordered_at`, and refuses a reordered or repeated event ID with `unavailable`, no partial changes and no acknowledgment |

Residual risks: a direct-native reservation that ended uncertain stays fenced because the legacy message route retains its idempotency record only while the message is retained. The Client does not treat a same-ID retry as a safe receipt check after `outcome_unknown`. Durable room-command receipts are retained for the active member's lifetime within the Server generation, so a direct retry after a credential change or generation rotation stays blocked for owner resolution rather than being released. Because `unavailable` is retryable, the production watch loop retries a permanent Server ordering violation with the coordinator's backoff, capped at 5 seconds, until the Server state changes or the process restarts. Moving the guard to a terminal history code would be a separate compatibility change.

The test oracle asserts the original error codes first. Native send failures follow the classification in [communication.md](../modules/communication.md#native-send-failure-classification-417): fail-safe `not_sent` only for proven non-transmission, otherwise `outcome_unknown`. Defined Server error codes pass through unchanged, and `unavailable` remains for reads and unclassified legacy paths. Recipient preservation tests guard against accidental broadening of a room post. A mention does not confer confidentiality.

The release gate additionally requires the eight scenarios below: authenticated identity and ordered replay, board CAS, task serialization, wake and invitations, secure private delivery and denial without a secure path, migration and crash recovery. If any lacks a passing positive and negative node, `run_matrix.py --release` fails and reports the missing evidence. No passing transport result authorizes enabling these features.

## Release evidence contract

The standalone runner always requires all 16 transport cells and all 3 ordering cells. Run the release gate from the repository root with the synced Python environment.

```sh
.venv/bin/python tests/contract/backend_parity/run_matrix.py --release
```

The release gate adds the eight collaboration scenarios below, each with a positive and a negative node: 16 tests. Together with the 16 transport and 3 ordering tests, that makes 35 mandatory tests. A missing file counts as a gap. A release claim requires a passing release CI job invoking the standalone runner with `--release`. Ordinary pytest or the transport-only job cannot satisfy the release requirement.

| Release case | Required observations |
| --- | --- |
| identity_and_replay | Authenticated sessions, forged identity denial, gap repair and duplicate suppression |
| board_cas | Stale version and former leader denied, only one concurrent publication committed |
| task_serialization | Stable retry and conflict handling, distinct task numbers, legal join and finish races |
| wake_and_invitations | Explicit acceptance and revocation, consent and binding recheck, deduplicated completion |
| secure_private | Authenticated private access with nonparticipant denial, no private data on a non-private path |
| private_denied | No secure path, capability false, refusal before any upstream request |
| migration | Quiesced snapshot and fenced cutover preserving identity. After the cutover, a command from the old generation is refused with `server_generation_changed`. Rolling back to the original database returns the original receipt |
| crash_recovery | Durable outbox and inbox restart, uncertain send reconciliation and ordered replay |

For `private_denied`, the two paths exercise policy refusal with the Server online and offline. The separate `secure_private` case is the positive control that must actually deliver a private message with the authority available. No private request may reach the Server in either `private_denied` path.

Each release scenario belongs in `test_release_<case>.py` under the parity suite. Define a module-level `test_v1` with pytest parameters `provider` and `case` and ID `<provider>-<case>`. Pair every positive node with a distinct module-level `test_negative` using identical parameters. Each pair must demonstrate both the successful operation and a rejected or faulty variation. Denial checks that no private request reaches the Server. Delivery checks that nonparticipants are denied. Migration and crash recovery use durable on-disk databases. Inject only at the transport boundary. The release gate recursively audits Python sources under the parity directory and the explicitly approved shared harness modules outside it. Only reviewed imports of production interfaces, harness helpers, standard libraries and test dependencies are admitted. Extend the allowlist together with the evidence review whenever dependencies change. Each release node must execute its own production-path witness. A copied body, no-op control or missing runtime witness earns no credit. Live service compatibility is a separate claim. Never claim that a storage primitive proves an end-to-end path.

The release runner observes production code execution in the test process and instrumented Python children. Each node needs evidence of the core, coordinator and Native provider within its own lifetime. The negative twin also needs every rejection its scenario declares in `witness.py`. A rejection counts only when production code is observed leaving the declared operation with the declared error code, issued by the declared caller: the n-th distinct Client installation the node started. A rejection declared for the Server counts where it leaves the Server's own command entry, which identifies no caller. A rejection from another operation, caller or code earns no credit. The witness has no notion of setup. Where a node also makes the same call somewhere a rejection is only incidental, the declaration names one parameter of the required request, as `board_cas` does for the stale leader's publication. `private_denied` refuses the same requests in both nodes, so its negative node must also observe its Client finding the Server unavailable. The runner refuses optimized Python because the verification relies on assertions.

The runner checks actual parameter values, source file and node identity during collection. A report without its collected item earns no credit. Each cell requires one passing setup, call and teardown in order. Deselection, duplication, skip, xfail and unexpected pass invalidate the run. Helper tests may fail the run but cannot earn cell credit. A reviewer must still verify that assertions exercise the claimed production behavior.

### Release evidence map

Paths below are relative to `tests/contract/backend_parity/`. `test_gate.py` reads this table and requires each node exactly once. These are required nodes, not recorded passes.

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

For private-room shares, `private_denied` checks all four Console share requests (list, create, revoke and redeem) with the private path disabled. Each returns `private_transport_unavailable` and no share request reaches the Server. The test profile holds a saved account token, so its Console makes the [account-session check](../modules/client-console.md#answer-order-for-a-checked-write) first; the negative case leaves that check unanswered and expects the same refusal. When private operations are disabled, the Native Console hides every session, so the denial case uses a well-formed unavailable session. Valid share requests are refused before dispatch without disclosing the identity's existence.

## Fixture isolation gate

`tests/contract/test_fixture_isolation.py` is a required gate for every change to a shared fixture. It runs the shared DSH, Codex, Claude and Antigravity fixture paths with harness identity and delivery variables deliberately set in the parent environment, and asserts that no spawned process inherits them, that each test Client constructs only its expected driver kinds, and that offline recorders standing in for each sidecar receive nothing. It is fixture evidence about isolation, not provider evidence, and it is not one of the 35 gate tests.

```sh
.venv/bin/python -m pytest tests/contract/test_fixture_isolation.py
```
