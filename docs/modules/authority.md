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

## Bounded history reads (#522)

The fold keeps one read path. A warm replica reads newest first from the
backend, through the page that contains its anchor, instead of from genesis
on every command.

**Anchor.** The fold state stores `anchor_position` (the backend order value
of the row at `cursor - 1`) and `anchor_chain` (the chained digest of every
row through that cursor). `fold_rows` stays `(idx, digest)`; no column is
added. The anchor index is `cursor - 1`. The chain starts empty at genesis
and is `sha256(previous_chain, row_digest)` per row.

**Read.** Fetch pages newest first until a page contains the anchor row.
Reverse to ascending order and require strictly increasing positions with no
gap. For every fetched row whose index is below the cursor, compare its
digest with `fold_rows`; a missing row, a different digest or a page that
does not reach the anchor is a mismatch. Fold rows at or after the cursor
exactly as the full walk does, with the same finality rule
`started - first_observed >= settle`, extend `anchor_chain`, and commit the
new anchor with the same cursor CAS. For a row after the cursor,
`first_observed` is keyed by the chain continued from `anchor_chain` through
that row, never by the row digest alone: a late row inserted before it
changes the key and restarts its settle wait. A quiet room reads one page.
More than one page of new rows reads as many pages as needed plus the anchor
page.

**Fallback.** A missing anchor, any digest mismatch, a gap, or history
shorter than the cursor runs one full walk from genesis. The caller states
explicitly whether the rows are a full walk or a bounded range. Only a full
walk may set `diverged` for a mismatch or short history below the cursor; a
bounded range asks for a full walk instead. The full walk recomputes the
chain and compares it with `anchor_chain` at the cursor. If it does not
match, the room diverges with `history_lost`; an edited row that no longer
matches its stored digest records its sender, as it does today. No bounded
read may silently skip a comparison.

**Full walks.** A full walk runs at first join, on reopening the profile, on
any mismatch, missing anchor or short history, and 24 hours after the last
full walk. The interval uses in-process monotonic time; nothing is stored,
because reopening walks fully anyway. There is no background job and no
`catching_up` state: when one is due, the next read simply is a full walk,
shared like any other, and if it follows a POST it is also the confirming
read. Existing fold files need no migration: they have no stored anchor, so
the missing-anchor rule gives them one full walk.

**Limits.** See [bounded history reads](../architecture/identity-and-membership.md#bounded-history-reads)
for what a bounded read cannot detect, the disagreement window between warm
and cold replicas, and why divergence is not repaired in place.

**Absence proof.** A gap-free read from the anchor to the head proves absence
for a pending operation. A row older than the anchor is covered by the
`settle` promise, not by the bounded read; if it appears, that is the
divergence case above. The receipt rules do not change: one effect, one
receipt, and a repost only after a walk that proves absence.

**Request counts.** The Slack adapter uses `_LIMIT = 100` rows per page.
Slack `conversations.history` allows up to 999 per request for the supported
tier and recommends 200. In `PublicRoom.execute`, a read makes one walk, or
two when the first finds unsettled rows. A posting command makes at least
three walks: before the POST, the walk that first sees the row, and the walk
after `settle`; an unsettled first walk makes a fourth. Each walk costs
`ceil(N/100)` pages before this change. After, with `k` rows after the
cursor, a walk costs `floor(k/100) + 1` pages: the anchor page plus one page
per 100 new rows. Exactly 100 new rows therefore takes two pages, not one.
One full walk still runs every 24 hours.

| Rows | Before, read | Before, post | After, read | After, post |
|---|---|---|---|---|
| 100 | 1-2 | 3-4 | 1-2 | 3-4 |
| 1,000 | 10-20 | 30-40 | 1-2 | 3-4 |
| 10,000 | 100-200 | 300-400 | 1-2 | 3-4 |

The after column assumes fewer than 100 rows after the cursor, including the
command's own; exactly 100 new rows adds one page per walk. The daily full
walk costs `ceil(N/100)` pages and is not per command.

Slack's `conversations.history` docs keep Tier 3, with a limit of 999
messages per request, for internal apps, Marketplace-approved apps and
installs from before May 29, 2025; other distributed non-Marketplace apps
get the low tier, at most 15 messages per request
(https://docs.slack.dev/reference/methods/conversations.history/). Fold rooms
are supported on the Tier 3 case, which includes the one-internal-app-per-
person model; a distributed non-Marketplace app is not supported. A user can
tell from the app's distribution status: internal, Marketplace-approved or a
pre-May-29-2025 install is supported; a distributed non-Marketplace app is
not.

**Phase B tests.** An anchor-page hit reads one page and reaches the same
chain as a full walk. A missing anchor or digest mismatch triggers exactly
one full walk; a chain still not reproduced diverges. A late row below the
anchor lets a warm replica accept an operation a cold replica rejects; the
full walk diverges and no reported receipt is retracted. An edit or deletion
on the anchor page is detected; below it, only at the full walk, and it
diverges. A gap-free anchor-to-head read proves absence and a repost yields
one receipt. Reopen and the 24-hour rule run a full walk with no
`catching_up` state. With an unsettled row after the cursor, a late row
appears between the cursor and it: the unsettled row's wait restarts and no
receipt is returned early. Replicas at the same cursor reach the same chain
after a full walk. The same short list passed as a full walk diverges, while
passed as a bounded range it asks for a full walk. A bounded read with
`k = 99` and `k = 100` rows after the cursor takes one and two pages
respectively. A fake adapter counts 100, 1,000 and 10,000 rows at page size
100 for reads and posts and asserts the budget. A crash before commit reuses
the anchor and chain. A cold replica still bootstraps from genesis.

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
