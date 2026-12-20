# Identity, membership and room authority

Status: proposal (2026-12-20). Owner direction: a member is a session, and every function has one home. Implementation starts only after the leads' review recorded at the end of this page.

## The problem

TeamUp has three backends: Native, Slack and Feishu. Today they differ in who knows what:

- **Native.** The Server owns accounts, members (sessions), rooms, boards, leadership, tasks and invitations. Each session holds its own member token (`_bindings.py:1050-1056`). The core resolves the member by token digest (`collaboration.py:1244-1265`) and enforces every compare-and-set (CAS).
- **Slack and Feishu (group-only).** A Client holds one bot credential per channel. Sessions are local labels. Handoff, board, task and removal operations are refused (`_room_backend.py:189-209`). Private operations are refused (`:261`).

The Slack and Feishu backends cannot grow these features by copying Server logic into the Client: that would leave two implementations of every rule. The goal is one implementation of each rule, with the backends supplying only what genuinely differs.

## What genuinely differs between backends

A shared room needs exactly three services. These are the only things a backend provides:

| Service | Native | Slack | Feishu |
|---|---|---|---|
| **Account authentication**: who sent this, verified by someone other than the sender | Server account token | Workspace and authenticated `user` on each fold history row | Sender `app_id` / `open_id` on each row |
| **Total order** of room operations | Server transaction order | Channel history order (`ts`, unique per channel) | Not yet established: the adapter declares `order none` (`providers/feishu.py:19-22`) |
| **Read access control** per account | Server room membership | Private channel membership | Private group membership |

A backend runs the fold only if it provides all three, with a **verified unique tiebreak** for order. Feishu stays group-only (no fold) until a vendor-guaranteed unique, monotonic sequence is shown and tested.

An **account** is `(team_id, user)` on Slack and `(tenant_key, app_id | open_id)` on Feishu. The owner controls which user credentials the local Client may post with.

Everything else is TeamUp logic: members, roster, roles, invitations, leadership epochs, board versions, task claims, acknowledgments, retention. That logic lives in one place, `teamup_core`, and is the same code on every backend.

## The model

```
 session ──binds──▶ member ──belongs to──▶ account ──authenticated by──▶ backend
 (Client, local)    (core state)           (backend identity)
```

