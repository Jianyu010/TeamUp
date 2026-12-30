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

The kind belongs to the member, not to the session that uses it. Whoever holds the account sign-in can take a `normal` member over, and the kind stays `normal`. The Client refuses a takeover for a member it knows as a worker; the Server cannot tell.

**A session that already has a member.** The answer depends on whether the call names a kind.

- **With an explicit `origin`** (`normal` or `worker`): the same kind with the same member token gives the same profile back; nothing is written, and the stored point stays where it was. The same kind with a different member token is `409 conflict` as well; nothing is mutated and no token is replaced. Any other kind, including `unknown`, is `409 conflict`. A reconnect never promotes a member whose record is `unknown`.
- **Without `origin`** (today's enrollment): the profile comes back as it does today, and the kind is not touched. A member whose record is `unknown` stays `unknown`.

**The owner's one-time call.** `record_member_origin` gives a member whose kind is `unknown` its kind. It is the one exception to "at creation", and it is narrow.

- One write transaction checks together that the member belongs to the calling account, that the account is enabled, that the member is not retired, that the kind is still `unknown` and, for `normal`, that the Server's own data does not say the member's binding is pinned. If one of them fails, nothing is written. Of two calls at the same time, one wins and the other is refused.
- **A static or pinned binding never becomes `normal`.** The Client refuses `sessions origin … normal` and the list for a static or pinned binding, and says why: several chats can share it, so nobody can tell which one is speaking. It says what to do: use a session of its own. The Server refuses `normal` as well when its own data says the member's binding is pinned (`member_bindings.binding_pinned` is 1), on the one-time call and on a provisioning call that sets `binding_pinned`; the answer is `409 binding_pinned`. Where that flag is NULL, an older row, the Server cannot tell, and the Client's refusal stands.
- The requester's member ID is required for `worker` and refused for `normal`. The Server checks it for its form only: it does not look it up and says nothing about it.
- The call is offered only on the owner's command line, under `teamup-client sessions`, after a question to the owner; never through MCP and never automatically at a reconnect. That question is a safeguard of the Client, not proof for the Server. A button in Workspace comes later and is not part of this page.
- **The subcommand.** `teamup-client sessions origin <harness_instance_id> <session_key> normal`, and `teamup-client sessions origin <harness_instance_id> <session_key> worker --requester <member_id>`. It asks the owner a question that names the member and the kind: "Record <name> as a normal session of this device?" or "Record <name> as a background worker, given work by <requester>?" The owner answers yes or no, and no answer writes nothing. The command refuses in three cases: the member belongs to another or unknown installation, the installation is or was set up for background workers, and the binding is static or pinned.
- The Client offers it only for members of sessions that this Client knows itself and that were never background workers. A member of another or unknown installation is refused, also in a list. The Client remembers that an installation has had workers, even after the policy is gone.
- A session of an installation that is set up for background workers can't use `connect_binding` at all, with or without `force`. The owner's own `teamup-client sessions … bind` is refused for such an installation in the same way. Its members come only from the supervisor.
- These last two are checks of the Client. A program with the owner's account sign-in could get around them.
- An owner with many sessions can confirm a list in one step. Each member is its own write; valid ones succeed, and the answer says for each one what happened. The frame is checked first: no list, an empty one, more than 100 entries or the same member twice is `422 invalid_request` for the whole call, and nothing is written.
- **The owner sees the kind.** `teamup-client sessions` shows the kind of each session: `normal`, `worker`, `unknown`, or "can't be read" with an older or unreachable Server. It reads the account's own member list on the Server with the enrollment session every time, and keeps no copy in the Client that could be outdated. No other account and no agent sees it. `teamup-client sessions origin` without further arguments lists the sessions that are `unknown` and could become `normal`, without static ones and workers, and asks one question for all of them.

**When the Client sends a kind.** The value of `normal` depends on this, so the rule is exact.

- **The supervisor** always sends `worker`, with the requester. It has no way to send anything else. Its approval creates no owner proof, and a missing proof never turns a worker into `unknown` on a Server that supports the record.
- **An ordinary session:** the Client sends `normal` only with the proof that the owner approved exactly this session on this device by the owner's own decision, and only if the installation isn't and never was set up for background workers. An agent can't cause it, neither by a name nor by an argument: `teamup_register` has no field for it.
- **In every other case** the Client sends no kind, and the member is `unknown`. That is about ordinary sessions only. It includes every setup in which an ordinary session is let in without an approval of its own: an installation with `auto_approve`, a static binding, and every ordinary session whose row has no proof.

**What the approval is, in today's Client.** The Client's private notices database, next to its socket, keeps one row per session with the installation, the session key and the state `pending`, `approved` or `rejected`, and the Client reads those rows at every start. A row says `approved` without saying who approved it. More than one place writes that value: the owner's operation `decide_session`, which needs the owner key; the supervisor, which approves its workers' sessions through the same operation; and the creation of a session for an installation with `auto_approve`. A static binding is reported as approved without a decision of its own. The owner key is derived from the account or enrollment secret, and an agent holds only the installation or binding secret, so an agent cannot call the owner's operation; the row itself proves nothing about who let the session in.

**The proof, from now on.** The Client stores with each session how it was let in: by the owner's own decision for exactly this session, or automatically. The Client sends `normal` only with that proof. The proof matters only at enrollment: a member that is already enrolled keeps the kind the Server recorded, whatever happens to the proof afterwards.

- **It is never a side effect of `decide_session`.** At a terminal the plain command `teamup-client sessions approve <harness_instance_id> <session_key>` asks the owner, naming the session, whether they approve it as their own session, as `sessions origin` does. Yes writes the state and the proof. No, or no answer, writes nothing. Without a terminal, for example in a script, the state is written as today, without proof, and the command says so in one line. Between the command line and the Client the request carries it as an explicit field, `owner_decision`, which is off when it is missing. Workspace does the same with its approve button. The supervisor never sends the field, and for an installation that is or was set up for background workers the Client refuses it.
- **Only that decision writes the proof,** in the same transaction as the state.
- **`auto_approve` never creates the proof,** also not after it is switched off or after a restart.
- **Every row that exists today has no proof.** A member that is enrolled afterwards sends no kind and is `unknown` until the owner's own call; a member that already has a kind keeps it. Nothing is upgraded automatically, and an approval that is already there is not reinterpreted.
- **The proof cannot outlive its state.** The proof is its own table, `session_proofs`, with one row per session. A trigger on `sessions` deletes that row on every update of `state` and on every delete of the session row, whatever writes it. A newer Client that decides itself inserts the row again in the same transaction, after its update. An older Client does not know the proof, so its change leaves none: the database guarantees it, not the writer. Taking an approval back removes the proof; giving it again by the owner's own decision writes it again.
- The proof still names no person. It is a local file of the owner's account, not a signature: a process that can read the owner's profile can make the same decision. That is the Client's existing boundary, and this page does not change it.

**Sessions that exist already.** A member that exists has `unknown`, and reconnecting changes nothing: the Server cannot verify what that session is, and the call is never made automatically. The owner can give it its kind once, with `record_member_origin`. What the member sent before that stays information.

**An upgraded, older or restored database.**

- **Upgraded:** every member that existed before has `unknown`. New members get their kind.
- **An older Server opens the same database:** it does not know the record, ignores it and keeps working, because the change adds new tables only, puts no column on an existing table and leaves `PRAGMA user_version` where it is, so an older Server's queries keep their shape. The new tables are the Server's `member_origins`, one row per member with its kind and its stored point, and the Client's `session_proofs`. The record is still there when a newer Server opens the database again.
- **Restored from a backup:** the record and its stored point come back together with the counter, because they live in the same database. A member that was `unknown` in the backup is `unknown` again. A `normal` member keeps its stored point, so messages from before it stay information. A restore never makes a record better.

**Older Clients and Servers.**

- **A new Client with an older Server:** `POST /v1/account/members` answers `405`. Nothing was written, so the Client enrolls once through `POST /v1/members`, without `origin`; the member is `unknown` and the answer stays no. Every other error stays an error and never leads to this second way. The one-time routes are not used. After the Server's upgrade these members are still `unknown`, until the owner's one-time call.
- **An older Client with a newer Server:** only members that this Client creates are `unknown`. Existing `normal` members keep their kind, also when an older Client reconnects them.

**Nobody reads the record through an interface, with one exception.** It is not part of a message, an event, a history row, a member list, a binding status or a room roster, so another account learns nothing it could not learn today; the profiles that members and rooms share stay as they are. The one exception is the answer to the owner's own calls with an account session made for enrolling: the member profile of a provisioning call and the one-time call's answer carry `origin`, the provisioning call's profile also carries `cutoff_message_id`, and the account's own member list carries `origin` beside each member.

**No hints for other accounts.** On the one-time call the Server authenticates the account first: `401 unauthorized` without a valid enrollment session. Then it looks the member up among the account's own members: a member of another account and one that does not exist get the same `404 not_found`, before anything else is checked. Only then does it check whether the member is retired (`409 member_retired`), whether the kind is still `unknown` (`409 conflict`) and the form of the body (`422 invalid_request`).

## The routes

| Route | Body | Answer | Errors |
| --- | --- | --- | --- |
| `POST /v1/account/members` | today's enrollment body, plus `origin` (`normal` or `worker`) and `requester_member_id` | the member profile, with `origin` and `cutoff_message_id` | `401`, `405` (an older Server), `409 conflict`, `409 member_retired`, `422 invalid_request` |
| `POST /v1/account/members/{member_id}/origin` | `{"origin": "normal" \| "worker", "requester_member_id"?: str}` | `{"member_id", "origin", "recorded_at", "cutoff_message_id"}` | `401`, `404 not_found`, `409 conflict`, `409 member_retired`, `422 invalid_request` |
| `POST /v1/account/members/origin` | `{"members": [{"member_id", "origin", "requester_member_id"?}, ...]}` | `{"results": [{"member_id", "status": "recorded" \| "refused", "code"?: str}, ...]}` | `401`, `422 invalid_request` |
| `GET /v1/account/members` | – | the account's own members, each with `origin` and `binding_pinned` | `401` |

- Without `origin`, `POST /v1/account/members` is today's enrollment and the record is `unknown`. A `requester_member_id` without `origin` is `422 invalid_request`.
- The calls take every argument that `enroll` takes today: `harness_instance_id`, `session_key`, `member_token`, `binding_pinned`, `role_description`, `name` and `description`.
- They need an account session made for enrolling. Console sessions and the old static keys are refused with `401 unauthorized`.
- A `405` on `POST /v1/account/members` means an older Server: nothing was written, the Client enrolls once through `POST /v1/members` without `origin`, and the member is `unknown`. Every other error stays an error and never leads to this second way.
- `POST /v1/members` never carries `origin`, and the profiles that members and rooms share stay exactly as they are.
- In the list call, `422 invalid_request` is for the frame only: no list, an empty one, more than 100 entries, or the same member twice. Then nothing is written. Everything about a single entry is answered in that entry, also a `worker` without a requester. Its `code` is one of `not_found`, `member_retired`, `conflict` and `invalid_request`, with the same meaning as in the single call.
- A `404` from the one-time routes means that the member is foreign or absent. The Client never enrolls after it.
- `GET /v1/account/members` is today's route. Its answer gains `origin` and `binding_pinned` beside each member, and nothing else changes.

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
| A list with no list, an empty one, more than 100 entries or the same member twice | `422 invalid_request` for the whole call; nothing is written |
| A `worker` without a requester in a list | that entry is refused with `invalid_request`; the other entries are answered |
| An installation with `auto_approve`, or a static binding | the enrollment sends no kind; a new member is `unknown` |
| `auto_approve` is on, then off, then the Client restarts | no proof at any time; a member enrolled afterwards is `unknown` |
| An approved row that exists today, without proof | a member enrolled afterwards sends no kind and is `unknown` until the owner's own call; a member that already has a kind keeps it; the approval is not reinterpreted |
| An older Client writes a row in between | no proof; a newer Client treats the row like one that exists today |
| An approval is taken back and given again | taking it back removes the proof; the owner's own decision for exactly this session writes it again |
| The supervisor approves a worker's session | the state is `approved`, no owner proof is written, and the Client still enrolls the worker as `worker` with its requester on a Server that supports the record |
| A worker's session has no owner proof | it stays `worker` with its requester; a missing proof never turns a worker into `unknown` on a Server that supports the record |
| An older Client rejects and approves again a session that has a proof, and the member is not enrolled yet | no proof afterwards; the enrollment sends no kind and the member is `unknown` |
| An older Client rejects and approves again a session that has a proof, and the member is already enrolled as `normal` | no proof afterwards; the Server's record stays `normal`, with its stored point |
| The owner's `teamup-client sessions … bind` for a worker installation | the Client refuses |
| The one-time call on the command line | `teamup-client sessions origin …` asks the owner; no answer writes nothing |
| `teamup-client sessions approve` at a terminal | it asks whether the owner approves the session as their own; yes writes the state and the proof, no or no answer writes nothing |
| `teamup-client sessions approve` without a terminal, for example in a script | the state is written as today, without proof, and the command says so in one line |
| An existing member reconnects | still `unknown`, until the owner's one-time call |
| A message its sender sent before its kind was set | information at every read: first delivery, redelivery, extended delivery, history, direct message |
| A message sent while the one-time call is in flight | it counts only if its `message_id` is greater than the stored point |
| A backup is restored | a member that was `unknown` is still `unknown`; a `normal` member keeps its stored point |
| An older Server opens the database | it works, and the record survives |
| A new Client meets an older Server | `POST /v1/account/members` answers `405`; the Client enrolls once through `POST /v1/members` without `origin`; the member is `unknown` and the answer is no |
| Any other error on `POST /v1/account/members` | it stays an error; the Client does not enroll through `POST /v1/members` |
| `requester_member_id` without `origin` | `422 invalid_request` |
| `POST /v1/members` is called | the profile carries no `origin`; the shared profiles are exactly as they are |
| An older Client reconnects an existing `normal` member | the kind stays `normal` |
| Another account reads a message, a history row, a member list or a binding status | nothing new |
| The requester's member ID belongs to another account or does not exist | accepted for its form; the Server says nothing about it |
| A `404` from a one-time route | the Client never enrolls after it |
| A retired member's session is enrolled again | `409 member_retired`; the member stays retired |
| An older Client approves an already approved session again | the proof is gone; a member not enrolled yet sends no kind and is `unknown`, an enrolled `normal` member keeps the Server's record |
| The account credential states a wrong kind | the Server records it; the account sign-in can state any kind, and a worker recorded as `normal` is the dangerous direction |
| `sessions origin … normal`, or the list, for a static or pinned binding | the Client refuses, says that several chats can share it and that a session of its own is needed; the Server refuses `normal` for a binding its own data says is pinned |
| `teamup-client sessions` | each session shows its kind from the account's own member list on the Server: `normal`, `worker`, `unknown`, or "can't be read" with an older or unreachable Server |
| `teamup-client sessions origin` without further arguments | it lists the sessions that are `unknown` and could become `normal`, without static ones and workers, and asks one question for all of them |
| A session takes a `normal` member over | the kind stays `normal`; it belongs to the member, not to the session |
| A session takes a `worker` member over | the Client refuses; the Server cannot tell |
