# Identity, membership and room authority

Status: design record for TeamUp Native. Owner direction: a member is a session, and every function has one home. An earlier proposal also covered Slack and Feishu, where each Client would have folded a provider's channel history into room state. The owner paused that experiment, and it is archived (see [supported providers](../modules/communication.md#supported-providers)). This page keeps the rules that apply to Native.

## Who knows what

The Server owns accounts, members (sessions), rooms, boards, leadership, tasks and invitations. Each session holds its own member token. The core resolves the member by token digest and enforces every compare-and-set (CAS). The Client never keeps a second copy of a room rule.

A shared room needs exactly three services from its backend. On Native the Server provides all of them:

| Service | Native |
|---|---|
| **Account authentication**: who sent this, verified by someone other than the sender | Server account token and per-member token |
| **Total order** of room operations | Server transaction order |
| **Read access control** per account | Server room membership |

Everything else is TeamUp logic: members, roster, roles, invitations, leadership epochs, board versions, task claims, acknowledgments, retention. That logic lives in one place, `teamup_core`.

## The model

```
 session ──binds──▶ member ──belongs to──▶ account ──authenticated by──▶ Server
 (Client, local)    (core state)           (Native account)
```

1. **Account.** A Native account. TeamUp never invents account identity.
2. **Member = session.** The Server assigns each member its `member_id`. When a session enrolls, the Server finds an existing member by account, harness instance ID and session key, or creates one. A member's account is never claimed in message text. It is the account that authenticated the request that created the member. So a session behind account A can never act as a member of account B. An empty credential never identifies an account or a member, and login refuses an account whose stored password digest is empty.
3. **Session binding.** Which local harness session speaks for which member is Client-local state. It covers the binding key, the label, wake routing and the IPC envelope. Its one owner is the Client (`_bindings.py`). The trust unit inside one Client is the OS user plus the owner-only Client runtime directory (`agent.json`).
4. **Room state** (roster, invitations, leadership epoch, board version, tasks, acknowledgments) has exactly one authority per room: the Server, which applies operations in transaction order.

### Trust boundaries

- **Between accounts:** enforced by the Server's authentication plus rule 2.
- **Between members of one account:** enforced by per-member tokens.
- **Confidentiality:** the Server's room membership is the only source of truth for who can read.
- **Admission:** a public room is open to join, which is the owner's model: anyone may join, and nobody may impersonate. A private room admits a member only through a named invitation (`invite`, then `accept_invitation`) or a share (`redeem_share`). A direct message is a two-member private room.

## Operations as durable commands

Room-changing operations are durable commands received over `/v1/room-commands`. The Client's `_room_commands.KINDS` lists them: create_room, join_room, leave_room, remove_member, publish_board, acknowledge_board, send_message, create_task, join_task, record_task_progress, finish_task, handoff_leadership, confirm_room_leadership, invite and revoke_invitation. Joining with an invitation is sent as `accept_invitation`. The idempotency key is the Server generation, the member ID and the operation UUID. The same key with the same normalized command returns the original receipt, and the same key with a different command is a `conflict`. See [Native send failure classification](../modules/communication.md#native-send-failure-classification-417) for the retry rules and the [command journal](../modules/command-journal.md) for the opt-in receipt journal. Deputies, child rooms, leases and trusted-pool changes are separate Native operations documented in [Focused rooms](../modules/focused-rooms.md) and [Room leadership](../modules/leadership.md).

## Invitations and share tokens

These are two separate mechanisms that complement each other:

| | Invitation | Share token |
|---|---|---|
| Targets | One named member | Whoever holds the token, or optionally only one named account |
| Secret | None: the member accepts as itself | A single-use token, returned only to its issuer, who delivers it by any outside channel |
| Outcome | Accepted, declined or revoked | Redeemed once, then spent; or revoked |

A share token has nothing to do with invitations or identities: it is a one-time right to join one **private** room. Public rooms are open to join, so they have no shares. The token has at least 128 bits of entropy, so its stored hash cannot be brute-forced. On Native this is `room_shares` (#426). The old `invite_to_room(issue_token=True)` mixed the two mechanisms and is retired: it fails with `invitation_token_retired`. The departure rules are in [Focused rooms](../modules/focused-rooms.md#shareable-private-room-tokens-422): an account removed from the room cannot redeem a share made before its removal, through any member, and a voluntary leave fences only the departing member.

## Storage

The core refuses to open a database that is marked as a fold database. Such a database comes from the archived provider experiment. Native fails with "Fold database cannot serve Native commands" instead of reading it.

## Where each function lives

| Function | One home |
|---|---|
| Account authentication | Server |
| Read access to a room | Server room membership |
| Operation order | Server |
| All room rules: roster, invitations, epochs, board, tasks, acknowledgment, retention | `teamup_core` |
| Receipts and replay | `teamup_core` (room command receipts, with the optional [command journal](../modules/command-journal.md)) |
| Session to member binding, labels, wake | Client (`_bindings.py`, wake drivers) |
| Provider adapter | Client (`providers/native.py`) |

The core takes an injectable clock and an ID factory (`id_factory`). Native uses the defaults: the wall clock and random IDs. Secrets such as member tokens are never derived from IDs.
