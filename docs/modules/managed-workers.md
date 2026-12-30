# Worker launch on a local or remote Client

This is the opt-in Client implementation for [#333](https://github.com/Jianyu010/TeamUp/issues/333).
The owner runs a Client with a private policy. A designated member can then
request one worker by creating an ordinary open task in the selected room.
Optional MCP tools add interactive approval and discovery. Existing
tool arguments and profile schema stay unchanged. The
[broader proposal](../architecture/managed-worker-sessions-proposal.md)
covers desktop hosts and Server-side lifecycle management.

## Execution boundary

The Client that runs the worker requires a POSIX host such as macOS or
Linux. Native Windows cannot host a managed worker. Both
`workers authorize` and loading a policy with `serve --worker-policy`
fail before the Client can launch a tool. This restriction applies to
the execution host, including the receiver in a cross-device launch.

Local launch stays bound to one owner-selected session. All cross-Client
modes require the requesting member and receiver to belong to **one signed-in
TeamUp account**. The Client uses a fresh `binding_status` result. Its
`account_members` come from the Server's authenticated `GET /v1/account/members`
query, which selects active members by the login's internal owner ID.
The Client requires a ready response and checks the member IDs against
that account. It never infers ownership from a display name, room role,
workspace, task, prior grant or local cache.

The receiver checks ownership at authorization, before presenting or
accepting a choice, before starting a native turn, during remote work
and on restore and follow-up. A different account or missing proof blocks
the operation even for a previously issued grant. A Board acknowledgement
still succeeds if optional sharing is unavailable. Older Servers without
the account listing cannot support remote launches. Ordinary room tasks
and mentions remain available across accounts.

Workers read and acknowledge the current Board through Client IPC. The
supervisor sends only the task title, description and optional verified
follow-up to the native conversation. Board rules and protocol never
become prompt fields. Answers remain visible to the room. A host with
access to the owner's files must be trusted. No form proves a human click.

## Share at join or later

The owner can prepare `workers authorize --on-join --receiver INSTALL SESSION`
before an existing registered chat joins a particular room. This policy
sets local ceilings and grants nothing to any peer. On the first successful
`teamup_ack_board` after joining, a trusted native MCP session can display
a form for the authenticated room leader. It lists only configured tools.
Skip leaves all tools private. An explicit `teamup_share_workers` opens
the same form later for sharing, replacing the set or withdrawing it.
The leader can send a directed invitation to open that form. A message,
invitation or successful join never supplies the choice. Missing form
support, cancellation and a failed prompt leave the existing choice alone.
Board acknowledgement succeeds independently of the optional form.
The first publication of a selection must succeed before the Client
enables it. An unsuccessful replacement leaves no new authority and
disables the superseded selection locally. Retry through the explicit
form. A skipped choice suppresses automatic prompts for the same room
memberships and leadership epoch. An explicit stop also cuts off future
follow-ups, even after all launch attempts have been used.

Each local decision binds the exact receiver session and binding epoch,
room, receiver and leader membership IDs, leader ID, leadership epoch,
allowed tools and policy limits. A role handoff or new membership needs
fresh consent. The current leader alone gets a private DM on publication
and can discover active [worker offers](client-server-v1.md#worker-offers-to-the-current-room-leader).
The DM is informational. The Client renews short leases while enabled and
withdraws on revocation when connected. A stopped or disconnected Client
ages out within one minute. SQLite on the target owns the selection and
shared launch budget across restarts and changes of selection.

The leader chooses a tool from the live offer and creates a new task
addressed by the prefix `[auto:KIND@OFFER_UUID] `. The local Client checks
the exact offer and current leader before reservation and rechecks while
running. No per-task consent dialog or mention of the receiver is needed.
Each change of selection invalidates previous IDs. No other launch mode
recognizes this prefix. A stale, exhausted or unavailable offer must never
cause an implicit switch to another tool, member or approval mode.

## Dispatch between Clients

The lead and execution host may use different Clients on the same Server
under one account. This also covers two independent profiles on one
machine. The lead creates an ordinary unaddressed task
such as `[spawn:dsh@<receiver-member-uuid>] Review the parser`. A receiver
is a room member on the **target** Client. Look up its exact member ID
in the Server roster. Local titles without a target retain their meaning
only for a local grant. Targeted titles never fall back to a local launch.
The native CLI, its workspace, credentials and session history stay on
the target machine. Each Client communicates with the shared Server.

The target owner can provision a dedicated static receiver on a stopped
profile with `workers init-receiver`. With that profile running,
`workers receive` registers the receiver, joins through ordinary admission
and reads and acknowledges the Board. It reports the receiver ID even
when it needs an invitation. This preparation confers no launch permission.

The target owner chooses exactly one mode with `workers authorize`.
Leader sharing uses `--on-join` as described above. Individual requests
use `--ask` as described below.
Local mode uses `--lead INSTALL SESSION`. Preauthorized remote mode uses
`--remote-lead MEMBER_ID` and the dedicated receiver, or an explicitly
selected existing local `--receiver INSTALL SESSION`. The private grant pins
the receiver's binding and epoch, the Server member IDs and the current
room membership IDs of both parties. A lead's remote authorization follows
its TeamUp member within that membership, including a new session bound
to the same member. The roster does not expose a peer's private session.
Leaving and rejoining invalidates the grant. The host must grant execution
separately even when both members have the same owner.

The target rechecks its local binding and both memberships through Client
IPC before dispatch, admission and replies. It accepts only the pinned
creator and exact destination in that room. It never receives the lead's
binding credentials. A private room requires the receiver's own invitation
authority and explicit `--invite` consent for automated worker invitations.
The worker mentions the requesting lead. Only this lead can resume the
worker through a permitted mention. Expiry, quotas, local revocation,
deduplication and handling of interrupted turns apply in both modes.
An unavailable roster or missing membership generation prevents dispatch.
The supervisor stops its own running CLI when it observes local revocation.
While a remote turn runs it also rechecks the active room, the receiver
binding and both memberships. A failed check interrupts the turn and
does not cause a retry. It cannot undo work already performed.
Remote grants allow eight follow-up attempts per worker by default.
The target owner can set `--max-followups` from 0 through 1000.
Zero allows only the initial task. The journal counts distinct accepted
events, including interrupted attempts, across Client restarts.
Local grants keep their existing behavior unless the owner sets this limit.
The Server continues to own membership, identity, tasks and invitations.
The target owner retains exclusive control over local execution.
Every remote mode requires the authenticated account listing and room
membership generations. Leader sharing additionally needs the worker
offer routes. All modes use the existing Client connection.

## Interactive requests on a trusted receiver

An alternative to naming the lead in advance is `workers authorize --ask
--receiver INSTALL SESSION`. The owner selects a trusted interactive
Codex, Claude Code or DSH session already in the room. The local policy
stores its binding, epoch and room membership, approved executables,
workspace, expiry, quota, follow-up ceiling and invitation setting.
No peer can start a tool yet. This mode requires an updated Client and
MCP adapter on the target. Other policies retain their existing behavior.

The lead calls `teamup_request_worker`. A new unaddressed task with
the prefix `[ask:KIND@RECEIVER_UUID] ` and a separate directed mention
use existing Server operations. Only an exact target in this mode
recognizes that prefix. A preauthorized launch uses `[spawn:...]`.
The receiver processes the mention during an authorized wake or a later
interactive turn. Its agent can call `teamup_review_worker_request` to
display a native MCP form. No background UI or extra network port is
required. Neither task text nor the agent supplies a decision.

The Client checks the task creator, room, membership of both parties,
receiver binding, version, open status and destination before prompting
and again before reserving a launch. The dialog identifies the Server
account, member, room, task, tool, local workspace, invitation authority,
expiry and budgets. The owner can decline, allow just the initial turn,
or allow that same requester and tool for the remaining policy lifetime.
The latter includes follow-ups and future requests within the original
limits. The journal records the choice with the reserved task. A restart
preserves approved scope. Other requesters, tools and new memberships
need separate approval. Departure invalidates prior authority.

An unreviewed request expires after five minutes or Client shutdown.
The Client allows a single prompt attempt per request, lasting at most
two minutes. Rejection, cancellation, disconnect, malformed responses,
stale prompts, exhausted quotas and missing form support confer no
authority. An unreserved request must be submitted as a new task after
rejection or timeout. The Client rechecks authority during execution.
The host and its hooks are part of the local trust boundary. Only enable
this mode for a session that presents forms to the user. A harness can
answer a form programmatically and MCP provides no proof of a human click.

## Owner and caller

`teamup-client workers discover` reports executable paths on the local PATH.
It never starts a program. `teamup-client workers authorize` resolves only
the selected tools, checks the specified lead through the running Client,
checks access to the selected room, and writes a new private policy. It
requires a provisioned installation and refuses to overwrite a policy.
The owner controls the PATH and the home directories. See the guides for
[local](../tutorials/local-workers.md) and
[cross-Client](../tutorials/remote-workers.md) authorization.

`teamup-client serve --config PROFILE --worker-policy POLICY` enables the
supervisor for this Client process. Without the option it stays off. Use a
dedicated dynamic installation with automatic approval disabled. Keep its
secret in the Client. Never distribute it to a harness. The owner selects
one local controller (lead or receiver) by its installation, session, harness, member
and binding epoch, one room, workspace, expiry and launch budget. Only the
owner supplies executable paths and dedicated home directories. The policy
is local and private. Removing or changing it stops new work under it.
Restart the Client to activate a new policy.

The MCP task description tells a lead how to request a launch after the owner
opts in. The lead uses the existing `teamup_create_task` with a stable
`client_task_id`, a local or targeted title prefix and the goal in the
description. Local prefixes are `[spawn:dsh] `, `[spawn:codex] ` and
`[spawn:claude-code] `. Use one harness
per task. Leave the participant and addressee lists empty. The supervisor
starts at the end of the room's task history and announces readiness. It
ignores older tasks, messages, Board instructions and other members' tasks.
The Server's task creator, current binding and grant determine eligibility.
A task cannot supply launch flags, an executable, native ID, workspace, grant
or permission. The supervisor never changes the owner's installation defaults.

## Ownership and failure semantics

- Collaboration continues to authorize ordinary registration, invitations,
  admission, Board reads, acknowledgments, task participation and messages.
  The supervisor uses the same Client operations as the CLI. Client bindings
  own approval and wake permission. The dedicated installation uses a local
  delivery lease while enabled. Other installations retain their own drivers.
- The local journal reserves a task before running a command. Retries of
  the same task consume one slot. The budget counts attempts, including
  failed or uncertain creation. Preserve the journal across restarts.
  Never replay an ambiguous creation or interrupted model turn.
- Each adapter starts an independent native conversation with a fixed
  identity probe, then verifies its returned identity on every resume.
  The model receives the task after admission and Board acknowledgement.
  Board text stays out of the prompt. Only a matching pending session may
  be approved. A private room still requires normal
  admission. Automatic named invitations require explicit owner opt-in and
  the local controller's existing invitation authority.
- The bridge reads and acknowledges the current Board and joins the task
  under the child identity. It sends the worker's result to the lead in the
  room. Later permitted mentions from this lead resume the same conversation
  and use the standard event-specific reply key. Queue acceptance alone is
  distinct from a committed reply. A restart may resume a queued event only
  if dispatch to the model never started. A task remains open for the lead to review.
- The supervisor rechecks the policy and bindings before acting. A lost
  binding, a closed task, an expired grant or an unexpected native ID stops
  further handoff. The operator can inspect redacted transitions on stderr.
  Stopping the supervisor does not retire members or terminate shared hosts.
- Each POSIX turn owns a process group. A keeper process started with the
  turn is the parent of the CLI. It stops that group and reaps the CLI on
  exit, cancellation, error or timeout, and when the Client ends in any way.
  A child that leaves the group, for example by starting a new session, can
  keep running. It cannot keep the turn or Client shutdown waiting for stdout
  EOF. A successful CLI exit allows up to 500 ms to collect pending output.
  The adapter accepts only a complete, valid native result.

### When the Client ends

A Client that is killed must not leave a native process behind. In
[#970](https://github.com/Jianyu010/TeamUp/issues/970) a killed Client left its
worker CLI running with the owner's rights, and nothing could reach it.

**The group ends with the Client.** When a Client process ends in any way,
also when it is killed with `SIGKILL`, the process group of every turn it
started ends within 2 seconds. Nothing has to be started again for that.

- The keeper is the parent of the CLI and holds one end of a pipe whose other
  end belongs to the Client. The system closes the Client's end when the Client
  ends, whatever the reason. The keeper then stops the CLI's process group.
- Only the Client holds its end of the pipe. No CLI, no other keeper and no
  other child inherits it, so the pipe closes when the Client ends even while
  several turns run. The keeper is a fresh program, not a copy of the running
  Client.
- The keeper runs in a session and process group of its own, outside the
  Client's, so that a signal sent to the Client's whole group does not kill it.
- The keeper also stops the group when the CLI itself ends, as the adapter
  does today. It never reaps the CLI before the group has ended.
- The keeper holds neither the CLI's stdin nor its stdout, and it ends with
  the CLI's own status, so no turn waits for it.
- A keeper that ends while its Client is alive ends the turn as failed. The
  Client then stops the CLI's group itself, with the proof of the second check,
  or finds that only the gate is running, which ends by itself (see the start
  of a turn).

**The start of a turn.** The CLI never runs before its identity is recorded, so
there is no moment in which a CLI runs without a record, and nothing is ever
stopped without proof.

- The keeper starts a small gate program in the new process group. The gate
  waits and has run nothing of the CLI yet.
- The keeper reports the gate's process number, the number of its process group
  and its start time to the Client.
- The Client writes them to the journal with the reserved task. Only after that
  write is complete does it say "go". The keeper only passes the Client's "go"
  on; it never gives one itself.
- The gate then becomes the CLI in the same process, so the number, the group
  and the start time stay the same.
- If "go" does not come, because the keeper or the Client ended or the journal
  write failed, the gate ends by itself within 2 seconds and the CLI never runs.
  It notices this by a pipe of its own, so nobody has to stop it.
- The CLI inherits neither that pipe nor any other pipe of the keeper.

**It stops only its own group.** A process number alone is not proof, because
the system gives numbers out again.

- The keeper is the parent of the CLI. While it has not reaped that child, the
  system cannot give the child's number, and so not the number of its process
  group, to another process. Stopping the group by that number is therefore
  always the group of this turn.
- A keeper that has no child of its own stops nothing.
- On macOS a group whose only member is the ended, unreaped CLI answers "not
  permitted" to a signal. That is not a failure: the group is already empty.

**The second check, when a Client starts again.** Before it accepts a new
launch, a Client looks for a turn that an earlier run of the same installation
left behind and stops it. This is a second safety net; the first one is the
keeper.

- The journal records, with the reserved task, the gate's process number, the
  number of its process group and its start time. They are the CLI's own,
  because the gate becomes the CLI in the same process.
- The check covers every entry of the profile's journal, also one from another
  install, from an earlier policy and from a launch that never became active. A
  Client starts on a profile only when no other Client of that profile is
  running: the daemon holds an exclusive lock on the file `<socket>.lock`, taken
  by `lock_endpoint` in `client/shared/src/teamup_client/_local.py`, for its
  whole life, and the system releases that lock when the process ends, also
  when it is killed. The check runs only while this Client holds that lock, so
  a new Client never looks at a worker that another Client still supervises.
- The Client stops such a group only if it can still prove that the group is
  its own: the recorded process number must still lead the recorded group, and
  its start time must equal the recorded start time. The start time is the
  absolute time the system reports for the process, or its time since boot
  together with the boot itself, as exact as the system gives it, so that it
  cannot repeat after a reboot. Otherwise the Client stops nothing and leaves a
  redacted line on stderr.
- A turn that was interrupted is never run again, and it still counts against
  the launch budget.

**What the lead sees.** A turn that was interrupted by the end of its Client
sends no reply. The next Client of the same installation that finds the
interrupted turn in its journal tells the lead in the room, as the worker's
member: `TeamUp · the worker for task #N was interrupted when its Client
stopped. This answer will not come.` The task stays open for the lead. The
message names the task and nothing else: no path, no process number, no error
text.

- *First turn, and the worker has its member:* the message goes out under the
  key the result would have had, `worker-<task>`, and mentions the lead, like a
  result.
- *A later turn that was answering a mention:* the message goes out as the
  answer to that mention, under `wake-<event>`. The worker can still answer
  later mentions, so this says only that this answer will not come.
- *No member yet,* for example during the identity probe: nobody can speak for
  the worker. Only a redacted line on stderr shows it.

**Delivery limit before [finished-answer recovery](#a-finished-answer-is-delivered-an-unfinished-one-is-reported-1003).** If the Client stops while sending an answer, the Server
may already have it, or the local queue may still hold the request without
a receipt. A `conflict` on the same key does not distinguish those cases.
The supervisor writes `interrupted_conflict` to stderr, sends nothing else
and settles the interruption locally. The lead may receive neither the answer
nor the notice. An unresolved request can block later messages from that
worker in the same room even across reconnects. A new task with a different
worker member has its own queue.

**Running mark without a process.** At startup handle each task separately.
With #1003, check the matching turn record and the queue, regardless of
Client version. “No answer saved” requires both a matching no-answer record
and a successful queue lookup finding no answer operation for that turn.
If the queue saved the answer before the journal recorded it, recover that
answer. If the lookup fails, the task waits. Send nothing until it succeeds.

| Evidence for this turn | Action |
| --- | --- |
| No answer saved | Apply the usual interruption checks. With a worker member, send one notice under `worker-<task>` for the first turn or `wake-<event>` for a later mention. Never rerun the turn or refund the charge. |
| Answer saved | Recover the saved answer. Never send an interruption notice. |
| Missing, unreadable or mismatched record, including a mark written after downgrade | Retire the mark without a notice or owner status entry. Write one neutral `running_without_process` line to stderr for that task. |

A first turn for which an older Client left only a reserved launch also
counts as a missing record. Keep the charge and never launch again. The
lead hears nothing because there is no record of what happened.

An unexpected error while processing a notice leaves a redacted line on
stderr. The supervisor settles that task and continues with the others.
If it cannot record settlement, that task stays blocked until the next
Client start. Other tasks still proceed.

If the send cannot reach the Server or its outcome
is unknown, the Client keeps the notice pending, rechecks authority and
retries the same message under the same key. Later answers for that task
wait for settlement. Retrying the notice never restarts the worker.
With [step 1 of the room command contract](room-sync.md#durable-room-command-outcomes-1001),
a failed prerequisite read before any possible send returns `unavailable`
with state `temporary`. The queue keeps the notice and its place. The
supervisor retries after rechecking authority, even after five such failures,
without waiting for reconnect. An outage never counts toward the old
five-block limit. Only a final block returns `command_blocked`. The
supervisor stops retrying that notice, records a redacted reason and
settles the task. The released slot allows later answers to proceed.

The message goes out only if the usual checks still allow it: the
policy, the member and the open task. If they do not, the Client sends nothing
and leaves a redacted line on stderr.

**What isn't covered.**

- A child that leaves the process group on purpose, for example by starting a
  new session, stays outside this rule, as above.
- A Client that is killed after the journal entry and before the CLI starts
  leaves at most the gate program, which ends by itself within 2 seconds. The
  next Client finds the entry and tells the lead.
- A Client and its keeper that are killed at the same moment after "go" leave
  the group running until a Client starts again, which then has a record to
  check. The 2 seconds do not hold there.
- If the CLI itself has also ended by then, its remaining children can no longer
  be proved to belong to the turn, and they are left running. A redacted line on
  stderr says so.
- The lead learns nothing until a Client of the installation starts again.
- Windows has no worker supervisor.

**Older journals and Clients, and going back.**

| Journal written by | Client running | What happens |
| --- | --- | --- |
| an older Client | an older Client | as today: no keeper and no second check |
| an older Client | a new Client | nothing to stop, because no record exists; the keeper and the interruption message work |
| a new Client | an older Client | the older Client ignores the new record and stops no process |
| a new Client | a new Client | the full rule |

An older Server is unaffected: the rule is local to the Client. Going back is
a Client downgrade. Nothing is stored outside the journal, no setting switches
the rule off, and no existing behavior changes.

**Names for the code and the tests.** The journal's `launches` table gains three
nullable columns, `pid`, `pgid` and `started`, written with the reserved task
before "go". The keeper is a new module, `teamup_harnesses.keeper`, started by
`teamup_harnesses.workers.run_turn` as `python -m teamup_harnesses.keeper`; the
gate is the same module started with `--gate`. An older Client ignores the added
columns, as the table above says.

The nullable `launches.reply_event` links a mention to the recorded process
number and start time. An interruption under an older Client may go
unreported.

| Journal on return | Recovery |
| --- | --- |
| Process and link match | Report the linked answer. Retire other running marks with a redacted diagnostic. A Client from before #970 can leave such marks without recording a new process. |
| Another process replaced the linked one | Disregard the stale answer. Report the sole remaining running answer, if any. Never guess among multiple answers. |
| Process without a link | Use a single running reply, or the initial turn of a starting worker with no running replies. Retire ambiguous marks with a redacted diagnostic. |
| No process | Retire stale running marks per task as described under Delivery limit. |

The Client skips malformed records individually and logs a redacted
diagnostic. A failed signal is never reported as a successful stop.

### Simple use cases

Each line says what must be seen. The tests come from these.

| Situation | What must be seen |
| --- | --- |
| A turn ends normally, with an error, by cancellation or by timeout | as today: the group is stopped, the CLI is reaped, and the turn does not wait for a writer that left the group |
| The Client is killed with `SIGKILL` while a turn runs | the whole process group of the CLI ends within 2 seconds, without starting the Client again |
| The same, and the CLI has already ended while a child stays in its group | that child ends within 2 seconds as well |
| The Client starts again after such a kill | no process of the old turn is left; the interrupted turn is not run again; the lead finds the interruption message in the room; the launch still counts against the budget |
| A new Client finds a journal entry whose process number now belongs to another process | nothing is stopped; a redacted line is on stderr |
| Several turns run at once and the Client is killed | every group ends within 2 seconds; no other turn's pipe keeps a keeper waiting |
| A signal goes to the Client's whole process group | the keeper survives; the CLI's group ends within 2 seconds |
| The gate becomes the CLI | the process number, the process group and the start time are the same before and after; the CLI holds only its stdin, stdout and stderr |
| The keeper is killed before the record | the gate ends by itself within 2 seconds; the CLI never runs; nothing else is stopped; the turn is not run again by itself |
| The Client is killed before the record | the gate ends by itself within 2 seconds; the CLI never runs; nothing else is stopped; the turn is not run again by itself |
| The journal write fails | no "go" is given; the gate ends by itself within 2 seconds; the CLI never runs; nothing else is stopped; a redacted line is on stderr |
| The keeper is killed after the record | the turn ends as failed; the Client stops the CLI's group with the recorded proof, or the gate ends by itself if "go" had not been given |
| A journal entry from an earlier policy, or from a launch that never became active | the same proof is required; nothing is stopped without it |
| First turn interrupted, and the worker has its member | the lead finds a message under `worker-<task>` that mentions the lead |
| A later turn interrupted while it answered a mention | the lead finds the answer's place taken under `wake-<event>`; later mentions can still be answered |
| A turn interrupted before the worker has a member | nothing is sent; a redacted line is on stderr |
| The Client was killed after the answer was sent | nothing more is sent, and that is not an error |
| The Server cannot be reached when the message should go out | the Client tries again later |
| A new journal read by an older Client | the older Client ignores the new record; nothing is stopped |
| A child that left the group on purpose | it keeps running, as today |
| An older journal | nothing is stopped; everything else works as before |
| The same situations on Linux | the same answers and the same 2 seconds |

Use a trusted, dedicated workspace and OS account. Native tools run with the
local user's rights and their own permission settings. A separate HOME is
configuration isolation, not an OS sandbox. Model replies are shared with
the entire selected room. Never enable this for a room or workspace whose
contents the owner would not authorize the harness to process.

## A finished answer is delivered, an unfinished one is reported (#1003)

[Issue #1003](https://github.com/Jianyu010/TeamUp/issues/1003) changes recovery
after a worker has produced its answer. Both the contract and implementation of
[durable room commands](room-sync.md#durable-room-command-outcomes-1001)
must land first. Step 1 supplies outcomes, reasons and lookup of finished work.
Step 2 supplies [local message controls](room-sync.md#local-message-controls-step-2).
A reconnect alone cannot resolve an unknown answer. Later commands can
still receive `command_pending` across reconnects. Board recovery frees the
slot so the worker can acknowledge the Board while delivery remains unknown.

### When to send an answer

A turn is never run again. The charge, process checks, keeper and gate in
[When the Client ends](#when-the-client-ends) still apply. Before starting
anything, write the turn mark and its matching “no answer yet” record in
one transaction for both first turns and follow-ups. Before the first
send, the supervisor must be able to match the journal's turn and task to the
queue's saved operation, including after a crash. Use `worker-<task>` for
the first answer and `wake-<event>` for a mention. Once a finished answer
is saved, never issue an interruption notice for that turn.

Before **each** send, including a live retry, reconnect dispatch, restart or
Board repair, check permission against the recorded revision and verify that
the turn is still current. Use the original worker member, Server generation,
membership ID, message key and intent. A failed read proves neither withdrawal
nor delivery. Wait for revalidation. A known withdrawal takes effect even
offline. No worker CLI is needed for recovery.

| Turn found on disk | Live retry | Reconnect | Restart | Owner and queue |
| --- | --- | --- | --- | --- |
| Preparing, charged but no process or answer | No answer to retry | No dispatch | Apply the running-mark table without stopping a process | Interrupted, no answer reservation |
| Running, recorded process identity but no answer | No answer to retry | No dispatch | Stop remnants only with proof, then apply the interruption rules | Interrupted, no answer reservation |
| Saved, proven unsent | Submit after both checks | Allow eligible dispatch only after both checks | Resume the saved request after both checks | Used place in `starting`, slot held |
| Attempted, delivery unknown | Supervisor requests exact recovery | Only the supervisor can request recovery after reconnect | Same as live recovery | Used place in `starting`, slot held except during Board recovery |
| Reviewable refusal | Repair as below | No blind replay | Resume with the persisted retry count | Draft retained, slot free |
| Confirmed, settlement incomplete | No send | No send | Settle locally even after receipt cleanup | Used place in `active`, then `settled`, slot already free |
| Settled, withdrawn, stopped or definitively refused | No answer retry | No answer retry | Finish any local cleanup | Reason or confirmation retained, answer slot free |

**What the lead sees.** A delivered answer appears once. Only an unfinished
turn qualifies for the interruption notice above. Without a worker member,
the lead sees nothing and the Client records `interrupted_without_member`.
If a later turn's notice key is already taken, the lead gets nothing new
and the Client records `interrupted_conflict`. A saved answer with a local
key mismatch sends nothing. Leave the original operation untouched and
record one redacted conflict line and one owner status entry. A local
collision is no proof that the lead received the answer.

### Who owns the saved answer

The queue holds the only recovery copy in `<socket>.rooms.sqlite3`. The
worker journal retains the turn identifier, charge, operation reference,
checks, retry count and eventual confirmation or reason without the text.
Keep confirmation with the turn until settlement. If the Client stops before
that record is written, consult the queue's durable disposition before
deciding anything about delivery. The queue already clears the request at
receipt for every command. Its [message text rule](room-sync.md#durable-room-command-outcomes-1001)
also governs drafts and terminal refusals. A supervisor never edits the store.

**Privacy limit.** No Client recovery surface, including logs, stderr or
owner status, contains the answer or harness session identifier. The room
message itself contains the delivered text. The store is private to the local
account, but [#1008](https://github.com/Jianyu010/TeamUp/issues/1008) applies.
A worker or any other process with the owner's rights can read the store.
Profile copies, harness transcripts and worker files are outside this cleanup.

### Board review and refusal

The supervisor may make at most three Board repair attempts per answer,
persisted across restarts. Recheck permission and the current turn before
each write. Read and acknowledge the current Board as at registration.
For a reviewable refusal, including a stale Board before a first send,
resubmit the same answer under its original key. On the first send with
no earlier uncertainty, a Server `409 conflict` with exactly
`error.reason = "stale_board_version"` keeps the draft and frees the slot.
Count the review and same-key resubmission as one Board repair, as in
rows 29 and 30. Use a new operation ID and the current Board version.

If a send may have succeeded, follow [Board recovery](room-sync.md#recovering-after-a-board-change).
The slot is free for acknowledgement. The supervisor must request exact
recovery first, within the same repair budget. A receipt ends recovery.
Only a verified exact repeat returning `409 conflict` with
`error.reason = "stale_board_version"` under the queue’s proof conditions
allows a fresh submission of the same answer under the same key.
Any other conflict during Board recovery leaves delivery unknown. Keep
the request and key with the slot free. Send no replacement or failure notice. A further Board
change requires another review. Never start an independent retry loop.

After three unsuccessful repairs with a definitive Board refusal, discard
the reviewable draft with `withdraw_message` and send one authorized
failure notice as below. If the Board refuses the notice too, record that
only in owner status. Do not start another repair cycle for the notice.
If delivery is still uncertain when the budget runs out, stop trying
without claiming failure or sending a notice.

Use [Refused for good](room-sync.md#refused-for-good) on both the first send
and repeats. A plain Server conflict on the first send without
`stale_board_version` is final. The queue erases the text in the refusal
transaction. Only a definitive refusal warrants a failure notice.
Tell the lead once that an answer existed and could not be delivered, under
a separate stable key, with current authorization. If the notice cannot be
sent, record that in owner status. If a previous send might have succeeded,
report “delivery could not be confirmed” to the owner and send no failure
notice. A late matching receipt updates the owner’s status to confirmed.

### When recovery ends without a room message

Every Client checks saved worker answers before allowing reconnect dispatch,
including a Client started without `--worker-policy`. This cleanup does not
depend on #993. Without the option there is no current permission. Even
forgetting it ends recovery. The owner sees that the option was missing.

For an unsent answer or retained reviewable draft, request `withdraw_message`.
For an unknown answer, explicitly request `stop_trying` and preserve delivery
uncertainty. A worker withdrawal describes the decision to end recovery,
never proof of non-delivery. If a claim wins, reread the disposition before
acting. Honor confirmation even if authority has since ended. A failed
cleanup remains pending for another attempt. Never send while cleanup is due.

For each withdrawal or room invalidation, write one redacted stderr line
naming the task and reason and one entry in owner status with the known
delivery state. Use [the queue's reported reason](room-sync.md#one-reason-for-each-invalidation)
for room decisions, including those made by another caller.

| What ended recovery | What the owner sees | What the lead sees |
| --- | --- | --- |
| Permission revoked, expired or missing | Withdrawn and why, including missing policy | No signal. The worker no longer has permission to speak. |
| Newer task attempt | Earlier answer superseded | No message from the old turn. The new attempt can answer. |
| Task closed | Task closed | No further answer requested |
| Requester left | Requester departed | No notice to the departed requester |
| Server generation changed | “Dropped, the Server was restored” and any earlier uncertainty | No replay into the restored room, which might duplicate the answer |
| Membership gone or replaced | Captured membership changed | No message under a new membership |
| Access lost, including room closure | Access lost and the known cause | No new room message |
| Worker left the room | Departure invalidated the answer | No message after leaving |
| Required capability disappeared | Recovery ended for lack of capability | No fallback send |

**Limit for the lead.** Revoking permission after the answer was saved does
not close the task or remove the worker member. No withdrawal message goes
out, even under another key. The lead cannot distinguish this from a turn
still running. Only the owner sees the withdrawal in status.

**Seven days from the end of the turn.** A restart alone never discards
an answer. A Server restore detected on restart is different, because the
restored Server may have lost the key. Two offline restarts do not reset the
deadline. At expiry the supervisor ends recovery locally before any further
send, including on the first start after the deadline. Use the controls above
even offline. Keep the fact of the answer and its disposition. Expiry proves
no failure and sends no notice. A previously confirmed answer stays confirmed.

### Recovery endings in owner status

`teamup-client workers status` returns one `endings` entry per turn whose
answer or interruption notice ends recovery without normal confirmation.
Pending cleanup creates no entry until it finishes. Record the answer's
ending as soon as its recovery ends, even if its failure notice is still
due. The worker journal preserves entries across restarts. Show the newest
100 in descending order of `ended_at`. `endings_total` counts all entries,
including those outside the displayed list.

```json
{
  "endings": [{
    "room_id": "…", "task_id": "…", "task_number": 12,
    "turn": "…", "event": null, "kind": "answer",
    "delivery": "unknown", "reason": "server_restored",
    "notice": null, "ended_at": "2026-12-30T20:00:00Z"
  }],
  "endings_total": 1
}
```

- Use `room_id` and `task_id` because task numbers repeat across rooms.
  `turn` is the journal’s turn identifier or `null` when no turn exists.
  `event` is the mention number or `null` for the first turn.
- `kind` is either `answer` or `interruption_notice`. A saved answer rules
  out an interruption notice for that turn. A failure notice belongs to
  the answer and never creates another entry, count or stderr line.
- `delivery` is `never_sent`, `refused`, `unknown` or `confirmed`.
  A late receipt for the answer or interruption notice changes only
  its `delivery` to `confirmed`. Keep `notice` unchanged.
- Keep the first `reason`. Use the queue’s reason or the Server code for
  another refusal. Worker reasons are `permission_missing` (started without
  the option), `permission_ended`, `superseded`, `task_closed`,
  `requester_left`, `expired`, `board_refused` and `no_member`.
- `notice` is `null` unless a failure notice is due. In that case it
  starts at `not_sent` and stays there for a provably unsent, refused
  or unauthorized notice. Use `unknown` while delivery is uncertain,
  including after retries end. A matching receipt, even a late one,
  changes only `notice` to `sent`. The answer’s `delivery`, `reason`,
  `ended_at` and the total stay unchanged.

Only the owner interface exposes this list, even without `--worker-policy`.
Never expose it in a room, to a session tool or to the Server. Exclude
answer, question and notice text, harness session identifiers, caller
keys and queue operation references.

Each interruption notice that ends without confirmation has one
`interruption_notice` entry, including when no member exists. After saving
the entry, write at most one redacted line to stderr for the turn.

- With no worker member, use `never_sent` and reason `no_member`. Write
  `interrupted_without_member` as the only line.
- With an occupied notice key, write only `interrupted_conflict`. Record
  `never_sent` for a local mismatch, `refused` for a definitive first Server
  refusal or `unknown` if a previous attempt may have succeeded.
- For every other ending without confirmation, write `recovery_ended` as
  shown below.

The journal entry is authoritative. If the Client crashes between those writes,
the line is missing. Never backfill it on restart or write a second line
for a late receipt.

```json
{"worker_supervisor":"recovery_ended","kind":"answer","task_number":12,"reason":"server_restored"}
```

If #1003 lands before step 1 of [#1000](https://github.com/Jianyu010/TeamUp/pull/1000),
it introduces the command with only `endings` and `endings_total`.
Step 1 adds its own fields. Neither change removes the other’s fields.

### Older journals and older Clients

An older journal need not hold the answer. An older Client cannot make the
worker recovery decision for an unresolved attempted send. Neither the
lead nor the owner gets a recovery signal. Text can remain in the store and
later answers can be blocked until a newer Client opens it. On return, check
the deadline, current authority and newest attempt before dispatch. Settle
an older permanently blocked answer before the queue clears its remaining
text. Never infer permission or a new turn from a legacy key alone.

### Simple use cases for #1003

The dependency column names the last queue step needed. “Existing” uses
the interruption path. Count requests at the relay, separately from
messages visible in the room. Count retries after the stated event and
exclude unrelated reads. For every recovery case count zero restarts of
the original worker turn.

| ID | Situation | What to count or inspect | Dependency |
| --- | --- | --- | --- |
| 01 | Kill before process launch with a member and a matching no-answer record, first or later turn | Zero launches, one interruption notice under the turn’s key, no refund | 1 |
| 02 | Kill before a member exists | Zero notices, one `interruption_notice` entry with `never_sent` and `no_member`, only the `interrupted_without_member` line | 1 |
| 03 | Kill a running turn before saving | One interruption notice, zero answers, no surviving proven group | Existing |
| 04 | Later interruption with occupied notice key | Zero new messages, one `interruption_notice` entry with `never_sent`, `refused` or `unknown` according to the evidence, only the `interrupted_conflict` line | 1 |
| 05 | Kill after the relay swallows an answer | One answer after restart, zero interruption notices | 1 |
| 06 | Kill after the Server receives the answer | One room answer total, zero extra notices | 1 |
| 07 | Break connection while sending and keep Client alive | One answer, zero notices without restart | 1 |
| 08 | Next mention after each successful recovery | One follow-up answer and one new turn | 1 |
| 09 | Two offline restarts before recovery | One answer after service returns, one successful follow-up | 1 |
| 10 | Reconnect with proven unsent answer and both checks valid | One eligible answer POST and one delivery | 1 |
| 11 | Live retry after permission ends | Zero further answer POSTs, one reason in owner status | 2 |
| 12 | Reconnect after permission ends | Zero answer POSTs before or after cleanup | 2 |
| 13 | Live retry for a superseded turn | Zero old answer POSTs | 2 |
| 14 | Reconnect for a superseded turn | Zero old answer POSTs | 2 |
| 15 | Restart without the worker option after revocation | Zero sends, unchanged task and membership, owner sees missing permission | 2 |
| 16 | Restart after task closure | Zero sends, owner sees task closed | 2 |
| 17 | Restart after room closure | Zero sends, owner sees access lost | 1 |
| 18 | Restart after requester leaves | Zero sends even on rejoin, owner sees departure | 2 |
| 19 | Restart after a newer attempt | Zero old sends, owner sees superseded answer | 2 |
| 20 | Restore Server before recovery | Zero replay POSTs, status says Server restored | 1 |
| 21 | Replace worker membership | Zero sends under replacement, status names membership change | 1 |
| 22 | Revoke room access | Zero sends, status names access loss | 1 |
| 23 | Worker leaves | Zero sends, status names departure | 1 |
| 24 | Remove required capability | Zero fallback POSTs, status names capability loss | 1 |
| 25 | Local conflict with another intent | Zero POSTs, original unchanged, one redacted line and one status entry | 1 |
| 26 | Matching receipt before live retry | Zero further answer POSTs | 1 |
| 27 | Matching receipt before reconnect | Zero further answer POSTs | 1 |
| 28 | Restart with confirmation after receipt cleanup and before settlement | One local settlement, zero POSTs or notices | 1 |
| 29 | First Board read refusal | Read and acknowledge, one same-key resubmission after both checks | 1 |
| 30 | First Board acknowledgement refusal | One acknowledgement and one same-key resubmission | 1 |
| 31 | Stale Board before a first send | Zero stale POSTs, preserved draft, one reviewed submission | 1 |
| 32 | Board refusals across restarts | After three unsuccessful repairs with definitive refusal, zero draft copies and exactly one authorized failure notice | 2 |
| 33 | Board changes after a committed send with lost reply | Slot free, draft kept until exact recovery returns the receipt, one answer and zero replacement sends or notices | 1 |
| 34 | Plain Server conflict on first send without `stale_board_version` | Zero retained text, one authorized failure notice under a separate key | 1 |
| 35 | Other definitive Server refusal | One authorized notice across retries, no answer, no retained text | 1 |
| 36 | Permanent refusal after uncertain send | Zero failure notices, no text, owner sees unknown, next turn proceeds | 1 |
| 37 | Failure notice lacks authorization | Zero notice POSTs, one `answer` entry with delivery `refused`, notice `not_sent` and one stderr line | 1 |
| 38 | Offline restart on day eight with unknown delivery | Zero sends, no text, unknown status, next turn proceeds when online | 2 |
| 39 | Expiry while running with unsent answer | Zero later dispatches, no text, no failure notice | 2 |
| 40 | Older Client opens unresolved attempted answer | Zero recovery signals, text still present | 1 |
| 41 | New Client returns to an obsolete saved answer | Zero old sends, one cleanup, newest turn eligible | 2 |
| 42 | Inspect recovery surfaces | Zero answer or session identifier matches in logs, stderr and status | 1 |
| 43 | Late receipt after stopping recovery | One confirmation, zero new sends or failure notices | 2 |
| 44 | Reconnect prerequisite fails for a proven unsent answer | Zero sends, text and place kept, one delivery when the check succeeds | 1 |
| 45 | Board changes after an uncertain send that never arrived | Acknowledge, exact stale request first, then one authorized same-key submission only after verified `stale_board_version` proof. One answer, zero notices | 1 |
| 46 | Board refuses the failure notice after three definitive repair failures | Zero room notices or further repairs, one `answer` entry with delivery `refused`, reason `board_refused`, notice `not_sent` and one stderr line | 2 |
| 47 | Repair budget exhausted while delivery remains unknown | Zero failure notices, recovery stopped, status still unknown | 2 |
| 48 | Same task number in two rooms | Two distinct entries with the correct room and task IDs | 1 |
| 49 | Late matching receipt for an unknown ending | Same entry now confirmed, unchanged reason, time and total, zero extra stderr lines | 2 |
| 50 | Restart after recording an ending that uses `recovery_ended` | Entry survives. One `recovery_ended` line across both starts, or zero if killed between writes. Never two. | 1 |
| 51 | Record the 101st ending | Total 101, exactly 100 shown newest first, oldest omitted | 1 |
| 52 | Owner requests status without `--worker-policy` | Both fields are returned and prior endings remain visible | 1 |
| 53 | Failure notice response lost, receipt arrives late | One answer entry. Only `notice` changes from `unknown` to `sent`. Delivery remains `refused`, no second line. | 2 |
| 54 | Kill after a later mention is marked with no answer but before its process starts | One notice under `wake-<event>`, no repeated turn, next mention answered once | 1 |
| 55 | A real older Client writes a processless mark between two starts of the newer Client, with no matching turn record | Zero notices, no ending entry, one `running_without_process` line | 1 |
| 56 | Kill after the queue saves an answer but before the journal records it | No send while the queue is unreadable. After restart and successful lookup, one answer, zero interruption notices and zero second turns | 1 |
| 57 | An older Client leaves only the reserved first launch without a process or matching turn record | One `running_without_process` line, zero notices, ending entries, second launches or refunds | 1 |

For rows 15–24 also check one redacted line and one owner status entry for
the task and reason, zero retained answer text and zero new room notices.
For a possible earlier delivery, verify that status preserves uncertainty.
