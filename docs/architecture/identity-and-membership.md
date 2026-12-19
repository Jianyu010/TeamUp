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
| **Account authentication**: who sent this, verified by someone other than the sender | Server account token | Workspace sender identity (`bot_id` / `user`) on each history row | Sender `app_id` / `open_id` on each row |
| **Total order** of room operations | Server transaction order | Channel history order (`ts`) | Group history order (`create_time`, `message_id`) |
| **Read access control** per account | Server room membership | Private channel membership | Private group membership |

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
- **Between members of one account:** on Native, enforced by per-member tokens, unchanged. On Slack and Feishu, members of one account share the account's credential. So member-level authorization between them is policy enforced by the Client, not security. The contract states this. It is the same person's sessions.
- **Confidentiality:** a backend's read access control is per account. A private room on Slack or Feishu is a private channel or group, and invitation and revocation are channel membership changes. No TeamUp secret is distributed between Clients.

## Operations as a replicated log

Room-changing operations already exist as durable commands (`_room_commands.KINDS`, `:17-29`): create_room, join_room, leave_room, remove_member, publish_board, acknowledge_board, send_message, create_task, join_task, record_task_progress and finish_task. Handoff joins this set. The Native Server receives these over `/v1/room-commands`. On Slack and Feishu, the Client posts the same command as a message whose text is a versioned envelope:

```
teamup-op v1 <base64url(JSON)>
JSON = {"op_id": UUID, "member_key": str, "kind": str, "args": {...}, "prev": hex-or-null}
```

- The account is **not** in the envelope. The fold takes it from the row's authenticated sender.
- `op_id` makes a retry idempotent: the fold applies an `op_id` at most once.
- `prev` is the digest of the folding Client's last applied operation. It is advisory, for divergence detection, and never decides validity.

### The fold

`fold(state, row) -> state'` is a pure function in `teamup_core`:

1. Parse the envelope. If parsing fails, or the version is unknown, the row is ordinary chat, not an operation.
2. `actor = (row.sender_account, envelope.member_key)`.
3. Apply `kind` through **the same core function** the Server uses, with the clock set to the row's backend timestamp and new IDs derived from `op_id` (see Determinism).
4. A rule failure (a stale epoch, a non-member or a forbidden action) is recorded as a rejection receipt for `op_id`. That is how the submitting session learns the outcome. CAS: the first valid operation in backend order wins, and every replica agrees because every replica folds the same order.

`authority.py` (the `AuthorityLedger` and `ReplicaLedger` with hash-chained receipts, at present without a production importer) becomes the replica's receipt store. A Native Server uses `AuthorityLedger`; a Slack or Feishu Client uses `ReplicaLedger` fed by the fold. This gives it a production importer and avoids a second receipt mechanism.

### Writes and reads under incomplete history

- **Write.** A Client posts the operation, then reports `outcome_unknown` until its own fold has applied that `op_id`, at which point it returns the receipt (accepted, or rejected with a code). This is the existing durable-command contract (`communication.md`, the room-commands rules) with the backend order as the acknowledgment.
- **Gap.** If history has a gap (a `history_gap` or a reordered page), the Client stops folding at the last contiguous row and refuses new writes with `catching_up` until the gap closes. The existing ordering tests (`slack_ts_last_digit`, `head_on_second_page`, `late_row`, `reordered_history`) become authorization tests.
- **Edit or delete of an applied operation row.** Operations are immutable. A Client that sees an edit or deletion of a row it has already applied marks the room `diverged`: reads continue, writes are refused, and the owner is told. Only the room leader's explicit re-anchor operation clears it. No silent re-fold.

## Determinism (the main implementation risk)

The fold must give identical state on every replica. The core already takes an injectable clock (`collaboration.py:3226-3233`). It still mints IDs with `uuid4()` at about 14 sites (for example `:4060`, `:5781`, `:7639`, `:8488`). Required change: an ID source, injected like the clock. Native keeps `uuid4`; the fold derives `uuid5(op_id, purpose)`. No other core logic changes for the fold. If a rule reads wall time or randomness anywhere else, it is a bug under this design and is fixed in the core, not worked around in a backend.

## Where each function lives after this change

| Function | One home |
|---|---|
| Account authentication | Backend (Server, Slack or Feishu) |
| Read access to a room | Backend (Server room membership, private channel or private group) |
| Operation order | Backend |
| All room rules: roster, invitations, epochs, board, tasks, acknowledgment, retention | `teamup_core` |
| Applying ordered operations | Core fold, run by the Server (Native) or by each Client (Slack/Feishu) |
| Receipts and replay | `authority.py` |
| Session to member binding, labels, wake | Client (`_bindings.py`, wake drivers) |
| Envelope codec and provider history readers | Provider adapters (thin; codec shared) |

The Server keeps no Slack or Feishu code, and the Client keeps no copy of a rule. The Native Server is the case where the fold happens to run centrally. Moving Native to Client-side folding is possible later; nothing in this design requires it.

## Bots

One backend account per person, shared by that person's sessions on every machine. That means one Slack app or Feishu app per person, or the person's own user identity where the owner allows it. Clients on two machines with the same account both fold the full history and never drop rows because they were "sent by me", so self-filtering cannot hide a sibling machine. Feishu apps need `im:message.group_msg.include_bot:read` to see other bots.

## Delivery plan

Each step lands alone, keeps every existing parity test green, and adds tests for exactly its own scope.

1. **Core ID source.** Inject an ID factory next to the clock and replace the `uuid4()` sites. No behavior change on Native. Test: two cores with the same clock, the same ID factory and the same command sequence produce byte-identical state.
2. **Handoff as a command.** Add `handoff_leadership` to `KINDS`, routed through the same core function as the direct call. Remove the direct path, so there is one path.
3. **Envelope codec.** Pure encode and decode with a version gate and size limit, shared by both providers. Fuzz and property tests.
4. **Fold driver.** History rows go to the codec, then the core with the row clock and derived IDs, then `ReplicaLedger`. Gap and diverged states. Provider-agnostic, tested with the existing simulated transports.
5. **Provider write path.** `RoomBackend` posts envelopes for command kinds and returns receipts from the fold. It lifts the `unsupported_capability` list at `_room_backend.py:189-209` only for kinds the fold supports.
6. **Private rooms on providers.** A private room maps to a private channel or group. Invite, accept, revoke and leave map to membership calls plus fold operations. `secure_private` becomes true only for such rooms.

### Acceptance tests (shared contract suite, all three backends)

- Two Clients race the same CAS (handoff and board publish): exactly one wins, and both report the same receipt.
- A Client offline across a handoff rejoins, folds and converges to the same epoch.
- An operation whose envelope names a member of another account is rejected by the fold.
- A row edited or deleted after it was applied puts the room in `diverged`, and writes are refused.
- A history gap leads to `catching_up`, writes are refused, and once the gap closes the room converges.
- A revoked account cannot read a private room: the backend refuses, and the fold rejects its later operations.
- Same account, two sessions, only session A invited: on Native, B is refused; on Slack and Feishu, B is refused by the Client and the contract records the account boundary.
- Determinism: replaying recorded histories on two replicas gives identical state digests.

## Not in scope

The Windows Server host (#492), automatic wake (#432) and the live run gating (#483) are unchanged by this design.

## Review record

To be filled after the leads' review: accepted changes, rejected suggestions with reasons, and the go-ahead decision.
