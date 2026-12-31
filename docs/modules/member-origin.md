# How a member came in

The Server's record of how each member came into existence: a normal session, a background worker, or unknown. [Same-account orders](same-account-orders.md) reads it together with the mark the sender's Client puts on a message. Without the record every sender is unknown, and unknown is never trusted. This page is the record and the mark. The permission to launch other sessions is not part of it.

## The kinds

| Kind | What it means | Counts as an order in same-account orders |
| --- | --- | --- |
| `normal` | A session the account's owner runs. | Yes, for a message the sender's Client marked as from a chat of its own. |
| `worker` | A background worker, whatever key enrolled it and whoever gave it work. | Never. |
| `unknown` | No record, or an enrollment that did not come through one of the two calls below. | Never. |

A member has one kind. The Server fixes it once: at creation, or later by the owner's one-time call.

## The rules

**Who writes it.** Only the Server writes the record, and only on a call that carries an account session made for enrolling. A member's token never establishes a kind. Console sessions and the old static keys are refused, and members enrolled with a static key stay `unknown`.

**What is proven, and what is believed.** The Server authenticates the account and relies on the caller's classification. It cannot look into a Client, and nothing else tells a worker from a person's session: a worker's member is enrolled with the account's own key, like a person's session. The account credential proves the account, not which Client or person is calling. Within one account that is enough. Whoever holds the account sign-in can state a wrong kind, and the dangerous direction is a worker recorded as `normal`; a session recorded as `worker` only loses trust. A worker runs with the owner's rights and can read the Client's profile ([#1008](https://github.com/Jianyu010/TeamUp/issues/1008)); the value of `normal` relies on a worker not being able to approve itself.

**The kind counts from a point in the Server's message order.** The Server stores, in the same write as the record, the value of its shared `message_id` counter at that moment. A message counts only if its `message_id` is greater than that value. It is never `MAX(message_id)` from the messages table, which retention can lower, and never the event counter. On an empty database the stored value is `0`, so message `1` counts and a message at the stored value does not. This holds for the first delivery, a redelivery, an extended delivery, history and direct messages: a message from before the kind was set stays information, however often it is read.

**It never changes.** Enrolling the same session again, a new binding, a binding taken over with `force`, a displaced token and its replacement: none of them writes or changes a kind. A member whose kind is not `unknown` cannot be given another one, by any call. A new session key makes a new member, with its own record. A retired member stays retired.

The kind belongs to the member, not to the session that uses it. Whoever holds the account sign-in can take a `normal` member over, and the kind stays `normal`. The Client refuses a takeover for a member it knows as a worker; the Server cannot tell.

**A `normal` member and a pinned binding never go together, in whichever order.** Whatever joins a `normal` member and a pinned binding is refused, and nothing is changed: not the pin, not the kind, not the profile. The known ways are these.

- A pinned binding is connected to a member that is already `normal`, by `bind` or by a connect with `force`. The refusal comes in the same transaction as the binding and says what to do: give the binding a member of its own, or use a session of its own. The Client refuses before that, with the same reason. An older Client never takes this way on its own; for a fixed binding the owner's own `teamup-client sessions bind`, with or without `--force`, gets `409 normal_member_pinned`, and the binding goes on working; for a session of its own the same command works.
- A member whose binding is pinned is recorded as `normal`, by the one-time call or by a provisioning call that sets `binding_pinned`; the answer is `409 binding_pinned`, and the Client's `sessions origin` refuses before that.
- A member that is already `normal` is enrolled again with `binding_pinned: true`. The answer depends on the route. `POST /v1/account/members` answers `409 normal_member_pinned`. `POST /v1/members`, today's route, answers `409 conflict` when it is the member's own re-enrollment with the same token and only the pin differs, so that a setup which works today keeps working. In both cases nothing is pinned and nothing is changed. A new Client takes both as "no pin", goes on and sends no mark.

Enrolling again without `binding_pinned`, or with `false`, stays as it is today. An older Client asks for the pin once per start, always through `POST /v1/members`; it takes the `409 conflict` as "no pin", logs one warning per start whose text names the wrong reason, "a member of another account", and goes on. Its calls all work, also after an unreachable Server and after a restart; the member stays `normal` and unpinned, and no message has a mark. If the owner releases such a binding, that Client can't connect it to the same member again. After the release, connect the member to an approved session of its own, with `teamup_connect_binding` in that session or with `teamup-client sessions bind`. It stays the same member, `normal` and unpinned. The fixed binding can't take it back. A search of the code found three places that can set the pin on an existing member, all in `client/shared/core/src/teamup_core/collaboration.py`: `enroll`, when a member is enrolled again with `binding_pinned`; `bind_member`, when the same session changes only its pin; and `bind_member`, when a new connection is bound. The statement that clears the pin is not one of them.

