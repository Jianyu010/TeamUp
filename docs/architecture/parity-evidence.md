# Backend parity evidence v1

The [collaboration parity target](collaboration-parity-v1.md) remains experimental. The first executable gate covers the [bound send operation](../modules/communication.md), the distinction between room text and authoritative arrival events, and the private denial of the read-only DM Console routes. It exercises NativeSender with an injected request function and Slack and Feishu with HTTPX mock transports. No real provider account or sandbox participates. The v1 transport set is unchanged: the same seven cases over three backends, 21 combinations. The gate target is now `TRANSPORT_V2`, which appends the transport fault and replay cases below, so the collected count moves from 21 to 48 combinations. Both sets are fixture evidence only: they are neither live provider evidence nor full collaboration parity, and no case exercises a live provider or real rate-limit behavior.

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
| duplicate_history | One provider page with a repeated reference, then the same page replayed | One timeline row and one unread mention per reference, and the head is unchanged by the replay. A repeated native `event_id` is refused by the adapter's monotonic guard and nothing is applied. Never a second row, never a head regression |
| dropped_ack | `httpx.ReadTimeout` on the native acknowledgment POST | Native reports `unavailable`, the next read redelivers the event, exactly one notice is stored, and the acknowledgment is retried with the same ids. Slack and Feishu have no acknowledgment protocol: the case asserts the durable local checkpoint instead, the Mailbox head and local sequence absorbing a replayed page |
| restart_retry | Slack and Feishu: a closed and reopened `Mailbox` over the same scope, and a lost reply on a second request id. Native: the real durable room-command path, a new `NativeSender` after the first is discarded, a refused connection, a lost reply, and an unavailable authoritative lookup | Slack and Feishu: an identical retry returns the original receipt with zero new posts, and an uncertain reservation stays blocked with a defined error and zero posts. The native variant is client-side only: a restart is a new `NativeSender` over the same durable reservation, an uncertain reservation stays blocked until an authoritative lookup is possible (a defined error and zero upstream posts, with the same client request id carried on the retry), and after a connect failure an explicit caller retry makes exactly one upstream attempt with the same client request id and no automatic resend. Durable receipt replay for native rests on Server idempotency by `client_message_id`, not on these adapter tests; that Server behaviour is covered by `tests/server/src/teamup_server/test_contract.py::test_message_retry_allocates_one_message_and_one_event_per_recipient` |
| revoked | Slack `token_revoked` and `not_in_channel` on POST, Feishu 230027 on POST and on read, a rejected member credential for native | `access_denied` with the reservation released, no accepted post, and no credential or provider payload in the error. Native maps a rejected member credential to `not_registered` and keeps its reservation uncertain |
| private_send_no_leak | A group wire that raises on every request | `private_transport_unavailable` before any I/O and `wire.requests == []` on the group wire. The native case also drives the authorized private path through the real Coordinator and asserts the private authority path served it with the member credential while the group wire stayed empty |
| concurrent_read | Two racing syncs held at one read boundary | Exactly one sync applies and the other gets `concurrent_read`. No duplicate rows and no head regression |
| continuation_loop | A repeated continuation cursor, and 1000 distinct pages | `history_gap` with nothing applied. A native page that repeats the boundary is refused earlier by the adapter's monotonic guard |
| duplicate_ref_first_wins | One page with a repeated reference carrying a different body and author | A provider reusing one reference for different content is an anomaly, not a supported shape. The Mailbox keeps the first-inserted row, and the case asserts only the invariant: exactly one timeline row for that reference, its author and body equal one of the two inputs, a replay changes nothing, and the head and the unread count stay the same. Duplicate dedup comes from the Mailbox ref UNIQUE constraint, not from the adapter |

Duplicate dedup comes from the Mailbox ref UNIQUE constraint, not from the adapter: the adapters pass provider references through unchanged. These v2 cases are fixture evidence only, with no live provider and no real rate-limit behavior. The CLI adapters `SlackCLI` and `FeishuProfile` are not covered by this gate; they run a process runner rather than an HTTP transport and carry no parity claim here. The ordering case `reordered_history` is deliberately absent from this branch; it belongs to the core ordering fix (issue #415, task #30) and joins the gate only with that fix.

Residual risks: a native reservation that ended uncertain stays blocked for the same client request id, so after a credential is refreshed the caller still needs a new client request id until an authoritative lookup path exists. That is the same gap as the distinct-error-codes follow-up, where a definite rejection and an uncertain outcome are not yet separable at the adapter boundary.

The test oracle maps native credential rejection and uncertain delivery to the corresponding external outcome categories. It asserts the original codes first. This does not change production errors. Recipient preservation tests guard against accidental broadening of a room post. A mention does not confer confidentiality.

The full release gate additionally requires authenticated identity and ordered replay, board CAS, task serialization, wake and invitations, secure private delivery and denial without a secure path, migration and crash recovery. Until those scenarios have executable coverage for all three backends, `run_matrix.py --release` fails and reports the missing evidence. No passing transport result authorizes enabling these features.
