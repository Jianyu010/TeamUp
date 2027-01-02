# Worker launch on a local or remote Client

The Server's record of how a member came in, which marks a background worker, is specified in [How a member came in](member-origin.md).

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
dedicated dynamic installation with automatic approval disabled. Its sessions
never [join by themselves](joining.md#who-can-and-cant-get-in). Keep its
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

### When the worker journal is locked at startup

With `--worker-policy`, a SQLite busy or locked result while opening the
journal delays workers only. The Client starts, writes one redacted line to
stderr without paths or journal contents, and retries every two seconds.
Rooms and other chats continue to work. Once the journal opens, the supervisor
checks for leftover processes before it starts any worker or sends a saved
answer. No Client restart is needed.

The supervisor can read the end of the room's task history while it waits.
As on a normal start, tasks through that initial scan are history. New launch
requests after the scan wait for the journal and the usual permission checks.
Worker mentions stay `waiting` without consuming their restore time. Interactive
requests during the delay get the existing temporary `unavailable` error.

While the worker history cannot be read, an approval with `owner_decision`
returns `unavailable` and writes neither approval nor proof, `record_session_origin`
and the list of origins return `unavailable` without contacting the Server, and
the owner's `sessions` report carries `worker_history_unavailable: true`.
Ordinary approvals, rooms and other chats continue, and the CLI still permits
approval without proof.

A damaged or unreadable journal that prevents initialization at the first
attempt still stops a Client started with the option. A start that ends on a
storage error other than a lock is unchanged: it ended this way before the
claims and the lease replacement, and the person is told on stderr with the
file's name and never its folder. If another storage error appears after a
startup lock, the Client logs `journal_unavailable` once, leaves a damaged
file unchanged and retries every 30 seconds with the same waiting rules
until workers can resume without a restart.
Without the option, a failed cleanup still logs one redacted diagnostic
and the Client starts without workers.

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

`running_turns` is the number of worker turns running in this Client, including
those a `--worker-policy` start runs in step 1. A turn counts while the recorded
process is still provably its own: the number leads the recorded group with the
recorded start time. A record can outlive its process, for example while an
answer is not saved yet or an interruption is not settled, and a recorded number
can belong to a foreign process after a crash; neither is counted. A status that
cannot read the number, or that the system does not let the Client check, is
unavailable, never a count of zero. The command asks the Client's owner
interface with the operation `worker_status`.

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
  A mention that arrives before the worker is restored waits for it; see
  [A mention that arrives before the worker is restored](#a-mention-that-arrives-before-the-worker-is-restored).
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
  of a turn). A proof that could not be read stops nothing there, and it does
  not change the turn's own result or error. The turn's record is then settled
  with the turn.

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
launch, the Client checks the profile’s journal for leftover process groups.
It stops each group for which it has the proof below. The keeper provides
the first line of protection.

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
- The proof has three answers, and a proof that could not be read is no answer.
  It says "no" only where the system itself says so: the recorded numbers
  cannot be a proof at all, the process or its group does not exist any more,
  or the process has another start time, another boot or another group. On
  Linux the boot is compared first, so another boot is a "no" even if the
  process cannot be read. Every other end of a read is unreadable: too many
  open files, no permission, a broken or empty answer, a library that cannot
  be loaded. The Client stops nothing on an unreadable proof and keeps the
  entry like one whose stop failed.
- A turn that was interrupted is never run again, and it still counts against
  the launch budget.

**Who may receive an interruption notice.** When reserving a task, the Client
also saves three nullable text fields in the same `launches` row. It records
the installation’s `harness_instance_id` in `install_id`, the room ID in
`room_id` and the lead’s member ID in `lead_id` (the approved requester
for a shared worker). The policy digest in `grant_id` still governs the
launch budget.

Before each send or retry, the installation, room and lead must all match
the loaded policy, including the required consent for a shared worker.
Only the loaded policy decides. A direct grant requires its lead to match
`lead_id`, regardless of earlier consent or a quota change. For `ask` and
`on_join`, consent must match the loaded digest. Even a quota change
invalidates earlier consent. Without current consent the Client settles
silently and writes one redacted line to stderr. The usual member and
open-task checks still apply.
If any ID is missing or differs, the Client sends nothing. It never infers
the origin from a matching digest or fills in missing IDs from today’s policy.
These checks govern only the notice. The process proof above applies to
every entry, even when no notice is allowed.

**A stop that failed.** If stopping a proven group fails and the proof still
holds afterwards, the entry keeps its process record, its reply link and its
running mark, whatever its three IDs are. The same holds when a proof could
not be read, at the first proof or at the second: nothing is stopped, and the
entry stays as it is. Each start writes one redacted line to stderr, and the
next start of the Client tries again. Until a start settles the entry, the
worker takes no new turn and the lead gets no notice. Ending the Client or
withdrawing the policy does not clear such a record either. If the group is
gone, because the system says so or because the proof no longer holds after
the failed stop, the entry is settled in the same start like every other
entry, with the notice if it is allowed.

For an entry missing any of the three IDs, settle that entry locally after
the process check. Clear the process record and reply link and mark its
running replies `blocked` in one transaction. Write one redacted line to
stderr. The launch still counts. A worker interrupted on a follow-up can answer new
mentions after the usual checks. An interrupted first turn ends the worker. Keep a complete record for a different installation
or room. In the same installation and room, a different lead means silent
settlement. Complete records that reach the notice check follow normal
settlement.

**What the lead sees.** A turn that was interrupted by the end of its Client
sends no reply. When the checks above pass, the next Client that finds the
interrupted turn in its journal tells the lead in the room, as the worker's
member: `TeamUp · the worker for task #N was interrupted when its Client
stopped. This answer will not come.` The task stays open for the lead. The
message names the task and nothing else: no path, no process number, no error
text. Once the Client settles the interruption in the journal, starting it
again sends no second notice.

- *First turn, and the worker has its member:* the message goes out under the
  key the result would have had, `worker-<task>`, and mentions the lead, like a
  result.
- *A later turn that was answering a mention:* the message goes out as the
  answer to that mention, under `wake-<event>`. The worker can still answer
  later mentions, so this says only that this answer will not come.
- *No member yet,* for example during the identity probe: nobody can speak for
  the worker. Only a redacted line on stderr shows it.

**When the first turn ends with the Client ([#1095](https://github.com/Jianyu010/TeamUp/issues/1095)).**
After checking for leftover processes, the supervisor never restores or repeats
an ambiguous `starting` launch. A saved answer follows its own delivery rule.
For a recorded first-turn process the interruption notice above is the only
message. Without a process record the first answer may already be in the
room. In that case the worker tells its lead once under `ended-<task>`:

> TeamUp · the worker for task #N ended when its Client stopped. If its answer isn't above, it will not come. It can't answer further messages. Please create a new task.

This separate message requires the same installation and policy, the worker's
binding, current authority, and an open task with the worker as a participant.
For a pre-keeper launch without origin fields, the exact grant and any required
saved consent identify the requester, who must still be the task creator.
This does not authorize an interruption notice for a process with missing
origin fields. Without a member, only a redacted diagnostic is possible.

After the notice is settled, the journal records the launch as `ended` and
closes its queued and running replies in the same transaction. The task stays
open and the launch still counts. The Client keeps the session only to mark
waiting and later mentions `failed`, including after another restart. It never
starts another turn or sends a separate refusal for those mentions.
If permission is withdrawn or expires during the first turn, the supervisor
records the launch as `ended` when it stops the worker and applies the same
mention rule without sending a Client interruption notice.

**Delivery limit.** A finished answer follows
[its own rule](#a-finished-answer-is-delivered) and never leads to this notice.
What remains is an answer that an older Client was sending without saving it.
The Server may already have it, or the local queue may still hold the request
without a receipt. A `conflict` on the same key does not distinguish those cases.
The supervisor writes `interrupted_conflict` to stderr, sends nothing else
and settles the interruption locally. The lead may receive neither the answer
nor the notice. An unresolved request can block later messages from that
worker in the same room even across reconnects. A new task with a different
worker member has its own queue.
A running mark without a process and without a saved answer comes from an older
Client. It can precede launch or follow delivery, so at startup the Client retires these marks one task at a time, writes one
neutral `running_without_process` line to stderr per task and sends no notice.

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
settles the notice. The task stays open and later answers can proceed.

The message goes out only if the usual checks still allow it: the
policy, the member and the open task. If they do not, the Client sends nothing
and leaves a redacted line on stderr.

**What isn't covered.**

- A child that leaves the process group on purpose, for example by starting a
  new session, stays outside this rule, as above.
- A Client that is killed after the journal entry and before the CLI starts
  leaves at most the gate program, which ends by itself within 2 seconds. The
  next Client finds the entry and checks whether it may notify the lead.
- A Client and its keeper that are killed at the same moment after "go" leave
  the group running until a Client starts again, which then has a record to
  check. The 2 seconds do not hold there.
- If the CLI itself has also ended by then, its remaining children can no longer
  be proved to belong to the turn, and they are left running. A redacted line on
  stderr says so.
- The lead learns nothing until a Client of the installation starts again.
- Windows has no worker supervisor.

**Older journals and Clients, and going back.**

A new Client adds the three nullable identity columns to an existing journal.
Earlier rows keep nulls. Older Clients can read the journal and ignore these
columns. Rows they insert also have nulls.

| Journal entry | What happens on restart |
| --- | --- |
| Before the keeper, without a process record | There is no group to check. An unfinished first launch with a member gets the separate end message above when authorized. There is no process interruption notice. |
| Process recorded with any ID missing | Check the process and settle silently as above, even under the same policy. |
| All three IDs recorded | A new Client applies the rules above. An older Client follows its existing rules for process records and notices. |

An older Server is unaffected. Downgrading the Client requires no journal
conversion.

**Names for the code and the tests.** The journal records `install_id`, `room_id`
and `lead_id` at reservation and `pid`, `pgid` and `started` before "go".
All six columns in `launches` are nullable. The keeper is a new module, `teamup_harnesses.keeper`, started by
`teamup_harnesses.workers.run_turn` as `python -m teamup_harnesses.keeper`; the
gate is the same module started with `--gate`. An older Client ignores the added
columns if it predates the keeper.

The nullable `launches.reply_event` links a mention to the recorded process
number and start time. An older entry missing any origin ID is settled
without a notice after the process check, subject to the stop failure rule above.

| Journal on return | Recovery |
| --- | --- |
| Process and link match | Report the linked answer. Retire other running marks with a redacted diagnostic. A Client from before #970 can leave such marks without recording a new process. |
| Another process replaced the linked one | Disregard the stale answer. Report the sole remaining running answer, if any. Never guess among multiple answers. |
| Process without a link | Use a single running reply, or the initial turn of a starting worker with no running replies. Retire ambiguous marks with a redacted diagnostic. |
| No process | Retire stale running marks per task as described under Delivery limit. |

The Client skips malformed records individually and logs a redacted
diagnostic. A failed signal is never reported as a successful stop.

### A finished answer is delivered

A finished answer was lost if the Client ended while sending it, the
connection broke, or the Server was away or the Board changed just as the turn
ended ([#1003](https://github.com/Jianyu010/TeamUp/issues/1003)). Now the
Client saves the answer first and repeats the same message until it is settled.
The turn itself never runs again.

**Save.** When a turn has its answer, one journal write saves the exact message
with the lead and the time, clears the process record and, for a first turn,
marks the worker `active`. Nothing is sent before that write. From then on the
turn is finished: no interruption notice goes out for it. If the write fails,
for example because the disk is full, the Client keeps the answer in memory and
repeats the write every 30 seconds while it runs. Later mentions for this worker
wait. Only if the Client ends before the write succeeds does the turn count as
interrupted. The journal holds one saved answer per task. A later turn of the
same task does not start until the first answer is settled, so two answers of
one task are never in the journal at the same time.

**Restart.** When the journal opens, even after a lock clears, the Client
claims all validated worker sessions before it judges a saved answer or its
failure notice. In the same step, the Client replaces any fallback lease
loaded for a claimed session with the managed worker lease and removes the
saved fallback. The saved leases are replaced all together or not at all: a
step that fails leaves them as they were. Until the journal identifies which
sessions belong to the supervisor, mentions for that installation stay
`waiting` and cannot go to a fallback driver. Other installations continue
as usual.

Each worker can send without waiting for another worker's
network checks. A session that is still being restored has not refused the
answer. Only confirmed delivery or a final reason listed under *Give up*
ends recovery.

**Send.** Before every attempt the Client checks the policy and any required
consent, the bindings, the worker's and the lead's membership and the open
task, and acknowledges the current Board. Installation, room and lead must
match as for an interruption notice. Then it sends the saved message
under the usual key, `worker-<task>` or `wake-<event>`. If a check or the send
gets no answer, or the outcome is unknown, the Client repeats all of it after 30
seconds, also after a restart. The queue and the Server recognize the repeated
request, so the lead gets the answer once. Later mentions for this worker wait
until the answer is settled. Other workers continue.

**Settle.** When the answer is confirmed, one write marks the turn as answered
and deletes the text.

**Give up.** The Client stops, deletes the text at once and writes one redacted
line to stderr in these cases:

| Reason | What the lead sees |
| --- | --- |
| The permission is withdrawn, the task is closed or the lead has left | Nothing |
| The Server refuses the answer for good, the queue reports `can_retry: false` without a confirmation, seven days have passed since the turn ended, or an older Client ran a later turn for this worker | One message that mentions the lead: `TeamUp · the answer for task #N may not have arrived. Ask again if you don't see it.` |

The message has its own key, `answer-<task>` for a first turn or
`answer-<event>` for a mention, and follows the checks and retries of the
interruption notice. If it cannot be delivered either, one redacted line on
stderr names the task number, and the owner has to tell the lead. The worker can
still answer later mentions.

The queue gives the answer up first. Only then does one journal write delete the
text and note, without it, that the message is due. If the queue reports that the
answer was confirmed, the turn is settled instead and no message is due. If the
Client ends in between, the next start finds the answer still in the journal,
gives it up again and gets the same result. The note needs no time limit. A
restart neither loses nor repeats the message.

**Where the text is.** The answer lies in a table of its own in the worker
journal, `<socket>.workers.sqlite3`, and while it is being sent also in the
[room command queue](room-sync.md#giving-up-a-workers-answer-1003). Both files
are private to the local account and overwrite deleted text (`secure_delete`).
Another program with that account's rights can read them, including a worker
([#1008](https://github.com/Jianyu010/TeamUp/issues/1008)). The text never
appears in a log, on stderr or in a status. The lead's local notification store
keeps a preview of the posted message, up to its first 140 characters, in
`<socket>.notices.sqlite3` for as long as that notice exists; that file is
private to the local account too and does not overwrite deleted text.

- Every start of a Client with this rule deletes, in both files, the text of
  settled answers and of answers older than seven days, with or without
  `--worker-policy`. Without the option, an answer that is too old is given up
  in the same order: the message stays due, and one line on stderr says so. The
  next start with the option checks as usual and sends it. If the task is closed
  by then, nothing is sent.
- If a storage error interrupts startup cleanup, the Client stops that cleanup
  pass, writes one redacted diagnostic to stderr and continues starting, with
  or without `--worker-policy`. The error never counts as delivery. The journal
  keeps unfinished entries for cleanup at the next start.
- A Client started without `--worker-policy` has no permission to send. It
  leaves younger answers in the journal for a later start with the option.
- If no such Client starts again, nobody deletes the text. Copies of the profile
  and the worker app's own history are not covered.

**Older journals and going back.** At its first start with
`--worker-policy`, a new Client adds the table to an existing journal, whatever
its age. Without the option it leaves a journal that has no such table unchanged. An older Client ignores the table: it neither sends
nor deletes the saved answer, and it treats a copy in the queue by its own rules.
When a new Client returns, it continues with the saved answer as above, whatever
mark the older Client left on that turn.

**Limit.** An answer that is in the queue and was never sent can go out when the
Client reconnects, before the supervisor has checked the permission again. The
Server still checks the member.

| Situation | What must be seen |
| --- | --- |
| The Client is killed while it sends an answer the Server never received | After the restart the lead has the answer once and no interruption notice. The next mention is answered. |
| The same, but the Server had received it | Still exactly one answer and no notice. The next mention is answered. |
| The connection breaks during the send and the Client keeps running | The lead gets the answer once, without a restart. |
| The Server is away, or the Board changes, just as the turn ends | The lead gets the answer once. The turn ran once. |
| Two restarts during an outage | One answer after the Server returns. A later mention waits and is then answered. |
| The Client is killed before the answer is saved | The interruption notice as today, and no answer. |
| The journal cannot be written when the turn ends, and can be again later | Nothing is sent before the write succeeds. Then the lead gets the answer once and no interruption notice. A later mention waits and is then answered. |
| Before the next attempt the permission is withdrawn, the task is closed or the lead leaves | Nothing is sent, except under the limit above. The text is gone from both files and stderr has one line. |
| The Client is killed while it gives an answer up, after the queue and before the journal write | After the restart the Client never sends the answer, and the lead gets the message above once. The lead may already have the answer if it reached the Server without a confirmation. If the Client has the confirmation, there is no message. |
| The Server refuses for good, the queue cannot repeat the send, or seven days have passed | The lead gets the message above once, also across a restart. The text is gone from both files. The next mention is answered. |
| The Client starts once without `--worker-policy` | Nothing is sent, except under the limit above. A younger answer is kept and delivered once at the next start with the option. |
| The Client starts without `--worker-policy` after the seven days, and later with the option | At the first start the text is deleted from both files, nothing is sent and stderr has one line. At the later start the lead gets the message above once, or nothing if the task is closed by then. |
| A journal from v0.5.3 is updated, a Client is killed while sending, v0.5.3 opens the files, and the new Client returns | The table exists, and v0.5.3 starts normally. The answer arrives once. If v0.5.3 ran a later turn, the lead gets the message above instead. |

### A mention that arrives before the worker is restored

The Client delivers waiting mentions as soon as it connects, while the
supervisor is still taking its workers back. In
[#1041](https://github.com/Jianyu010/TeamUp/issues/1041) a mention that came
first found no active worker, was refused and was recorded as `failed`. That
state is final, so nothing tried again when the worker was back a moment later.
Only background workers are affected; a chat a person opened keeps its existing
states.

**Not restored yet is not a refusal.** While the journal still holds the worker
and the Client has not finished its attempt to take it back, the mention waits.
The Client records it as `waiting`, never as `failed`, and offers it again as
soon as the worker is restored. It is then delivered once, and the mentions for
one worker are delivered in the order they arrived. A waiting mention keeps its
place among that worker's mentions, holds no dispatch slot and no room-command
slot, and never holds up a mention for another session.

**A real refusal stays final.** A mention is refused as today when there is no
permission, the follow-up limit is reached, the notice is of the wrong kind, or
the journal records the worker as ended: the state is `failed`, nothing new goes
to the lead, and the next mention is judged on its own. A real refusal is
decided without waiting.

**How long a mention waits.** The wait ends with the first of these.

- The worker is restored: the mention starts it, once.
- The mention is refused for a real reason: it is final, and nothing is sent to
  the lead.
- The worker's task has ended: the mention gets a final state.
- The Client has given the worker up: the mention gets a final state. It gives
  a worker up when the record is invalid, the policy no longer allows it, or
  the controller's or the worker's binding, membership or account proof no
  longer matches the record.
- The wait has lasted 30 minutes: the mention gets a final state.

The 30 minutes count only while this Client runs and is connected to the
Server. A Client start begins them anew, and at a start the attempt to restore
the worker comes first: a mention read before the worker is back waits for that
attempt. Only the first restore call of a start is protected from the deadline,
while it runs and until it has an outcome, and that call may run for at most
five minutes. A first call that succeeds late, within those five minutes, still
starts the mention once, without a notice. When the five minutes pass without an
outcome, and after every temporary error, the protection ends: the connected
time between the retries counts toward the 30 minutes, and the Client checks
the limit before it starts the next retry. When the limit is reached, the
mention gets its final state and one notice, if the policy, the member and the
open task still allow it. Nothing starts for that mention later, even if the
worker comes back, and mentions that arrive after that are judged on their own.
A mention can wait through several Client runs, and each run gives it the full
limit. A Client that is not running, or not connected, decides nothing and
consumes none of the limit.

**What the requesting lead sees.** While the mention waits, the lead sees
nothing. When it is delivered, the lead finds the worker's answer under
`wake-<event>` as today. When the wait ends with a final state, the Client tells
the lead in the room, as the worker's member, under the same key and mentioning
the lead like a result: `TeamUp · the worker for task #N will not answer this
mention.` The message names the task and nothing else. It takes the answer's
place, so the Server records the mention as handled and the mention can never
start a turn later. A mention refused for a real reason while it waits gets no
such message: the refusal stays silent, as today, and nothing goes to the lead.

The notice follows the same delivery limit as the interruption notice. A send
that cannot reach the Server, or whose outcome is unknown, is retried under the
same key after rechecking authority; later answers for that task wait for
settlement, and retrying never restarts the worker. A definitive block ends the
retries, records a redacted reason and frees later answers for that task. No
notice goes out under another key.

After a restart the Client checks the original sender's open room command
before letting later answers proceed. This also works for existing journals.
It recognizes only the matching notice, with its original text, recipient and
key. A mention can have a notice even if the worker never took the mention
and there is no reply record. If the Client rejected the process record,
it still checks for that notice. Settling it never makes the process record
valid or restores the worker. Later notices for the same task wait their turn.
The same rule covers the worker's first-turn
notice and the controller's failed-launch notice. A pending ordinary answer
remains an answer. Recovery checks authority again before each attempt and
ends on refusal without holding the worker or starting another turn.

An explicit withdrawal or expiry of the policy, loss of wake permission,
membership or task participation, a closed task or a changed lead ends the
notice permanently. Restoring permission cannot revive it. A failed read,
timeout, unavailable service, local I/O or database error, or incomplete
response cannot prove withdrawal. Keep the notice open and retry the same
checks and operation when available.

On definitive loss of authority the room queue waits for any send in progress
and closes only the matching notice. The sender, room, full message including
its key and recipient, operation ID and attempt must still match. A receipt,
a later attempt or a different answer is left alone. An uncertain outcome
stays unknown. Closing frees the queue for later messages across restarts.

The message goes out only if the usual checks still allow it: the policy, the
member and the open task. If they do not, the Client sends nothing, leaves a
redacted line on stderr and keeps the final state locally. A task that has ended
is such a case. A refused notice is never replaced by a message under another
key. The final state does not depend on the notice: a mention that got it is
never offered again, whether or not the lead was told.

**A mention the worker has already taken.** The journal's record for the task
and event is the proof that the worker took a mention, and it is written before
the turn starts. A mention with such a record never starts a second turn, and
the Client never writes a second record for it. After a Client crash the record
decides. A mention whose turn never started resumes once, as today. A mention
whose turn was running when the Client ended stays interrupted, counts against
the budget and is reported to the lead under `wake-<event>`. An answered
mention is done.

**When the Server is away as a turn begins ([#1057](https://github.com/Jianyu010/TeamUp/issues/1057)).**
A worker can have taken a mention and still be waiting to start its turn.
Before starting the CLI, the Client confirms the worker's permission, the
open task and the mention with the Server. If a check gets no answer, the
mention keeps its place as `queued`. This includes a binding the Client cannot
confirm during an outage. On every retry the Client starts all checks again,
including the policy, consent where required, bindings, room, lead, Board,
task and original mention. No earlier answer authorizes the turn. Nothing
starts until the whole check succeeds. Later mentions for this worker wait
in order. Other workers continue.

The same 30-minute limit above applies. The clock starts with the turn's own
first check that gets no answer. Waiting behind another turn doesn't count.
Only time connected to the Server counts. A missing answer while connected
consumes that time. A disconnect
pauses the clock. A retry does not reset it. At the limit the Client makes
the turn final before attempting the same unanswered-mention notice under
`wake-<event>`, with the same authority checks and delivery limits.
If the queue reports an unknown outcome with `can_retry: false`, a pre-start
check ends the turn immediately as at the limit (including an admitted first
turn), and a notice with that outcome ends its retries and frees later turns.
A real
refusal, withdrawn permission, a finished task or an ended worker stops the
wait immediately and silently. Client shutdown stops the wait immediately
too. A new Client may resume a still-queued turn once after fresh checks,
with the clock starting anew.

**The first task turn ([#1062](https://github.com/Jianyu010/TeamUp/issues/1062)).**
After session approval, the Client records the launch as `queued` and clears
the probe's process record in one transaction. Registration, room join,
reading and acknowledging the current Board, and task join are the first
checks of this turn. They share its 30-minute clock. A new Client may resume
this queued turn once under the same restart rule. An ambiguous `starting`
row never suffices. Mentions wait behind the first turn, including after
restart. Never repeat the probe or approval. Keep one worker, one member
and one budget slot for the request.

The Client saves the registered member and its binding epoch together in
the queued launch before setting wake permission for the room and the lead.
If interrupted before that save, it registers the same session again to
recover the same member. A save that fails is made again with the next try
of the launch. A saved epoch does not prove that permission was set.
On each restart that resumes a queued first turn, the Client rechecks authority
and the worker binding, then sets wake permission again. A temporary failure
to set it retries under the same checks and time limit. Once the first turn
has started, restoration and follow-up turns respect the owner’s current
permission and never set it again.

Recheck permission before each retry. Repeat the unanswered call itself
with the same credential and keys, even when its effect is visible, to
release its place in the [queue](room-sync.md). Never restore a removed
member. A real refusal ends the launch immediately except for the existing
authorized invitation path after a confirmed `forbidden` on room join.
Its reason goes only to stderr.
Silence cannot trigger an invitation.

**A failed read is no refusal.** While the launch is `queued`, a failed read
or write of the Client's own saved data, the consent or the journal, leaves
it `queued`, in the restore pass and in the launch itself. Nothing is
recorded as `blocked` and nobody is told. The launch is tried again under
the same checks and the same 30-minute clock; a retry does not reset the
clock. Other workers are restored and new tasks are still taken, also when
one row can never be read again: that row is tried again by itself on the
next pass. Only errors of the Client's own saved data count. A missing
program, a missing working folder or any other error ends the launch as
before. Known refusals stay silent and final. After the start was recorded,
nothing ever starts a second time, and a failed save of the start follows
the launch failure rules. If the journal cannot be written while the launch
records its ending, the launch stays `queued` and this Client keeps trying
to record that ending.

A question that waits for its worker goes on waiting, under the same clock
and the same limit, while that worker's row has no outcome yet or its
consent cannot be read. A real refusal stays as it is.

At the limit a worker is admitted only if every one of these calls has been
answered: it has a member identity, belongs to the room, has acknowledged
the current Board and participates in the task. An effect that is visible
without its answer doesn't count.
The task stays open. Record the outcome before reporting it.

- **Admitted.** The launch becomes `active`. Subject to the usual checks,
  the worker mentions the requesting lead under `worker-<task>` with
  `TeamUp · the worker for task #N could not start its first turn.`
  The first turn stays closed. Later mentions may start their own turns.
- **Never admitted.** The launch ends permanently as `blocked`. Show the
  owner the task number and a redacted reason on stderr. If authorized,
  the original controller posts `TeamUp · the worker for task #N could not launch. No answer will come.`
  once under `worker-<task>` and mentions the requesting lead unless it is
  that lead. A lead's own post [wakes nobody](client-server-v1.md#transactions-and-errors).
  In that case or if delivery cannot be confirmed, direct the owner to
  tell the lead's session.

If the Client's queue reports that an unanswered call can no longer be repeated, the launch ends at once like a worker that was never admitted.
If the Board changes while a task join is unanswered, the controller reports
the failed launch immediately under the same rule.

**When retries stop.** The Client commits the gate's process identity
and the turn's start together, before it sends "go". For a mention this
transaction links the event and changes `replies` from `queued` to `running`.
For the first task turn it changes the queued launch to the existing
`starting` state with its process record. From that commit onward the turn
can never start again, even if the Client stops before "go". The gate still
waits at most two seconds. A failed or late save or a broken "go" pipe
follows the launch failure rules above and never triggers a Server retry.
A finished answer that cannot be sent follows
[its own rule](#a-finished-answer-is-delivered).

**After a Client crash.** A mention that was waiting is still waiting: the local
state and the Server's unprocessed mention both survive, the next Client
attempts to restore the worker before it offers the mention, and the 30 minutes
begin anew. A mention the journal records is taken, as above.

For a managed worker's mention the journal record comes first and the delivery
state after it, and the attempt mark is not written for this kind of session. A
Client that ends before the journal record leaves the mention `waiting`: the
worker never got it, and it is offered again. A Client that ends after the
journal record and before the delivery state leaves the mention `waiting` too,
and it is offered again. The journal has one record for each task and event, so
nothing starts twice, and the record decides the delivery state: a record that
is queued, running or answered means the worker took the mention, and a record
whose turn was interrupted leaves the mention final. What an older version left
as `submitting` or `unknown` stays closed, as today, so nothing old starts by
surprise.

**Mentions an older version recorded as `failed`.** They stay `failed`. The
update migrates nothing and a final state is never offered again, so nothing old
starts by surprise. A mention an older version left undecided was not refused
and follows this rule like any other waiting mention.

**Older Clients.** Waiting for restoration and queuing a first launch require
no Server changes or additional journal columns. Separately, the
[interruption notice](#when-the-client-ends) adds three nullable columns
to `launches`: `install_id`, `room_id` and `lead_id`. Client v0.5.3 reads
only the columns it knows and leaves these three null on insert. It restores
only `active` launches, so it does not resume a first launch in the new
`queued` state. It can still refuse a mention that arrives before its worker
is restored and handles a `waiting` mention as before.

### Simple use cases

Each line says what must be seen. The tests come from these.

| Situation | What must be seen |
| --- | --- |
| A turn ends normally, with an error, by cancellation or by timeout | as today: the group is stopped, the CLI is reaped, and the turn does not wait for a writer that left the group |
| The Client is killed with `SIGKILL` while a turn runs | the whole process group of the CLI ends within 2 seconds, without starting the Client again |
| The same, and the CLI has already ended while a child stays in its group | that child ends within 2 seconds as well |
| The Client starts again after such a kill and the notice checks pass | no process of the old turn is left; the interrupted turn is not run again; the lead finds the interruption message in the room; the launch still counts against the budget |
| A new Client finds a journal entry whose process number now belongs to another process | nothing is stopped; a redacted line is on stderr |
| Several turns run at once and the Client is killed | every group ends within 2 seconds; no other turn's pipe keeps a keeper waiting |
| A signal goes to the Client's whole process group | the keeper survives; the CLI's group ends within 2 seconds |
| The gate becomes the CLI | the process number, the process group and the start time are the same before and after; the CLI holds only its stdin, stdout and stderr |
| The keeper is killed before the record | the gate ends by itself within 2 seconds; the CLI never runs; nothing else is stopped; the turn is not run again by itself |
| The Client is killed before the record | the gate ends by itself within 2 seconds; the CLI never runs; nothing else is stopped; the turn is not run again by itself |
| The journal write fails | The gate receives no "go" and ends by itself within 2 seconds. The CLI never runs. Nothing else is stopped. A redacted line appears on stderr. The lead receives neither a reply nor an interruption notice. The task stays open. |
| The journal write succeeds after the gate’s 2 seconds have elapsed | The gate does not wait longer. The Client sends no "go" to an ended keeper. The CLI never runs. The turn fails with `Worker turn was not started` instead of `BrokenPipeError`. The Client clears the process record, counts the launch and writes one redacted line to stderr. That line contains the fixed text `Worker turn was not started` and no private details. If writing "go" fails because the gate has already ended, the same outcome and stderr text apply. As for a failed write, the lead receives neither a reply nor an interruption notice. The task stays open. |
| The keeper is killed after the record | the turn ends as failed; the Client stops the CLI's group with the recorded proof, or the gate ends by itself if "go" had not been given |
| A journal entry from an earlier policy, or from a launch that never became active | the same proof is required; nothing is stopped without it |
| An origin ID is missing and cleanup succeeds | Settle without a notice. The worker can answer a new authorized mention. |
| An origin ID is missing and stopping a proven group fails | Keep the record for the next start. Send nothing. |
| The loaded policy requires consent and only the quota changed | Settle without a notice and write one redacted line to stderr. |
| First turn interrupted, and the notice checks pass | the lead finds a message under `worker-<task>` that mentions the lead |
| A later turn interrupted while it answered a mention, and the notice checks pass | the lead finds the answer's place taken under `wake-<event>`; later mentions can still be answered |
| A turn interrupted before the worker has a member | nothing is sent; a redacted line is on stderr |
| The Client was killed after the answer was sent | nothing more is sent, and that is not an error |
| The Server cannot be reached when the message should go out | the Client tries again later |
| A new journal read by an older Client | the older Client ignores the added identity columns and can still read its usual fields |
| A child that left the group on purpose | it keeps running, as today |
| A journal from before the keeper | there is no process record to act on |
| The same situations on Linux | the same answers and the same 2 seconds |
| A mention arrives while the Client is taking the worker back | the mention is not refused, and the worker's answer appears in the room once |
| Two mentions arrive before the worker is restored | the older one is answered first and the newer one after it, each exactly once |
| A mention waits for one worker while other sessions receive mentions | the other sessions' mentions are delivered without waiting for it |
| A mention waits while the Server is away | it keeps waiting, and none of the 30 minutes pass while the Client is not connected |
| The Client was stopped, a mention arrived, and the Client starts again | the Client attempts to restore the worker first, the mention is delivered once, and the 30 minutes begin anew |
| The first restore call of a start succeeds late, within its own five minutes | the mention is delivered once and the lead finds no notice |
| A real refusal is found while a mention waits: no permission, limit reached, wrong kind, worker ended | the mention is final, the lead receives no message, and the next mention is judged on its own |
| Temporary errors repeat while the Client is connected until the 30 minutes are reached | the lead finds one message under `wake-<event>` that names the task and says the mention will not be answered, and nothing starts for that mention later |
| The Client has given the worker up while the policy, the member and the open task still allow a message | the same message, and the mention is never offered again |
| The worker's task has ended while a mention waits | nothing is sent to the room, the mention is final, and a redacted line is on stderr |
| The policy or the member no longer allows the message | nothing is sent, the mention is final, and a redacted line is on stderr |
| The final message cannot reach the Server, or its outcome is unknown | the Client rechecks authority and retries the same message under the same key; nothing goes out under another key; the mention stays final |
| The final message is blocked for good | the Client stops retrying, writes a redacted reason to stderr and lets later answers for that task proceed; no alternate key and no worker restart |
| The worker took a mention and the Client ends before the turn starts | the mention resumes once and is never run a second time |
| The worker took a mention, its turn was running, the Client ends and the notice checks pass | The turn still counts against the budget. The Client never replays the mention. The lead finds the interruption message under `wake-<event>` |
| The Client ends before the journal records the mention | the mention is still `waiting`, the worker never got it, and it is offered again |
| The Client ends after the journal record and before the delivery state | the mention is still `waiting` and is offered again, and the journal's one record for the task and event means nothing starts twice |
| A mention is offered again while the record's turn is running | the record decides: the mention counts as taken, and no second turn starts |
| A mention an older version left as `submitting` or `unknown` | it stays closed, as today, and nothing old starts |
| A mention an older version recorded as `failed` | it stays `failed` and nothing starts for it after the update |
| A mention an older version left undecided | it waits like any other waiting mention and is delivered once when the worker is restored |
| An older Client reads the state | it behaves as before and can still refuse a mention that arrives before its worker is restored |

Use a trusted, dedicated workspace and OS account. Native tools run with the
local user's rights and their own permission settings. A separate HOME is
configuration isolation, not an OS sandbox. Model replies are shared with
the entire selected room. Never enable this for a room or workspace whose
contents the owner would not authorize the harness to process.

### Restart examples for an interrupted turn

- Only the quota of a direct grant changed. The same installation, room and lead still qualify,
  the worker has its member and the task is open. The lead gets one notice.
  After settlement, a further restart sends nothing.
- The installation differs, or the same installation loads a different room
  or lead. No notice goes to either room or lead. A proven group is still
  stopped. An unproven group is left alone.
- A Client reads an older entry without an installation ID. Even if the policy
  digest matches, it settles the entry silently after successful cleanup.
  After a downgrade the older Client can
  still read the journal. On upgrade, entries inserted during the
  downgrade lack IDs and follow the same silent settlement rule.

### Examples of a turn waiting to start

- The Server goes away during a single mention's checks or as the second
  mention reaches the front. On return the worker answers each once, in order.
  Another worker can answer throughout.
- A retry finds a new lead, a closed task or withdrawn permission. The
  old turn ends without a prompt or notice to either lead.
- An hour offline uses none of the limit. Thirty connected minutes without
  confirmation end the turn. If authorized, the lead gets one notice under
  the answer's key. A later recovery cannot start that turn.
- The Client stops after queueing the first turn or while a mention is queued. The next
  Client rechecks and starts the waiting turn once. If the process record
  already committed, it never starts the turn again.
- A save finishes after the gate expires. The CLI never runs and the fixed
  diagnostic is logged. No startup retry or extra notice follows.

### Registration and admission examples

- A public or invite-only room loses each reply in turn. Repeating the
  original calls leaves one member, one worker and one answer.
- A restart during registration or task join resumes the same queued turn.
- A private room's first refusal is lost and the queue rules out retry.
  The controller reports failure immediately. No invitation follows.
- A removed member stays out even after an invitation. A finished task
  ends the wait in silence.