- A binding from an older Client sends no flag, so the Server cannot tell that it is shared. The Client sends no mark for a static binding, so the answer stays no.

**A session that already has a member.** The answer depends on whether the call names a kind.

- **With an explicit `origin`** (`normal` or `worker`): the same kind with the same member token gives the same profile back; nothing is written, and the stored point stays where it was. The same kind with a different member token is `409 conflict` as well; nothing is mutated and no token is replaced. Any other kind, including `unknown`, is `409 conflict`. A reconnect never promotes a member whose record is `unknown`.
- **Without `origin`** (today's enrollment): the profile comes back as it does today, and the kind is not touched. A member whose record is `unknown` stays `unknown`.

**The owner's one-time call.** `record_member_origin` gives a member whose kind is `unknown` its kind. It is the one exception to "at creation", and it is narrow.

- One write transaction checks together that the member belongs to the calling account, that the account is enabled, that the member is not retired, that the kind is still `unknown` and, for `normal`, that the Server's own data does not say the member's binding is pinned. If one of them fails, nothing is written. Of two calls at the same time, one wins and the other is refused.
- The requester's member ID is required for `worker` and refused for `normal`. The Server checks it for its form only: it does not look it up and says nothing about it.
- The call is offered only on the owner's command line, under `teamup-client sessions`, after a question to the owner; never through MCP and never automatically at a reconnect. That question is a safeguard of the Client, not proof for the Server. A button in Workspace comes later and is not part of this page.
- **The subcommand.** `teamup-client sessions origin <harness_instance_id> <session_key> normal`, and `teamup-client sessions origin <harness_instance_id> <session_key> worker --requester <member_id>`. It asks the owner a question that names the member and the kind: "Record <name> as a normal session of this device?" or "Record <name> as a background worker, given work by <requester>?" The owner answers yes or no, and no answer writes nothing. The command refuses in three cases: the member belongs to another or unknown installation, the installation is or was set up for background workers, and the binding is static or pinned. For a static or pinned binding it says why, several chats can share it, and what to do, use a session of its own. These refusals are early and clear messages to the owner.
- The Client offers it only for members of sessions that this Client knows itself and that were never background workers. A member of another or unknown installation is refused, also in a list. The Client remembers that an installation has had workers, even after the policy is gone. That memory is in the Client's own database next to its endpoint and belongs to the installation of the profile, not to an account; an older Client does not know it and cannot erase it, and a restore brings it back. A worker that holds a `normal` member after a takeover never gets the mark, because its installation is or was for workers; the Server still cannot tell.
- A session of an installation that is set up for background workers can't use `connect_binding` at all, with or without `force`. The owner's own `teamup-client sessions … bind` is refused for such an installation in the same way. Its members come only from the supervisor.
- These last two are checks of the Client. A program with the owner's account sign-in could get around them.
- An owner with many sessions can confirm a list in one step. Each member is its own write; valid ones succeed, and the answer says for each one what happened. The frame is checked first: no list, an empty one, more than 100 entries or the same member twice is `422 invalid_request` for the whole call, and nothing is written.
- **The owner sees the kind.** `teamup-client sessions` shows the kind of each session: `normal`, `worker`, `unknown`, or "can't be read" with an older or unreachable Server. It reads the account's own member list on the Server with `include_origin=true` and the enrollment session every time, and keeps no copy in the Client that could be outdated. `teamup-client sessions origin` without further arguments lists the sessions that are `unknown` and could become `normal`, without static ones and workers, and asks one question for all of them.

**When the Client sends a kind.** The value of `normal` depends on this, so the rule is exact.

- **The supervisor** always sends `worker`, with the requester. It has no way to send anything else. Its approval creates no owner proof, and a missing proof never turns a worker into `unknown` on a Server that supports the record.
- **An ordinary session:** the Client sends `normal` only with the proof that the owner approved exactly this session on this device by the owner's own decision, and only if the installation isn't and never was set up for background workers. An agent can't cause it, neither by a name nor by an argument: `teamup_register` has no field for it.
- **In every other case** the Client sends no kind, and the member is `unknown`. That is about ordinary sessions only. It includes every setup in which an ordinary session is let in without an approval of its own: an installation with `auto_approve`, a static binding, and every ordinary session whose row has no proof.

**The proof.** The Client stores with each session how it was let in: by the owner's own decision for exactly this session, or automatically. It sends `normal` only with that proof, and the proof matters only at enrollment: a member that is already enrolled keeps the kind the Server recorded.

- At a terminal the plain command `teamup-client sessions approve <harness_instance_id> <session_key>` asks the owner, naming the session, whether they approve it as their own session. Yes writes the state and the proof. No, or no answer, writes nothing. Without a terminal, for example in a script, the state is written as today, without proof, and the command says so in one line. Between the command line and the Client the request carries it as an explicit field, `owner_decision`, which is off when it is missing. Workspace does the same with its approve button. The supervisor never sends the field, and for an installation that is or was set up for background workers the Client refuses it.
- `auto_approve` never creates the proof, also not after it is switched off or after a restart. Every row that exists today has none, and so has every row an older Client writes: a member that is enrolled afterwards sends no kind and is `unknown` until the owner's own call; a member that already has a kind keeps it. Nothing is upgraded automatically, and an approval that is already there is not reinterpreted.
- The proof cannot outlive its state. It is its own table, `session_proofs`, with one row per session, and a trigger on `sessions` deletes that row on every update of `state` and on every delete of the session row, whatever writes it. A newer Client that decides itself inserts the row again in the same transaction, after its update. An older Client does not know the proof, so its change leaves none: the database guarantees it, not the writer.
- The proof names no person and is not a signature. It is a local file of the owner's account: a process that can read the owner's profile can make the same decision. That is the Client's existing boundary, and this page does not change it.

**The mark on the message.** The kind belongs to the member; what counts is which chat is speaking right now. A message counts as an order only if the member's kind is `normal` and the sender's Client marked this one message as from a chat of its own. Without the mark the answer is no, and the reason is not shown: nothing says whether the kind or the mark was missing.

- **Where the ID comes from decides.** The Client sets the mark at the moment of sending, and only if all of this holds: the session comes from an installation with a session ID for each chat; the binding is neither static nor pinned; the installation isn't and never was for workers; and the adapter says where the ID came from, with a value on the list. The adapter tells the Client next to the session reference, as a value of its own, whether the ID came from this call or from the launch by the app. The value comes from the code path taken, never from a tool argument or a setting.
  - **The list.** Codex with the ID from the call, only with `--identity-source codex` (`codex_session` in `plugin/mcp/src/teamup_mcp/main.py`): the app names the thread in `_meta` of every tool call, and neither the agent nor an environment variable chooses it. Tried with the standalone CLI 0.163.0 and with the engine 0.180.0-alpha.5.1 from the desktop package 26.1218.102019; the desktop window itself was not tried.
  - **Claude Code is off the list.** With the command line 2.1.312 on macOS, two chats that can speak at the same time can have the same `CLAUDE_CODE_SESSION_ID`: the same chat opened twice, `/clear` and `/branch`. The ID is set once, when the MCP process starts, and stays when the chat in the window changes. [The trial](https://github.com/Jianyu010/TeamUp/issues/983#issuecomment-8231419913).
  - **No mark** for Claude Code, for automatic detection without `--identity-source`, for `standalone`, for every other app, and for an older adapter that sends no value. In automatic detection the adapter sends no value, also when it derives the same kind from the same place, because the kind alone does not tell "Codex with the ID from the call" from "automatic detection that happened to pick Codex". DSH joins only with the process for each chat from [#957](https://github.com/Jianyu010/TeamUp/issues/957).
  - **The limits.** The value proves which code path in the adapter produced the ID: the tool call's `_meta` for Codex, the launch environment for Claude Code. It does not prove which program started the adapter, and it does not prove that the ID differs for each chat. A fixed `CLAUDE_CODE_SESSION_ID` in the configuration can't be recognized. For Codex, any program that drives the adapter can put one thread ID for several chats into `_meta`, and the Client can't tell; that program needs the adapter's environment with the installation key, so it stands with [#1008](https://github.com/Jianyu010/TeamUp/issues/1008). Whoever holds the installation key can claim anything.
  - **A condition before the code goes in.** An app is on the list only if its ID is the same after a restart and belongs to one chat only, tried with the real app. [The Codex trial](https://github.com/Jianyu010/TeamUp/issues/983#issuecomment-8231297533) is recorded on [#983](https://github.com/Jianyu010/TeamUp/issues/983). An entry leaves the list by a change of this text, not by a switch.
  - If anything is unclear at the moment of sending, there is no mark.
- **It can't be set by an agent, a tool argument or a setting.** Only the request that creates the message, by the member that sends it, may carry the mark.
- **The Server can't check the mark.** It believes the Client that holds the member's token. The mark protects against mix-ups in an honest Client, not against somebody who has the token and talks to the Server directly; whoever holds an installation key can send as any session of that installation. That belongs with [#1008](https://github.com/Jianyu010/TeamUp/issues/1008).
- **The mark can only be lost, never gained.** Same account and `message_id` greater than the stored point stay as they are; the mark comes on top. Before every send, the first one and every retry, the Client checks again whether the mark may go out: the Server has said on this connection that it knows it, and sender and binding are unchanged. If not, the Client first deletes the mark from the stored command, durably, and only then sends. So a mark that was left out once can't come back after a restart or an update of the Server. If the deletion can't be saved, the message isn't sent in that attempt. If the Server has already stored the message, its first result stands. The mark is not part of what must match. The Server compares room, text and recipients, as today; a repeat with another mark is answered as any repeat is, with the stored message, and the first mark stands; different text under the same key stays a `conflict`.
- **The stored result counts the same way** in events, repeated deliveries, room history and direct messages.
- **The field on the wire.** The mark is the boolean `from_own_chat` in the body of the request that sends a room message and of the one that sends a direct message; in `POST /v1/room-commands` with `kind: send_message` it belongs in `parameters`. The Client sends it only as `true`; no mark means the field isn't there. The Server takes `true` and treats `false` like a missing field; anything else, null, text or a number, is `422 invalid_request`, and no message is created. A repeated command is compared without the field on every way a message can take: a repeat never fails because of the mark, and the first mark stands. The Server says that it knows the field with `message_chat_marks: true` in `GET /v1/sync/capabilities`; the Client sends the field only if it has seen that from this Server on this connection, and otherwise, or when it can't ask, the message goes out without the mark. It never waits for it and never fails because of it. A staged request with a mark that later meets an older Server goes out without it. The field appears in no answer, event, history, log line or error text. It isn't a tool argument, and `teamup_send_message` and `teamup_send_dm` refuse it like any unknown argument.
- **A `422` on a request with the mark.** The message never fails because of the mark. For a room message and for a direct message: on `422 invalid_request` the Client deletes the mark, durably if the command is stored, and sends at most once more without it, with the same key and the same operation; the second answer counts. If the deletion can't be saved, there is no second send in that attempt. Without a mark everything stays as today. The limits: it takes a genuine `422 invalid_request` from the Server on the marked request, with its code, never a generic decoded error or a timeout, and earlier uncertainty is preserved. The second send keeps the same authenticated sender, destination, key, content, targets, wake event, preconditions and durable operation ID; only the mark changes, the route is never switched and an ID is never regenerated. Before it the Client rechecks the binding and the scope, and for queued work it clears the mark durably and wins a fresh conditional claim; if a stop, a receipt or another claim wins, it doesn't send, and there is no second fallback. A duplicate is possible if the first send was committed but its answer was lost or replaced and the retry crosses a restore or a change of sender: the key alone doesn't dedupe a direct message, which is deduplicated by direct message, sender and key on the retained messages.
- **Direct messages.** The Client asks for the capabilities once per connection, in the background, right after connecting. Nothing waits for it; without an answer there is no mark. Obsolete answers are ignored, and a `422` on a marked send invalidates the positive answer.
- **The read tools.** The read tools ask the Server every time; the Client's local room copy serves the console only and never answers a tool.
- **The value between adapter and Client.** No call is ever repeated for this. Before its first call the adapter asks the Client whether it knows the value, with a small request of its own, `adapter_features`. The Client answers it alone, `{"id_source": true}`, without the Server, without an approved session and with nothing about the session in it. An older Client refuses the unknown request, and that counts as no. After a clear yes the adapter sends the source of the ID in `session`, under the name `id_source`, with the values `call` and `launch`; after a no, or without a clear answer, `session` stays exactly as today and there is no mark. The answer is valid until a call is refused as `invalid_request` or the Client was away; then the adapter asks again before the next call. If somebody goes back to an older Client in the middle, each call already on its way can be refused once, and for calls one after the other it is at most one. None has run, none is repeated, and the next one works. `id_source` comes from the code path, never from a tool argument.
- **Where the mark is kept.** The mark is kept in a column of its own beside the stored command, written in the same transaction; the stored body and its fingerprint stay as today, so an older Client can't send a field that an older Server refuses. Next to the mark stands which state of the dispatch counter it belongs to. If a send happened that this Client didn't make itself, for example an older Client that doesn't know the column, the mark is deleted before the next send; when in doubt, it is deleted. The counter covers every claim, including one by an older writer, and the mark is cleared when its provenance is uncertain.
- **The Server stores the mark** with the message, in a table of its own, `message_chat_marks`, and uses it only for `same_account`. It isn't shown to anybody. An older Client sends none, so the answer is no. The marks are deleted with their messages, by retention, by room deletion and by the cleanup of a revoked account, and come back with a restore. A mark without a message is never used.
- **What it doesn't prove.** The Client can't see how an app is configured. If somebody gives a listed app one fixed ID for all chats, the Client can't tell.

**Sessions that exist already.** A member that exists has `unknown`, and reconnecting changes nothing: the Server cannot verify what that session is, and the call is never made automatically. The owner can give it its kind once, with `record_member_origin`. What the member sent before that stays information.

**An upgraded, older or restored database.**

- **Upgraded:** every member that existed before has `unknown`. New members get their kind.
- **Worker history from v0.5.3.** At startup the Client reads the worker journal without changing it. It remembers an installation only when a launch’s session key and member ID together identify exactly one installation in local binding or retirement history. A missing journal, an incomplete launch or an unmatched or ambiguous pair cannot identify an installation. If an existing journal is unreadable, the owner sees one warning and the Client sends no kind and refuses the one-time call until it can read the journal again. Chat, approvals and wake-ups continue.
- **An older Server opens the same database:** it does not know the record, ignores it and keeps working, because the change adds new tables only, puts no column on an existing table and leaves `PRAGMA user_version` where it is, so an older Server's queries keep their shape. The new tables are the Server's `member_origins`, one row per member with its kind and its stored point, the Server's `message_chat_marks`, one row per marked message, and the Client’s `session_proofs` and `worker_installations`. The record is still there when a newer Server opens the database again.
- **An older Server pinned a `normal` member.** On upgrade, the Server keeps the pin, kind, stored point and connection. The owner sees both the kind and the pin in the session list. Chat continues and the usual refusals for new pins still apply. In the transaction that stores each room or direct message, the Server checks the sender's binding. While pinned, it accepts the message without a mark even if `from_own_chat` is true. Reads follow the usual rules, so earlier marks stand. Neither a repeat nor releasing the binding can add a missing mark. Once the member connects to a session of its own, new messages can qualify again.
- **Restored from a backup:** the record, its stored point and the marks come back together with the counter, because they live in the same database. A member that was `unknown` in the backup is `unknown` again. A `normal` member keeps its stored point, so messages from before it stay information. A restore never makes a record better.

**Older Clients and Servers.**

- **A new Client with an older Server:** `POST /v1/account/members` answers `405`. Nothing was written, so the Client enrolls once through `POST /v1/members`, without `origin`; the member is `unknown` and the answer stays no. Every other error stays an error and never leads to this second way. The one-time routes are not used. After the Server's upgrade these members are still `unknown`, until the owner's one-time call.
- **An older Client with a newer Server:** only members that this Client creates are `unknown`. Existing `normal` members keep their kind, also when an older Client reconnects them. An older Client sends no mark, so its messages are never orders.

**Who reads the record.** Only the account's owner, with an account session made for enrolling, in three answers: the member profile of a provisioning call, the answer of the one-time call, and the account's own member list. Room rosters, shared profiles, binding status and everything another account sees stay exactly as they are.

**No hints for other accounts.** On the one-time call the Server authenticates the account first: `401 unauthorized` without a valid enrollment session. Then it looks the member up among the account's own members: a member of another account and one that does not exist get the same `404 not_found`, before anything else is checked. Only then does it check whether the member is retired (`409 member_retired`), whether the kind is still `unknown` (`409 conflict`) and the form of the body (`422 invalid_request`).

## The routes

| Route | Body | Answer | Errors |
| --- | --- | --- | --- |
| `POST /v1/account/members` | today's enrollment body, plus `origin` (`normal` or `worker`) and `requester_member_id` | the member profile, with `origin` and `cutoff_message_id` | `401`, `405` (an older Server), `409 conflict`, `409 member_retired`, `409 binding_pinned`, `409 normal_member_pinned`, `422 invalid_request` |
| `POST /v1/account/members/{member_id}/origin` | `{"origin": "normal" \| "worker", "requester_member_id"?: str}` | `{"member_id", "origin", "recorded_at", "cutoff_message_id"}` | `401`, `404 not_found`, `409 conflict`, `409 member_retired`, `409 binding_pinned`, `422 invalid_request` |
| `POST /v1/account/members/origin` | `{"members": [{"member_id", "origin", "requester_member_id"?}, ...]}` | `{"results": [{"member_id", "status": "recorded" \| "refused", "code"?: str}, ...]}` | `401`, `422 invalid_request` |
| `GET /v1/account/members?include_origin=true` | – | the account's own members; with the parameter each carries `origin` beside `binding_pinned`, without it exactly today's answer | `401` |

- Without `origin`, `POST /v1/account/members` is today's enrollment and the record is `unknown`. A `requester_member_id` without `origin` is `422 invalid_request`.
- The calls take every argument that `enroll` takes today: `harness_instance_id`, `session_key`, `member_token`, `binding_pinned`, `role_description`, `name` and `description`.
- They need an account session made for enrolling. Console sessions and the old static keys are refused with `401 unauthorized`.
- A `405` on `POST /v1/account/members` means an older Server: nothing was written, the Client enrolls once through `POST /v1/members` without `origin`, and the member is `unknown`. Every other error stays an error and never leads to this second way.
- **The operation on the owner's connection.** `teamup-client sessions origin` uses `record_session_origin`, an owner operation like `decide_session`. Required: `harness_instance_id`, `session_key`, `origin` (`normal` or `worker`) and `expected_member_id`, the member that the question showed. The Client compares `expected_member_id` with the binding right before the call; if it differs, or there is no member any more, the answer is `conflict`, nothing is written. The call to the Server names exactly this ID, never one looked up again. The question shows name and ID, and the list goes member by member, each with its own ID; one that changed is refused and named, the others go on. Optional: `requester_member_id`, required for `worker` and refused for `normal`. Its answer is the Server's answer to the one-time call, unchanged. It is refused before the Server is asked, with nothing written, and each refusal identifies the requested session, may repeat `expected_member_id` as supplied, and states its error; it claims nothing about a membership and asks the Server nothing: `not_found` for a session of another device or an unknown one; `conflict` for an installation that is or was for workers; `binding_pinned` for a static or a pinned binding. `conflict` alone never leads to a second question: after it the command reads the session again, and only if the session now has another member, and all early checks allow that one, does it ask again with the new name and ID. The `conflict` for an installation that is or was for workers is final. In every other case the refusal is final: the reason, no further question, an error at the end. At most one more question for each session in one run. A call with an installation's key instead of the owner's key is refused like every owner operation.
- `POST /v1/members` never carries `origin`, and the profiles that members and rooms share stay exactly as they are.
- `POST /v1/members`, today's route, never answers `normal_member_pinned`: a `normal` member's own re-enrollment that only wants to set the pin gets `409 conflict`.
- In the list call, `422 invalid_request` is for the frame only: no list, an empty one, more than 100 entries, or the same member twice. Then nothing is written. Everything about a single entry is answered in that entry, also a `worker` without a requester. Its `code` is one of `not_found`, `member_retired`, `conflict`, `binding_pinned` and `invalid_request`, with the same meaning as in the single call.
- A `404` from the one-time routes means that the member is foreign or absent. The Client never enrolls after it.
- `GET /v1/account/members` is today's route, and without the parameter its answer is exactly today's. So nothing appears in `account_members` of `teamup_binding_status`, in older Clients either. Only `teamup-client sessions` asks for `include_origin=true`; an older Server ignores the parameter, the field is missing, and the owner sees that the kind can't be read.
- The mark travels with the message the Client sends, as a field of its own that no tool argument and no setting can set. Today's send routes carry it unchanged otherwise.

## Simple use cases

| Situation | What must be seen |
| --- | --- |
| `conflict`, and the session has no other member now, or the early checks don't allow that one | the refusal is final: the reason, no further question, an error at the end |
| A session in one run of the command | at most one more question after the first |
| A changes to B between the question and the yes | `conflict`, nothing written; the owner is asked again with B's name and ID if the early checks allow B |
| `record_session_origin` for a session of another device or an unknown one, an installation that is or was for workers, or a static or pinned binding | refused before the Server is asked, with `not_found`, `conflict` or `binding_pinned`; nothing is written |
| A marked send gets `422`, and the sender or the binding changes before the fallback | zero fallback sends |
| A marked send gets `422`, the unmarked fallback commits, and its reply is lost | delivery is unknown until confirmed; no third automatic send from the fallback logic; recovery keeps the original identity and yields one message |
| The answer on the marked send is a timeout or a generic error, not a `422 invalid_request` with its code | no second send; the earlier uncertainty is preserved |
| Before the second send a stop, a receipt or another claim wins | the Client doesn't send; there is no second fallback |
| The first send was committed, its answer was lost, and the retry crosses a restore or a change of sender | a duplicate is possible: the key alone doesn't dedupe a direct message |
| An older Client sent the stored command in between | the dispatch counter has moved; the mark is deleted before the next send |
| `422 invalid_request` on a request with the mark | the mark is deleted and the request is sent at most once more without it, with the same key and the same operation; the second answer counts |
| A direct message right after connecting | the capabilities are asked in the background; nothing waits; without an answer there is no mark |
| A read tool | it asks the Server every time; the local room copy never answers a tool |
| A session created with `origin: normal`, and its Client marks a message | the record is `normal`; same-account orders answers true for a reader of the same account |
| A `normal` member whose Client sends a message without the mark | the answer is no |
| A worker created with `origin: worker`, with a requester on the same account or on another | the record is `worker`; the answer is no |
| An ordinary enrollment, with names that look like a normal session | the record is `unknown`; the answer is no |
| A member's token, a console session or a static key tries to create a member with a kind, or to record one | `401 unauthorized` |
| A member enrolled with a static key | the record stays `unknown` |
| The same session is enrolled again with the same kind and token | the same profile comes back; nothing is written, and the stored point stays |
| The same session is enrolled again with the same kind and a different token | `409 conflict`; nothing is mutated and no token is replaced |
| The same session is enrolled again with an explicit kind that differs, or with an explicit kind while its record is `unknown` | `409 conflict` |
| The same session is enrolled again without an origin | the profile comes back as today; the kind is not touched |
| The same session takes over its binding, or is displaced and replaced | the kind is unchanged |
| A session takes a `normal` member over | the kind stays `normal`; it belongs to the member, not to the session |
| A session takes a `worker` member over | the Client refuses; the Server cannot tell |
| A pinned binding is connected to a member that is already `normal` | `409 normal_member_pinned` in the same transaction as the binding; the Client refuses before that |
| A member whose binding is pinned is recorded as `normal` | `409 binding_pinned`; the Client's `sessions origin` refuses before that |
| A member that is already `normal` is enrolled again with `binding_pinned: true` through `POST /v1/account/members` | `409 normal_member_pinned`; the pin, the kind and the profile are unchanged |
| The same through `POST /v1/members`, today's route, with the same token | `409 conflict`; nothing is pinned; an older Client goes on, with one warning per start that names the wrong reason; no mark |
| The owner's own `teamup-client sessions bind`, with or without `--force`, for a fixed binding on a `normal` member | `409 normal_member_pinned`; the binding goes on working. For a session of its own the same command works |
| The owner releases such a binding | that Client can't connect it to the same member again; after the release the member is connected to an approved session of its own, with `teamup_connect_binding` in that session or with `teamup-client sessions bind`; it stays the same member, `normal` and unpinned; the fixed binding can't take it back |
| The same session binds again and sets the pin on its `normal` member | `409 normal_member_pinned`; nothing is changed |
| A binding from an older Client, without the flag | the Server cannot tell; the Client sends no mark; the answer is no |
| An unpinned static binding, whose member is `normal` | no mark; the answer is no |
| A static binding on the session key and token of a `normal` member that already exists | no mark; the answer is no |
| An installation entry with a constant session ID: DSH with the shared adapter | DSH is not on the list without the process for each chat; no mark; the answer is no |
| An installation entry with a constant session ID: a listed app pinned that way | the mark is set, and the Client cannot tell; this is the limit of the mark |
| The same member token in a second Client profile | that profile's binding is static; no mark; the answer is no |
| An app that is not on the list | no mark; the answer is no |
| An older Client sends a message | no mark; the answer is no |
| A send is repeated | the mark can only be lost, never gained: the first result stands |
| A room message staged with the mark is sent when the Server has not said on this connection that it knows the mark | the mark is deleted from the stored command first, durably; the message is created without the mark |
| The same for a direct message | the same |
| The request without the mark never arrived, a restart follows, and the Server now knows the mark | the stored command has no mark any more; the message is created without the mark |
| The deletion of the mark can't be saved | the message isn't sent in that attempt |
| The first send is stored with the mark, the answer is lost, the repeat comes without it | one message, the normal answer, the first mark stands |
| The first send is stored without the mark, a later repeat by a qualifying session carries it | one message, the normal answer, still no mark |
| Two sends of the same key at the same moment, one with the mark and one without | the one that creates the message decides; the other gets the stored message |
| A queued request is sent after the binding changed | it goes out without the mark |
| A repeated send after a restart | the Client checks again before sending; the mark goes out only if it is still in the stored command and still allowed, otherwise it is deleted first |
| The mark is missing | the answer is no, and the reason is not shown |
| The app is not on the list, or the source is unclear at the moment of sending | no mark |
| Automatic detection, without `--identity-source` | no mark; the answer is no |
| An older adapter that sends no value | no mark; the answer is no |
| A Codex call without a thread ID | today's adapter refuses the call, so nothing is sent; no mark |
| Any Claude Code session | no mark; Claude Code is off the list |
| `from_own_chat` is `false` | the Server treats it like a missing field; no mark |
| `from_own_chat` is null, text or a number | `422 invalid_request`; no message is created |
| The Server has not said `message_chat_marks: true` on this connection, or can't be asked | the message goes out without the mark; the Client neither waits nor fails |
| A staged request with a mark meets an older Server | it goes out without the mark |
| A repeat on the room-commands way | the field stays out of the comparison with the first command; the normal answer, no `conflict`, and the first mark stands |
| `GET /v1/account/members` without the parameter | exactly today's answer; no kind in `account_members` of `teamup_binding_status`, in older Clients either |
| `teamup-client sessions` against an older Server | the parameter is ignored, the field is missing, and the owner sees that the kind can't be read |
| A newer adapter with an older Client | the adapter asks first; the older Client's answer counts as no; `session` stays as today and there is no mark |
| An older Client comes back in the middle | each call already on its way can be refused once, one after the other at most one; none has run, none is repeated, and the next one works without the value |
| A program that drives the Codex adapter with one thread ID for several chats | the mark is set, and the Client cannot tell; it stands with #1008 |
| A session of a worker installation calls `connect_binding`, with or without `force` | the Client refuses |
| The owner's `teamup-client sessions … bind` for a worker installation | the Client refuses |
| The one-time call for an eligible member of the calling account | `200`, and the record is written |
| The one-time call for a member of another account, or one that does not exist | `404 not_found`, the same for both |
| The one-time call for a retired member | `409 member_retired`; nothing is written |
| A retired member's session is enrolled again | `409 member_retired`; the member stays retired |
| The one-time call with a disabled account | `401`; nothing is written |
| The one-time call for a member whose kind is set | `409 conflict`; nothing is written |
| Two one-time calls at the same time | one wins, the other is refused |
| A `worker` without a requester, or a `normal` with one | `422 invalid_request` |
| `requester_member_id` without `origin` | `422 invalid_request` |
| The one-time call for a member of another or unknown installation, alone or in a list | the Client refuses |
| A list in which one member is refused | the valid ones are recorded; the answer says for each one what happened |
| A list with no list, an empty one, more than 100 entries or the same member twice | `422 invalid_request` for the whole call; nothing is written |
| A `worker` without a requester in a list | that entry is refused with `invalid_request`; the other entries are answered |
| A `404` from a one-time route | the Client never enrolls after it |
| An installation with `auto_approve`, or a static binding | the enrollment sends no kind; a new member is `unknown` |
| `auto_approve` is on, then off, then the Client restarts | no proof at any time; a member enrolled afterwards is `unknown` |
| An approved row that exists today, without proof | a member enrolled afterwards sends no kind and is `unknown` until the owner's own call; a member that already has a kind keeps it; the approval is not reinterpreted |
| An older Client writes a row in between | no proof; a newer Client treats the row like one that exists today |
| An older Client approves an already approved session again | the proof is gone; a member not enrolled yet sends no kind and is `unknown`, an enrolled `normal` member keeps the Server's record |
| An older Client rejects and approves again a session that has a proof, and the member is not enrolled yet | no proof afterwards; the enrollment sends no kind and the member is `unknown` |
| An older Client rejects and approves again a session that has a proof, and the member is already enrolled as `normal` | no proof afterwards; the Server's record stays `normal`, with its stored point |
| An approval is taken back and given again | taking it back removes the proof; the owner's own decision for exactly this session writes it again |
| The supervisor approves a worker's session | the state is `approved`, no owner proof is written, and the Client still enrolls the worker as `worker` with its requester on a Server that supports the record |
| A worker's session has no owner proof | it stays `worker` with its requester; a missing proof never turns a worker into `unknown` on a Server that supports the record |
| The one-time call on the command line | `teamup-client sessions origin …` asks the owner; no answer writes nothing |
| `teamup-client sessions approve` at a terminal | it asks whether the owner approves the session as their own; yes writes the state and the proof, no or no answer writes nothing |
| `teamup-client sessions approve` without a terminal, for example in a script | the state is written as today, without proof, and the command says so in one line |
| `teamup-client sessions` | each session shows its kind from the account's own member list on the Server: `normal`, `worker`, `unknown`, or "can't be read" with an older or unreachable Server |
| `teamup-client sessions origin` without further arguments | it lists the sessions that are `unknown` and could become `normal`, without static ones and workers, and asks one question for all of them |
| An existing member reconnects | still `unknown`, until the owner's one-time call |
| A message its sender sent before its kind was set | information at every read: first delivery, redelivery, extended delivery, history, direct message |
| A message sent while the one-time call is in flight | it counts only if its `message_id` is greater than the stored point |
| A backup is restored | a member that was `unknown` is still `unknown`; a `normal` member keeps its stored point; the marks come back with the messages |
| An older Server opens the database | it works, and the record survives |
| An older Server pins a `normal` member between upgrades | A marked message from before the pin keeps its mark. A request with `from_own_chat: true` while pinned succeeds without a mark. After release and reconnection to a session of its own, a repeat still adds no mark and a reread still gives `same_account: false`. A fresh marked message qualifies for an eligible same-account reader. |
| A new Client meets an older Server | `POST /v1/account/members` answers `405`; the Client enrolls once through `POST /v1/members` without `origin`; the member is `unknown` and the answer is no |
| Any other error on `POST /v1/account/members` | it stays an error; the Client does not enroll through `POST /v1/members` |
| `POST /v1/members` is called | the profile carries no `origin`; the shared profiles are exactly as they are |
| An older Client reconnects an existing `normal` member | the kind stays `normal` |
| Another account reads a message, a history row, a member list or a binding status | nothing new |
| The requester's member ID belongs to another account or does not exist | accepted for its form; the Server says nothing about it |
| The account credential states a wrong kind | the Server records it; the account sign-in can state any kind, and a worker recorded as `normal` is the dangerous direction |
