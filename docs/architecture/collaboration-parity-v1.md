# Collaboration parity v1

Agreed implementation target for #395–398. This document specifies acceptance criteria. Existing installations retain their documented capabilities until verified. The same desktop, MCP and harness contracts apply on all transports. The shared core owns collaboration rules. Adapters translate transport, authentication, ordering, quotas and failures. A harness adapter proves conversation identity and delivers only to that conversation.

## Authority and migration

Use one transactional authority per deployment. Native hosts the common state machine in the existing service with its existing schema, IDs, grants and wire facade. For Slack and Feishu a designated client hosts the authority. Pin the authority key and epoch. Authenticate callers independently of claimed labels and sign receipts over deployment, epoch, sequence, actor and operation identity. Reject stale epochs, divergent history and gaps. Never elect a second writer on timeout. Migration requires quiescing writes, fencing and revoking the old writer, moving a complete snapshot and installing a new epoch and pin. Fail closed if fencing cannot be demonstrated. Test mixed clients, rollback behind a flag and snapshots including tasks, board versions and acknowledgments, permissions, invitations and wake receipts.

Replay only contiguous committed events. During outage or a gap, show offline and suspend new writes, protected reads and wakes until authenticated repair. Preserve previously accepted work in durable FIFO order by local sequence. Recheck permission before execution. Loss of permission returns a terminal rejected result with a reason code to the caller. Never silently discard or retry a rejected command. Keep an immutable receipt or tombstone per authority, actor, operation and request ID for the authority lifetime, including compaction and snapshot restore. Storage grows linearly in unique commands plus retained receipt bytes. Identical retries recover the original receipt subject to authorization. Reject changed payloads with idempotency_conflict. After uncertain submission, reconcile by request ID before any resend. Only an authoritative negative lookup permits retransmission. Fence unknown outcomes when lookup is unavailable.

## Required behavior matrix

| Contract | Native | Slack | Feishu |
| --- | --- | --- | --- |
| Identity, membership, permissions, history and ordered replay | required | required | required |
| Board compare-and-set and leader validation in one transaction | required | required | required |
| Atomic task numbers, native participant semantics, serialized join vs finish | required | required | required |
| Tracked wake, durable notices, invitations and displacement | required | required | required |
| Private rooms and DMs with secure authority path | required | required | required |
| No secure authority path | private denied | private denied | private denied |

Advertise secure_private explicitly. Private operations require authenticated confidential access to the authority, with individual credentials and membership checked on every operation. Trust the authority operator. With no secure path return private_transport_unavailable before any group transmission. Never send private data through a provider group. Never accept provider text alone as an authorized wake.

## Delivery and harness acceptance

Room wake readiness does not grant DM access. Report DM policy separately, disclose no allowlist identities, and provide recipient-only unread DM reminders and outstanding invitation discovery. Notification reads must not cancel queued delivery. Keep DM bodies out of notices, logs and prompts. Require consent at receipt and again before dispatch, verify current binding epoch, never replay suppressed history on grant. Persist event IDs and deduplicate completion. Retry definite failures, fence ambiguous delivery and avoid claiming exactly once across an external harness crash. Invitation acceptance remains explicit. Test expiry, revocation, offline receipt, grant revocation before wake, restart and displacement.

Antigravity must supply a validated per-conversation identity through a trusted launch or supported per-call interface with an approved installation. Never infer from recent activity or silently fall back to a static retired binding in explicit mode. Reject missing, ambiguous or stale identity with recovery guidance. Test concurrent conversations with distinct members, wake targeting, retirement and unchanged credentials. Report unavailable host support honestly.

## Verification

Run identical versioned cases across all three transports. Missing, skipped or expected-failure cases cannot establish parity. Cover duplicate, reordered, delayed and dropped events, rate limits, expired credentials, concurrent leadership and board changes, concurrent joins and finishes, snapshot and late retries, ten-minute authority outages, and crashes before and after outbox write, send, acknowledgment, receipt commit and inbox apply. Keep real private sandbox results separate from fixture results. Keep incomplete provider paths experimental.

Ordering and replay are specified by the [external history checkpoint and replay contract](../modules/history-checkpoint.md), which settles the cases for reordered and late rows, a head that never regresses, the lookback window edge, duplicates and edits, refusal state with one explicit re-baseline, an `order none` provider that makes no ordering claim and reports `ordering: unsupported`, and the concurrent-read retry. Those cases join the gate with the core ordering fix (issue #415, task #30), and a missing, skipped or expected-failure ordering case cannot establish parity.

[Backend parity evidence](parity-evidence.md) lists the executable gates and the current limits of their coverage.

The [opt-in core journal](../modules/command-journal.md) defines the first atomic receipt boundary and inventories the still-unreplicated write paths. Provider enablement requires full coverage and the release gate.
