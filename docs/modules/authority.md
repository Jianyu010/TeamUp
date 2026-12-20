# Authority receipt ledger v1

[Collaboration parity v1](../architecture/collaboration-parity-v1.md) requires a single transactional writer and contiguous replay. The experimental [ledger](../../client/shared/src/teamup_client/authority.py) provides those storage primitives for a future designated client. Existing Native, Slack, Feishu, IPC and MCP behavior stays unchanged. This module does not provision credentials, run a transport or enable production replication.

## Local trusted boundary

The composition root supplies an owner-protected database path on local storage, an externally trusted `AuthorityPin(deployment, epoch, key_id)`, a verifier bound to its key and, for the writer only, an in-memory signer. The pin and writer or replica role are persisted at creation and checked on each transaction. Different pins and role changes fail closed. Never promote a replica on timeout. Moving to another epoch requires the separate fenced migration procedure.

Construct `Command(actor, operation, request_id, payload, private=True)` from authenticated identity, stable operation name, caller-generated key and canonical request bytes. The trusted caller classifies the operation from the target and policy. Never delegate actor, private classification, capability or pin selection to a message sender. Only a confidential authenticated path may set `secure_private=True`. Private operations otherwise raise `private_transport_unavailable` before any application callback. A receipt contains sensitive original bytes. Full replica streams are for equally trusted, protected authority storage only. Never publish them into group messages or give them to ordinary participants.

The required `authorize(db, command)` callback checks current authenticated access and target classification inside the transaction, including on lookup, retries and replay. Only literal True authorizes. Denials raise terminal `permission_denied`. All callbacks are trusted synchronous local functions. Authorization is read-only. Mutations use only their own tables on the supplied SQLite connection. No nested transaction, commit, rollback, DDL scripts that implicitly commit, network, external delivery or other side effects are allowed. Use durable outbox rows for later delivery. Signing and verification use only local memory. The ledger owns commit and rollback.

## Operations

- `AuthorityLedger.commit(command, execute)` serializes writes. The callback `execute(db, command)` returns result bytes in the same transaction as the signed receipt. An identical authorized retry returns the original verified receipt without executing again. A changed payload or classification under the same actor, operation and request ID raises `idempotency_conflict`.
- `AuthorityLedger.lookup(command)` returns a verified receipt or None for an authoritative miss. After an unknown send outcome, only a successful negative lookup permits retransmission. Errors are never negative lookups.
- `ReplicaLedger.apply(receipt, project)` verifies the pin and signature, then projects only the next sequence with the exact previous digest. The callback `project(db, receipt)` runs atomically with recording the receipt. An identical replay returns False without projection. A new application returns True. Reject gaps with `sequence_gap` and forks or reused keys with `divergent_history`. Suspend further delivery until the caller repairs a gap from the authority.
- `AuthorityError.code` also distinguishes `pin_mismatch`, `role_mismatch` and `invalid_signature`. Storage failures and callback exceptions propagate. A failure before commit rolls back both domain changes and the receipt. Return or deliver the receipt only after commit.

The signed bytes are the compact ASCII JSON array produced by `Receipt.signing_bytes()`. It binds a version domain, pin, one-based sequence, previous digest (empty at genesis), actor, operation, request ID, private bit, payload and result. Binary fields use standard base64. Each successor references SHA-256 of the preceding signed content, excluding signature bytes. The signer returns nonempty bytes and the pinned verifier must return True. Key management and signature algorithms belong to the trusted host.

Retain receipts for the authority lifetime. Storage grows linearly with unique command count plus retained request, response and signature bytes. Preserve the complete database including receipts when snapshotting or compacting. Restore only a trusted complete snapshot under the original pin with the old writer stopped and no missing committed suffix. Restoring an older snapshot as a competing writer is unsafe.

`ReplicaLedger.cursor()` returns the last committed contiguous sequence, zero for an empty replica. It exposes no receipt contents. It is local authority metadata, never evidence of a caller's permission.

## Verification

On macOS arm64, Python 3.13.13, the following command passed 17 tests (nine ledger cases and eight boundary checks). The ledger tests use an injected test signer and temporary SQLite files. They cover competing retries, conflict detection, snapshot restoration, authorization revocation, pin changes, fork detection, receipt tampering, missing private transport, projection rollback and a child process exiting during projection. This verifies local behavior only.

```bash
.venv/bin/python -m pytest -q tests/client/shared/src/teamup_client/test_authority.py tests/test_boundaries.py
```

## Fold projection

