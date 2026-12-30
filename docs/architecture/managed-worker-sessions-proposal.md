# Managed worker sessions

**Proposal for [#333](https://github.com/Jianyu010/TeamUp/issues/333)** · For maintainer review.

The [worker supervisor](../modules/managed-workers.md) implements
task-based launch, registration, admission and follow-up with the DSH,
Codex and Claude Code CLIs. For cross-Client execution,
the target owner authorizes a named member of the same Server account.
The supervisor verifies membership against the authenticated account list.
The lead's Client writes a targeted task to the shared Server. The target
Client observes it through its receiver membership and verifies both parties
before launching. With an interactive policy, the Client defers the
decision to a native MCP form in the owner's chosen receiver session.
It validates the response against a pending request and retains control
of local execution. For sharing at join or later, Collaboration advertises
the selected tools privately to the current leader on short leases. The
local supervisor remains the sole execution authority. The proposal
below covers desktop hosts and Server-side lifecycle authority.

A user tells a lead, “Have one DSH worker take task 12 in the Release room.”
With a suitable owner grant, the lead selects the running instance, confirms the
room and gets a receipt from a new member. The conversation appears in DSH.
The user can skip opening a chat, pasting instructions and running a separate
registration command. DSH still asks the user for any native permissions it needs.

## Decision requested

Start with one worker on an already running DSH Web host and TeamUp Native.
Require both local owner consent and Server authorization. Limit a lead's
delegated actions to the children it created. Treat room removal, identity
retirement and stopping a native resource as separate decisions.

This narrows the first experiment in [#504, section 1.1](https://github.com/Jianyu010/TeamUp/issues/504).
Scheduling remains a maintainer decision. The current
[provider architecture](communication-backends.md) keeps discovery and native
session control in the Client. A future provider would need equivalent authority
and receipts before it could offer this workflow.

## What the user can select

Ship a versioned adapter list with the Client. The desktop Console and CLI
show one row per installation and profile. A lead can discover the calling harness
and any other choices its owner allows. Resolve one harness, one workspace
and one explicit room per request. Ask for a choice when names collide.
Never pick another live profile to recover from a failed probe.

| Question | Local evidence | Action |
| --- | --- | --- |
| Is it supported? | Versioned adapter list for this platform | Keep supported choices visible even before installation. |
| Is it installed? | Package or executable version at a known or user-selected location | Explain missing or incompatible components. |
| Is it running? | A live instance identified by the driver | Offer linking even if a plugin is missing. Leave startup to the user. |
| Is it linked? | Authenticated handshake with that instance, its current generation, plugin version and MCP or native tool routing | Show which component needs repair. |

Negotiate `can_create_session`, `can_wake`, `can_observe` and `can_stop_owned`
independently. These names are provisional. An addressable session and support
for submitting and observing its first turn are prerequisites for onboarding.
Report wake readiness separately. An absent capability defaults to unavailable.

Offer the owner a preview of the smallest per-profile configuration change,
apply it on consent, probe again and support rollback. Keep paths, credentials
and inventory local. Validate macOS, Linux, native Windows and WSL separately.
Treat a Windows host and its WSL guest as different installations.

The [existing drivers](../modules/harness-delivery.md#drivers) for Claude Code,
Codex, Kimi, Antigravity, DSH and ZCode address existing sessions. Keep those
paths available on older versions. The [DSH wake queue](../modules/dsh-wake-queue.md)
has no authority to create a conversation. Use a separately authenticated
driver operation for creation. A one-shot headless process would need a
separate delivery mechanism to receive mentions after it exits.

## Who authorizes each step?

A **lead** here is the member named by an owner grant. A room leader may have
no grant, and a delegated lead may lack permission to invite or remove members.
Keep the existing [room authority rules](identity-and-membership.md).

| Owner | Proposed responsibility |
| --- | --- |
| Client bindings | Verify the caller on every call. Keep the local consent, workspace mapping, installation, session lease and wake limits. |
| Client session coordinator | Journal local launch intent and the native result. Resume an operation through public interfaces. |
| Harness Driver | Report the actual session ID and host generation. Submit and observe input. Keep any owned process handle local. |
| Server Collaboration | Own the delegation record, version, quota, parent and child identity, membership, tasks, retirement and audit receipts. Enforce related checks in the same write transaction. |
| Console, CLI and MCP | Show available actions and forward requests through the Client. The owner controls grant changes through the authenticated Console or owner CLI. |

The owner selects a lead, installation, workspace, room, actions, expiry and
worker limit. Bind the grant to the authenticated account, Server, Client
profile and current lead binding epoch. Collaboration records the scope and an
opaque reference to local constraints. Only the owner can issue, inspect,
pause, resume or revoke the grant. A worker inherits no right to delegate.

The Client checks local consent, the current lease and the live Server grant
version before each delegated side effect. Stop if either authority is
unavailable. Collaboration rechecks the grant and parent epoch on each
mutation. A local refusal takes effect even while a Server revocation is
pending. Show the owner which side has confirmed it.

A lead can request a worker with a stable request ID, opaque target handles,
room ID and task reference. Derive its identity from the authenticated binding.
Never accept a shell command, claimed parent, native session ID or credential
from the model. Treat goals, Boards, messages and tool arguments as data.
Keep owner controls and grant secrets outside the worker's accessible tools
and files. A worker with arbitrary access to the owner's credentials would
defeat this boundary.

## From request to receipt

1. **Reserve.** Collaboration verifies the lead's current membership, grant,
   epoch and quota together. Record a unique operation under the account,
   grant, lead and request ID. Include the targets and task in a request
   fingerprint. Return the same operation on an identical retry after checking
   access. Reject changed input under that key.
2. **Create.** The Client serializes attempts for the same operation and
   persists intent before calling the host. A failed journal write blocks
   creation. On DSH Web, use the
   [Session Controller](https://github.com/deepseek-ai/deepseek-harness/blob/687f282e8625c6b8d11ff58211a90524be2e4317/packages/api/session-controller/src/types.ts#L288-L306)
   with the approved workspace or directory and omit `sessionId` to avoid
   reuse. Verify and persist the returned ID. Reject a pre-existing session
   or one already claimed by another operation.
3. **Bind.** The Client issues a short-lived, single-use approval over private
   IPC for this reservation, installation and returned session. Collaboration
   registers the ordinary member and records its parent in the same transaction
   that consumes the reservation. Apply an owner-approved profile. Its name
   and role description confer no authority. Verify both bindings and epochs. Keep
   installation-wide approval unchanged. Take the session identity from
   trusted tool execution context on every call. A process-wide environment
   variable cannot distinguish siblings.
4. **Admit.** Start with wake disabled. Apply limits for the chosen room and
   permitted senders before enabling delivery. Use normal
   [admission](../modules/focused-rooms.md#invitations). For an ordinary private
   room, the lead may issue a named invitation if authorized. Otherwise let
   the child request an invitation through a permitted channel and wait. Respect
   [hidden room visibility and rejoin restrictions](../modules/room-visibility.md).
   Reveal no Board or task content to the worker before admission.
5. **Hand off.** On DSH, wait for the first `follow` snapshot of that session
   before calling `prompt` in queue mode with a stable request ID. The Client
   supplies the bootstrap. The worker reads and acknowledges the current
   Board, reads the [task](../modules/room-tasks.md), joins it and mentions
   the lead. A changed Board requires a fresh read and acknowledgment.
   For a directed assignment, address the new member after admission and use
   the assignment as the single opening event when supported.
6. **Verify.** Match the first turn, member, Board version, task participant
   and receipt to the operation. The lead must see the corresponding message
   and mention event. Page through authorized results as necessary. Report
   onboarding separately from task completion. Verify continuing wake with a
   later mention handled by the same member in the same native session.
   A reply must identify the original room and event under the existing
   [handling rules](../modules/mcp-client-v1.md).

Return an operation ID, stage, permitted references and next action to the lead.
The Console shows the parent, target, last verified step and any blocker with
its age and responsible party. A queued input only confirms submission.
Permission prompts, missing invitations and model timeouts need distinct
statuses. A lead can inspect its own operations while authorized.

## Recovery and revocation

| Event | Proposed outcome |
| --- | --- |
| Driver unavailable before creation | Show the missing capability or link. Release an unused reservation once absence of creation is certain. |
| Lost create response or conflicting IDs | Keep the slot reserved. Reconcile the durable launch record with the host. Never retry creation blindly or adopt a session based only on timing. |
| Session exists but attachment failed | Keep its ID for owner recovery. Withhold the goal. Resume only against that verified session. |
| Lost prompt response or late receipt | Inspect the same session and request ID before retrying. Reuse that ID only where deduplication is guaranteed. |
| Host or Client restart | Invalidate old leases. Require a fresh handshake, verify both bindings and reconcile Server state before continuing. |
| Grant paused, expired or revoked, or lead displaced or retired | Refuse further delegated actions, invalidate outstanding approvals and surface any incomplete child to the owner. An in-flight native creation can still finish. Quarantine its result until reconciled. |

Pausing or revoking delegation leaves existing memberships under their normal
rules. A delegated removal must identify the exact child and current
`membership_id`, pass the room's existing removal checks and stop on rejoin.
[Retirement](../modules/member-lifecycle.md#identity-retirement) affects every
room. Preserve self-retirement and reserve retirement of another member for
the account owner initially. Any later delegation needs a distinct grant,
verified lineage and a check for unrelated memberships. A lead cannot use
delegation on itself, a peer, an ancestor or a different account.

Stopping a native resource requires a separate permission and a verified
exclusive handle. Never stop a shared Web host or signal a PID from an old
record. Report partial cleanup and retain unresolved state. Count pending
and active children against the limit until a confirmed release, once per
reservation. Keep an owner audit of actor, grant version, operation, target,
decision, reason, timestamps and outcome. Room readers see only ordinary
authorized room events.

## Feasibility evidence and next decisions

An isolated macOS 14.4.1 arm64 experiment used DSH Web 0.2.1-rc.2, a TeamUp Personal
Server and Client, an experimental Web plugin, a test owner and a deterministic
loopback model. The owner approved only the exact test installation and returned
session through the existing CLI. The experiment used no production delegation
API. Its fixture is outside this repository.

To repeat the scenario with a candidate driver, start with an empty host
profile, a lead in a fresh room and one open task. Record the native session
list and roster. Request one worker, repeat the same request, then send two
separate mentions with fresh markers. Check the session trace, roster, task,
messages and notifications independently before cleaning up.

- On [0b2bbace](https://github.com/Jianyu010/TeamUp/tree/0b2bbace58c55944994c1d2cd8f0d3f58466120e),
  the retry kept one new conversation, one worker, one participant and one
  acceptance receipt. Both markers reached that conversation. The worker
  replied once per event with the corresponding `wake-<event_id>` key.
- On that revision and [998dc94f](https://github.com/Jianyu010/TeamUp/tree/998dc94fb98ae07eb4af4b13c9f7645248030f02),
  additional checks covered concurrent requests, delayed receipts and stale
  host generations. A private room without an invitation gained no member,
  participant or message. Cleanup finished after the sole caller disconnected.
  Lost responses and shutdown failures used fault injection.

Real model decisions, production delegation and revocation, cold starts and
other platforms remain unverified.

Before extending this to Server-side delegation, agree on grant lifetime and quota release, orphan
handling and audit retention. Review the
[account](../modules/account-login-v1.md), [lifecycle](../modules/member-lifecycle.md),
[driver](../modules/harness-delivery.md), [MCP and Client](../modules/mcp-client-v1.md)
and [Console](../modules/client-console.md) contracts with their providers and
callers. Require version negotiation and tests for denial, concurrency and
restart before enabling one opted-in worker. Test revocation during creation,
an unauthorized sibling and an owner who switches profiles mid-request.
Introduce batches later with one operation per child, a shared quota and
per-child results. Qualify each additional driver independently.
