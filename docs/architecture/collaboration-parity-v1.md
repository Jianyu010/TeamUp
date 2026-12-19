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

Fixture runs must not reach live harness destinations. `tests/contract/test_fixture_isolation.py` proves this with offline recorders, and every fixture starts its processes with the explicit environment from `tests/_env.py`.

[Backend parity evidence](parity-evidence.md) lists the executable gates and the current limits of their coverage.

The [opt-in core journal](../modules/command-journal.md) defines the first atomic receipt boundary and inventories the still-unreplicated write paths. Provider enablement requires full coverage and the release gate.

## Designated Client profile · single host only

This experimental profile is an explicit owner choice. It gives local agents a common collaboration authority even when the selected transport has no TeamUp Server. It does not provide multi-device parity. Ordinary group-only profiles retain their wire format, schema and capability denials. Do not import existing group history into authority state. Do not activate existing profiles automatically.

The Client hosts the real shared Collaboration core. The owner provisions an installation and pins the deployment, writer, epoch, provider account and group. Hold an exclusive lock in a private authority directory for its lifetime. Keep the database, outbox and credentials in owner-only storage, excluded from routine exports and directory backups alongside renewal secrets. Take separately protected, quiesced authority snapshots. A second local opener fails without writing. Local locks cannot prevent another host from running a copy. A provider-authenticated foreign writer or epoch marker fences further public projection until operator reconciliation. Never auto-promote or overwrite on conflict.

Only authenticated local IPC commands acting as individually approved members may change collaboration state. Verify member identity, binding generation and current permission for each action. Use the existing core transaction and receipt path for supported commands. Classify and guard all other writer paths. Local membership invitations confer no provider channel access. The optional signed journal remains off. Timed maintenance including expiry, lease sweeps and stall reminders remains outside this single-host release claim.

A configured public room can project new public messages through the selected real adapter. A durable outbox keyed by deployment, epoch, writer and operation ID is written atomically with the public message, or derived by replaying committed messages from a durable cursor. Recheck room visibility before sending. Never expose raw commands, private data, journal entries or credentials. Persist an uncertain send fence before handing bytes to the provider. Mark delivery only on an accepted receipt or matching observation from the pinned provider-authenticated bot in the bound group. Only reconcile an existing marker with matching content. A missing, failed or negative lookup cannot establish non-delivery and never triggers automatic resend. Repeated observations count once. A provider header, untrusted sender, forged marker or arrival-shaped payload cannot authorize actions, create state or wake a member. Provider access cannot grant private authority.

DM and private-room operations require the private authenticated path. Deny without any group I/O if it is disabled or unavailable. A configured Client may explicitly disable private operations via a default-on secure_private policy, which can only narrow existing authorization. Advertise the effective capability. Owner choice cannot make an insecure transport secure. Check at both the command and Console boundaries.

Verification requires real production wiring per profile with injected transport only, an exact positive and negative node per case and no skipped or shared evidence. Exercise interruption before and after outbox persistence, before submission and after acceptance before confirmation, positive, negative and failed lookup, duplicate posts, foreign writer and epoch, concurrent opens, private path loss and genuine versus spoofed senders. Demonstrate opt-out equivalence, additive migration, rollback and preserved membership and operation receipts. Unverified behavior must stay outside the release claim.

### Implementation choices and evidence dependencies

The authenticated authority supplies the private path. The optional boolean Client profile setting `secure_private` can only disable it. The default preserves Native's existing behavior. A true value cannot create private authority on an unconfigured group-only connection. The composition root in main.py wires the designated authority independently of provider modules. Keep the existing dependency test prohibiting provider access to Coordinator. Local authority mode does not run periodic maintenance, lease sweeps, expiry or stall reminders.

The projector derives its outbox by replaying committed public messages after a durable per-room cursor. It persists the exact pending projection and its uncertainty fence before transmission. One uncertain row blocks later sends for that room. Only a matching provider-authenticated observation, a successful receipt or explicit owner abandonment advances that cursor. The owner can inspect the uncertain row and abandon it through the owner-only interface. Abandonment never resends and cannot retract an already accepted post. Private operations never enter this outbox. No inbound group traffic is imported. Only the pinned bot can provide confirmation evidence. Headers, text and forged markers from any other sender have no effect.

Observation obeys the bounded lookback in the history checkpoint contract (task #32). An old marker beyond the window stays uncertain. External identity_and_replay evidence depends on that contract and its adapter tests. Test sender spoofing, genuine matching and unrelated messages, loss of confirmation, ordered blocking and explicit owner resolution. The earlier transport gate remains required. No synthetic Native substitute for an external provider can satisfy the release gate.
