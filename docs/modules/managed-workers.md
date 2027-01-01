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
under one account on different physical devices. Each device runs one Client.
The lead creates an ordinary unaddressed task
such as `[spawn:dsh@<receiver-member-uuid>] Review the parser`. A receiver
is a room member on the **target** Client. Look up its exact member ID
in the Server roster. Local titles without a target retain their meaning
only for a local grant. Targeted titles never fall back to a local launch.
The native CLI, its workspace, credentials and session history stay on
the target machine. Each Client communicates with the shared Server.

The target owner can provision a dedicated static receiver in the device’s
existing profile while its Client is stopped with `workers init-receiver`. With that profile running,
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

## Workers inside the one normal Client (#993)

For [#993](https://github.com/Jianyu010/TeamUp/issues/993). This section is its
contract. No code follows before the integrator and a reviewer from another
account agree, and it is not part of the third candidate.

**One Client per physical device.** The desktop app and command line use
the same normal Client. A worker is a session inside it. No step, fallback,
rollback or test may start another Client beside the owner's, even with
another profile, transport or OS environment. A remote receiver needs a
different device. Use in-process doubles or a dedicated device with no
running Client for tests. With an older Client already running, ask the
owner to update it and leave it alone.

**Security prerequisite.** Today a worker runs with the owner's OS rights
and can read the Client profile, including the owner IPC credential and
session approvals. A separate workspace or HOME does not prevent this.
[Decision on #1008](https://github.com/Jianyu010/TeamUp/issues/1008#issuecomment-8232126085)
keeps step 2 and all later worker launches off for everyone on every platform
until the OS isolates the worker and its children from both the profile and
the owner socket. No supported setup provides that today. There is no
opt-in bypass. Step 1 adds only the idle manager and read-only status.
It neither enables new launches nor changes existing policy behavior.

**What this section replaces.** These changes apply at the named step, subject to the security prerequisite.

- From step 2 on, `serve --worker-policy POLICY` no longer enables the worker
  part; see "Today's policies, older Clients and Servers".
- Step 2 replaces the assumption in [finished-answer recovery (#1003)](#a-finished-answer-is-delivered)
  that starting without `--worker-policy` means there is no current
  permission. Before reconnect, check the stored permission for the verified
  Server, account and room. Step 2 changes the merged rule of "A finished
  answer is delivered" under "Limit": "An answer that is in the queue and was
  never sent can go out when the Client reconnects, before the supervisor has
  checked the permission again." Until step 2, the merged rule applies. A valid
  imported grant survives restart without the option. All other recovery
  checks still apply. Without a valid grant there are two cases, kept apart.
  "Not imported yet" is checked first. The Client recognises it by the absence
  of a stored mark that the import for this Server, account and room has
  finished, and not by the missing permission alone. Adding a permission
  without an import sets the same mark, in the same write. Where that mark is
  missing, or where the Client cannot read the stored permissions, nothing is
  sent and nothing is deleted, and the answer waits for the seven days at
  most. Where the mark is there, the stored permission for this Server,
  account and room was withdrawn, has expired or is missing: the same as
  withdrawn, the text is deleted at once. Nothing may be lost because of an
  update.
- From step 2 on, a new or changed permission no longer needs a restart of the
  Client; see "Where the permissions live and who may write them".
- From step 2 on, a permission is no longer read from a file that the owner
  edits; see the same section.
- From step 3 on, the launch journal is split between three owners; see "The
  three parts and what each one owns".

The following rules continue to apply throughout: the execution boundary, leader sharing, dispatch
between Clients, interactive requests on a trusted receiver, the keeper, the
gate, the second check and the interruption message.

### Steps

Four steps. Each one works by itself, can be tested alone and can be taken back
alone.

| Step | What it adds | Why here |
| --- | --- | --- |
| 1 | The worker manager exists in every Client, also in one that runs without `--worker-policy`. Everything else is as today: `--worker-policy` behaves as it does now, and a Client without a permission starts nothing and says nothing new in a room | Later steps need a manager in the normal Client |
| 2 | The permissions are their own part: scoped permissions, owner-only `worker_permissions`, policy import, bounded waits, eight device slots and refusal codes | A manager that can start something must be governed before a room can reach it |
| 3 | The order of a start: room side, device slot, permission check and charge, link and process identity, revision check before "go" | It needs both earlier steps |
| 4 | The owner may adjust the device limit | Steps 2 and 3 already enforce a fixed limit of eight |

Taking a step back leaves the earlier steps in place. Step 1 taken back means the
Client returns to its earlier behavior without the idle manager. Rolling
back step 4 restores eight slots. Existing turns finish and count against
the limit. Rolling back step 3 restores step 2 accounting only after
outstanding starts are reconciled. Preserve charges, keys and evidence
of live processes. Refuse a rollback that cannot preserve them.

### The three parts and what each one owns

| Part | Does | Doesn't | Owns |
| --- | --- | --- | --- |
| Worker manager, one for each Client | Finds the apps on this device; reserves one free slot of the device; creates, resumes, watches and ends agent sessions | Hold a room or a permission; learn anything about a room or a permission; start anything it was not asked to start | The turn journal: one row for each turn, with its process number, process group, start time and state |
| Permissions | Keeps the owner's permissions, each limited to one room, with end time and limits; checks every request; counts used places | Start a process; read a task's text; widen a permission | The permission records and the used places of each permission |
| The Client's room side | Confirms who asks and for which task; brings the new session into the room; passes on tasks and reports | Start a process; widen a permission | The link between a session and its task: task, session, member, binding epoch and the reply keys |

The room side checks eligibility before asking for a slot. The permissions
part authorizes and charges the start before the manager launches anything.
The manager learns what to start or end, never why. It reads no permission.

The public interface between the parts, which the code will implement under these
names:

| From | To | Operation | Carries |
| --- | --- | --- | --- |
| Room side | Worker manager | `reserve` | nothing about a room or a permission |
| Worker manager | Room side | the reservation | the turn identifier, or a refusal with the reason |
| Room side | Permissions | `charge` | the verified Server and account, the room, who asks, the task's key, the app, the folder, whether it is a first launch or a follow-up, and the turn identifier |
| Permissions | Room side | the answer | charged or refused with the reason, and the revision of the permission |
| Room side | Worker manager | `identity` | the turn identifier; the manager records the gate's process identity |
| Room side | Permissions | `recheck` right before "go" | the turn identifier and the revision |
| Room side | Worker manager | `go`, or `release` | the turn identifier |
| Worker manager | Room side | `running` | how many turns run, and which turns ended without a result |
| Owner | Permissions | `worker_permissions` | one permission record, with the action `add`, `change`, `show` or `remove` |

The worker manager mints the turn identifier, and it is opaque. The room side's
link and the permission's charge carry it, so that the three records can be
joined without the manager holding anything about a room.

The rest of the Client reaches the worker part today through `running`, `review`,
`owns`, `submit_event` and the driver call of the key `managed-worker`. With this
section these become calls on the room side, which then asks the permissions and
the manager. The worker modules keep importing only the Client's configuration,
its local files, its protocol types and its IPC wrapper, and they reach a harness
only through the injected turn function.

What the manager stores and what it is handed is tested through this interface
inside one process, not through a Client. The status of "Seeing the manager" is
checked with a real Client as well.

Today's `launches` table holds all three together, in the private file
`<socket>.workers.sqlite3` next to the Client's socket. That file stays one file,
and each part writes only its own tables in it. The columns of today go to the
owners above:

| Column today | Owner after the split |
| --- | --- |
| `task`, `session`, `member`, `epoch`, `kind` | the room side |
| `grant_id`, `number` | the permissions |
| `pid`, `pgid`, `started`, `state` | the worker manager |
| the `replies` table, with the answer key of each event | the room side |

Today a used place is counted for the digest of the policy file, so that a changed
file starts a new count. With this section it is counted for the permission record
itself: a record has an identifier of its own, a change of that record keeps its
used places, and only a new record starts with none.

The task's key, the turn identifier and the revision of the permission are stored
with the charge, in the permissions' own table. Every change of a record raises
its revision.

The `launches.reply_event` column that pull request 997 adds belongs to the room
side with this section, because it links an answer to a turn: the room side owns
the answer keys, and the manager keeps the process record.

Three rules hold the worker manager, and each one has a test:

1. Joining or leaving a room never creates, ends or restarts the worker manager.
2. All rooms share the same worker manager.
3. The worker manager keeps no room or permission state.

### Where the permissions live and who may write them

Each local permission belongs to exactly one `(server_id, owner_id, room_id)`
in this profile. The Client supplies the Server identity and signed-in
account ID from the selected connection. Require all three on add, import,
lookup, change, removal, charge and recheck. Scope task keys and used places
accordingly. Never use the room ID, username or transport address alone.
If identity cannot be verified, refuse the request without charging it.

A [verified connection move](client-console.md#changing-a-workspaces-connection-577)
from SSH to HTTPS preserves the record and its usage. The Client compares
`server_id` from `GET /v1/server-identity` on both connections and verifies
the migration ticket and proof for the same `owner_id`. The changed profile
records both under `expected_server`. Check the current account too.
An unverified address change grants nothing.

**Worker installation.** For [member origin](member-origin.md#the-rules)
([#984](https://github.com/Jianyu010/TeamUp/issues/984)),
an installation set up for background workers is one reserved for them
by a worker policy, import or permission, or previously used for workers.
The Client records that designation durably by installation identity before
first use. It survives revocation, restart and key rotation. Sessions on it
come only from the supervisor with origin `worker` and the requester.
Refuse ordinary approval, auto-approval, owner binding and `connect_binding`
even with force. In the opposite order, refuse a grant or import on an
installation with a non-worker session, ordinary approval or auto-approval.
Check session history and the designation under the same exclusion as
approval and grant. Concurrent attempts cannot both succeed. Uncertain
legacy ownership requires a separate unused installation. None of these
checks rely on a claim by the session.

**First permission or import.** Before permanently reserving an eligible
installation, the terminal or desktop dialog asks the owner once, using
the actual installation name in place of `INSTALL`.

> Reserve INSTALL for background workers only? You will never be able to
> use INSTALL for your own sessions, even after you remove the permission.

Only an explicit yes allows the reservation. When the CLI has no terminal,
the owner must supply `confirm_worker_install` equal to the exact installation
ID on the owner request. A policy file cannot supply confirmation.
If the owner declines, dismisses the prompt or provides no matching
confirmation, write nothing and leave the import file intact. Recheck eligibility and commit
the designation and first grant together. Later grants for that reserved
installation need no further reservation prompt.

The Client has one owner-only operation for writing permissions,
`worker_permissions`, which requires the owner IPC credential of the profile. Two
front ends call it, the desktop app and `teamup-client workers` on the command
line. There is no second writer. Today only the command line writes a permission;
the app's front end comes with step 2.

**What counts as "the owner did it".** The request came over the Client's owner
interface with the owner IPC credential, from the app or from the command line
run by the local user with the private profile. Nothing else counts: not an
agent's MCP call, not a room message, not a task text or a mention, not a changed
file, not a policy file edited by hand, and not another Client of the same
account.

The forms of "Interactive requests on a trusted receiver" and of "Share at join or
later" stay. They may narrow a choice inside a permission that already exists:
which tool, and for which requester. They never create a permission, never widen
one and never raise a limit. A harness can answer such a form by itself, and the
Client has no proof of a human click, as those sections say.

A record carries the fields of today's policy file, unchanged, so that the import
copies them without renaming: `install`, `room_id`, `workspace`, `expires_at`,
`quota`, `invite`, `harnesses`, optional `max_followups`, and the one controller
variant, `lead` or `receiver` with `remote_lead`, `ask_membership_id` or
`on_join`. The Client adds `server_id`, `owner_id`, `permission_id` and `revision`.

**The answers of `worker_permissions`.**

| Action | Answer |
| --- | --- |
| `add` | `{"permission_id": "…", "revision": 1, "record": {…}}` |
| `change` | the same fields, with the new `revision` |
| `show` | the same fields, plus `"used": [{"task_number": 12, "state": "spent"}]` and `"refusal"`, the code a new request under this permission would get now, or `null` |
| `remove` | `{"permission_id": "…", "removed": true}` |

A used place is one entry of `used`. Its `state` is `starting`, `active` or
`blocked`, as today, or `spent` when the launch was charged and no process identity
was ever written. A spent launch has no turn in the manager.

A change takes effect at once: no restart and no stop of the Client.

**The refusals, from step 2 on.** A new launch that is refused gets a
code and one fixed sentence, the way today's refusals travel. The sentence never
contains a limit, a folder or a path. The owner sees the same code in the status,
as `refusal`.

| Code | When |
| --- | --- |
| `worker_permission_missing` | no permission for this room |
| `worker_permission_expired` | the permission has run out |
| `worker_permission_used_up` | the permission has no launch left |
| `worker_platform_unsupported` | native Windows |
| `worker_device_full` | a new launch has no available slot after waiting follow-ups take priority |
| `worker_queue_full` | this permission already has 128 waiting requests |
| `worker_manager_unavailable` | manager failure or deadline exceeded |
| `worker_installation_conflict` | incompatible installation use |

In step 1 nothing new is said in a room: a Client without a permission starts
nothing, and whatever it answers today stays.

### Seeing the manager

`teamup-client workers status` is a read-only, owner-only command over the owner
interface. In step 1 it answers:

```json
{"manager": true, "manager_id": "…", "platform": "darwin", "supported": true, "running_turns": 0}
```

`platform` is what `sys.platform` reports, and `supported` says whether a managed
worker is supported by the platform. It does not grant launch authority or override #1008. `manager_id` is new at every start of the Client and stays
the same until the Client ends, whatever happens in rooms. The status never shows
a room or a permission as something the manager holds.

From step 2 on, the same command also answers `permissions`, with the fields of
the `show` action of `worker_permissions` for each record.

From step 2 on, "owner status" for a refused question, a fixed reply or a
notice means an entry in the list `endings` of `teamup-client workers status`.
The list holds one entry for each worker message whose recovery ends without a
normal confirmation, written once when that recovery has ended, also when its
notice is still due. A normal confirmation creates no entry.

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
  `turn` is the journal's turn identifier, never a harness session, or `null`
  when no turn exists. `event` is the mention number or `null` for the first
  turn.
- `kind` is `answer`, `interruption_notice`, `failure_notice` or, for a
  refused question or a fixed reply, `refused_question`.
- `delivery` is `never_sent`, `refused`, `unknown` or `confirmed`. A late
  matching receipt changes only `delivery` to `confirmed` in the same entry
  and keeps its time, reason and count. `notice` is the only other field that
  may change.
- Keep the first `reason`: the queue's reason or the Server code for another
  refusal. Where the Client decides the ending itself, `reason` is one of
  `permission_withdrawn`, `permission_expired`, `task_closed`, `lead_left`,
  `seven_days`, `later_turn`, `no_confirmation`, `binding_ended` when the
  worker's binding ends and `board_changed` when the Board changes while a
  fixed reply or a notice is being recovered.
- For an answer that required a failure notice, `notice` starts at `due` and
  may change once, to `sent`, `not_sent` or `unknown`. Otherwise it is `null`.

An entry holds no message text. Exclude answer, question and notice text,
harness session identifiers, caller keys and queue operation references. Only
the owner interface exposes the list, with or without `--worker-policy`; never
a room, a session tool or the Server.

Entries stay in the worker journal across restarts. The status shows the newest
100 in descending order of `ended_at`, and `endings_total` counts all of them,
including those outside the list. With nothing ended, `endings` is `[]` and
`endings_total` is `0`.

From step 2 on, the same command also answers `waiting`, one entry for each
question that still waits. An entry names `room_id`, `task_id`, `task_number`,
`event` and the turn or the mention it waits for. It holds no text and follows
the same limits on data as `endings`. An entry disappears when the wait ends,
and with nothing waiting the list is `[]`.

### Next to nothing

Without a permission and without the option, the manager starts no process, no
thread and no timer, and creates no file for idle operation. Recovery of
existing work under #1003 still runs before reconnect. `<socket>.workers.sqlite3` appears only
with the first start.

### Several rooms at once

Separate for each room: the permission, its used places, its end time and its
waiting requests.

In steps 2 and 3 the single manager atomically reserves at most eight slots
across all rooms and accounts on the device. Count pending starts and
running turns together. Only step 4 makes this limit adjustable.
Lowering it never stops a running turn.

**Admission from step 2.** Each permission has 128 waiting places,
including queued follow-ups. Check admission atomically. A new launch
without a waiting place gets `worker_queue_full`. When the device is full,
refuse a new launch immediately with `worker_device_full`. Neither refusal
charges a launch.

**Questions to a busy worker.** A permitted follow-up keeps its waiting
place while the same worker finishes a turn, even beyond five minutes.
If the device is full, it waits for a free slot. Across the device, give
eligible waiting follow-ups the next slots in arrival order before admitting
new launches. Preserve the original arrival order while waiting. Recheck
authority at the front and begin the start deadline only when a slot is
available. End the wait if the permission, task or binding ends.

**Waiting for recovery from step 2.** Start no follow-up turn while an
earlier recovery holds the worker member’s command slot in that room.
Wait until recovery ends or releases the slot, as during Board recovery.
For a saved answer, later mentions wait until the answer is settled; a freed
slot alone does not end that wait. This wait holds no device slot or lock
needed by other work. Revocation takes effect immediately. The `waiting` list
of the owner status shows the waiting question and the earlier recovery it
waits for, by task and event. The requester sees nothing during the wait
because the member cannot send another message.

There is no separate recovery wait timer. [Finished-answer recovery (#1003)](#a-finished-answer-is-delivered)
ends on confirmation or on one of the endings in its "Give up" list, at most
seven days after the turn ended, even offline. Fixed replies and the other
notices use the record time below; the message about a lost answer has no
time limit. Restart never resets either deadline. Permission,
task or binding loss ends the wait earlier.
When the slot becomes free, recheck authority and device capacity. Ending
the wait never changes the earlier delivery state. An unknown outcome
stays unknown unless confirmed.

**What the requester sees from step 2.** Each permitted mention gets one
reply while the worker can still answer. If the queue is full or the permission’s follow-up allowance is
exhausted, start no turn and charge nothing. The worker’s member replies
to the requester with this fixed sentence under `wake-<event>`.

> I couldn’t answer this question.

Use the same sentence if the turn fails before saving an answer and the
worker may still speak. No extra turn or charge is needed to send it. The
original turn’s charge stands. Run the usual authorization checks before
sending. Use the event’s existing reply record and key across retries and
restarts. Never send a second reply or substitute this sentence for a
saved answer whose delivery is uncertain. A timeout never proves non-delivery.

If the permission, task or binding has ended, send nothing. Record the
task, event and reason once in owner status. The requester sees only
that the question remains unanswered. A lost permission never grants
authority to send a refusal.

**Recovery of fixed replies and notices from step 2.** The supervisor
owns delivery of the fixed reply through the event’s reply record. Before
handing it to the room queue, persist `refusing`, the reason, the scoped
intent and key, the original record time, the seven-day deadline and a
repeat count of zero. This creates no turn, turn identifier or charge.
The queue owns the request. Attach its operation reference after staging.

On restart, use the recorded scope and key for an authorized lookup.
If staging succeeded but recording the reference did not, verify the
matching intent and attach the recovered reference. Resume the original
operation. A matching receipt ends recovery. A failed lookup, a mismatch
or an absent row for an already recorded reference never authorizes a
new submission. Only verified absence before staging allows the initial
submission, and only after checking expiry and current authority.

Only the supervisor may retry after a lost response. Recheck permission,
task, binding and Board before every send. Repeat the exact stored request
under the original key at most three times after the initial attempt.
Persist the count across restarts in the event record. Time offline consumes
no attempts. Reconnect never dispatches these messages on its own.

End recovery on the third inconclusive repeat, on a Board change, on loss
of permission, task or binding, or seven days after the original record
time, whichever comes first. Enforce expiry locally even offline, before
any startup or reconnect send. A definitive refusal also ends recovery.
Never send a second notice about a refusal or start a Board repair cycle.

Use `stop_trying` for uncertain delivery and `withdraw_message` for a
provably unsent request or a retained reviewable draft. Preserve a
definitive refusal. If nothing was staged, close the event locally.
Record the task, event and reason once in owner status. The room slot is
free and the key stays reserved. Uncertain delivery remains `unknown`.
After an uncertain fixed reply the person who asked may learn nothing,
because a second one is never sent; the owner's status has the entry.
After cleanup, restart, reconnect and redelivery of the event send nothing.
A late matching receipt changes only the disposition to `confirmed`.

Step 2 of #993 extends the [local queue interface](https://github.com/Jianyu010/TeamUp/blob/95de4901057b4a4431c90fbf3daf319ed661db3f/docs/modules/room-sync.md#local-message-controls-step-2)
of [#1010](https://github.com/Jianyu010/TeamUp/issues/1010) for this cleanup.
For fixed replies only, the supervisor uses the
recorded task and event instead of a turn reference for the scoped lookup.
For cleanup it also supplies the queue’s matching operation reference. The queue verifies that
exact association. It permits only lookup for cleanup and settlement of
that one operation, even after permission ends. It never authorizes a send.

Apply the same retry budget, deadline and settlement rules to interruption
notices, using each notice’s own durable record, stable notice key and task
and turn identity. A first-turn notice may
have no mention event. Never invent one or use the event-only path for
these notices. Owner status identifies them by task and turn. These rules
supersede the earlier notice retry rules from step 2 onward. They do not
apply to the message about a lost answer, for which "A finished answer is
delivered" keeps its rule, "The note needs no time limit": the limit of three
repeats and seven days is only for the other notices. Saved answers keep
their separate #1003 rules.

**Interactive request limit.** The five-minute expiry applies only to
unreviewed interactive requests. The single prompt still has two minutes.
At Client shutdown an unreviewed request expires without storage or charge.
The requester may receive no notice and can ask again.

A change in one room never touches another. Taking a permission back in one room
stops new launches there and ends that room's running turns as below. The other
rooms keep their permissions, their waiting requests, their used places and their
running turns.

### Bounded waits

The worker path never holds the Client event loop, owner IPC service or
a shared Client lock while waiting. Use asynchronous work and monotonic
deadlines. The idle status read in step 1 and manager operations from
step 2 have these maximum waits. The earlier deadline always wins.

| Wait | Maximum |
| --- | --- |
| `running`, status or `reserve` | 1 second each |
| Eligibility, app discovery, permission lookup, charge, link write or revision recheck | 1 second each, including lock contention |
| Start from admission through `go` | 5 seconds total, including startup of the keeper |
| Gate identity, recording it, final recheck and `go` | 2 seconds total from gate creation, never extended by a retry |
| `release`, cancellation or confirmation of termination | 2 seconds each |

On timeout or manager failure, return `worker_manager_unavailable` to the
waiting caller. An unanswered status is unavailable, never a count of zero.
Refuse an uncommitted start, invalidate its reservation and ignore late
replies. No late `go` may start it. A charge committed before the timeout
stays visible by task and turn, even if its reply was lost. Reconcile it
before any retry. If `go` may already have taken effect, retain the slot
and recorded identity until the process is accounted for. Finish cleanup
off the caller's path. Other sessions continue throughout. These limits
bound coordination waits. Step 2 requires a finite turn limit. Native
execution keeps its existing 15-minute limit (`asyncio.timeout(900)`)
until #980 makes it adjustable. This bounds the running turn, not the
entire time spent waiting for a slot or recovering delivery. Keep the deadlines
in one place in the implementation. Before finalizing step 2 tests, measure
normal starts on a busy device. If they cannot meet a deadline, revise this
contract before changing the implementation.

### The order of a start

From step 3 on:

1. The room side confirms who asks and for which task.
2. The worker manager reserves one free slot of the device. It learns nothing
   about a room or a permission, and hands back the turn identifier. The slot is
   held only for this start. Recovery releases it only when safe.
3. The permissions check the live record and charge one launch, in one
   transaction. The same transaction stores the task's key, the turn identifier
   and the revision of the permission. If the check refuses, the slot is given
   back and nothing is charged.
4. The room side writes its link, and the worker manager writes the process
   identity.
5. Right before "go", the permissions compare the revision. A permission that was
   taken back, ran out or changed so that it no longer covers this start gets no
   "go". The launch that this start has charged itself does not count against it.

**One charge for each task.** The task's key is unique in the permission's own
table. After a crash behind step 3, a retry finds the key: it is not charged
again and starts nothing. Follow-ups have their own key for each event, as today.

**Capacity and launch count are separate.** Slots count turns. Releasing
a slot never refunds a charge. Return an unused reservation once the start
is refused or released and cannot launch. Reconcile the journal before
admitting new starts after a restart. Keep the diagnostic for uncertain
children even if the PID has been reused.

| Recorded evidence | Slot and diagnostic |
| --- | --- |
| Older entry without a process number | No slot. Write one redacted line. |
| Device rebooted, number reused or start time different | The recorded turn ended. Free its slot and leave any replacement process alone. |
| CLI exited but children in its group cannot be attributed to the turn | Free the slot. Keep the existing redacted diagnostic and never stop unproven processes. |
| Process absent and no uncertain children | Free the slot. |
| Recorded process still exists with the same start time, or its identity cannot be read | Hold its slot. Owner status identifies the turn and says whether it is running or unverifiable. Recheck before refusing a later start for lack of capacity. |

Recovery never blocks ordinary sessions.

### While a worker runs

The permissions decide, and the room side asks the manager to end a turn. The
manager never learns why.

| The owner | What happens at once |
| --- | --- |
| takes a permission back | No new launch under it. Its running turns end as interrupted: no reply, no retry, the work already done stays done, and the launch still counts |
| lets it run out | The same |
| changes a permission, its apps, its folder, its limits or its end time | New launches follow the new record at once; running turns go on |
| lowers the device limit below the number of running turns | No new launch; running turns go on |

A waiting request for a new launch under a revoked or expired permission loses its
authority. It is refused, it spends no used place, and it has to be submitted
again as a new task.

A used place is spent when the launch is charged, before the process starts. It
never comes back: not on a take-back, not on an interruption, not on a failed
start, and not on a change of the permission. Only a new permission record starts
with none.

### A restart, a crash in the middle of a start, and a lost answer

Nothing runs twice, and no used place comes back.

- **The order of the writes.** The slot comes first, then the charge with the
  task's key, the turn identifier and the revision, then the link and the process
  identity, and only then "go". A failure before "go" leaves no running process,
  because the gate ends by itself within 2 seconds.
- **A crash behind step 3.** The charge is there and the link is not. A retry finds
  the task's key: it is not charged again and starts nothing. At the next start of
  the Client the charge without a link is retired, with one redacted line
  `worker_charge_without_link`.
- **What a restart retires.** A link without a process identity, and a charge
  without a process identity, are retired at the next start of the Client. Nothing
  runs for them, and no used place comes back.
- **A spent launch without a process.** A charge without a process stays
  `spent`. Before a worker member exists it leaves one local diagnostic
  as specified below. A reply marked `running` without a process instead
  follows the recovery table of "When the Client ends".
- **Who reports.** For an unfinished turn, the lead is told only when the worker
  has a member, under the key the result would have had, as today. Before the
  worker has a member there is no room message, and the charge shows in the
  owner's status as a used place with the state `spent`. "No room message" is what
  the room sees; a "local diagnostic" is a line on stderr and the owner's status.
- **One line for each launch.** A charge without a link writes
  `worker_charge_without_link`. A charge with a link and without a process
  identity writes `worker_launch_without_process`. Every other start that is
  interrupted before the worker has a member writes `interrupted_without_member`,
  as today. A launch writes one of these three, never two.
- **A restart.** The permissions are back with their end times and their used
  places. The manager's second check stops what an earlier run left behind, with
  the recorded proof. An interrupted turn is never run again.
- **A lost answer.** The room side owns the link and keys `worker-<task>`
  and `wake-<event>`. The saved answer text lies in a table of its own in the
  worker journal, and in the room queue only while it is being sent.
  [Finished-answer recovery (#1003)](#a-finished-answer-is-delivered)
  governs saved answers, including cleanup without a current permission.
  A charge or missing process alone never authorizes a notice or a replay.
- **One charge, no replay.** A retry of the same task spends one place in all, and
  starts nothing again.

### Today's policies, older Clients and Servers

- **A policy file from today, from step 2 on.** `serve --worker-policy POLICY`
  requests a one-time import through the same owner-only permission writer.
  After migration, the stored grant replaces the option as evidence of
  current permission for [#1003](#a-finished-answer-is-delivered).
  Omitting the option alone does not revoke an imported grant. Without
  a valid grant, the supervisor still handles saved answers locally.
  The import carries the permission's limits, its used places, which are the
  `launches` rows of that grant, and the task keys of its running and interrupted
  turns. After the import the file is made useless for new starts, so that taking
  a permission back holds for an older Client too: an older Client that reads the
  original file finds nothing it may start. Taking a permission back writes that
  state again, in case the owner restored the file.
- **Before the import.** A profile with a policy file that was never imported
  starts nothing.
- **An older Client.** It has no worker part without the option and ignores the
  permission store. A journal written by a new Client is read as the table under
  "Older journals and Clients, and going back" says. A policy file of a shape it
  does not know still makes it refuse to start, as today.
- **An older Client that is already running.** It cannot learn a new answer, so it
  stays as it is. The new command line or app notices that the running Client does
  not know the operation, and tells the owner to update it. Nobody restarts it for
  its owner, and no second profile is created.
- **An older Server.** Existing sessions keep their current behavior.
  A permission requires verified Server and account identities. Remote launch
  also needs the account listing and the membership IDs.
- **Going back and returning.** It is a Client downgrade. The store stays where it
  is and is ignored, and the older Client starts nothing. A later new Client finds
  the permissions, the used places and the task keys again.

### Platforms

| Platform | Today | With this section |
| --- | --- | --- |
| macOS | supported | step 1 only until #1008 is solved |
| WSL2 (Linux) | supported | step 1 only until #1008 is solved |
| native Windows | no worker supervisor | no journal file, no permission record and no process; the status works and says that the platform is not supported; from step 2 on, a start is refused with `worker_platform_unsupported` |

Nothing is refused on WSL2 for being WSL2, as today.

### Left to #980 and #983

- **[#980](https://github.com/Jianyu010/TeamUp/issues/980), the time limit of a
  turn.** A permission record has a place for a limit for each turn, next to the
  number of launches and the follow-ups. Its default, its upper limit and the
  message to the lead when a turn is stopped by it are decided there. A task can
  never raise a limit; only the permission on the host counts.
- **[#983](https://github.com/Jianyu010/TeamUp/issues/983) step 2, who may
  launch.** A permission names who may ask in its room: the room's lead, or a
  named member for a remote lead, as today. Whether an approved session may start
  others without the owner's click, and the Server's record of who launched whom,
  are decided there.

### Simple use cases for #993

Until #1008 is solved, exercise steps 2–4 only with in-process doubles.
Never launch a real worker for those steps or a second Client on the device.

| Step | Situation | What must be seen |
| --- | --- | --- |
| 1 | A normally started Client, without the option | the manager exists; `manager_id` is new at this start and stays the same until the Client ends; the status shows it |
| 1 | The same Client, with no permission | no process, no thread, no timer and no file; `<socket>.workers.sqlite3` does not exist in a profile without a journal; nothing new is said in a room |
| 1 | A member joins or leaves a room | the worker manager is not created, ended or restarted, and `manager_id` stays the same |
| 1 | Native Windows | no journal file, no permission record and no process; the status works and says that the platform is not supported |
| 2 | A normally started Client gets its first permission and starts a worker | the worker starts without a restart of the Client |
| 2 | One Client holds permissions for three rooms | three separate records, and a launch in one room uses that room's permission only |
| 2 | The owner adds, changes and takes back a permission while the Client runs | each takes effect at once, and the Client's process number stays the same |
| 2 | No permission, an expired one or a used-up limit | nothing starts; the requester gets `worker_permission_missing`, `worker_permission_expired` or `worker_permission_used_up` with one fixed sentence; the owner sees the same code in the status |
| 2 | Codex, Claude Code and DSH | each starts a worker under a permission that allows it |
| 2 | This device, and another device of the same account | both start workers under their own permissions, with the account check of today |
| 2 | The whole run | no second running Client, no second Client ID and no second TeamUp profile; a working folder of the agent app does not count |
| 2 | A form answers inside a permission that exists | the choice narrows; no permission is created, widened or raised |
| 2 | Restart without `--worker-policy` with a valid imported permission and an eligible unsent answer | Same grant and used places. After both recovery checks, one answer, no withdrawal and no new worker turn. |
| 2 | Restart without `--worker-policy` after the permission was revoked | Zero sends or new turns. Before reconnect, end recovery locally and record the reason for the owner. Preserve any uncertainty about earlier delivery. |
| 2 | An import of today's policy file | the limits, the used places and the task keys are there; the file can start nothing afterwards |
| 2 | A take-back after an import, and then an older Client | the older Client starts nothing |
| 2 | An older Client that is already running | the new command line or app tells the owner to update it; the older Client stays as it is; it is not restarted, and no second profile appears |
| 2 | Downgrade and return | the older Client starts nothing; the new Client finds permissions, used places and task keys again |
| 3 | A permission is taken back in one room while a worker runs in another | nothing starts in the first room, and the other room's worker goes on |
| 3 | Three rooms launch at once | the same worker manager serves all three |
| 3 | The worker manager is asked what it stores, and what it is handed | no room and no permission is in it, and it is handed none; this is checked through the interface inside one process |
| 3 | Two requests in the same room for one last launch, with two free slots | one starts, one is refused, and one launch is charged |
| 3 | A refusal in step 3 | nothing is charged and the slot is given back at once |
| 3 | The permission is changed between steps 3 and 5, with the same identifier, so that it still covers the start | the start goes on |
| 3 | The same change, so that it no longer covers the start | no "go"; the launch stays charged |
| 3 | A crash right after step 3, without a link, then a retry | the retry finds the task's key, is not charged again and starts nothing; the charge without a link is retired with `worker_charge_without_link` |
| 3 | A waiting request for a new launch under a permission that was taken back or ran out | it is refused, it spends no used place, and it has to be submitted again as a new task |
| 3 | After a restart | valid permissions are back, used places stay used, and no old task runs again |
| 3 | A crash after the link and before the process identity | nothing runs; the place stays spent; no room message, exactly one line `worker_launch_without_process`, and the charge shows in the status as `spent` |
| 3 | A crash after the process identity and before "go" | the gate ends by itself; the turn is never run again; the place stays spent |
| 3 | A spent launch without a process, next to a reply mark that says `running` without a process | the two are told apart; the first sends no room message and leaves a local diagnostic, the second follows the recovery table of "When the Client ends" |
| 3 | A retry of the same task after a crash | one place is charged in all, and nothing runs again |
| 3 | A lost answer | nothing is sent twice |
| 2 | A turn has ended for certain | the device's capacity is back; the launch stays charged |
| 2 | Eight older entries without process numbers | Eight redacted lines, zero occupied slots, an eligible start succeeds. |
| 2 | Reboot, dead CLI or reused process number | Slot free in each case. No unrelated process is stopped. |
| 2 | CLI gone with unattributed children | Slot free, one redacted diagnostic, no signal to those children. |
| 2 | Matching live process or unreadable identity | Slot held in each case. Owner status identifies the turn and reason. |
| 2 | A permitted mention arrives during a turn lasting over five minutes | It waits and is answered exactly once after that turn. |
| 2 | Identical room ID on a different Server or account | No matching permission and no charge in either case |
| 2 | Verified SSH to HTTPS move | Same permission ID, revision and used places |
| 2 | Grant or import after an ordinary session | Refused. No worker designation or launch. |
| 2 | Ordinary approval or forced binding after worker use, even after removal and restart | Refused. No ordinary session acquires that installation. |
| 2 | Owner confirms first grant or import | One warning names the installation and explains permanence. Reservation survives removal. No second warning on reuse. |
| 2 | Owner declines or leaves the question unanswered | Zero writes. The installation remains available for ordinary sessions. |
| 2 | No terminal on first grant or import | Zero writes unless the owner request explicitly confirms this installation ID. |
| 2 | Concurrent ordinary approval and worker grant | At most one succeeds |
| 2 | MCP call, room message, task text, changed file, hand-edited policy or another device on the account attempts a write | Test each separately. Zero permission writes or revision changes. |
| 2 | Change a permission, then replace it with a new record | Change preserves used places. New ID starts at zero. |
| 2 | A policy file exists but was never imported | Zero starts and no permission created |
| 2 | Inspect each refusal | One fixed sentence with no limit, folder or path |
| 2 | Take back a permission during a turn | Turn ends, launch remains charged, no automatic retry |
| 2 | Change a permission during a turn | Running turn continues, next start uses the new revision |
| 2 | Eight device slots occupied across rooms | Ninth new launch gets `worker_device_full`, zero new charges |
| 2 | 128 requests waiting on one permission | Next new launch gets `worker_queue_full`, zero new charges. Other permissions unaffected. |
| 2 | A follow-up arrives with all 128 waiting places taken | One fixed reply to that event, zero turns and zero charges |
| 2 | The permission’s follow-up allowance is exhausted | One fixed reply to that event, zero turns and zero charges |
| 2 | Two eligible follow-ups wait on a full device alongside a new launch | New launch refused immediately. As slots open, follow-ups run in arrival order before any new launch and each gets one answer. |
| 2 | A permitted turn fails before saving an answer and the worker may still speak | One fixed reply, no extra turn or charge |
| 2 | Permission revoked while a question waits | Zero messages, one owner status entry naming task, event and reason |
| 2 | Task closes or binding ends before the question reaches the front | For each case, zero messages and one owner entry with task, event and reason |
| 2 | The same event returns after restart following a normal or fixed reply | Exactly one reply in total under `wake-<event>`, zero repeat turns |
| 2 | Earlier recovery is confirmed while a question waits | Owner sees the waiting question and what it waits for in `waiting`, by task and event, until the wait ends. Zero follow-up turns before release, one answer afterwards. |
| 2 | Earlier recovery ends without confirmation | One follow-up answer after release. Earlier delivery stays unknown. |
| 2 | Board recovery frees the member’s command slot | A follow-up behind a saved answer waits until the answer is settled; only the other messages proceed without waiting for a receipt. The earlier outcome stays unknown. |
| 2 | Permission revoked during the recovery wait | Immediate cancellation of the wait, zero messages, one refusal entry in owner status |
| 2 | Interruption notice still unresolved after seven days offline | Zero further notice attempts after restart. No claim of non-delivery. |
| 2 | Fixed reply arrived but the response was lost | One exact repeat confirms it. One room message for that event. The next question is answered once. |
| 2 | Initial response and all three repeat responses are lost | Free slot, reserved key, unknown delivery, at most one room reply. Next question answered once. Zero further sends after restart or reconnect. |
| 2 | Client killed after recording the refusal but before staging | Lookup finds no operation. At most one room reply and zero turns for the refusal. |
| 2 | Restart on day eight after a crash before staging | Zero submissions, zero sends, local settlement and one owner status entry |
| 2 | Lookup fails after a crash during staging | Zero new submissions until the original operation is accounted for |
| 2 | Client killed after staging but before the reference is recorded | Recover the original operation. Zero replacement submissions and at most one room reply. |
| 2 | Permission ends while the fixed reply is uncertain | Zero further sends, free slot, unknown delivery and one owner status entry |
| 2 | Receipt arrives after cleanup | Confirmed, zero sends, no change to the next operation |
| 2 | Board changes during notice recovery | Zero Board repairs, slot free, no claim of failed delivery without evidence |
| 2 | Interruption notice loses all responses | It allows at most three exact repeats across restarts. Slot free afterwards, zero follow-on notices. |
| 2 | The message about a lost answer loses all responses | It is repeated under the same key until it is settled, also after more than three repeats and after seven days. |
| 2 | Seven days offline from the refusal record | No repeats spent offline. Local cleanup frees the slot and no reconnect sends the reply. |
| 2 | Native turn reaches 15 minutes before #980 | Execution times out. Recheck queued questions before starting another turn. |
| 2 | Client shuts down with an unreviewed interactive request | Zero stored requests and zero charges. The requester can ask again. |
| 2 | Stall each wait in the deadline table | Bounded error, no late launch, ordinary sessions respond, every committed charge traceable |
| 2 | OS isolation absent | No real worker launch on any platform |
| 3 | Roll back step 3 alone | Step 2 still enforces eight slots and preserves permission usage, task keys and live work |
| 4 | Roll back step 4 alone | Limit returns to eight. No running turn is killed and excess usage blocks new starts. |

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

The same key also covers a Client that was killed after the answer was sent:
if the Server already has a message under that key, nothing more is sent, and
that is not an error. If the Server cannot be reached, the Client tries again
later. The message goes out only if the usual checks still allow it: the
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
