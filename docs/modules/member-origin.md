# How a member came in

The Server's record of how each member came into existence: a normal session, a background worker, or unknown. [Same-account orders](same-account-orders.md) reads it: without it every sender is unknown, and unknown is never trusted. This page is the record alone. The permission to launch other sessions is not part of it.

## The kinds

| Kind | What it means | Counts as an order in same-account orders |
| --- | --- | --- |
| `normal` | A session the account's owner runs. | Yes, when the other conditions hold. |
| `worker` | A background worker, whatever key enrolled it and whoever gave it work. | Never. |
| `unknown` | No record, or an enrollment that did not come through one of the two calls below. | Never. |

A member has one kind. The Server fixes it once: at creation, or later by the owner's one-time call.

## The rules

**Who writes it.** Only the Server writes the record, and only on a call that carries an account session made for enrolling. A member's token never establishes a kind. Console sessions and the old static keys are refused, and members enrolled with a static key stay `unknown`.

**What is proven, and what is believed.** The Server authenticates the account and relies on the caller's classification. It cannot look into a Client, and nothing else tells a worker from a person's session: a worker's member is enrolled with the account's own key, like a person's session. The account credential proves the account, not which Client or person is calling. Within one account that is enough. Whoever holds the account sign-in can state a wrong kind, and the dangerous direction is a worker recorded as `normal`; a session recorded as `worker` only loses trust.

**The kind counts from a point in the Server's message order.** The Server stores, in the same write as the record, the value of its shared `message_id` counter at that moment. A message counts only if its `message_id` is greater than that value. It is never `MAX(message_id)` from the messages table, which retention can lower, and never the event counter. On an empty database the stored value is `0`, so message `1` counts and a message at the stored value does not. This holds for the first delivery, a redelivery, an extended delivery, history and direct messages: a message from before the kind was set stays information, however often it is read.

**It never changes.** Enrolling the same session again, a new binding, a binding taken over with `force`, a displaced token and its replacement: none of them writes or changes a kind. A member whose kind is not `unknown` cannot be given another one, by any call. A new session key makes a new member, with its own record. A retired member stays retired.

**A session that already has a member.** The answer depends on whether the call names a kind.

