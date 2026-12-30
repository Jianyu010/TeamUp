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

**Delivery limit.** If the Client stops while sending an answer, the Server
may already have it, or the local queue may still hold the request without
a receipt. A `conflict` on the same key does not distinguish those cases.
The supervisor writes `interrupted_conflict` to stderr, sends nothing else
and settles the interruption locally. The lead may receive neither the answer
nor the notice. An unresolved request can block later messages from that
worker in the same room even across reconnects. A new task with a different
worker member has its own queue.
A running mark without a process can precede launch or follow delivery, so
at startup the Client retires these marks one task at a time, writes one
neutral `running_without_process` line to stderr per task and sends no notice.

An unexpected error while processing a notice leaves a redacted line on
stderr. The supervisor settles that task and continues with the others.
If it cannot record settlement, that task stays blocked until the next
Client start. Other tasks still proceed.

If the send cannot reach the Server or its outcome
is unknown, the Client keeps the notice pending, rechecks authority and
retries the same message under the same key. Later answers for that task
wait for settlement. Retrying the notice never restarts the worker.
When the queue returns `command_blocked`, the Client cannot tell whether
the block is temporary. The supervisor repeats the checks and retries the
same notice under the same key. Only `command_blocked` counts toward the
limit, and restarting the Client resets the count. On the fifth blocked
attempt, the supervisor stops retrying and writes a redacted line to stderr.
If the queue permanently refused the notice, later answers can go through.
If the unsent notice is still queued, the queue refuses later answers with
`command_pending` until the Client reconnects. On a successful reconnect
the queue delivers the notice once, and new answers can go through.
The Client does not replay the answers refused in the meantime.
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

