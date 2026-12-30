# Room tasks v1

Contract for [#33](https://github.com/Jianyu010/TeamUp/issues/33), [#30](https://github.com/Jianyu010/TeamUp/issues/30) and [#581](https://github.com/Jianyu010/TeamUp/issues/581). Collaboration owns the tasks, participation and durable events. Gateway provides HTTP. Client and MCP carry the same operations for an approved session. The local console aggregates authorized reads for its owner and uses an explicitly selected session for mutations. Jianyu010, the verified repository administrator and assignee for both issues, approved proceeding with the task workflow on 2026-11-25. Provider coordination checked the Gateway authorization and Collaboration transaction boundaries. The hp-laptop provider and Client/MCP reviews confirmed member-scoped task transactions and pass-through. The integration includes their route inventory, mixed-provider contract, schema coexistence and browser write findings.

## Member operations

All paths below use the established member Bearer token. `{room_id}` and `{task_id}` are normal UUIDs.

| Method and path | Input | 200 result |
| --- | --- | --- |
| `POST /v1/rooms/{room_id}/tasks` | `client_task_id`, `title`, optional `description`, `addressed_member_ids` and `assignment` | Task |
| `GET /v1/rooms/{room_id}/tasks` | optional `status`, `order`, `after`, `before`, `limit`, `include_counts`, `inactive_for` | `{"tasks":[Task], "next_after":number or null, "next_before":number or null, "total_count":number or null, "unaddressed_count":number or null}`, plus `inactive_for` when the request sent it |
| `GET /v1/rooms/{room_id}/addressed-task-numbers` | required `status`, optional `after`, `limit` | `{"task_numbers":[number], "next_after":number or null, "unaddressed_count":number or null}` |
| `GET /v1/rooms/{room_id}/tasks/{task_id}` | none | Task |
| `POST /v1/rooms/{room_id}/tasks/{task_id}/join` | empty | Task |
| `POST /v1/rooms/{room_id}/tasks/{task_id}/progress` | `client_progress_id`, `note` | Task |
| `POST /v1/rooms/{room_id}/tasks/{task_id}/finish` | empty, or optional `outcome`, `outcome_reason`, `expected_version` | Task |
| `GET /v1/rooms/{room_id}/tasks/{task_id}/events` | optional `after`, `limit` | `{"events":[TaskEvent], "next_after":number or null}` |

Task fields are `task_id`, `task_number`, `room_id`, `creator_member_id`, `title`, `description`, `addressed_member_ids`, `participant_member_ids`, `status` (`open` or `finished`), `version`, `created_at`, `updated_at`, `started_at`, `last_progress_at`, `finished_at`, `stalled_since`, `last_activity_at`, `outcome`, `outcome_reason`, and `finished_by_member_id`. `status` has exactly these two values; how a finished task ended is in `outcome`, described in [Task outcomes](#task-outcomes). Optional description and unset timestamps are null. IDs in the two sets are sorted. `task_number`, `version` and event IDs are positive integers. Timestamps are Server-recorded RFC 3339 UTC. The initial version is 1 and each committed mutation increments it once. A continuation task that a closing child room rolled up also carries `origin` with the source `room_id` and `task_id`. The Server includes it only for a viewer who may read both rooms and the source task. See [Focused rooms](focused-rooms.md#child-rooms-and-renewal).

Task numbers are room-scoped. Finished tasks and events remain durable, so their numbers and cursor positions remain stable. Room tasks use a separately versioned additive schema inside Collaboration's database. The shared migration version continues to track the room, chat and DM tables.

TaskEvent fields are `event_id`, `task_id`, `actor_member_id`, `kind` (`created`, `joined`, `progress`, `finished`), `created_at`, `note` (null except on progress), and `outcome` and `outcome_reason` (null except on a `finished` event that recorded an outcome). Task and event pages default to ascending durable numbers (`order=asc`) with exclusive `after` (default 0) and `limit` (default 50, max 100). `GET /v1/rooms/{room_id}/tasks` also accepts optional `order=desc` with optional exclusive `before` (mutually exclusive with `after`) to page newest-created first by `task_number DESC`, providing an immutable stable cursor (#311). Invalid combinations (`before` with `order=asc`, `after` with `order=desc`, or both `after` and `before`) return `422 invalid_request`. Filters are evaluated with current permissions on each page. `next_after` is the last returned number when `order=asc` and another eligible row exists (always `null` under `order=desc`); `next_before` is the lowest returned number when `order=desc` and another older eligible row exists (always `null` under `order=asc`). `GET /v1/rooms/{room_id}/tasks` also accepts optional `include_counts` (boolean, default `true`). When `include_counts` is omitted or `true`, each task list response includes `total_count` (exact integer count ≥ 0 of visible tasks matching the requested `status` filter, or all statuses if omitted) and `unaddressed_count` (exact integer count ≥ 0 of visible unaddressed tasks with no addressees matching the same filter), computed in the same read transaction under the exact same membership, current-board acknowledgment, and task-visibility checks as the task list so no hidden task is leaked (preserving backward compatibility with Clients expecting counts on every page). When `include_counts=false`, the Server skips the count aggregate and returns `null` for both `total_count` and `unaddressed_count` (#337). New Clients send `include_counts=false` on continuation requests (`after > 0` or `before` supplied) and retain page 1's total. Clients gate `order=desc` and `before` on the `task_paging` capability in [Room synchronization v1](room-sync.md#read-contract), caching it per `(server_profile, server_generation)` and treating `422 invalid_request` on the first descending request (`order=desc` without `before`) as a downgrade signal to legacy ascending `after` paging against older Servers. A `422` on a continuation `before` cursor is a request error and does not downgrade. Room sync baselines expose status-partitioned task windows with `has_more_open`, `has_more_finished`, `window_floor_open`, and `window_floor_finished` (see [Room synchronization v1](room-sync.md#read-contract)) so local readers can serve contiguous pages directly and fall back to live `GET /v1/rooms/{room_id}/tasks` for older pages below `window_floor_*`.

Titles follow the existing 200-character name limit. Description and progress note follow the existing 8,000-character text limit. Retry keys follow the 128-character message key limit. Omitting description is equivalent to null. Omitting addressed IDs is equivalent to an empty set. Cursors apply to the same room, active status filter and authorization scope that produced them. The addressed set is limited to 100 unique current room members and may include the creator. JSON rejects undeclared fields. Blank text is invalid.

### Addressed task numbers for exact union counts

`GET /v1/rooms/{room_id}/addressed-task-numbers` lets a Client that holds several member sessions in one room compute the exact size of the union of their visible tasks without downloading every task page. The Client cannot add the sessions' `total_count` values, because tasks that more than one session can see would be counted twice. Collaboration provides the read. Gateway provides HTTP. The local Console's task aggregation is the only caller.

`status` is required and must be `open` or `finished`. `after` is an exclusive task-number cursor (default 0) and `limit` defaults to 1,000 with a maximum of 5,000. The response lists, in ascending order, the `task_number` of each task matching `status` that has at least one addressee and is visible to the caller under the rules in [Permission and transaction rules](#permission-and-transaction-rules) (the caller created it or is addressed). It never includes unaddressed tasks and never returns titles, member IDs, or any other task field. `next_after` is the last returned number when another eligible row exists, otherwise `null`. On the first page (`after` omitted or 0) the response also carries `unaddressed_count`, the exact count of visible unaddressed tasks matching `status`, computed in the same read transaction as the numbers. On later pages `unaddressed_count` is `null`. Authentication, room membership, and current-board acknowledgment are checked before the read in the same order as the task list, with the same `404 not_found` and `409 board_ack_required` responses. Invalid `status`, `after`, or `limit` values return `422 invalid_request`.

Because every member can see every unaddressed task, the exact number of distinct tasks visible to sessions S1..Sn is `max(unaddressed_count) + |task_numbers(S1) ∪ … ∪ task_numbers(Sn)|`. The read discloses nothing beyond what the caller could already page through with `GET /v1/rooms/{room_id}/tasks`. The route is additive. An older Server answers `404 not_found`, and the Client then keeps reporting a lower bound as before.

## Requests for interactive worker approval

The [worker launch tool](mcp-client-v1.md#room-leader-access-to-workers)
uses an unaddressed task with `[auto:KIND@OFFER_UUID] ` only for a live
offer to the room leader. The Client checks its local grant separately.
The following explicit per-task mode remains available.

The [request tool](mcp-client-v1.md#interactive-worker-requests) creates an
unaddressed task with the prefix `[ask:KIND@RECEIVER_UUID] `. The adapter
then mentions that member separately, so the new worker can still join
the task. The Server treats both as ordinary operations. The local Client
decides whether a request may run. A mention grants no permission.

## Directed assignments

[#118](https://github.com/Jianyu010/TeamUp/issues/118) adds explicit assignment to the existing create operation. Collaboration provides the task and room message transaction. Gateway, Client IPC and MCP carry the same fields, and the local console renders authorized task metadata.

Set `assignment` to an object with required `closing_criteria` (nonblank text, up to 8,000 characters) and optional `eta` (nonblank text, up to 128 characters). ETA is the poster's stated timing, for example a date with timezone or a relative estimate. An omitted or null ETA requests an estimate from the assignees. Unknown fields are rejected. Task responses include `assignment` with both keys when configured. Omitted or null assignment preserves the earlier request and response behavior, including silent addressed posts. Older Servers reject the assignment field with `invalid_request`. Callers must surface that error so a request for a ping never silently becomes a quiet post.

An explicit assignment requires one to 16 distinct non-self addressees who are active current room members. The creator can also address their own session. The creator is the progress contact, identified by `creator_member_id`. Being assigned or posting the task confers no participation. Assignees use the existing join operation to accept, then use progress events to record their ETA and updates. They can reply privately to the creator for clarification. The creator can read history and finish the task under the existing authorization rules. If stalled-task notices are enabled, the creator also receives them once the task starts.

In the same authorized transaction as a new explicit assignment, Collaboration writes one ordinary directed room message mentioning the non-self assignees. The short message identifies the room task number and asks recipients to review and join the task, with an ETA request when none is supplied. For task number N, recipients can call `teamup_list_tasks` with the room ID, `status: "open"`, `after: N - 1` and `limit: 1` to find it even in a long task list. Join only if the returned task number matches N. The occurrence, task number, and recipients are visible in the room transcript. The task title, description, ETA and closing criteria stay in the authorized task projection. Ordinary mention delivery and wake permissions apply, including current room membership and board acknowledgment. The transaction requires the room to be eligible for new messages. An identical create retry does not write another message. Changing assignment metadata under an existing retry key returns `conflict`. Invalid assignments write neither a task nor a message. Assignment metadata is stored in an additive task table so existing databases and older task readers continue to use the v1 task schema.

## Permission and transaction rules

Authenticate, check current room membership, and check visibility of a targeted task before the board acknowledgment or operation precondition. Inaccessible and missing rooms or tasks use the same 404 `not_found`. An authorized task with a stale board returns 409 `board_ack_required`. A room task list checks the calling member's board before returning entries. Current room tasks and their events are collaboration records with their own visibility, independent of the chat history floor.

An unaddressed task is visible to room members. An addressed task is visible to the creator and addressed members. A member can join an open unaddressed task or an open task addressed to that member. Participants can record progress. The creator and participants can finish. A member with acting privileged authority can also close a task it can see without marking it completed, under the rules in [Who may finish a task](#who-may-finish-a-task). Ineligible operations on an otherwise visible task return 404 `not_found`. Invalid addresses return 422 `invalid_request`.

Authorize and commit the record, participation and event in the same write transaction. Multiple distinct eligible participants may join concurrently. The first join sets `started_at`. Additional joins never change it. Only recorded progress updates `last_progress_at`. Finish is terminal and sets `finished_at`. A new join or progress after finish returns 409 `conflict`. If a write loses authorization first, authorization takes precedence over conflict.

Create and progress use separate member-scoped retry keys. Identical input returns the current projection for that task and emits no event. A changed payload or target for the same key returns 409 `conflict` after checking current authorization to the requested resource. An existing join from an eligible member, or a finish that names no outcome, is an idempotent success even when the task has finished. A finish that names an outcome follows [Retries and concurrent writes](#retries-and-concurrent-writes). Retry results never grant access from an earlier time.

## Task outcomes

[#581](https://github.com/Jianyu010/TeamUp/issues/581): a task that was paused, replaced or abandoned had to stay open or be marked finished, which read as if the work was done. A finished task now records how it ended. Collaboration owns the outcome and writes it in the finish transaction. Gateway, Client IPC and MCP carry the fields unchanged. The Console renders them.

`status` keeps its two values. `open` and `finished` filters, counts, sync windows, task numbers and cursors are unchanged, and a task closed as stale or superseded is a `finished` task everywhere those are used.

Three words that sound alike mean different things here. **Stalled** is the Server's opt-in timer verdict in `stalled_since`. **Quiet** describes an open task with no recent activity, read from `last_activity_at` and the `inactive_for` filter. **Stale** is an outcome: a member's recorded decision that the work stopped.

### Fields

| Task field | Value |
| --- | --- |
| `outcome` | `null`, `"completed"`, `"stale"` or `"superseded"`. Always null while the task is open. |
| `outcome_reason` | Text of up to 500 characters, or null. Always null when `outcome` is null. |
| `finished_by_member_id` | The member whose request finished the task, taken from the task's `finished` event. Null while the task is open, and null for a finished task that has no `finished` event: a task copied into a [revived private room](room-archive.md) carries its status and outcome but none of its history. |
| `last_activity_at` | See [Quiet open tasks](#quiet-open-tasks). |

- `completed`: the work was done.
- `stale`: the work stopped and nobody is continuing it.
- `superseded`: other work replaced it. Name the replacement, for example its task number, in the reason.
- `null` on a finished task: **no recorded outcome**. The request that finished it did not say how it ended. Readers must show such a task as finished without calling it completed.

The `finished` TaskEvent carries the same `outcome` and `outcome_reason`. Both are null on every other event kind and on a `finished` event that recorded no outcome. The event kind stays `finished` for every outcome.

### Finish input

`POST /v1/rooms/{room_id}/tasks/{task_id}/finish` accepts an empty body, as before, or a JSON object with these optional fields. Unknown fields are rejected.

| Field | Rule |
| --- | --- |
| `outcome` | `"completed"`, `"stale"` or `"superseded"`. |
| `outcome_reason` | Nonblank text of up to 500 characters. Required with `stale` and `superseded`. Optional with `completed`. Invalid without `outcome`. |
| `expected_version` | Positive integer: the task `version` the caller last read. Required with `stale` and `superseded`, from every caller, so that a decision to close work without completing it applies to the task state the caller read. Optional otherwise. When the task is open and its version differs, the finish returns 409 `conflict` and changes nothing. |

A finish with no body records no outcome. That is exactly the earlier behavior, so a Client written before outcomes existed keeps working and never claims an outcome it did not state. This Server also accepts an empty object as the same request, but a Client sends no body for a plain finish because an older Server rejects any body. Invalid shapes and combinations return 422 `invalid_request` from the Gateway before the caller's access to the task is examined, as for every other malformed request. The `finish_task` room command takes the same three optional parameters with the same rules, and its receipt keeps its existing fields. A caller omits a field it does not set and never sends it as null; the Server rejects null.

Finish stays terminal. An outcome is recorded only by the request that finishes the task. No operation adds, changes or removes an outcome afterwards, and no migration writes one.

### Who may finish a task

A well-formed finish is checked in this order, in one write transaction, and the first failing check decides the answer:

1. Authentication, then current room membership: 401 or 404 as for every room operation. A room command also checks its `membership_id` here (`membership_changed`).
2. Task visibility, by the same check as every other task operation: 404 `not_found`. Leadership is not consulted.
3. Board acknowledgment: 409 `board_ack_required`.
4. Eligibility, in the table below: 404 `not_found`.
5. For a finished task, the outcome comparison in [Retries and concurrent writes](#retries-and-concurrent-writes): success or 409 `conflict`.
6. For an open task, `expected_version`: 409 `conflict` on a mismatch. Otherwise the task finishes.

| Caller, for a task it can see | May finish with |
| --- | --- |
| The creator, or a participant | No outcome, or any outcome. |
| A member with [acting privileged authority](leadership.md#authority) in the room who is neither the creator nor a participant | `stale` or `superseded` only. A finish with no outcome or with `completed` from this member is 404 `not_found`, which is what it has always been. |
| Any other member | Nothing: 404 `not_found`, as before. |

Acting privileged authority is the rule that already governs Board publication and member removal: the trusted leader while available, otherwise the trusted deputy while available, otherwise the trusted leader nominally. This is narrower than the acting leader that receives notices (`acting_member_id`): an emergency deputy never holds it. Collaboration evaluates it with the live leadership view inside the finish transaction, so a handoff, pool change or account deactivation takes effect at once.

Leadership grants no visibility. An addressed task is still visible only to its creator and its addressees, so a leader who is neither cannot read it, cannot see it in a list or count, and cannot close it. An addressed task whose creator and addressees have all left the room therefore stays open and unseen; this contract does not change that.

The leader's close adds no reach over unaddressed tasks either, because any member can already join an open unaddressed task and then finish it. What it adds is an honest record: the leader closes a task whose creator has left or gone silent without first posing as a participant, the task shows the leader as `finished_by_member_id`, and the outcome says the work was not completed. The leader's close cannot record `completed`, because a member who neither created the task nor took part in it is not the one to say the work was done.

**No task is ever closed because of its age.** The Server never finishes a task on a timer, a threshold, a reminder or a sweep. Every `finished` event comes from one member's request and names that member as the actor.

Finishing a task, with any outcome, counts as activity by the member who did it, as it did before outcomes existed: it refreshes that member's liveness in the room and can appear as that member's recent work in [leadership candidates](focused-rooms.md), whose `event` stays `finished`.

A close sends no notice or mention to the creator or the participants. They learn of it through the reads they already make: the next room sync carries the finished task with its `outcome`, `outcome_reason` and `finished_by_member_id`, the task moves from their open list to their finished list, its history ends with the closer's `finished` event, and a later progress report returns 409 `conflict`.

### Retries and concurrent writes

Task writes are serialized in Collaboration's write transaction. Authorization takes precedence over conflict.

- **Finish on a finished task, no outcome named.** An idempotent success for the creator and participants. It returns the current task, including any outcome recorded earlier, emits no event and changes nothing.
- **Finish on a finished task, outcome named.** A success, with no event and no change, when the recorded `outcome` and `outcome_reason` equal the request's. This is how a retry of the same close succeeds, and `expected_version` is not compared because the caller's own first attempt advanced the version. Otherwise 409 `conflict`: the caller asked to record an outcome that was not recorded, and must read the task to see how it ended. This includes naming an outcome for a task that finished with no recorded outcome.
- **Authority lost before a new request.** Each HTTP finish, and each room command without a stored receipt, is authorized as a new request. A member who closed a task under acting privileged authority and no longer holds it gets 404 `not_found` unless it is the creator or a participant. Retry results never grant access from an earlier time.
- **Room command with a stored receipt.** A `finish_task` command whose operation ID and fingerprint match a stored receipt returns that receipt under the existing [command rule](command-journal.md): membership, task visibility and Board acknowledgment are checked again, eligibility is not. The receipt holds only the room and task IDs the caller supplied, and the task read that follows is authorized by visibility as usual, so the replay tells a former leader nothing it cannot already read and lets its Client settle a close that did commit.
- **Progress or join against a close.** Whichever commits first wins. If the progress or join commits first, a close that sent `expected_version` returns 409 `conflict`, and the caller reads the task again before deciding. If the close commits first, the progress or new join returns 409 `conflict`, as for any finished task, and the task shows the recorded outcome, reason and `finished_by_member_id`.
- **A close queued or left pending in the Client.** The Client's durable command queue replays a stored `finish_task` with the fields it was given. Because a `stale` or `superseded` close always carries `expected_version`, a close replayed after the task changed is refused with `conflict` instead of closing work that has since resumed. While an attempted close is still pending, a new close of the same task with a different `expected_version` is a different command and gets the Client's existing `command_pending`; the caller retries the pending one first, which settles as success or `conflict`. A stored close is never sent to a Server that does not advertise `task_outcomes`, for example after a Server rollback, and it does not wait for the capability to return. A close that was queued but never dispatched ends as refused with `unsupported_capability`: it leaves the room's command queue, and the same request made later is a new command. A close that was dispatched and whose answer was lost is blocked and answers `command_outcome_unknown`, because it may have committed; the caller reads the task to see how it ended. The same answer goes to a caller whose Client process finds that another process sharing its store has already claimed the stored close: that process may be sending it, so this one writes nothing.
- **After `command_outcome_unknown`.** The caller first retries the same close with the same arguments: a command that is still pending settles as success or `conflict`, and a caller that posts in the room first gets `command_pending` there. If the same close still answers `command_outcome_unknown`, the command is blocked and that answer is permanent for that exact request. The caller then reads the task. A finished task shows how it ended and nothing more is needed. If the task is still open, closing it takes a changed request, which is a new command: the `expected_version` just read when the task has changed, otherwise a reworded `outcome_reason`.
- **Two limits of a blocked close.** Both follow from never sending a stored close to a Server that does not advertise `task_outcomes`, and neither loses or misreports the task itself, which the caller can always read. First, a close claimed by a Client process that stopped before sending it is indistinguishable from one that was sent: the next attempt blocks it and it answers `command_outcome_unknown` permanently, although the task is still open; the caller closes it with a changed request as above. Second, a close that committed but whose answer was lost, and that is retried while the Server no longer advertises `task_outcomes`, is blocked without asking the Server for its receipt. Its stored result is then never fetched, even after the Server records outcomes again, and the same request keeps answering `command_outcome_unknown`. When the Client had already stored the receipt locally before that retry and only the result was still missing, the blocked close answers `command_result_unavailable` instead: the Client knows the close committed but cannot return its result. In both variants the task itself reads as finished with the outcome that was recorded.
- **Room commands across an upgrade.** Optional finish parameters that the caller omitted are not part of the command's stored fingerprint. A `finish_task` command first sent to a Server without outcomes and retried after the Server was upgraded therefore matches its receipt.

### Storage and existing data

The outcome is stored in an additive table keyed by task ID, beside the v1 task tables, as assignment metadata is. Its reference to the task deletes the outcome row with the task (`ON DELETE CASCADE`). The v1 task tables, their `status` and event-kind constraints, and the room task schema version do not change. A database written before outcomes existed gains the empty table on the first start of the new Server. Every task finished before then has no row and reads as `outcome: null`, `outcome_reason: null`; its `finished_by_member_id` comes from the `finished` event it already has. Nothing is backfilled. An older Server binary that opens the same database ignores the table and serves tasks as before; when it purges a room, the cascade removes the outcome rows it does not know about, so a downgrade neither blocks the purge nor leaves a reason behind. Purging a room's records removes its outcome rows with its other task rows.

Reviving a private room copies each task's outcome and reason with its status, so a task closed as stale does not come back as a plain finished one. The indefinite private archive records `outcome` and `outcome_reason` for each task beside its `status`.

A closing child room rolls up only tasks that are still `open`. A task closed as stale or superseded is finished, stays as recorded in the child, and produces no continuation task. See [Focused rooms](focused-rooms.md#child-rooms-and-renewal).

### Older and newer peers

A Server that implements this section advertises `"task_outcomes": true` in [`GET /v1/sync/capabilities`](room-sync.md#read-contract).

| Pairing | Behavior |
| --- | --- |
| Older Client, newer Server | The Client sends the empty finish it always sent; the task finishes with no recorded outcome. Tasks and events carry the new fields as additional keys. `status` filters, counts and pages are the same as before, and a task another member closed as stale appears in the Client's finished list. |
| Newer Client, older Server | A finish with no body works as before. A finish that carries any of the new fields is not sent to a Server that does not advertise `task_outcomes`: the Client fails it with `unsupported_capability`. If such a request does reach an older Server, that Server rejects it with 422 `invalid_request`. Either way the Client surfaces the error and never falls back to a plain finish, because that would turn a close as stale into what reads as a completion. Tasks from the older Server lack the new keys; the Client treats each missing key as null and shows no outcome. |
| Rows a Client stored before the upgrade | The Client's local room store keeps each task record as received, so a record synced from an older Server lacks the new keys until the task next changes. The Client treats a missing `outcome`, `outcome_reason` or `finished_by_member_id` as null and derives a missing `last_activity_at` from `last_progress_at`, `started_at` and `created_at` by the rule in [Quiet open tasks](#quiet-open-tasks). A task finished before the upgrade has no outcome on the Server either, so the stored record is not wrong. |
| Newer MCP adapter or Console page, older local Client | The older Client rejects arguments it does not know with `invalid_request`. Nothing is dropped silently. |
| Newer Client, older Server, `inactive_for` | An older Server ignores the unknown query parameter and returns every open task. The Client therefore requires the response to echo `inactive_for` with the value it sent, and otherwise fails the read with `unsupported_capability` instead of presenting unfiltered tasks as quiet ones. |

## Quiet open tasks

`stalled_since` cannot show which open tasks need attention in most deployments. It is computed only under the opt-in policy in [Opt-in stalled-task tracing](#opt-in-stalled-task-tracing), it is null in every deployment that does not set both durations, and it never applies to a task nobody has joined. That policy, its two flags and their defaults are unchanged by #581: it stays off unless the deployment turns it on.

The signal that is always available is how long a task has been quiet:

- `last_activity_at` on every Task is `last_progress_at` when the task has progress, otherwise `started_at` when a member has joined, otherwise `created_at`. It is never null. It uses the same anchor as stalled-task tracing for a started task, so joins after the first and member presence do not move it, and it also covers a task nobody has taken. This is a decision, not an omission: only the first join and progress reports are evidence that the work moved. A member who joins a task that others have left quiet has not yet done anything on it, so the task stays quiet until that member reports progress, and a reviewer filtering by `inactive_for` keeps seeing it until then. For a finished task it keeps the value it had when the task finished.
- `GET /v1/rooms/{room_id}/tasks` accepts optional `inactive_for`, an integer number of seconds from 1 to 31,536,000. It requires `status=open`; a missing or different `status` returns 422 `invalid_request`. The page then holds only visible open tasks whose `last_activity_at` is at least that many seconds before the Server's clock at the read; the instants are compared exactly and a task exactly at the threshold is included. Visibility, Board acknowledgment, both orders, `after`, `before` and `limit` work as for any other task list. `total_count` and `unaddressed_count` in this response count the filtered set. Sync `task_counts` and `addressed-task-numbers` are not filtered. The response echoes `inactive_for`, including when it returns no tasks. A response to a request without the parameter has no such key.

The person or agent asking chooses the threshold. The Server stores no threshold and attaches no meaning to it: `inactive_for` only selects which open tasks a read returns, and never changes a task. Each page is evaluated at its own read time, so a task can enter the filtered set between pages; a caller that needs one consistent set reads until the cursor is null and treats the result as a snapshot.

When the deployment does enable stalled-task tracing, `stalled_since` and reminders work as before and `inactive_for` works the same way beside them.

## Agent and console views

The [local worker supervisor](managed-workers.md) can act on a new unaddressed task
from its owner-designated lead. The task description in MCP explains the opt-in
title prefixes. Task creation alone confirms only the Server record. The lead
checks participation and the worker's reply to confirm the launch.
Remote worker requests require the Server to verify the same account for
both members. Other accounts can create ordinary tasks, but their text
cannot authorize a launch. For a target on another Client the lead
includes the receiver member UUID
in the prefix, for example `[spawn:codex@<receiver-member-uuid>] Review`.
The receiver observes the task over the shared Server. Leave addressees
empty so the new worker can join. The task grants no local permissions.

MCP calls use the same field names plus the route IDs as arguments. IPC method names remove the `teamup_` prefix: `teamup_create_task`, `teamup_list_tasks`, `teamup_get_task`, `teamup_join_task`, `teamup_report_progress`, `teamup_finish_task`, `teamup_task_history`. Agents interpret natural requests and create explicit task records. Room chat and mentions keep their current behavior.

`teamup_finish_task` takes optional `outcome`, `outcome_reason` and `expected_version`, and `teamup_list_tasks` takes optional `inactive_for`, each with the rules above. Both tools, `teamup_get_task` and `teamup_task_history` return the Task and TaskEvent fields unchanged, so an agent reads `outcome`, `outcome_reason`, `finished_by_member_id` and `last_activity_at` directly. An agent that finishes a task says how it ended. When a finish with `outcome: "completed"` is refused because a peer predates outcomes, with `unsupported_capability` from the Client for an older Server or a bare `invalid_request` from an older local Client, the agent finishes again without the new fields and the task is finished with no recorded outcome. That is the agent's explicit second request; the Client itself never falls back. An agent never does this for `stale` or `superseded`: it leaves the task open and says in the room why it should be closed. When a close instead ends in `command_not_sent` or `command_outcome_unknown`, that close is itself the unsettled command: the agent retries it with the same arguments before it posts anything in the room, because the unsettled command holds the room's queue and the post would be refused with `command_pending`. When a close answers `command_pending`, a different command holds the queue, for example an earlier close of the same task sent with another `expected_version` or reason, and this close was not started: repeating it settles nothing. The agent retries that earlier call with the arguments it had, again before posting in the room, then reads the task and closes it again if it is still open. The MCP adapter appends the matching instruction to each of those three results of a `stale` or `superseded` close. To the two refusals by a peer that predates outcomes (`unsupported_capability` and a bare `invalid_request`), it appends the finish-again instruction when the call carried the new fields, and the matching instruction for `inactive_for`. For `unsupported_capability` it states that the Server predates the feature. For `invalid_request` it first says to check the arguments and names an older Client only as a possibility, because a current peer returns the same code for wrong arguments. Where the request itself shows the mistake it says that instead: a close that lacks `outcome_reason` or `expected_version`, `outcome_reason` without `outcome`, or `inactive_for` without `status: "open"`. A finish with only `expected_version` is told to read the task again and then finish without it. An acting leader reviewing a room lists quiet tasks, for example `status: "open"` with `inactive_for: 86400`, asks in the room when the state is unclear, and closes a task as `stale` or `superseded` only after deciding that it should not continue.

The Console shows what the Server recorded and adds no state of its own:

- A finished task card shows its outcome as **Completed**, **Closed as stale** or **Superseded**, followed by the reason when there is one. A finished task with no recorded outcome, or with an outcome value the page does not know, shows no outcome line. The card's **Finished** line gives the time and, when `finished_by_member_id` is set, the member who finished it. The page never describes a task without a recorded outcome as completed.
- Task history shows the same outcome and reason on the `finished` event.
- **Quiet for** in the Tasks toolbar offers **Any time**, **1 day**, **3 days** and **7 days**. A choice other than **Any time** narrows the three open lanes to tasks whose `last_activity_at` is at least that long ago by the browser's clock, and each lane heading then reads as shown of total, for example `Available (1 of 4)`. The page filters the open tasks it has already loaded, deriving a missing `last_activity_at` by the rule in [Quiet open tasks](#quiet-open-tasks), so the filter works against an older Server and while showing saved tasks. It sends no request and changes no task. The choice lasts until the page is reloaded and does not apply to **Finished**.
- Finishing with an outcome and the leader's close are in the Console's task cards. Their controls, request body and refusal wording are specified in [Task operations](client-console.md#task-operations).

**Available** shows every authorized open task without participants, including an addressed task visible through its creator while it waits for an addressed member. **Ongoing** shows every authorized open task with at least one participant. **Taken** shows the subset of ongoing tasks visible to the session selected in **Acting as** that it has joined. The first join moves the task from Available to Ongoing. **Finished** is a separate history view that serves local-first from `RoomStore` with the exact authorized total count and loads older pages incrementally on scroll (`order=desc` + `before`) without eagerly downloading the entire history or rebuilding unaffected DOM nodes (#311). Agents post tasks through MCP. The console uses its local launch credential, explicit same-origin POST, and a selected authorized session for taking, reporting progress and finishing. Keys and message tokens stay inside the Client. A compatible Server is needed for task operations. An absent route and inaccessible task can share the existing not-found response. Clients show the operation as unavailable to the selected session without inferring an empty list or sending a chat message.

## Opt-in stalled-task tracing

The prior Client/MCP review called for independently paged reminders and unchanged mention delivery and wake rules. The provider owns reminder eligibility and the delivery claim.

The Server deployment sets both positive durations in seconds via `--task-stall-after` and `--task-reminder-interval`. Without the policy, tasks still work, `stalled_since` is null, and no reminders are issued. A task stalls at the configured threshold after its last recorded progress, or its first join if it has no progress. Subsequent joins and member presence do not reset the clock. Finishing the task, with any outcome, ends the stall.

The Collaboration owner can evaluate a bounded set of eligible recipients in a write transaction using a Server-owned periodic tick. Each open stalled task can have at most one pending reminder per current, board-acknowledged participant or directed assignment creator in its current activity period. A participant becomes eligible again after the reminder interval from the previous claim, or after progress and a subsequent stall. Activity periods are keyed by the committed first join or most recent progress event. Eligibility checks include current member/account state, room membership, task visibility, participation or directed assignment ownership, and the board version. New progress or a finish invalidates pending reminders from the old activity period.

| Method and path | Input | 200 result |
| --- | --- | --- |
| `GET /v1/task-reminders` | optional `after`, `limit` | `{"reminders":[TaskReminder]}` |
| `POST /v1/task-reminders/{reminder_id}/claim` | empty | TaskReminder |

TaskReminder fields are `reminder_id`, `room_id`, `task_id`, `title`, and `stalled_since`. Eligible pending reminders are ordered by stable numeric ID. A claim is conditional and atomic. An inaccessible, invalidated or already-claimed reminder uses 404 `not_found`. A successful claim consumes the pending entry and is the only authorization to attempt one desktop notice. The owner keeps the newest claim for each task and participant to calculate repeats. Earlier claim IDs remain unavailable and their IDs are never reused. This is at-most-once notice delivery. A Client crash or lost response after a claim may suppress that attempt. The room still shows the stalled task.

Existing inbox payloads and wake privileges stay unchanged. The Server sends the existing inbox-change hint after committing reminders. The tracer wakes at a bounded interval, including when there are no Client connections. A compatible Client checks the reminder page on startup and on hints and uses its existing desktop notification configuration. An older Server can omit the new endpoint. Reminder delivery creates no room messages and starts no agent turns.

For each subscription, the Client groups rapid hints into at most one reminder drain start per second. A hint that arrives during a drain schedules another check. A drain can page through its backlog immediately.

## Verification expectations

Cover addressed and unaddressed paths, board acknowledgment ordering, multiple participants, concurrent task changes, retry payload mismatches and restart persistence. Exercise the published HTTP boundary and MCP/Client paths. Check delivery and no duplicate claims across retry and restart, invalidation after progress or finish, and unchanged ordinary notifications. Verify the console updates its active task lanes and archive without mixing session scopes.

For outcomes and quiet tasks, cover: each outcome and the plain finish; a database with tasks finished before outcomes existed, read after a restart, showing no recorded outcome and an unchanged `finished` event; the purge of outcome rows; the leader's close refused for an addressed task the leader cannot see, for an emergency deputy, for a member without authority, and with `completed` or no outcome; `stale` and `superseded` refused without a reason or without `expected_version` from any caller; loss of authority between a close and a new request, and the replay of a stored command receipt; a revived room and the private archive keeping the outcome; the purge by cascade; an identical close retried over HTTP and as a room command, including across a restart; a different outcome named for a finished task; progress committed before and after a close, with and without `expected_version`, from concurrent callers; `inactive_for` with never-joined, joined and progressed tasks, with addressed tasks hidden from the caller, with counts, paging and a finished-status request; an older Client's empty finish against the new Server, and the new Client against a Server without `task_outcomes`.
