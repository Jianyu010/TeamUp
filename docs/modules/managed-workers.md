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
- Each POSIX turn owns a process group. The adapter stops that group and
  reaps its direct child on exit, cancellation, error or timeout. A child
  that leaves the group, for example by starting a new session, can keep
  running. It cannot keep the turn or Client shutdown waiting for stdout
  EOF. A successful CLI exit allows up to 500 ms to collect pending output.
  The adapter accepts only a complete, valid native result.

Use a trusted, dedicated workspace and OS account. Native tools run with the
local user's rights and their own permission settings. A separate HOME is
configuration isolation, not an OS sandbox. Model replies are shared with
the entire selected room. Never enable this for a room or workspace whose
contents the owner would not authorize the harness to process.