The published core entry `teamup_core.FoldProjection.apply_folded_command`
skips bearer authentication for the Client fold driver only. The driver
derives a member ID from the authenticated history sender and member key.
The entry requires a dedicated fold database and an active transaction.
It shares the internal member-scoped dispatch with Native after Native
resolves the bearer. An internal resolved member belongs only to its current
transaction. Empty bearers never resolve a member. Native login refuses an
empty password digest. No Server, Gateway, MCP or IPC route may reference it.
The boundary test restricts all callers outside the core to the fold driver.
See [fold storage](../architecture/identity-and-membership.md#fold-driver-and-storage).

## Public fold reservations (#502)

The driver reads membership, board and leadership metadata through
`FoldProjection.command_context` in its transaction. It records the local
board read separately from replicated state.

A history walk supplies its monotonic start time to `Fold.refresh`.
First observation uses the end of that walk. Only a reread that started
at least `settle` later can finalize the row. A confirming read must also
start after the POST returns. Wait out an older shared walk before starting
or sharing a sufficiently recent one.

One fold entry takes caller intent. After a complete read, derive a stable
operation UUID from the provider channel scope, authenticated account,
member key, kind, caller retry key and index n. Starting at zero, skip
final rejections and stop at the first success or missing receipt. Choose
n once per invocation. Bind a matching pending operation before refreshing
history. Return that operation's result even if the refresh settles a
rejection. Only a later explicit call can advance n and change intent after
rejection. Never re-evaluate a rejected row. This works before genesis. Look up
that actor's receipt **before** filling context. Compare kind and caller
fields only. A match recovers the original receipt even after rebuilding
the database. Changed intent returns `idempotency_conflict`. Wire replay
still compares the full canonical payload. Without a key, identical intent
reuses a pending operation. Otherwise generate a fresh UUID. Unkeyed retries
cannot recover identity after database loss or completion.

Normalize defaults and compare all arguments exactly except the fixed
per-kind captures. These are membership revision for join, no fields for
create, and acting membership ID for other commands. Remove and publish
also capture leadership epoch. Task and message commands also capture the
expected board version. Compare captured fields whenever the caller supplies
them. Dropping any other optional field changes intent.

For a pending operation, the same key and matching intent reuse the frozen
wire without refilling context. Changed intent under that key returns
`idempotency_conflict`. A different key or a different unkeyed intent returns
`pending`. Retry the original intent to resolve it.

Within the fold transaction, capture membership, board read and version,
epoch and previous operation once. Preserve every caller-supplied version
and epoch. Refuse an unread acknowledgment locally. Freeze the encoded wire
in `fold_pending`, one operation per actor. Increment its attempt counter
before dispatch. Serialize the decision against that counter so concurrent
retries cannot both spend one absence observation. A definite first failure
releases only the matching member and operation. Only `not_sent`,
`rate_limited` and `access_denied` from the POST itself qualify. A crash after
incrementing the counter and every other failure count as uncertain. Any earlier uncertainty
keeps it frozen even after a subsequent definite refusal.

Never resend automatically. After an explicit retry, allow the identical
wire only when a complete walk **started** at least `settle` after the
last attempt ended and still shows absence. While a POST is in flight, the
operation cannot be resent. Completion, failure or cancellation starts
the monotonic wait. A shared walk started earlier cannot
authorize a retry. Restart the monotonic wait on reopen for
any outstanding attempt. A visible non-final match prevents reposting.
Finalization clears pending by member and operation ID even if a rebuild
captured different context. The earliest applied row owns the receipt.
A late duplicate has no second effect.

Test a crash before POST, a lost response followed by a rate limit, racing
explicit retries, both copies landing, and database loss before and after
visibility. Check one effect, the original receipt and the next actor write
on both incremental and cold replicas. Test Native and fold retries after
board acknowledgment, including a rebuilt replica, two rejections then one
success, and replay after success. A rejected invocation posts once. A retry
that settles an uncertain rejection posts nothing. Two later concurrent
retries together post once at the next index.

## Private recovery (#503)

Proposed extension of [step 6](../architecture/identity-and-membership.md#private-provider-flows-step-6).
A bound room uses the existing actor slot, reservation, cursor, transaction
and receipt. Rebuild pending membership actions from final decisions and
ordered presence in that fold. Never maintain a second membership ledger.
The issuing profile owns share secrets outside the rebuildable projection.

A valid public share claim is a standing request. Serialize it behind the
mediating member's existing pending operation. Bind retries to the original
claim and frozen `redeem_share` operation. A duplicate delivery never starts
a new redemption. Reconcile pending work before switching members. Only
the original member can retry its wire. A remaining sibling can mediate
an unresolved claim after the original member leaves only after checking
the final prefix for a spend, removal or outstanding attempt.

**Single exception to explicit retry.** The mediator may resend the identical
attestation after proven absence under the [existing timing and attempt
rules](#public-fold-reservations-502). It waits through an in-flight POST,
an unsettled match, a gap or uncertain authorization. A final rejection ends
that attempt. An offline issuer catches up from the public claim history
when its issuing profile returns. No other operation gains automatic retries.

For add, kick and leave, refresh final history and current access immediately
before acting. A matching provider event after the decision completes the
transition. A timeout calls for reconciliation. A snapshot showing the
requested state can suppress a redundant call but cannot manufacture an
event. An already-present response counts as a successful add. With a
missing event, retain the hold. Never retry an add after decline, removal
or revocation. Never kick while a sibling still has access.
