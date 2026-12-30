# How a member came in

The Server's record of how each member came into existence: a normal session, a background worker, a session another member launched, or unknown. [Same-account orders](same-account-orders.md) reads it: without it every sender is unknown, and unknown is never trusted. This page is the record alone. The permission to launch others is a later step ([#983](https://github.com/Jianyu010/TeamUp/issues/983)).

## The kinds

| Kind | What it means | Counts as an order in same-account orders |
| --- | --- | --- |
| `normal` | A session the account's owner runs. | Yes, when the other conditions hold. |
| `worker` | A background worker, whatever key enrolled it and whoever gave it work. | Never. |
| `launched` | A session another member started. The record keeps that member's ID. | Never, in this step. |
| `unknown` | No record, or an enrollment that did not come through one of the calls below. | Never. |

A member has one kind. The Server fixes it when it creates the member.

## Who writes it, and what is proven

Only the Server writes the record, at the moment it creates the member, and only on a call that carries the account's own credential. A member's token never establishes a kind.

- `Collaboration.provision_normal_session(account_token, *, harness_instance_id, session_key, member_token, name=None, description=None)` creates the member and records `normal`. It takes the same arguments as `enroll` and answers with the same member profile.
- `Collaboration.provision_background_worker(account_token, *, harness_instance_id, session_key, member_token, requester_member_id, name=None, description=None)` creates the member and records `worker`, and the member that gave it work.
- `Collaboration.enroll(...)`, as it is today, creates the member and records `unknown`.
- `Collaboration.record_member_origin(account_token, member_id, kind, *, requester_member_id=None)` gives a member whose record is `unknown` its kind, once.

**What is proven:** the call carried the account's credential, so the account's own Client made it, and the Server wrote the kind itself.

**What the Server only believes:** that the session really is what the account's own Client said. The Server cannot look into a Client, and nothing else tells a worker from a person's session: a worker's member is enrolled with the account's own key, like a person's session.

**Is that enough for same-account orders?** Yes, within one account. The only party that can state a wrong kind is the account's own Client, the party that would also be misled by it. No other account and no session's own token can state any kind at all. The dangerous direction is a worker recorded as `normal`; a session recorded as `worker` only loses trust.

## It never changes

- The record is written once. Enrolling the same session again, a new binding, a binding taken over with `force`, a displaced token and its replacement: none of them writes or changes a kind.
- A member whose record is not `unknown` cannot be given another one, by any call.
- A new session key makes a new member, with its own record.
- A retired member stays retired. It does not come back with a better record.

## Sessions that exist already

A member that exists has `unknown`, and reconnecting changes nothing: the Server cannot verify what that session is. The owner can give it a record once, with `record_member_origin` and the account credential. The Server records the time and that it was the account credential. The same belief applies as for a new member.

## An upgraded, older or restored database

- **Upgraded:** every member that existed before has `unknown`. New members get their kind.
- **An older Server opens the same database:** it does not know the record, ignores it and keeps working. The record is still there when a newer Server opens the database again.
- **Restored from a backup:** the record says what the backup held. A member that was `unknown` in the backup is `unknown` again. A restore never makes a record better.

## Older Clients and Servers

An older Client calls `enroll`, so its members are `unknown`. An older Server has no record and none of the calls above. With either, same-account orders answers no for everybody, as it does today.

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
| A member that already has a kind is given another | refused |
| An existing member reconnects | still `unknown`, until the owner's one-time call |
| A database is reopened or restored | a member that was `unknown` is still `unknown` |
| An older Server opens the database | it works, and the record survives |
| Another account reads a message, a history row, a member list or a binding status | nothing new |
| A session another member launched | the record is `launched`, with that member's ID; never an order in this step |
