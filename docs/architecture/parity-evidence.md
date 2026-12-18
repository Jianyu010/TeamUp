# Backend parity evidence v1

The [collaboration parity target](collaboration-parity-v1.md) remains experimental. The first executable gate covers the [bound send operation](../modules/communication.md), the distinction between room text and authoritative arrival events, and the private denial of the read-only DM Console routes. It exercises NativeSender with an injected request function and Slack and Feishu with HTTPX mock transports. No real provider account or sandbox participates. The transport cases in this gate, 21 at this revision across three backends and seven cases, are fixture evidence only: they are neither live provider evidence nor full collaboration parity.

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

The test oracle maps native credential rejection and uncertain delivery to the corresponding external outcome categories. It asserts the original codes first. This does not change production errors. Recipient preservation tests guard against accidental broadening of a room post. A mention does not confer confidentiality.

The full release gate additionally requires authenticated identity and ordered replay, board CAS, task serialization, wake and invitations, secure private delivery and denial without a secure path, migration and crash recovery. Until those scenarios have executable coverage for all three backends, `run_matrix.py --release` fails and reports the missing evidence. No passing transport result authorizes enabling these features.
