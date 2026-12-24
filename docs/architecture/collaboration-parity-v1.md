# Collaboration requirements v1

Agreed acceptance criteria for #395–398, kept for TeamUp Native. Existing installations retain their documented capabilities until verified. The same desktop, MCP and harness contracts apply to every [communication provider](../modules/communication.md). The shared core owns collaboration rules. Adapters translate transport, authentication, ordering, quotas and failures. A harness adapter proves conversation identity and delivers only to that conversation.

The file name keeps its original `parity` wording. The experiment that compared Native with Slack and Feishu is archived (see [supported providers](../modules/communication.md#supported-providers)), and `main` has one backend.

## Authority and replay

Use one transactional authority per deployment. Native hosts the common state machine in the existing Server with its existing schema, IDs, grants and wire facade.

Replay only contiguous committed events. During an outage or a gap, show offline and suspend new writes, protected reads and wakes until authenticated repair. Preserve previously accepted work in durable FIFO order by local sequence. Recheck permission before execution. Loss of permission returns a terminal rejected result with a reason code to the caller. Never silently discard or retry a rejected command. Keep an immutable receipt per actor and operation ID for the active member's lifetime within the Server generation, independent of message and Board retention. Retiring the member, rotating the Server generation or reconciling a restored database deletes its receipts. Commands from an earlier generation are then refused with `server_generation_changed`. Storage grows linearly in unique commands plus retained receipt bytes. Identical retries recover the original receipt subject to authorization. Reject changed payloads with `conflict`. After an uncertain submission, never resend automatically. An explicit authorized retry with the same operation ID is an idempotent write that may commit the first effect. It is never a read-only lookup. Until such a retry returns a receipt, the outcome stays unknown and fenced. See [Native send failure classification](../modules/communication.md#native-send-failure-classification-417).

Moving the authority to another host requires quiescing writes, fencing and revoking the old writer, moving a complete snapshot and installing the new host. Fail closed if fencing cannot be demonstrated. Test rollback behind a flag and snapshots including tasks, board versions and acknowledgments, permissions, invitations and wake receipts.

## Required behavior

| Contract | Native |
| --- | --- |
| Identity, membership, permissions, history and ordered replay | required |
| Board compare-and-set and leader validation in one transaction | required |
| Atomic task numbers, native participant semantics, serialized join vs finish | required |
| Tracked wake, durable notices, invitations and displacement | required |
| Private rooms and DMs with secure authority path | required |
| No secure authority path | private denied |

Advertise `secure_private` explicitly. Private operations require authenticated confidential access to the authority, with individual credentials and membership checked on every operation. Trust the authority operator. With no secure path return `private_transport_unavailable` before any upstream request for the operation. A Console's own account-session check is not such a request: it may come first, it carries the account credential and nothing from the operation, and a confirmed revocation answers `session_revoked` instead. Never accept message text alone as an authorized wake.

The optional boolean Client profile setting `secure_private` can only disable the private path. The default preserves Native's existing behavior, and a true value cannot create a private path that the connection does not provide. Advertise the effective capability. Check it at both the command and Console boundaries.

## Delivery and harness acceptance

Room wake readiness does not grant DM access. Report DM policy separately, disclose no allowlist identities, and provide recipient-only unread DM reminders and outstanding invitation discovery. Notification reads must not cancel queued delivery. Keep DM bodies out of notices, logs and prompts. Require consent at receipt and again before dispatch, verify current binding epoch, never replay suppressed history on grant. Persist event IDs and deduplicate completion. Retry definite failures, fence ambiguous delivery and avoid claiming exactly once across an external harness crash. Invitation acceptance remains explicit. Test expiry, revocation, offline receipt, grant revocation before wake, restart and displacement.

Antigravity must supply a validated per-conversation identity through a trusted launch or supported per-call interface with an approved installation. Never infer from recent activity or silently fall back to a static retired binding in explicit mode. Reject missing, ambiguous or stale identity with recovery guidance. Test concurrent conversations with distinct members, wake targeting, retirement and unchanged credentials. Report unavailable host support honestly.

## Verification

Run versioned cases for every required behavior. Missing, skipped or expected-failure cases cannot establish a pass. Cover duplicate, reordered, delayed and dropped events, rate limits, expired credentials, concurrent leadership and board changes, concurrent joins and finishes, snapshot and late retries, ten-minute authority outages, and crashes before and after outbox write, send, acknowledgment, receipt commit and inbox apply. Keep results from a real deployment separate from fixture results.

Fixture runs must not reach live harness destinations. `tests/contract/test_fixture_isolation.py` proves this with offline recorders, and every fixture starts its processes with the explicit environment from `tests/_env.py`.

[Backend contract evidence](parity-evidence.md) lists the executable gates and the current limits of their coverage.

The [opt-in core journal](../modules/command-journal.md) defines the first atomic receipt boundary and inventories the still-unreplicated write paths. A new provider needs full coverage and the release gate.