- **With an explicit `origin`** (`normal` or `worker`): the same kind with the same member token gives the same profile back; nothing is written, and the stored point stays where it was. The same kind with a different member token is `409 conflict` as well; nothing is mutated and no token is replaced. Any other kind, including `unknown`, is `409 conflict`. A reconnect never promotes a member whose record is `unknown`.
- **Without `origin`** (today's enrollment): the profile comes back as it does today, and the kind is not touched. A member whose record is `unknown` stays `unknown`.

**The owner's one-time call.** `record_member_origin` gives a member whose kind is `unknown` its kind. It is the one exception to "at creation", and it is narrow.

- One write transaction checks together that the member belongs to the calling account, that the account is enabled, that the member is not retired and that the kind is still `unknown`. If one of them fails, nothing is written. Of two calls at the same time, one wins and the other is refused.
- The requester's member ID is required for `worker` and refused for `normal`. The Server checks it for its form only: it does not look it up and says nothing about it.
- The call is offered only in Workspace and on the owner's command line, after a question to the owner; never through MCP and never automatically at a reconnect. That question is a safeguard of the Client, not proof for the Server.
- The Client offers it only for members of sessions that this Client knows itself and that were never background workers. A member of another or unknown installation is refused, also in a list. The Client remembers that an installation has had workers, even after the policy is gone.
- A session of an installation that is set up for background workers can't use `connect_binding` at all, with or without `force`. Its members come only from the supervisor.
- These last two are checks of the Client. A program with the owner's account sign-in could get around them.
- An owner with many sessions can confirm a list in one step. Each member is its own write; valid ones succeed, and the answer says for each one what happened.

**Sessions that exist already.** A member that exists has `unknown`, and reconnecting changes nothing: the Server cannot verify what that session is, and the call is never made automatically. The owner can give it its kind once, with `record_member_origin`. What the member sent before that stays information.

**An upgraded, older or restored database.**

- **Upgraded:** every member that existed before has `unknown`. New members get their kind.
- **An older Server opens the same database:** it does not know the record, ignores it and keeps working, because the change only adds a table and columns and leaves `PRAGMA user_version` where it is. The record is still there when a newer Server opens the database again.
- **Restored from a backup:** the record and its stored point come back together with the counter, because they live in the same database. A member that was `unknown` in the backup is `unknown` again. A `normal` member keeps its stored point, so messages from before it stay information. A restore never makes a record better.

**Older Clients and Servers.**

- **A new Client with an older Server:** the member profile comes back without `origin`. The member is `unknown`, the answer stays no, and the one-time routes are not used. After the Server's upgrade these members are still `unknown`, until the owner's one-time call.
- **An older Client with a newer Server:** only members that this Client creates are `unknown`. Existing `normal` members keep their kind, also when an older Client reconnects them.

**Nobody reads the record through an interface, with one exception.** It is not part of a message, an event, a history row, a member list, a binding status or a room roster, so another account learns nothing it could not learn today; the profiles that members and rooms share stay as they are. The one exception is the answer to the owner's own calls with an account session made for enrolling: the member profile of a provisioning call and the one-time call's answer carry `origin`.

**No hints for other accounts.** On the one-time call the Server authenticates the account first: `401 unauthorized` without a valid enrollment session. Then it looks the member up among the account's own members: a member of another account and one that does not exist get the same `404 not_found`, before anything else is checked. Only then does it check whether the member is retired (`409 member_retired`), whether the kind is still `unknown` (`409 conflict`) and the form of the body (`422 invalid_request`).

## The routes

| Route | Body | Answer | Errors |
| --- | --- | --- | --- |
| `POST /v1/account/members` | today's enrollment body, plus `origin` (`normal` or `worker`) and `requester_member_id` | the member profile, with `origin` | `401`, `409 conflict`, `422 invalid_request` |
| `POST /v1/account/members/{member_id}/origin` | `{"origin": "normal" \| "worker", "requester_member_id"?: str}` | `{"member_id", "origin", "recorded_at", "cutoff_message_id"}` | `401`, `404 not_found`, `409 conflict`, `409 member_retired`, `422 invalid_request` |
| `POST /v1/account/members/origin` | `{"members": [{"member_id", "origin", "requester_member_id"?}, ...]}` | `{"results": [{"member_id", "status": "recorded" \| "refused", "code"?: str}, ...]}` | `401`, `422 invalid_request` |

- Without `origin`, `POST /v1/account/members` is today's enrollment and the record is `unknown`.
- The calls take every argument that `enroll` takes today: `harness_instance_id`, `session_key`, `member_token`, `binding_pinned`, `role_description`, `name` and `description`.
- They need an account session made for enrolling. Console sessions and the old static keys are refused with `401 unauthorized`.
- The member profile of a new Server carries `origin`. An older Server's profile does not, and then the member is `unknown`. That is how a new Client tells an older Server on the enrollment route.
- A `404` from the one-time routes means that the member is foreign or absent. The Client never enrolls after it.

## Simple use cases

| Situation | What must be seen |
| --- | --- |
| A session created with `origin: normal` | the record is `normal`; same-account orders answers true for a reader of the same account |
| A worker created with `origin: worker`, with a requester on the same account or on another | the record is `worker`; the answer is no |
| An ordinary enrollment, with names that look like a normal session | the record is `unknown`; the answer is no |
| A member's token, a console session or a static key tries to create a member with a kind, or to record one | `401 unauthorized` |
| A member enrolled with a static key | the record stays `unknown` |
| The same session is enrolled again with the same kind and token | the same profile comes back; nothing is written, and the stored point stays |
| The same session is enrolled again with the same kind and a different token | `409 conflict`; nothing is mutated and no token is replaced |
| The same session is enrolled again with an explicit kind that differs, or with an explicit kind while its record is `unknown` | `409 conflict` |
| The same session is enrolled again without an origin | the profile comes back as today; the kind is not touched |
| The same session takes over its binding, or is displaced and replaced | the kind is unchanged |
| A session of a worker installation calls `connect_binding`, with or without `force` | the Client refuses |
| The one-time call for an eligible member of the calling account | `200`, and the record is written |
| The one-time call for a member of another account, or one that does not exist | `404 not_found`, the same for both |
| The one-time call for a retired member | `409 member_retired`; nothing is written |
| The one-time call with a disabled account | `401`; nothing is written |
| The one-time call for a member whose kind is set | `409 conflict`; nothing is written |
| Two one-time calls at the same time | one wins, the other is refused |
| A `worker` without a requester, or a `normal` with one | `422 invalid_request` |
| The one-time call for a member of another or unknown installation, alone or in a list | the Client refuses |
| A list in which one member is refused | the valid ones are recorded; the answer says for each one what happened |
| An existing member reconnects | still `unknown`, until the owner's one-time call |
| A message its sender sent before its kind was set | information at every read: first delivery, redelivery, extended delivery, history, direct message |
| A message sent while the one-time call is in flight | it counts only if its `message_id` is greater than the stored point |
| A backup is restored | a member that was `unknown` is still `unknown`; a `normal` member keeps its stored point |
| An older Server opens the database | it works, and the record survives |
| A new Client meets an older Server | the profile comes back without `origin`; the members are `unknown` and the answer is no |
| An older Client reconnects an existing `normal` member | the kind stays `normal` |
| Another account reads a message, a history row, a member list or a binding status | nothing new |
| The requester's member ID belongs to another account or does not exist | accepted for its form; the Server says nothing about it |