For [#1003](https://github.com/Jianyu010/TeamUp/issues/1003). This section is its
contract. It is contract only: no code follows before the integrator and a
reviewer from another account agree, and it comes after the third candidate. It
needs the contract of [#1001](https://github.com/Jianyu010/TeamUp/issues/1001)
first; see "An answer that can never be delivered".

**What changes.** A finished answer is kept until a matching receipt proves that
the Server has it. It is repeated only while its outcome is unknown, under the
same key and exactly as it was, and never after a receipt. The lead gets a
finished answer once. An unfinished one is still reported as interrupted, as
"When the Client ends" says. Never both.

**What stays.** A turn that was interrupted is never run again. The keys are the
ones of today, `worker-<task>` and `wake-<event>`. The second check, the keeper
and the gate are untouched.

### The states of a turn and its answer

Every row is a state a restart can find. The columns say what is on disk, what
each way of trying again does, what the lead gets, what the owner sees, and when
the queue is free for the next turn. The rest of this section explains the table,
and the tests come from it.

| State | On disk | Live retry | Reconnect | Restart | What the lead gets | What the owner sees | Queue free for the next turn |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Preparing, before the process starts | the turn record with its identifier, the reserved slot and the charge; no process identity, no answer | nothing to retry | nothing | no process ran, so nothing is stopped; the turn is never run again | the notice of "When the Client ends" if the worker has a member; nothing otherwise | the turn as interrupted; `interrupted_without_member` if there is no member | yes: no command was staged |
| Running | the turn record with its identifier and the process number, group and start time; no answer yet | nothing to retry | nothing | the group ends with the Client; the next Client stops what is left, with proof; the turn is never run again | the notice, if the worker has a member; nothing otherwise | the turn as interrupted; `interrupted_without_member` if there is no member | yes: no command was staged |
| Saved, never sent | the turn record, the charge with the task's key, and the staged command with its request and `attempts = 0` | sends it, after both checks | the automatic dispatch may send it, after both checks | the same request goes out under the same key, after both checks | the answer, once | a used place in state `starting` | no, until it is sent and settled |
| Sent, outcome unknown | the same, with `attempts ≥ 1`, no receipt and no rejection | repeats the same request under the same key, after both checks; a local `conflict` sends nothing | the same | the same | the answer once, whenever an attempt lands; nothing more after the receipt | a used place in state `starting`; after seven days, "delivery could not be confirmed" | no, until a receipt, a rejection or the expiry cleanup |
| Confirmed, journal not settled | the turn record with the confirmation; the command's text may be gone and its receipt cleaned up | nothing: after a receipt nothing is ever repeated | nothing | settles the turn locally: zero sends, no notice | nothing more; the lead already has the answer | a used place in state `active`, then `settled` | yes, from the receipt on; the settlement is local |
| Settled | the turn record as settled; no text | nothing | nothing | nothing | nothing more | the used place as settled | yes |
| Given up for certain | the turn record with the reason; the text deleted | nothing | nothing | nothing | one message that the answer existed and couldn't be delivered, but only when the Server refused the answer for good; under its own key, deduplicated, and only with current authorization | the reason in the status | yes, after the release |
| Withdrawn | the turn record with the reason; the text deleted | nothing | nothing | nothing | nothing: the right to speak in that room is gone, or the answer is outdated | the withdrawn answer with its reason, without the text | yes, after the release |
| Expired after seven days | the turn record as expired, the text deleted, and what is known about the delivery | nothing is sent any more | nothing is sent any more | nothing is sent; the first start past the expiry cleans up before any reconnect dispatch | nothing; an unknown outcome never claims a failure | "delivery could not be confirmed", or the confirmed failure if there was one | yes, after the cleanup |

**Both checks before every send.** A live retry, a reconnect dispatch and a
restart repeat ask the permissions first, with the stored revision, and they check
that the turn is still the current one. A permission that was taken back, ran out
or no longer covers the answer stops the repeat, and so does a turn that is no
longer current.

**A local `conflict` sends nothing.** The queue can raise a `conflict` locally
when the key belongs to a different intent, before the Server is contacted.
Repeating the colliding request under that key cannot resolve it. So there is
zero dispatch on a mismatch, the original command stays as it is, and the
conflict becomes visible: one redacted line on stderr and an entry in the owner's
status. Only a matching receipt proves success.

**The confirmation stays with the turn.** A matching receipt is recorded with the
turn and stays there until the journal is settled, also after the queue has
deleted the text and cleaned up its receipt. A restart that finds such a turn
settles it locally, with zero sends and no notice.

### Who owns the saved answer

**The queue is the one owner, and the worker journal keeps no text.** The queue of
`_room_commands.py` already stages a command, with its request, before it sends
it. It lies in `<socket>.rooms.sqlite3`, a private file next to the Client's
socket that only the local user can open, and that store deletes rows with
`PRAGMA secure_delete = ON`. It survives a restart, and it never repeats a command
on its own: only the caller may repeat one, under the same key. A second copy of
a private conversation in the worker journal would be a second owner of the same
thing, so the journal gets no text. This replaces the direction in the issue,
which put the text into the journal.

**The worker part owns the decision.** It knows the task, the event, the key and
whether the answer may still be sent. It asks the Client's room side to repeat
the stored command for the worker's own member, with the stored request, the
stored key and the stored membership generation. It never rewrites the text.

**When it is written.** When the worker's session submits the finished answer,
before the first attempt to send it, as today. The queue counts that first attempt
when it stages the command (`dispatching=True`), and `rollback_command_dispatch`
takes the count back when the attempt never left; that is the difference between
"never sent" and "sent, outcome unknown" in the table.

**When the text is deleted.** As soon as one of these is true:

- a matching receipt proves that the Server has the answer;
- the answer is refused for good;
- the answer is withdrawn, because the permission ended, the task or the room was
  closed, the requester left, or a newer attempt for the same task has started;
- the seven days are over.

The store already clears a request: `reject_command` sets it to null unless the
draft is kept, and `block_command(..., redact=True)` sets it to null as well. A
withdrawal uses one of these two. Deleting the text never deletes the record of
the turn, its confirmation or its reason.

**The privacy promise is scoped to recovery surfaces.** The text is sent to the
room as the answer, and that is its purpose. It never appears in a log line, on
stderr, in the status or in any other recovery surface.

### An answer that may no longer be sent

An answer whose permission has ended in the meantime, whose task or room is
closed, whose requester has left, or whose task has a newer attempt, is withdrawn:
it is not sent, and nothing goes into the room, because the right to speak there is
gone or the answer is outdated. The Client writes one redacted line on stderr that
names the task number and which of the four reasons it was, the text is deleted,
and the owner's status shows the withdrawn answer with its reason, without the
text. This is the row "Withdrawn" of the table.

### An answer that is given up

**A finished answer is never dropped silently.** If the Server refused it for
good, the lead gets one message saying that the answer existed and couldn't be
delivered, as soon as a message can get through. A withdrawal sends nothing into
the room, and the owner's status shows it with its reason. That message has a key of its
own, is deduplicated like every other message, and needs the current
authorization, like the notice of "When the Client ends". If it cannot be sent,
the owner sees it in the status.

**"Couldn't be delivered" is reserved for a refusal for good**: the Server
rejected the answer. For a dispatch whose
outcome is unknown, the status says "delivery could not be confirmed", and no
failure notice goes out. Expiry alone never proves non-delivery. The lead never
gets both the answer and a failure notice.

**How long an unconfirmed answer is kept at most: seven days after the turn
ended.** A restart never gives an answer up by itself, so two restarts during an
outage cannot lose the only undelivered answer. The bound exists because the text
is a private conversation and should not stay on disk for months; seven days
covers an outage over a weekend. When the seven days are over, nothing is sent any
more: not live, not by a reconnect, and not at a start. Only the text is deleted.
That the answer existed, and what is known about its delivery, stays in the
owner's status.

### An answer that can never be delivered

An unresolved command holds up every later command of the same member in the same
room, so an answer that can never be delivered would hold up the same worker's
later ones. Two things from #1001 are needed: an answer that tells a short outage
from a refusal for good, and a safe way to release a message from the queue. The
release is what frees the queue in the last column of the table.

**#1001 comes first.** Its contract belongs to `docs/modules/room-sync.md` and all
callers of the queue have to agree with it. Without it, releasing an answer during
an outage would lose an answer that could still have been sent. Until it is in,
the known limit of #970 stays: later answers of that worker can be refused with
`command_pending` until the Client connects again.

### Older journals and older Clients

The saved answer lies in the queue's store, not in the worker journal, so no
journal of an older version has to understand it. An older Client finds an
unresolved command and, as today, neither repeats it nor withdraws it: the lead
may get neither the answer nor the notice, and later answers of that worker can
be refused. Going back to an older version leaves the command where it is. A newer
Client that takes over again repeats it only if it belongs to the newest attempt
of its task; an answer of an earlier attempt is withdrawn and deleted, and one
line on stderr says so.

### The notice and the answer

The notice of "When the Client ends" is right when no finished answer was saved,
and only then. When an answer was saved, the answer replaces the notice: no notice
goes out under that key. A turn that was interrupted before its answer was
finished is still never run again.

### Simple use cases for #1003

Each line says what must be seen. The tests come from these and from the table.

| Situation | What must be seen |
| --- | --- |
| The Client is killed while it sends an answer that the Server never received | after the restart the lead gets the answer once, and no notice about an interruption |
| The same, but the Server had received it | the lead still has it exactly once, and nothing more is sent |
| The connection breaks while the answer is sent, and the Client keeps running | the lead gets the answer once, without a restart |
| After the three cases above, the next answer on that task | it goes out at once |
| The permission was taken back, the task was closed, the room was closed, the requester left or a newer attempt started | nothing is sent and nothing goes into the room; one redacted line on stderr names the task number and the reason; the text is deleted; the status shows the withdrawn answer with its reason, without the text |
| The Client is killed before the process starts | no process ran; the turn is never run again; the notice goes out if the worker has a member, and `interrupted_without_member` if it has none |
| The Client is killed before the answer is finished, while the process runs | the group ends with the Client; the next Client stops what is left, with proof; the notice goes out as today |
| An older Client opens the store and a newer one takes over again | no old answer is sent for a newer turn; the newer Client repeats only what belongs to the newest attempt |
| A newer attempt for the same task starts | the earlier attempt's saved answer is withdrawn and deleted, and one line on stderr says so |
| A local `conflict`, because the key belongs to a different intent | zero dispatch; the original command stays; one redacted line on stderr and an entry in the status make the conflict visible |
| A matching receipt | nothing is repeated again, live, by a reconnect or at a start |
| A restart finds a confirmed turn whose journal is not settled, also after the text was deleted and the receipt cleaned up | it settles the turn locally, with zero sends and no notice |
| A retry is due, and the turn is no longer the current one | nothing is sent |
| Two restarts during an outage, then recovery | the answer is still there, it is repeated once, and a later turn works |
| An offline restart on day eight | no replay; a later turn proceeds; the status says "delivery could not be confirmed", and no failure notice goes out |
| The Server refuses the answer for good | the lead gets one message that the answer existed and couldn't be delivered, under its own key, deduplicated, and only with current authorization |
| The text is looked for in a log, on stderr or in the status | it is not there; it is only in the room message itself |