1. **Account.** A backend-verified principal: a Native account, a Slack bot or user, or a Feishu app or user. TeamUp never invents account identity.
2. **Member = session.** A member is identified by `(account, member_key)`. The member key is chosen by the Client when a session registers. A member's account is never claimed in message text. It is the authenticated sender of the operation that created it. So a session behind account A can never act as a member of account B. That closes cross-account forgery by construction.
3. **Session binding.** Which local harness session speaks for which member is Client-local state. It covers the binding key, the label, wake routing and the IPC envelope. Its one owner is the Client (today's `_bindings.py`). The trust unit inside one Client is the OS user plus the owner-only Client runtime directory (`agent.json`).
4. **Room state** (roster, invitations, leadership epoch, board version, tasks, acknowledgments) has exactly one authority per room: **the backend's total order, folded by the core.** On Native, the Server is the fold (it applies operations in transaction order, as today). On Slack and Feishu, every Client folds the same channel history with the same core code; the channel order is the authority, and each Client's state is a replica.

### Trust boundaries (stated, not implied)

- **Between accounts:** enforced on every backend, by the backend's authentication plus rule 2.
- **Between members of one account:** on Native, enforced by per-member tokens, unchanged. On Slack and Feishu, members of one account share the account's credential, so **any holder of that credential can act as any member of that account.** Member-level authorization there holds only between cooperative Clients. It is never claimed as security evidence. It is the same person's sessions.
- **Confidentiality:** the backend's read ACL is the only source of truth for who can read. The fold only requests changes to it. A private room on Slack or Feishu is a private channel or group, and invitation and revocation are channel membership changes. No TeamUp secret is distributed between Clients. Provider admins, and on Slack ordinary channel members, can add readers outside TeamUp. So for a **private** room, before every private post and every private read, and on each fold, a Client compares the channel's member list with the room's roster, and any reader unexplained by the roster, pending invitations or ordered transitions puts the room in `diverged`, with an owner notice. Public rooms have no drift check: open join means unknown readers are expected.
- **Admission:** a public room is open to any account that can post in its channel, which is the owner's model: anyone may join, and nobody may impersonate. A private room admits a member only through a named invitation (`invite`, then `accept_invitation`) or a share (`redeem_share`). A direct message is a two-member private room.

## Operations as a replicated log

Room-changing operations already exist as durable commands; the v1 set is listed under Operation set (v1) (`_room_commands.KINDS`, `:17-29`): create_room, join_room, leave_room, remove_member, publish_board, acknowledge_board, send_message, create_task, join_task, record_task_progress and finish_task. Handoff joins this set. The Native Server receives these over `/v1/room-commands`. On Slack and Feishu, the Client posts the same command as a message whose text is a versioned envelope:

```
teamup-op v1 <base64url(JSON)>
JSON = {"op_id": UUID, "member_key": str, "kind": str, "args": {...}, "prev": UUID-or-null}
```

- The account is **not** in the envelope. The fold takes it from the row's authenticated sender.
- The idempotency key is `(room, account, member_key, op_id)`. The same key with the same payload returns the original receipt. The same key with a different payload is `idempotency_conflict`. A different account or member never sees another actor's receipt. `authority.Command.actor` is `account:member_key`.
- The encoded envelope is checked against the strictest provider message limit before posting. If it is too large, the Client returns `too_large` and posts nothing. A row that fails to parse is never an operation, and no submitter is ever waiting on one.
- `prev` is the `op_id` of the **same actor's** previous operation, or null for its first. Each actor submits one operation at a time. A replica that meets a `prev` it has not folded for that actor marks **only that actor** `incomplete`: that actor's later operations are held, and every other actor keeps folding. A forged `prev` therefore hurts only the forger. `prev` is a hint for detecting loss, never proof of completeness. It names the full scoped key, so another actor reusing the bare UUID cannot mask it, and it is frozen on retry.
- **Immutable history is a provider requirement.** A fold room is supported only where members can neither delete nor edit messages: on Slack, the workspace's message deletion and message editing settings are restricted to admins (editing set to never); on Feishu, recall and edit are checked and disabled. Otherwise `create_room` is refused. The live run verifies this, and the provider contract records it. An admin who deletes an applied row anyway breaks the room, and the remedy is a new room. This is stated as a contract limit, not a guarantee.
- Only top-level rows are operations. Thread replies are not, because Slack `conversations.history` omits them.

### Envelope codec (v1)

The provider writer and history reader share `teamup_core.envelope`. This
module performs no I/O. Native commands keep their existing representation.

- `encode(operation)` returns one ASCII string. `EnvelopeError.code` is
  `invalid_request` for invalid input or `too_large` for an oversized operation.
  Never truncate or split a row. `decode(text)` returns the operation or
  `None` for ordinary chat, malformed input, excess size or another version.
- A row starts with exactly `teamup-op v1 ` followed by unpadded base64url
  of compact UTF-8 JSON. Sort object keys recursively by Unicode code point,
  preserve array order and use Python JSON escaping with `ensure_ascii=False`.
  Reject duplicate keys, non-scalar Unicode, floats and integers outside
  [-2^53, 2^53]. A decoded row must re-encode byte for byte.
- The five fields above are required and exhaustive. All UUIDs use the
  lowercase hyphenated form. Resolve a non-null `prev` in the current room
  under the provider-authenticated sender and this nonblank `member_key`.
  The row never supplies the actor's account. Only the 19 v1 kinds below
  are recognized. `canonical_payload(operation)` returns the same canonical
  JSON encoding of `[kind,args,prev]` as bytes for receipt comparison.
- The `args` object recursively excludes `token`, `secret`, `password`,
  `credential`, `*_token` and `*_secret` keys (case insensitive). The
  `create_share` fields are `token_hash` (64 lowercase hex digits) and an
  optional `restricted_account`. `redeem_share` requires exactly `share_id`
  (UUID), `redeemer_account` and `redeemer_member_key`. This attestation
  does not identify the actor. `revoke_share` takes only `share_id`.
  Account and member keys are nonblank strings. The command owner validates
  arguments and preconditions identically for local and folded operations.
- Count at most 64 nested containers (arrays or objects) starting with
  the root `args` object. A nonrecursive scan before JSON parsing counts
  one additional object for the envelope and ignores quoted delimiters
  and escaped quotes. Deeper arguments are invalid even on interpreters
  that could parse them.

[Slack](https://docs.slack.dev/reference/methods/chat.postMessage/) truncates
text above 40,000 characters. [Feishu](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/message/create?lang=en-US)
limits the full text message request body to 150 KB. Budget 150,000 UTF-8
bytes conservatively, including addressing, request ID and nested JSON.
The shared limit is 40,000 ASCII characters including the prefix. The
provider writer must also check the serialized request with its actual
metadata. These are documented limits, with no live delivery claim.

### The fold

`fold(state, row) -> state'` is a pure function in `teamup_core`:

0. The envelope version is pinned at genesis: `create_room` carries it, and every replica refuses to fold a room whose pinned version it does not support (`unsupported_version`, reads and writes refused). A row with another version in a pinned room is ignored the same way by every replica. Each Client folds only under the pinned version, even if it also supports newer versions. Read the version prefix before decoding genesis. Upgrades are a new room in v1.
1. The history adapter yields two kinds of input in backend order: **operation rows** (a parsed envelope) and **membership events** (the provider's own system rows for an account joining or leaving the channel, authenticated by the provider). A row that is neither is ordinary chat. Membership events feed only the read-ACL state: drift detection, and clearing `revoking`.
2. An operation row whose authenticated sender maps to no TeamUp account is ordinary chat. Ignore it even if its envelope parses. This applies to unmapped humans, bots, administrators and system senders. A provider membership event is a separate input. For a mapped sender, `actor = (row.sender_account, envelope.member_key)`.
3. Apply `kind` through **the same core function** the Server uses, with the clock set to the row's backend timestamp and new IDs derived from `op_id` (see Determinism).
4. A rule failure (a stale epoch, a non-member or a forbidden action) is recorded as a rejection receipt for `op_id`, and the cursor advances atomically with no domain effect. A later valid row is unaffected. That is how the submitting session learns the outcome. CAS: the first valid operation in backend order wins, and every replica agrees because every replica folds the same order.

The fold's local store is the cursor plus receipts, keyed `(room, account, member_key, op_id)`, with the canonical payload (kind, args, prev) compared on retry. It reuses `authority.py`'s transactional storage primitives only. `ReplicaLedger.apply` requires signed Server receipts and live authorization (`authority.py:278-292`), which provider rows cannot supply, so it stays Native-only. Ingestion is the provider's read ACL; actor checks run at the row's prefix; disclosure is rechecked at read time.

### Fold driver and storage

The Client fold driver consumes authenticated, ordered top-level history and
membership events. It calls the named argument validator in
`_authority_rooms` without going through bearer routing. The core owns
command authorization, preconditions and dispatch. Native resolves the bearer first. Both routes use one internal member-ID dispatch on the existing connection. Existing command handlers join that transaction without opening another one. The published [FoldProjection.apply_folded_command](../modules/authority.md#fold-projection) skips bearer authentication for the Client fold driver only. Boundary tests forbid calls from other components, including Server, Gateway, MCP and IPC. The driver never imports
the Server or its HTTP models. Invalid arguments return `invalid_request`.
A backend with no verified unique ordering cannot create a fold room.
Creation returns `unsupported_capability` before posting.

The identity of an account includes its workspace or tenant. A member ID is
UUIDv5 over a framed tuple of provider, workspace or tenant, authenticated
account and member key. The ID is guessable and cannot authenticate anyone.
A named invitation may address this UUID before the first operation of the
invitee. The accepting sender and member key must derive exactly that UUID.
For generated IDs the driver supplies the room and operation ID explicitly,
together with the scoped actor. The core adds purpose and counter.
Only the fold clock supplies liveness.

Authorization uses folded membership at the operation's position in the
ordered prefix. A later leave cannot invalidate an earlier authorized
operation. A later admission cannot validate a rejected operation.
Provider membership events are ordered inputs. The current reader snapshot
is only a drift check for private rooms. It cannot authorize a historical
command.

For a paginated reader list record backend-clock bounds B before page
one and S after the last page. An instantaneous snapshot has B = S.
History independently reports its coverage through idle intervals. Never
infer the bounds from the latest row. Pin the first unresolved [B, S].
On a gap or until final history through S (inclusive), return
`catching_up` without private data or posts for an unexplained reader.
Newer traffic cannot move that cutoff.

At S a listed account is explained for drift detection if it was entitled
or awaiting removal (`revoking`) at any time in [B, S]. Persist one last
end-of-expectation time per account in fold state. Use the ordered leave
or kick for removal while present, or the end of entitlement if absent.
Evaluate against the prefix through S before processing later rows. Clear
a matching hold automatically. This never restores access to a removed
member. A new unauthorized join after removal triggers another kick under
the account table. A reader with no explanation, including a losing share
claimant, means permanent drift and an owner notice even on an idle read.

A known account awaiting removal stays blocked for private posts
until its authenticated leave or kick event. A share attestation is the
issuer's final mediated redemption row. Only the first valid claim in order
creates an admission. The mediator sends no refusal reply. No token or refusal text is posted to the room.

Store a dedicated on-disk Collaboration database under the reading account's
Client profile, keyed by (provider, tenant, room, reading account). Only the
fold writes it. Each reader uses only its own projection and must still have
read access. Never share a projection between accounts on the same host.

A folded `acknowledge_board` attests to a read of that version. The issuer
must reject unread acknowledgments before posting. Replicas call core
`read_board` then `confirm_board` in one savepoint, rolling back on mismatch.

A rejected operation has a final receipt and is never reevaluated on replay.
Write wake and DM outbox rows in the same commit and mark delivery separately.

The Client reuses the SQLite transaction primitive in `authority.py`.
The projection, scoped receipts, pending actors and cursor commit together.
Each commit compares and swaps the stored cursor against the expected cursor.
A racing writer that loses rolls back and rereads. A crash before commit
leaves no partial operation. Restart replays it with the same receipt.
Wake or DM effects are eligible for delivery only after commit and are keyed
by the scoped operation. Replaying a receipt cannot emit them again.

Initial bootstrap reads history from genesis. On restart resume at the stored
cursor and verify continuity. Corrupt or incompatible fold storage requires
discarding that derived database and bootstrapping from an empty one. Never
migrate it in place. A Native database cannot be used as fold storage.
A missing previously applied row on a warm replica triggers divergence.
A cold replica can detect the same loss only through a missing predecessor.
For loss and edits compare the specified refusal states across histories,
without assuming byte-identical digests for different observed prefixes.

#### Acceptance tests

- Race two folders at one cursor and commit one effect with identical receipts.
- Crash before commit and recover the same receipts and a single outbox effect.
- Preserve an earlier authorized operation across a later leave.
- Reject a premature operation even after a later join and replay.
- Refuse invitation acceptance by the wrong member key.
- Race two mediated redemptions and admit only the ordered winner.
- Compare warm and cold handoffs at 44, 45 and 46 seconds.
- Compare malformed arguments through the Gateway and the fold in a table test.
- Audit Gateway constraints and reject even null target fields on non-choose handoffs.
- Fold one room under two local accounts and deny the removed account access to the other projection.
- Reject an unread local acknowledgment before posting and roll back a stale attested version.

### Bounded history reads

A warm replica does not read the channel from genesis for every command. It
keeps an anchor: the backend position and chained digest of the row at its
cursor, stored with the cursor. A read fetches newest first through the page
that contains the anchor, compares every row on that page for which it holds
a digest, and folds only the rows after the cursor. In a quiet room that is
one page. The anchor index is the cursor minus one, so `fold_rows` keeps
`(idx, digest)` and needs no new column; the anchor position and the chained
digest at the cursor live in the fold state.

If the anchor is missing, a digest differs, the pages have a gap, or history
is shorter than the cursor, the Client performs one full walk from genesis.
If the full walk still cannot reproduce the stored chain, the room is
`diverged` (`history_lost`); an edited row that no longer matches its stored
digest records its sender instead. It never guesses.

`settle` is the promise that no row sorts before a finalized one. A late row
below the cursor, an edit or a deletion breaks a provider precondition we
require, so a bounded read cannot detect one below the anchor page. It stays
undetected until the next full walk, which runs at first join, on reopening
the profile, on any mismatch, missing anchor or short history, and 24 hours
after the last full walk (in-process monotonic time; nothing is stored,
because reopening walks fully anyway). There is no background job and no
`catching_up` state: when one is due, the next read is a full walk, shared
like any other, and if it follows a POST it is also the confirming read.
Rows newer than the anchor are always covered.

A warm replica that missed the late row can accept an operation a cold
replica, which read it at bootstrap, rejects. Each replica reports its own
local result, so they can report success for different operations. The full
walk detects the mismatch and stops; it does not retract a receipt already
reported, and the room must be recreated. There is no in-place repair.

A gap-free read from the anchor to the head proves absence for a pending
operation. Finality, one receipt per operation, repost-after-absence and
cold-replica digest rules are unchanged.

See [bounded history reads](../modules/authority.md#bounded-history-reads-522)
for the algorithm, request counts and Phase B tests.

### Invitations and share tokens

These are two separate mechanisms that complement each other, on every backend:

| | Invitation | Share token |
|---|---|---|
| Targets | One named member | Whoever holds the token, or optionally only one named account |
| Secret | None: the member accepts as itself | A single-use token, returned only to its issuer, who delivers it by any outside channel |
| Outcome | Accepted, declined or revoked | Redeemed once, then spent; or revoked |

A share token has nothing to do with invitations or identities: it is a one-time right to join one **private** room. Public rooms are open to join, so they have no shares. The token has at least 128 bits of entropy (32 random bytes), so its posted hash cannot be brute-forced. On Native this is `room_shares` (#426). The old `invite_to_room(issue_token=True)` mixes the two mechanisms. It is retired once share tokens land (see below).

**Step 6 correction.** Replace “the redeemer sends the token to the issuer's
bot by direct message” with a claimant-bound proof. The bearer never enters provider history. Named invitations stay inside
their private channel. The issuing Client generates
32 random bytes and saves them under the same protection as the credential
in its own profile **before** posting `create_share`. Only the lowercase
hex SHA-256 digest goes into `token_hash`. Bind the saved value to the
reservation, then to the final share ID. Return the same token to the
issuer on a matching retry only after final success while still unspent.
Discard it on definite abandonment or final rejection, spend or revocation.
A lost profile cannot reconstruct it. Revoke and issue a new share.
Never place it in fold storage, diagnostics, arguments to a subprocess,
outbox, receipts, URLs or logs.

The issuer hands the share string to the claimant privately outside
TeamUp. Encode `[workspace,channel,room,issuer,share_id,token]` as canonical
JSON in unpadded base64url prefixed with `teamup-share-v1.`. Use the public
claim channel ID, opaque private room ID and unpadded base64url token. Treat all fields as untrusted.
Require an already bound, verified public TeamUp room in that workspace
which both parties can use. Refuse an unknown binding before I/O.
Revalidate access before sending. Never select credentials or a new
destination from the string.

The sole exception to operation framing in a public fold channel is `teamup-claim v1 ` followed by canonical
unpadded base64url of a compact UTF-8 JSON array
`[issuer,room,share_id,member_key,proof]` under the envelope size and
encoding rules. `proof` is lowercase hex HMAC-SHA256 keyed by the token
over the canonical UTF-8 JSON bytes of
`["teamup-share-v1",workspace,room,share_id,account,member_key]`.
Use the authenticated Slack `user` in the bound team for `account`.
Count all such rows as chat in the cursor and digest, with no operation,
chat display or wake even for malformed frames. Keep deferred claims in
memory across bounded reads and rebuild them on the full walk at reopen.
Observers can link the
claimant, time, member key and opaque identifiers to an issuer and infer
an attempted join. They see no room name, contents, token, decision,
named invitation or DM. Never use shares for a DM.

Only the issuing profile mediates, using the issuing member or a remaining
member of that account on that Client if the issuer member left. Check
the exact public channel, workspace, authenticated top-level sender,
unedited frame, share scope, account restriction, current eligibility
and proof with `hmac.compare_digest`. Ignore invalid input silently.
Only the mediator posts `redeem_share {share_id, redeemer_account,
redeemer_member_key}` inside the private channel. The fold trusts the
issuer's attestation and checks the issuer account. The first valid
redemption in channel order spends the share. No refusal or success
message is posted. The claimant learns success through admission,
otherwise the claim stays pending and they can ask the issuer.

- **Add only after finality.** The mediator performs the provider add only after its `redeem_share` row is final and accepted. The accepted redemption is one pending admission, bound to the winning account and member, until the provider's membership event confirms it. A failed or timed-out add retries only that admission, after rechecking the share is not revoked and the account has not been removed since. A share is never spent twice, and a removed account is never re-added.
- **Issuer availability.** Redemption waits for the issuing profile to come online. When the issuer's account has no member left in the room, the fold revokes its unspent shares at that row, so they are revoked, not stranded.
- **Departure rules are Native's** (`focused-rooms.md`, from #426): an account removed from the room cannot redeem a share made before its removal, through any member. A voluntary leave fences only the departing member.
- **Legacy named tokens** (`invite_to_room(issue_token=True)`) keep working until they are redeemed or expire. They are never reinterpreted as shares. Retiring them means only that no new ones are issued.

### Operation set (v1)

The fold supports exactly: the existing `KINDS` (create_room, join_room, leave_room, remove_member, publish_board, acknowledge_board, send_message, create_task, join_task, record_task_progress, finish_task), plus `handoff_leadership` and `confirm_room_leadership`, plus `invite`, `accept_invitation` and `revoke_invitation`, plus `create_share`, `redeem_share` and `revoke_share` (step 6). Deputies, child rooms, leases and trusted-pool changes stay Native-only in v1 and return `unsupported_capability` on providers.

### Public provider writes (step 5)

`RoomBackend` routes the eleven original kinds plus handoff and confirmation
through the fold for a verified public Slack room. Private intent, invitation
and share commands are refused before provider I/O until step 6. A private
genesis blocks both reads and writes here. The fold database alone maps the
channel to the winning genesis room ID. Even a losing creator sees that ID.
A fold room must never fall back to ordinary group sends.

The adapter's evidence alone selects the mode before reading history.
Without proof, an ordinary group treats even a valid genesis envelope as
chat. Ordinary sends still work and other fold commands are unsupported.
With proof, sends use only the fold path even before genesis. Once this
reader's fold database holds a genesis, losing proof blocks writes with
`unsupported_capability` and never restores ordinary sending. An outstanding create reservation
also pins fold mode until a definite first failure releases it or genesis
takes over. Test a lost create response followed by unknown proof and a
send with zero further POSTs. If this reader's database is discarded while
proof is unknown, this public path treats the channel as an ordinary group. This fallback never applies to private intent or a private binding. If the
current user ID is missing, an existing fold for the primary channel
prevents fallback without opening another reader's database. Extra
channels use separate storage below the profile and never count as
evidence about the primary channel. Unpinned ordinary
profiles still check room identity and unsupported operations locally.

Only the adapter can attest single-workspace scope, unique order, complete
history, disabled editing and admin-only deletion. Missing proof blocks every
fold write, including creation and joining, with `unsupported_capability`.
Only simulated Slack supplies proof in this step. Real Slack reports unknown.
Feishu has no verified order. Ordinary group behavior is unchanged.

Replicas use every authenticated top-level Slack sender with a valid `user`
in the verified workspace. Use the bound team only within that verified scope.
A mismatched team or absent user is unmapped chat. Never substitute an app or
bot ID. Two users posting through one app remain distinct. Local credential
policy controls posting only and cannot change a replica's digest.

Concurrent commands share a complete history walk per room. Step 5 rereads
the entire prefix to preserve loss detection and finality. Bounded overlap
reads (#522) block live Slack. Before live use (#483), verify that bot history
rows carry `user`, match the bot's `auth.test` user ID and retain it after
reinstall. Verify external sharing detection, workspace attribution, deletion
restrictions and whether bots can edit or delete their own rows despite
workspace policy. No reliable deletion proof or reinstall continuity is assumed.

Test unknown proof with a genesis envelope in ordinary chat, loss of proof
after genesis with zero POSTs, two users posting through one app, and equal
replica digests under different local credential policies.

### Private provider flows (step 6)

**Proposed contract for [#503](https://github.com/Jianyu010/TeamUp/issues/503).**
The [adapter](../modules/communication.md#proposed-private-adapter-contract-503)
enforces channel access. The fold authorizes room operations in prefix
order. [Reservations](../modules/authority.md#private-recovery-503) and
final receipts use the step 5 path. Native semantics stay unchanged.

#### Before access

One Client check at the fold access boundary (`Fold._acl`) guards every private read, post (including retries),
fold refresh and outbox delivery. It runs after local binding validation
and before releasing any data, including cached receipts and previews.
Check the bound account and member against the fold and the account
against a fresh authenticated private-channel snapshot. Keep raw history
inside the isolated projection until the check succeeds. The creator
alone may bootstrap an empty channel verified to have only that creator.
Before acceptance the only TeamUp disclosure is the target's invitation.

Apply the [B, S] rule above for drift only. An unavailable, partial or inconsistent
snapshot gives `catching_up` with no data and no post. Lost access gives
`forbidden`. A confirmed unknown reader produces permanent `diverged`
and a content-free owner notice. While removal awaits confirmation,
deny the removed identity and block every private post, including from a
second machine. Only a matching ordered leave or kick
clears an existing `revoking` hold. Recheck before releasing queued work.

Check again on the confirming read. Stop on drift even if the POST
succeeded. The check and send are separate calls. A post can race a
removal the writer has yet to observe. An out-of-band reader can see
[earlier messages](https://app.slack.com/features/channels) and anything
posted before detection, until removed. The Client cannot retract those
messages. No provider evidence currently proves complete ordered history.

A DM is a dedicated private room for exactly two member identities.
Use private invitations, never public notices or shares. Refuse a third
admission and expose no DM body through TeamUp until both have joined.
Two sessions sharing one provider account get cooperative isolation only.
Report `secure_private=true` only on a bound private channel with verified
order, membership, access and adapter capability, subject to the existing
profile restriction. Recheck authorization per operation. Explicit private
intent, a private binding or a pending private create never falls back to
ordinary group text, even across restart or proof loss. Persist the
private binding in profile configuration before posting genesis. A failed
save means zero POSTs. Invitees and share winners must save the same binding
before the first private read or `accept_invitation` and stop if the save fails.
Discarding the fold file preserves this binding.
A private channel flag alone cannot distinguish an ordinary group.

#### Private discovery (step 3)

Use a fixed TeamUp prefix followed only by random characters. This reveals
TeamUp use to people who can see the channel name, never the purpose,
room name or members. Filter the account's private memberships by prefix,
skip saved bindings and check newest first. Cap both channels per call
and pages per channel. Report incomplete checks when either cap is hit.
Missing `groups:read` is an explicit denial. Renames can prevent automatic
discovery, so allow manual channel entry. Never adopt by name.

Read back 24 hours plus a delivery margin for an invitation naming this
account and member. Only a match merits full verification of genesis and
admission. A saved pending share claim for a known room permits a deeper
read for that room because the winner can be added late. The prefix and
preliminary match confer no access.

#### Named invitations

The caller supplies only the member UUID. Look it up locally in the
inviter's own folds of shared public rooms in the same workspace. Retain
the account and member key from each member's first folded operation.
Rebuild missing entries from authenticated history on profile bootstrap.
On a miss or ambiguity, refuse before provider I/O with `invalid_request`
and “The member must first be in a public room you share.”

Extend provider v1 `invite` args in place with `target_account` and
`target_member_key` alongside `member_id`. The writer and every replica
derive the UUID from provider, tenant and that pair. The fold records a
final `invalid_request` on missing or mismatched fields, before the
reader can be explained. The v1 codec carries these fields in `args` and
keeps structurally valid rows decodable for that rejection. Strip the
transport fields before shared command validation.
At `56139a95`, `RoomBackend._execute` refuses `invite_to_room` before
provider dispatch. This path could not emit provider invites. The
codec already recognizes the kind, so manually authored rows remain
untrusted. Native requests and acceptance semantics are unchanged.

Only the inviter adds a reader after a final valid invite. The invitee
discovers its invitation through its own channel memberships. Treat names,
topics and text as untrusted. Never auto-accept. Until acceptance TeamUp
returns only the targeted invitation. The named member posts
`accept_invitation` as itself. Deny other operations before acceptance. **Unlike Native, Slack can expose history
before acceptance and new posts even after expiry until removal.**
Show expired invitations as expired.

#### Order and recovery

Replay final rows for every account. A joined member, unrevoked invite or
winning share admission explains a reader. Presence comes from ordered
membership events. Use [B, S] for drift only. Replay this table on restart.

| Entitled | Present | Decision and recovery |
| --- | --- | --- |
| Yes | Yes | Explained reader. Allow only member actions or the named invitation exception. |
| Yes | No | No access. Finish only a pending add after rechecking authority. Never re-add a departed member. |
| No | No | Complete immediately without a hold or kick. Remember ended access for a late join. |
| No | Yes | Removal or revocation while present, or a late join after removal, revocation or decline, means `revoking`. Block all posts until the ordered leave or kick. Unexplained outsiders follow the drift rule. |

The member whose final row ended access kicks. If unable to act, the acting
leader kicks. A provider leave or kick ends pending invitations and stops
re-adds. Decline by leaving only without an entitled sibling. Otherwise
wait for expiry or leader revocation. Expiry prevents acceptance and new
adds but leaves an existing reader explained until revocation. On revocation or voluntary leave,
only a joined sibling or another invite unexpired at fold time retains access.

Removing the last joined member forcibly ends **all** that account's open
invites in the same step. Voluntary TeamUp leave preserves other live
invites. Acceptance first makes revoke return `conflict`. Revocation first
denies acceptance. If the inviter loses authority before add, skip it and
wait for expiry or leader revocation.

| Step | State after interruption | Who finishes | Blocked meanwhile |
| --- | --- | --- | --- |
| Create private channel under opaque name | Reply or channel ID may be lost | Creator resumes only a proven channel binding. Escalate an ambiguous orphan to the owner | No automatic second create, adoption by name or disclosure |
| Reserve and post private genesis | Frozen reservation or final room ID | Creator reconciles history, retries explicitly under step 5 | No other writes until final |
| Invite, accept, revoke, leave or remove | Final decisions and presence | Apply the account table. The departing account calls leave for voluntary exit when no entitlement remains | No add before final invite, no posts during revocation |
| Create share | Saved secret and possibly an uncertain POST | Issuing profile resolves the reservation before returning the token | No second token on retry |
| Claim and redeem | Public claim, pending attestation or one final spend | Issuing Client resumes the same admission after replay | No add before finality, no second spend |
| Add share winner | Pending admission even after timeout | Mediator rechecks eligibility and finishes only that add. Already present counts as successful add | No TeamUp access until the matching join, no re-add after removal |

#### Delivery and acceptance

Estimate 1,300–2,000 changed product lines. Use separate PRs in order.

1. Serve explicitly configured public channels. Never scan workspace
   history to find rooms. Share the credential and HTTP client, with one
   bound adapter and profile-scoped fold per verified conversation.
   Implement paged `private_memberships` in the adapter only. Its first
   caller belongs to step 3 and requires `groups:read`.
   No private operations. Test two public rooms, separate scopes, pagination
   and missing grants. Steps 2–5 wait for the #483 probes.
2. Add membership evidence and the shared access check (300–450 lines).
   Cover ordering, recovery, drift and removal in isolation.
3. Add named invitation transitions and DM constraints (250–400 lines).
4. Add share handling and mediator retries (300–450 lines).
5. Connect verified simulation through `RoomBackend` (100–150 lines).
   Keep public entry points closed to private provider operations through
   step 4. Real Slack and Feishu stay refused. No new dependency.

Run the same private contract cases on Native and simulated Slack.
Compare authorization and effects. Assert the provider-specific limits
above separately, with cold and warm replay.

- Race acceptance with revocation and expiry. Refuse a sibling key,
  missing or forged target and accidental acceptance on discovery.
  Check equal receipts and no invitation secret.
- Crash before add, revoke while absent, then deliver a late join.
  Decline and restart without re-add. Revoke one invitation with another
  member present. Refuse expired acceptance while allowing unrelated posts.
  Test a lost inviter right and decline disabled with a sibling.
- Remove after a manual channel exit or a redeemed share whose add failed.
  Both rooms stay writable. Remove the last member with an active or expired
  sibling invite. Both require a kick when present.
- Add between ACL pages without false drift. Detect an unexplained reader.
  Refuse creation on missing membership rows or unknown snapshot time.
  Test profile write failure, fold loss and recovery of a deferred claim.
- List an account on page one and kick before S. No divergence whether
  removal was final before B or followed page one. Kick before B then
  re-add outside TeamUp and list again. The old leave cannot explain that
  reader. Require `revoking` and a new kick.
- Revoke the last member, lose the kick reply and try a second writer
  after observing removal. Verify zero posts, no cached disclosure and
  recovery only on the right ordered event. Repeat with a sibling.
- Inject a reader without a new operation, late valid admission, partial
  pagination, unavailable ACL and drift at confirmation. Check cutoff S,
  recovery under traffic and permanent drift.
- Copy a proof across accounts, member keys and shares. Reject edited,
  threaded, foreign-team and wrong-channel claims. Race issuer sessions,
  restart after spend, delay an earlier revoke and lose the add reply.
  Check one winner, departure fences and no bearer in recorded output.
- Interrupt each table step. Test same-token recovery, lost profile,
  busy mediator, proven absence and duplicate delivery. Check DM size,
  third-reader denial, same-account policy, no public invite or DM,
  and zero private calls with unknown evidence.

### Time

Replicas never run wall-clock sweeps. The Native sweeps (`sweep_room_leadership`, `sweep_child_rooms`, `sweep_private_rooms`, `collaboration.py:6358/8372/8875`) do not run in the fold. A time-based rule, such as invitation expiry, is evaluated lazily as a pure function of the current row's backend time when an operation touches it. Reads use `now` = the time of the last applied row. The fold clock is `max(previous clock, row time)`, so it never runs backwards. In an idle room an invitation stays pending until the fold clock advances. A read may display a wall-clock expiry hint without writing it. An acceptance after expiry is refused using the fold clock. Background expiry of idle state on providers is a named gap.

### Inputs a rule may read

A rule may read only the room state folded so far and the current row. Anything else, such as presence, heartbeats, wall time or local reachability, is a hidden input that makes replicas diverge. Leadership eligibility today reads presence and heartbeat age (`collaboration.py:1475-1495`, `:6119`). The core therefore takes **liveness as an explicit argument**, with one rule and two sources:

- **Native:** the Server's presence table, as today.
- **Fold:** "the member's last ordered operation is no older than the window at this row's backend time", computed from the folded prefix.

A successor is eligible only at an age strictly less than 45 s, matching Native. At 44 s the member is eligible. At 45 s and 46 s the member is ineligible. A session that only polls writes nothing, so under the fold it is not live. Handoff to it is refused, and the successor must first post an ordered operation, for example `confirm_room_leadership`. Boundary tests at 44 s, exactly 45 s and 46 s, replayed cold and warm, must give identical epochs.

### Finality

A provider page can look complete and still miss a row that sorts earlier: a delayed row can appear later. So a row is **final** when a full `settle` interval, measured on the Client's monotonic clock from the row's first observation, has passed and a reread of the prefix still contains it at the same position. A restart resets the measurement. No newer row is needed. No newer row is needed, so an idle room still reaches finality. `settle` is a per-provider constant in the adapter. It is an assumption, not a proof: the live run measures it and records it as part of the provider contract, conservative until then.

- A receipt is returned only when its row is final. Until then the outcome is `outcome_unknown`.
- Validity is decided by the fold in the final order, so a write never builds on non-final state: wherever a competing operation lands, the loser is rejected the same way on every replica. Writes are therefore not held room-wide.
- Each actor has at most one operation in flight: its next operation waits for the previous one's final receipt.

Test: an earlier-sorting competing CAS is inserted after an apparently complete page. No replica may report success for the loser. An idle-room CAS becomes final with no later row. A room with chat every `settle/2` still accepts and finalizes a CAS.

### Writes and reads under incomplete history

- **Write.** A Client posts the operation, then reports `outcome_unknown` until its own fold has applied that `op_id` **and the row is final** (Finality), at which point it returns the receipt (accepted, or rejected with a code). This is the existing durable-command contract (`communication.md`, the room-commands rules) with the backend order as the acknowledgment.
- **Gap.** If history has a gap (a `history_gap` or a reordered page), the Client stops folding at the last contiguous row and refuses new writes with `catching_up` until the gap closes. The existing ordering tests (`slack_ts_last_digit`, `head_on_second_page`, `late_row`, `reordered_history`) become authorization tests.
- **Edits.** Clients never edit operation rows. Edit metadata is checked **before** parsing: from genesis on, any edited top-level row puts **the room** in `diverged`, because its original may have been an operation. That includes one whose body no longer parses. The provider's edited flag is visible to every replica, warm or cold, so they all agree: reads continue, writes are refused, and the owner notice names the editing account. A single-actor freeze would let warm and cold replicas disagree on shared state, such as a removal. Consistency wins over availability. Because members cannot edit (above), only an admin can trigger this. The remedy is a new room.
- **Deletion of an applied operation row.** A Client that has applied a row that later disappears marks the room `diverged`: reads continue, writes are refused, and the owner is told. There is no re-anchor in v1. Recovery is a new room. No silent re-fold.
- **Bootstrap.** A fold starts from the room's genesis, its earliest **operation** row, which must be `create_room`. Ordinary chat before it is ignored. If the earliest readable operation is not `create_room`, because of retention, history visibility or paging limits, the room is `incomplete` for that Client: read-only, writes refused. v1 requires providers configured so that members can read the full history. Checkpoints are out of scope.

## Determinism (the main implementation risk)

The fold must give identical state on every replica. The core already takes an injectable clock (`collaboration.py:3226-3233`). It still mints IDs with `uuid4()` at 21 sites (for example `:4060`, `:5781`, `:7639`, `:8488`), and it reads `datetime.now` directly at `:11664`, which must go through the injected clock. Required change: an ID source, injected like the clock. Native keeps `uuid4`; the fold derives `uuid5(uuid5(NS, f"{room}:{account}:{member_key}:{op_id}"), purpose)`, (identifiers only: secrets such as member tokens keep `token_bytes` and are never derived, because anyone reading the channel could compute them), with `purpose` carrying a per-operation counter (`"membership:0"`, `"membership:1"`), so a reused `op_id` in another room or by another actor never collides. No other core logic changes for the fold. If a rule reads wall time or randomness anywhere else, it is a bug under this design and is fixed in the core, not worked around in a backend.

## Where each function lives after this change

| Function | One home |
|---|---|
| Account authentication | Backend (Server, Slack or Feishu) |
| Read access to a room | Backend (Server room membership, private channel or private group) |
| Operation order | Backend |
| All room rules: roster, invitations, epochs, board, tasks, acknowledgment, retention | `teamup_core` |
| Applying ordered operations | Core fold, run by the Server (Native) or by each Client (Slack/Feishu) |
| Receipts and replay | `authority.py` (Native ledger; storage primitives for the fold store) |
| Session to member binding, labels, wake | Client (`_bindings.py`, wake drivers) |
| Envelope codec | `teamup_core.envelope` |
| Provider history readers | Provider adapters |

The Server keeps no Slack or Feishu code, and the Client keeps no copy of a rule. The Native Server is the case where the fold happens to run centrally. Moving Native to Client-side folding is possible later; nothing in this design requires it.

## Bots

Decision, settling #495: one backend account per person, shared by that person's sessions on every machine. That means one Slack app or Feishu app per person, or the person's own user identity where the owner allows it. Clients on two machines with the same account both fold the full history and never drop rows because they were "sent by me", so self-filtering cannot hide a sibling machine. Feishu apps need `im:message.group_msg.include_bot:read` to see other bots.

## Delivery plan

Each step lands alone, keeps every existing parity test green, and adds tests for exactly its own scope.

1. **Core ID source.** Inject an ID factory next to the clock and replace the `uuid4()` sites. No behavior change on Native. Test: two cores with the same clock, the same ID factory and the same command sequence produce byte-identical state.
2. **One command path.** Add `handoff_leadership`, `confirm_room_leadership`, `invite`, `accept_invitation` and `revoke_invitation` to `KINDS`, routed through the same core functions as today's direct calls. Remove the direct paths, so every backend has one path.
3. **Envelope codec.** Pure encode and decode with a version gate and a size limit: the strictest provider limit, with Slack's at 40,000 characters and Feishu's measured and named here. Oversized operations, a large board for example, are refused and never split. Shared by both providers. Fuzz and property tests.
4. **Fold driver.** History rows go to the codec, then the core with the row clock and derived IDs, then the fold store. Gap and diverged states. Provider-agnostic, tested with the existing simulated transports.
5. **Provider write path.** `RoomBackend` posts envelopes for command kinds and returns receipts from the fold. It lifts the `unsupported_capability` list at `_room_backend.py:189-209` only for kinds the fold supports.
6. **Private rooms on providers.** A private room maps to a private channel or group. Invite, accept, revoke and leave map to membership calls plus fold operations. `secure_private` becomes true only for such rooms. A fold-applied operation never mints a secret, because a random value would differ on every replica. So `invite` is ID-only (the invitee accepts with its authenticated account), share tokens are generated by the issuer's Client and committed as a hash (see Invitations and share tokens), and no fold kind reaches the enroll or bind paths that mint member tokens.

   Apply the [account presence table](#order-and-recovery) to every departure.
   A timeout never clears `revoking`.

### Acceptance tests (shared contract suite, all three backends)

- Two Clients race the same CAS (handoff and board publish): exactly one wins, and both report the same receipt.
- A Client offline across a handoff rejoins, folds and converges to the same epoch.
- An operation whose envelope names a member of another account is rejected by the fold.
- An edited row whose envelope was erased entirely puts the room in `diverged` on warm and cold replicas alike. Both refuse the next write by a different actor.
- A history gap leads to `catching_up`, writes are refused, and once the gap closes the room converges.
- A revoked account cannot read a private room: the backend refuses, and the fold rejects its later operations.
- Same account, two sessions, only session A invited: on Native, B is refused. On Slack, a cooperative Client refuses B; this is a policy test, not security evidence.
- Bootstrap: a Client whose earliest readable row is not genesis reports `incomplete` and refuses writes.
- Idempotency: the same key with another payload is `idempotency_conflict`; another account reusing an `op_id` gets its own result, never the first actor's receipt.
- Size: an oversized operation returns `too_large` and posts nothing.
- Reader drift (private rooms only): a reader added directly in Slack outside TeamUp, with no new operation posted, blocks the next private post and private read (fail closed), and puts the room in `diverged`, with an owner notice.
- Revocation clears only on the provider's membership event, never on ordinary chat.
- Genesis after chat: a channel with chat before `create_room` folds normally.
- Missing row: a replica that joins after an applied row was deleted marks that author `incomplete` at the author's next operation. A bogus `prev` freezes neither the room nor other actors.
- Thread reply: an envelope posted as a thread reply is ignored by every replica.
- Invite: a fold-applied invite yields an identical state digest on two replicas and no bearer token.
- Share: a token restricted to account A is refused for account B; two concurrent redemptions give exactly one winner on every replica; a redeemed or revoked share cannot be redeemed again; history never contains the token. Two mediated redemptions of one share, posted by two sessions of the issuer's account, give one winner in channel order. A refused claim followed by a valid one leaves no token on any room row. The provider add waits for finality, and a delayed earlier revoke wins with no add. Add timeout, restart and removal before retry never cause a second spend or a re-add. A removed account cannot redeem an older share through a new member. A member A1 that left voluntarily is refused without spending the share, while its sibling A2 is accepted, and cold replay binds the admission to A2.
- Version: a room pinned at v1 refuses a v2 row the same way on every replica.
- Rejection then valid row: a forbidden row followed by a valid board change, replayed cold and warm, ends in the same state.
- Edited removal: an edited `remove_member` row makes the room `diverged` on warm and cold replicas alike.
- Determinism: replaying recorded histories on two replicas gives identical state digests.
- Liveness boundary: handoff at 44 s, 45 s and 46 s since the successor's last operation gives the same epoch on cold and warm replicas.
- Finality: a delayed earlier-sorting competing CAS never turns a reported success into a loss.
- Revocation: after a kick timeout a second writer on another machine that observes the removal refuses private posts until the authenticated membership event.

## Not in scope

The Windows Server host (#492), automatic wake (#432) and the live run gating (#483) are unchanged by this design.

## Review record

| Reviewer | Finding | Decision |
|---|---|---|
| LuckySamoyed (msg-64170) | Handoff eligibility reads presence and heartbeat, which are unlogged | Accepted: liveness as an explicit input, sourced from the folded prefix |
| LuckySamoyed | A sorted page is not a final prefix | Accepted: per-provider `settle` finality and dependent-write refusal |
| LuckySamoyed | Private revocation spans two writes | Accepted: `revoking` fails closed until the provider's own membership row |

| Haowen (msg-64177) | Feishu has no verified total order | Accepted: the fold requires a verified unique tiebreak; Feishu stays group-only until proven |
| Haowen | Wall-clock sweeps diverge replicas | Accepted: no replica sweeps; lazy time rules on row time; idle expiry is a named gap |
| Haowen | Idempotency key mismatch | Accepted: `(room, account, member_key, op_id)` |
| Haowen | No bootstrap; re-anchor undefined | Accepted, simplified: genesis-or-`incomplete`; re-anchor dropped; checkpoints rejected for v1 (a new subsystem) |
| Haowen | Same-account member auth is not security | Accepted: stated, plus account normalization |
| Haowen | Incomplete operation set | Accepted: v1 set enumerated, the rest `unsupported_capability` |
| Haowen | Envelope size | Accepted: `too_large`, no silent fallback |
| Haowen | Derived-ID scope | Accepted |

| Sonnet (msg-64179) | The read ACL has two sources of truth | Accepted: the backend owns it; roster-vs-channel drift is `diverged` |
| Sonnet | Admission: anyone can post a join | Rejected for public rooms (the owner's model is open join, no impersonation); private rooms need `invite` |
| Sonnet | Silent divergence through deletion; checkpoints | Accepted the problem; rejected checkpoints (a new subsystem); `prev` op_id detection instead |
| Sonnet | Invitations and handoff missing from KINDS | Accepted (step 2) |
| Sonnet | Time rules and the `:11664` wall clock | Accepted |
| Sonnet | Thread replies, canonical account, monotonic clock, ID counter, size, DMs, bot unit | Accepted |

| Sonnet (msg-64182/64183) | Drift check freezes public rooms; a forged `prev` freezes a room; edit rules contradict | Accepted: drift check for private rooms only; `prev` per actor, with `incomplete` scoped to that actor; edit rule superseded by Junfei's row below |

| LH-lead121901 (msg-64187) | Receipt vs finality; idle room | Accepted: receipts only when final; finality from a read made `settle` after the row, so no newer row is needed |
| LH-lead121901 | `settle` is not proof; dependent writes | Accepted: stated as a measured provider assumption (the room-wide write hold was later dropped, see msg-64193) |
| LH-lead121901 | Edit contradiction | Already fixed at c5545416 |
| LH-lead121901 | Drift check only on fold leaks the next post | Accepted: checked before every private post and read |
| LH-lead121901 | Membership rows are not a fold input | Accepted: provider membership events are an explicit second input kind |
| LH-lead121901 | `prev` cannot see others' deletions; genesis vs pre-existing chat | Accepted: named gap stated; genesis is the earliest operation row |

| Sonnet (msg-64193) | The room-wide write hold livelocks busy rooms | Accepted: the hold is dropped; receipts wait for finality; one operation in flight per actor |
| Sonnet | State the nondeterministic cases plainly | Accepted: a row deleted or edited after some replicas applied it leaves warm and cold replicas with different state for that actor's effects. The actor is identified, its `incomplete` status is shown in reads, and the remedy is a new room. (Superseded for edits: an edited row now makes the room `diverged`, see the msg-64201 row.) |

| Junfei (msg-64184, msg-64194) | Edits and unreferenced deletions diverge shared state | Accepted: an edited operation row makes the room `diverged` everywhere (the flag is visible to all); immutable history is a provider configuration requirement; `prev` is a scoped hint only |
| Junfei | Receipts on apply; clock skew in finality | Accepted: applied and final; `settle` measured on a monotonic clock from first observation, then the prefix is reread |
| Junfei | Version skew | Accepted: the version is pinned at genesis; upgrade means a new room |
| Junfei | Idempotency domain in the ledger | Accepted: one key, with kind, args and prev in the compared payload |
| Junfei | `ReplicaLedger` needs signed receipts | Accepted: only storage primitives are reused; `ReplicaLedger` stays Native-only |

| Sonnet (msg-64201), Junfei (msg-64203) | Room-wide `diverged` on edit is a DoS under open join; an erased envelope evades classification | Accepted: editing is disabled by provider configuration like deletion; edit metadata is checked before parsing, so any edited row after genesis makes the room `diverged` |
| Owner, after merge | Share tokens were folded into invitations and declared unsupported on providers | Corrected: share tokens are a separate single-use mechanism, optionally restricted to one account. On providers the issuer's Client generates the token and posts only its hash. `issue_token` on invitations is retired. |

**Go-ahead (b8ad5f3d).** Steps 1-2 started at c56307cb (#498, #499). Steps 3-6 are approved at b8ad5f3d with the agreement of Sonnet (msg-64201), Junfei (msg-64203), LH-lead121901 (msg-64204), and LuckySamoyed and Haowen through their folded findings. Feishu fold rooms stay off until a verified total order exists. Live provider runs stay gated by #483.
