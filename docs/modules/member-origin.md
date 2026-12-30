# How a member came in

The Server's record of how each member came into existence: a normal session, a background worker, a session another member launched, or unknown. [Same-account orders](same-account-orders.md) reads it: without it every sender is unknown, and unknown is never trusted. This page is the record alone. The permission to launch others is a later step ([#983](https://github.com/Jianyu010/TeamUp/issues/983)).

## The kinds

| Kind | What it means | Counts as an order in same-account orders |
| --- | --- | --- |
| `normal` | A session the account's owner runs. | Yes, when the other conditions hold. |
| `worker` | A background worker, whatever key enrolled it and whoever gave it work. | Never. |
| `launched` | A session another member started. The name is reserved for step 2 of #983. | Never. |
| `unknown` | No record, or an enrollment that did not come through one of the calls below. | Never. |

A member has one kind. The Server fixes it once: at creation, or later by the owner's one-time call.

## Who writes it, and what is proven

Only the Server writes the record, and only on a call that carries the account's own credential. A member's token never establishes a kind.

- `Collaboration.provision_normal_session(account_token, *, harness_instance_id, session_key, member_token, name=None, description=None)` creates the member and records `normal`. It takes the same arguments as `enroll` and answers with the same member profile.
- `Collaboration.provision_background_worker(account_token, *, harness_instance_id, session_key, member_token, requester_member_id, name=None, description=None)` creates the member and records `worker`. The requester's member ID is required, also when the requester belongs to another account.
- `Collaboration.enroll(...)`, as it is today, creates the member and records `unknown`.
- `Collaboration.record_member_origin(account_token, member_id, kind, *, requester_member_id=None)` gives a member whose kind is `unknown` its kind. It is the one exception to "at creation", and it is narrow.
  - One write transaction checks together that the member belongs to the calling account, that the account is enabled, that the member is not retired and that the kind is still `unknown`. If one of them fails, nothing is written. Of two calls at the same time, one wins and the other is refused.
  - `requester_member_id` is required for `worker` and refused for `normal`. `launched` cannot be recorded in this step: the name is reserved, and an attempt is refused.
  - The account credential proves the account, not which Client or person is calling. So the call is offered only in Workspace and on the owner's command line, after a question to the owner; never through MCP and never automatically at a reconnect. That question is a safeguard of the Client, not proof for the Server.
  - The Client refuses it for members of an installation that is set up for background workers.
  - An owner with many sessions can confirm a list in one step. Each member is still checked by itself.

**What is proven:** the call carried the account's credential, so the Server has authenticated the account, and the Server wrote the kind itself. Which Client or person made the call is not proven.

**What the Server only believes:** the caller's classification. The Server cannot look into a Client, and nothing else tells a worker from a person's session: a worker's member is enrolled with the account's own key, like a person's session. Workspace and the command line ask the owner before the call; that is a safeguard of the Client, not proof of who called.

**Is that enough for same-account orders?** Yes, within one account, as long as the record says what it is: the Server authenticates the account and relies on the caller's classification. No other account and no session's own token can state any kind at all. Whoever holds the account credential can state a wrong kind. The dangerous direction is a worker recorded as `normal`; a session recorded as `worker` only loses trust.

## The kind counts from a point in the Server's message order

The Server stores, in the same write as the record, the point in its own message order at which the kind was set. A message counts only if it came after that point. The Server's own order decides, not a clock and not anything a Client says.

This holds for the first delivery, a redelivery, an extended delivery, history and direct messages. A message from before the kind was set stays information, however often it is read.

## It never changes

- The record is written once. Enrolling the same session again, a new binding, a binding taken over with `force`, a displaced token and its replacement: none of them writes or changes a kind.
- A member whose kind is not `unknown` cannot be given another one, by any call.
- A new session key makes a new member, with its own record.
- A retired member stays retired. It does not come back with a better record.

## Sessions that exist already

A member that exists has `unknown`, and reconnecting changes nothing: the Server cannot verify what that session is, and the call is never made automatically. The owner can give it its kind once, with `record_member_origin`. The Server records the time and that it was the account credential. The same belief applies as for a new member, and what the member sent before that stays information.

## An upgraded, older or restored database

- **Upgraded:** every member that existed before has `unknown`. New members get their kind.
- **An older Server opens the same database:** it does not know the record, ignores it and keeps working. The record is still there when a newer Server opens the database again.
- **Restored from a backup:** the record says what the backup held. A member that was `unknown` in the backup is `unknown` again. A restore never makes a record better.

## Older Clients and Servers

- **A new Client with an older Server:** the Server does not know the new calls. The Client then uses today's `enroll`, and the answer stays no. After the Server's upgrade these members are `unknown`, until the owner's one-time call.
- **An older Client with a newer Server:** only members that this Client creates are `unknown`. Existing `normal` members keep their kind, also when an older Client reconnects them.

## Who may read it

Nobody reads the record through an interface. It is not part of a message, an event, a history row, a member list, a binding status or a room roster, so another account learns nothing it could not learn today. The Server uses it only for its own answers.

## Simple use cases

| Situation | What must be seen |
| --- | --- |
| A session created with `provision_normal_session` | the record is `normal`; same-account orders answers true for a reader of the same account |
| A worker created with `provision_background_worker`, with a requester on the same account or on another | the record is `worker`; the answer is no |
| An ordinary `enroll`, with names that look like a normal session | the record is `unknown`; the answer is no |
| A member's token tries to create a member with a kind, or to record one | refused, as `enroll` refuses a member's token today |
| The same session enrolls again, takes over its binding, or is displaced and replaced | the kind is unchanged |
| A member that already has a kind is given another | refused, and nothing is written |
| An existing member reconnects | still `unknown`, until the owner's one-time call |
| A message its sender sent while it was `unknown`, read after the owner set its kind | information; it never becomes an order |
| The one-time call for a member of another account, a retired member, a disabled account, or a member whose kind is set | refused, and nothing is written |
| Two one-time calls at the same time | one wins, the other is refused |
| An attempt to record `launched` | refused |
| A `worker` without a requester, or a `normal` with one | refused |
| An older Client reconnects an existing `normal` member | the kind stays `normal` |
| A database is reopened or restored | a member that was `unknown` is still `unknown` |
| An older Server opens the database | it works, and the record survives |
| Another account reads a message, a history row, a member list or a binding status | nothing new |
