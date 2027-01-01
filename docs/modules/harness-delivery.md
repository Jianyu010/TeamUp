# Harness Delivery Design

**Status: Partially implemented.** The session registry, session attachment and approval, wake permissions, Claude Code, Codex, Kimi, Antigravity Desktop, DeepSeek Harness Desktop, and ZCode Desktop adapters are implemented under [MCP–Client v1](mcp-client-v1.md#session-attachment) and have automated acceptance coverage. Codex correlates queued messages and turns by event identifier. Per-minute rate limiting remains pending. This work is the second step of [issue #11](https://github.com/Jianyu010/TeamUp/issues/11). See [MCP–Client v1](mcp-client-v1.md#desktop-notifications-and-delivery-state) for the implemented desktop alerts and delivery states.

The wake texts for a message from another session of the owner's account are specified in [Same-account orders](same-account-orders.md).

## Goal

When A mentions B and B's owner permits wake, B's specific session receives the request within seconds and handles it like a cross-session message. The Client stores one local notice per event. After a transfer, it can wake the successor again for an unhandled event. If wake permission is missing, the session is offline, or the delivery outcome is unknown, the agent can check `teamup_notifications`. The Client configuration controls desktop alerts, which default to off on macOS.

Direct messages use the same physical harness dispatch boundary with a recipient-owned sender policy (disabled by default, named senders or explicit all-senders opt-in) and a private DM prompt. The desktop alert identifies the sender without a body preview. See [Direct Messages](direct-messages.md#notifications-and-reconnection).

```
A's session ─send_message─▶ Server ─SSE signal + inbox─▶ B's Client
                                                           │ 1. member_id → session registry
                                                           │ 2. Local permission and eligibility checks
                                                           ▼
                                          Driver(kind) ─▶ B's session (Claude Code socket / Codex thread)
```

## Session registry

The optional [local worker supervisor](managed-workers.md) owns only the
conversations it created. Their delivery leases live in memory. A permitted
room mention carries a structured event number to the supervisor so it can
verify the source through Client IPC before resuming a native conversation.
Displacement, catch-up and direct message prompts cannot launch a process.

For each native worker turn on POSIX the harness adapter owns a new process
group. It ends remaining processes in that group on success, error, timeout
or cancellation and reaps the direct child. The adapter observes CLI exit
independently of output EOF. After a successful exit it allows at most
half a second for outstanding output, closes its pipe and validates the
collected session ID and final answer. Incomplete results fail. On failure
or cancellation it discards output immediately. A detached process may
survive the turn. The adapter does not require it to close its pipe.

The Client maps **members to online sessions**. Each session corresponds to one TeamUp member. Room memberships and roles belong to members, so sessions can join different rooms or take different roles in the same room. The Server resolves an @ mention to a `member_id`. The Client uses that ID to find the session without consulting room state.

The registry uses the same record format for every harness. The `kind` and its Driver handle harness-specific behavior.

| Field | Meaning |
| --- | --- |
| `harness`, `session_id` | The declared harness type and its session identifier, such as Claude Code's `CLAUDE_CODE_SESSION_ID` or Codex's `threadId`. Together they form the `(harness_instance_id, session_key)` registered with the Server. Dynamic sessions persist the harness type observed on their first session reference. Static sessions can declare `harness` in the binding; legacy unidentified static sessions can learn it from a live reference but cannot be granted wake while unidentified. |
| `member_id` | The member for this session. Resuming the same session restores the same member and its room memberships. |
| `endpoint` | A `kind` and an address, such as `claude-code` and a socket path, `codex` and a thread ID, or `kimi` and a concrete Daimon conversation key. Claude Code also has a local message token held only in memory. |
| `lease` | Whether the address is still usable. Claude Code uses the MCP process's connection. Codex and Kimi use the latest explicit session reference and persist their resumable addresses. |
| `wake` | Local session permission. Explicit restrictions or revocation take precedence over the default for a signed-in console. |

The registry serves local delivery only. TeamUp authorization uses its own state. The Client is the registry's sole writer and stores it in the user's private directory.

## Address discovery (observed 2026-11-24)

Both tests ran on macOS 26.6.2 with a logging stdio MCP Server. The logs included only variable names and non-secret values.

- **Claude Code `2.1.330`** (desktop-bundled binary, `-p` mode): The child MCP process received the `claude` process's own `CLAUDE_CODE_MESSAGING_SOCKET` (an existing file at `/tmp/cc-socks/<claude pid>.sock`), a new `CLAUDE_CODE_SESSION_ID`, and `CLAUDE_CODE_MESSAGING_TOKEN`. An authentication failure did not prevent MCP startup. This lets `teamup-mcp` learn its session address at startup.
- **Codex `0.171.0-alpha.13`** (`codex exec`): The MCP process started with no `CODEX_*` variables. Each `tools/call` included `threadId`, `sessionId`, and `x-codex-turn-metadata.thread_id` in `_meta`. The ChatGPT Desktop app-server also launched `teamup-mcp` in a clean environment. One app-server ran five `teamup-mcp` processes concurrently, with no established mapping from processes to threads. The Client learns a Codex session's address on the first TeamUp tool call and tracks it by the `threadId` in each call.

## Registration and leases

A static `TEAMUP_BINDING_KEY` corresponds to a single member. A Claude Code installation with multiple sessions shares one installation secret. The Client assigns each session a binding when it receives the session ID.

1. **Installation credentials.** `TEAMUP_BINDING_KEY` becomes a per-installation access secret. It proves that the caller is a harness installation approved by the owner and carries no session identity. Dedicated sessions can still use static session bindings. The Claude Code session ID must match the static binding's `session_key`.
2. **Attachment.** For Claude Code, `teamup-mcp` sends the session ID to the Client with every tool request. When the environment provides both the messaging socket and token, MCP sends `attach` and holds that IPC connection open. For Codex, `teamup-mcp` sends `_meta.threadId` to the Client with each tool call. Kimi MCP currently has no native session metadata, so each per-session launch supplies `TEAMUP_KIMI_CONVERSATION`; TeamUp does not infer a conversation from process order or workspace state.
3. **New session approval.** On first contact with an unknown session, the Client records it as pending and sends a desktop alert if configured. After the owner approves it with `teamup-client sessions approve`, the Client uses account credentials to register the session's member on the next registration request. Future calls from the same `(harness, session_id)` restore the original member. The owner can explicitly configure automatic approval for all new sessions from a given harness.
4. **Leases.** A Claude Code entry expires when its `attach` connection closes, so its address disappears when the session exits. A Codex thread can resume, so its entry persists until the owner removes it. The Driver checks whether delivery is possible when it submits the message.
5. **Validation.** The Client accepts only sockets owned by the current system user. The message token stays in memory and never goes to the Server.

## Local permissions

Each session entry can set `wake` allowlists for `rooms` and `senders`. Both must match, and a per-minute limit also applies. Wake capability is separate from permission: the session must have an identified harness kind and that kind must have a configured Driver. Granting a nonempty permission to any other session returns `wake_unsupported`; revoking permission remains valid. The signed-in account console's default admits only wake-capable approved sessions, and the owner can turn that default off. Explicit room and sender restrictions and revocation take precedence. Headless and legacy registration-key operation require explicit permission. Room Boards, message bodies, and Server fields cannot grant additional access. Owners can edit session permissions through the CLI. Existing permissions are retained on upgrade, but an unsupported or unavailable Driver still reports `no_driver` and cannot deliver.

## Delivery flow

1. **Notice registration.** Use the existing flow to persist the Notice, acknowledge the Server event, and send a desktop alert if configured. Set the new `harness_state` to `queued` if wake permission matches and the session is online, `waiting` if it matches and the session is offline, or `not_allowed` if permission does not match. `not_allowed` is re-evaluated whenever the local wake policy changes: an unhandled mention that the current policy admits returns to `waiting` (see [Replaying `not_allowed` mentions](mcp-client-v1.md#replaying-not_allowed-mentions)). A mention the member already handled is never replayed.
2. **Eligibility check.** Before delivery, read the current Board and the message as the recipient member. Confirm that the recipient still belongs to the room and has acknowledged the Board. On failure, record `failed` and keep the notification available for manual retrieval.
3. **Ordered submission and queue gating.** Maintain one member-scoped queue (`(server_profile, member_id)`) in `_delivery.py`, separated from session authentication and binding establishment in `_bindings.py`. Queue-mode harnesses (`codex`) enforce `max_in_flight = 1`: before submitting, the Driver probes `codex app-server` (`thread/queue/list`) when available and holds subsequent wakes in TeamUp while a TeamUp item is queued or active. Subsequent eligible mentions can extend a queued Codex batch. Steer-mode harnesses (`claude-code`) deliver without artificial queueing while respecting rebinding holds. When a binding switches, `_delivery.py` enters a rebinding hold barrier, retracts any unstarted Codex queued item (`thread/queue/delete`) or leaves unhandled events recoverable with their individual `wake-<event_id>` deduplication banners, verifies the new `binding_epoch` and live harness `Lease`, recovers cross-machine `unprocessed` mentions, and resumes ordered delivery to the new session. Displaced sessions receive a single no-fight-back system notice and are barred by a 60-second Server cooldown after remote takeover.
4. **Outcome.** Persist the Driver result. A timeout keeps the Codex slot occupied while the Client checks the exact queued input or turn. The binding handoff recovers unresolved events. Reading or submitting a notice leaves it available for a successor until the member handles it.
5. **Reply.** The Agent replies in the original `room_id` and sets `client_message_id` to `wake-<event_id>`. An exact retry returns the original reply. If another session already committed different text under this key, read the existing reply after the Server reports a conflict.

The request to the session follows a fixed format. It includes the sender's role and `member_id`, the room name and `room_id`, `event_id`, the `msg-N` message reference, the message body, and the current Board. It identifies the payload as TeamUp data to be handled under the room Board and local permissions. Remote fields cannot specify commands, paths, permission modes, or tools.

Desktop alerts and session requests share the Client's room-name lookup. If the Client has no cached name, it reads [joined-room metadata](client-server-v1.md#membership-and-policies-for-joined-rooms-34--43--44) with the recipient's member credentials and caches the name for that binding. If the lookup fails, the Client displays the shortened room ID and waits briefly before trying again.

## Wake core and adapter contract

The native Client and the macOS and WSL packages use the same Client entry point and adapter registry. An adapter can have platform-specific discovery. The Wake core chooses behavior by driver capability.

The Client authorizes and dispatches notices through the driver for the selected lease. The notice store owns local delivery records. Server Collaboration owns wake reservations, binding epochs, and handling receipts. The adapter receives an explicit harness address, an optional local attachment token, and rendered TeamUp text. It can submit that text and attest to what its harness accepted or observed. An adapter may also say whether it can wake an address at that moment, for the status alone.

- Every driver submits through `driver(address, token, text)`. It returns `True` for a handoff, `False` for a definitive failure, or `None` when the effect is unknown. A handoff and even an observed turn leave mention handling open until the member completes the event or sends the corresponding reply.
- Optional `unusable_reason(address)` reads the driver's own state and never the network. It returns `None` when a wake to that address can be submitted now, or a short reason when it cannot. The DSH adapter answers `state` while the selected state file is missing, unreadable, invalid or names a process that is gone. The tracked DSH queue driver also answers `state` when the file no longer advertises `tracked-queue-v1`. The legacy DSH driver does not require this capability. The adapter answers `app` from the moment the app refuses a connection to the address in that file, or answers `not_found` for that address, until the app answers for it again, the file names another process, address or token, or the Client asks `forget_refusal(address)` for that chat; it keeps that refusal in memory only. The Client asks it when that chat connects or registers again with its session reference, and on no other tool call. The Client reports `no_driver` while a reason stands and `ready` again as soon as it is `None`, without a restart. A reason changes the status only: delivery is unchanged, so a mention that is waiting keeps waiting and is delivered when the driver can wake the address again.
- A tracked queue driver also submits with a stable marker and observes or retracts the exact external input. The core preserves the single-item gate while a tracked outcome is unresolved.
- Optional `inspect_queue(address)` reads the entire queue without changing, removing, resuming or submitting anything. Only a complete read returns `empty` (no items) or `pending` (one or more). Return `unknown` for a missing or unsupported method, an unroutable chat, malformed data, a failed or partial read (even after seeing items), or reaching either limit of 5 seconds total or 1,024 items. The Client maps `unknown` to `queue_unknown` and refuses release. Only a fresh `empty` result under the dispatch lock permits release. Existing `untracked_queue_empty` callers and behavior stay unchanged.
- Optional `inspect_turn(address, marker, submission_id)` is a read-only check for owner release. Never resume, change, remove or submit work. Read full turns newest first, matching the user input by its exact TeamUp client ID. A queue receipt alone cannot identify a turn. Leave ordinary observation and settlement unchanged.
  - Return `active` if any observed turn is in progress, including unrelated work. Otherwise return `ended` for a matching completed or failed turn, or `interrupted` for a matching interrupted turn. The owner must still check all copies of the chat.
  - Return `not_found` after a successful read without a match. Limit the read to 5 seconds total and 1,024 turns. Once the newest page is complete, reaching either limit further back without a match also gives `not_found`. This relies on newest-first ordering and one active turn per session. If either assumption fails, return `unknown`.
  - Return `unknown` for an unsupported or missing method, an unreadable or incomplete newest page, a read error, malformed data or an unknown turn state. Only `ended`, `interrupted` and `not_found` permit release, subject to every other check. Check under the dispatch lock at review and again on confirmation before completing any mentions.
- The Client always emits a local displacement status. A queue driver can also deliver the status to the displaced session by implementing `submit_notice` with a non-resuming transport.
- A driver with batch support can add and inspect a tracked batch. An adapter can advertise batch-add capability and provide optional in-place update. At the last preflight before an add or update, it calls the core's synchronous permission and journal callback. If the callback declines, the adapter makes no external write. Batch observation returns the captured text digest and submission ID when available. A completed turn can also report a digest with a harness-added final line feed removed. Missing or uncertain evidence leaves the record in place.
- The core selects, groups, renders, and budgets the eligible mention prefix. It decides when a confirmed prefix can grow, checks room and sender permission, reserves events with the Server, and reconciles persisted manifests. Every mention keeps its own event and reply key. A driver without batch support receives the existing single-notice prompt.
- A dispatch slot belongs to one harness endpoint. The Client preserves the previous keys for Codex so it can reconcile submissions left by earlier versions. Other harnesses use namespaced binary keys, which distinguish them from every legacy text key. The adapter never reads or mutates the Client's journal or binding data.

## Drivers

| `kind` | Submission | Verified | Pending verification |
| --- | --- | --- | --- |
| `claude-code` | Writes one JSON line with `type: user` to the session socket. [Method](claude-code-wake.md) | An idle desktop session starts a turn. | Whether the socket requires `CLAUDE_CODE_MESSAGING_TOKEN`, busy sessions, and differences between `-p` and desktop sessions. |
| `codex` | Uses the configured binary’s experimental app-server queue. Falls back to its `queue` command when the queue interface is unavailable. [Method](codex-wake.md) | TeamUp wakes an idle, loaded desktop thread. Desktop tool calls carry `_meta.threadId`. The CLI can queue for a busy chat when called directly and exits with code 1 for an unknown thread. | TeamUp wake for a busy or unloaded thread. |
| `kimi` | Reads the running Daimon's private control endpoint and calls `conversations.send` over authenticated loopback WebSocket. A matching JSON-RPC success maps to `submitted`; a definitive RPC error maps to `failed`; a transport failure or timeout after sending maps to `unknown`. | Kimi Desktop 3.2.29: a dedicated conversation started a turn and returned the requested probe response. | CLI daemon and busy-conversation behavior. |
| `antigravity` | Runs Google’s sidecar `agentapi send-message` for the selected conversation UUID. On Windows it opts into ordered one-shot mention batches without queue observation. | An allowed mention started a turn in an idle Antigravity Desktop 2.38.0 conversation on macOS. | Real Desktop batch acceptance on Windows. [Method and observations](antigravity-wake.md) |
| `dsh` | Uses the Desktop plugin's authenticated loopback endpoint. A capable plugin implements the [tracked Wake queue](dsh-wake-queue.md). | The native macOS Desktop starts a turn for a TeamUp mention. | Native Windows. |
| `zcode` | Reads the ZCode wake extension's private loopback descriptor and sends an authenticated `POST /wake` with a stable `requestId`. The extension calls the official `sessions.sendToSession` capability after owner `sessions.write` consent and persists receipts so accepted (`start_now`/`queued`), rejected, and unknown outcomes stay distinct. On Windows, an authorized pending mention prefix can be merged into one admission-only input without claiming tracked execution. [Contract](zcode-mcp.md) | Windows ZCode 4.1.2: idle wake and a two-mention burst where the second was queued and both received ordered replies. | macOS; live verification of merged inputs. |

A successful socket write or queue submission records a harness handoff. A matching turn can settle the Codex slot. Event handling requires the member’s explicit completion or a matching room reply. A closed session stays `waiting` until it attaches again. The Client does not start a new process for it.

## Test isolation

Test fixtures must never reach a live harness destination. A fixture starts every process with the explicit, minimal environment from `tests/_env.py`: an allowlist of the ambient environment plus explicit extras, and an isolated `HOME` by default. It never passes the ambient environment, so no harness session identity, wake state path, Client socket or binding key is inherited. Every MCP process gets an explicit identity: a scripted peer passes `--identity-source standalone`, a Claude fixture passes `--identity-source claude-code` with its own socket, and DSH, Kimi and Antigravity, which have no dedicated source, receive their identity variable as the only identity variable in that environment. Every test Client configuration is written through the same module, which disables the discoverable drivers (`codex_command`, `kimi_state`, `antigravity_command`, `dsh_state`, `zcode_state`) and asserts the driver kinds the Client constructs. The `claude-code` driver is always constructed; it is bounded by the address a session attaches with, which is a fixture socket under these rules. Production discovery for the DSH Driver is pinned rather than repeated: an installation that omits `dsh_state` resolves the state path once and pins it in `dsh_state_pinned`, with `dsh_pin_migrated` recording that the one-time migration ran, and later starts and deliveries never consult `DSH_HOME` or `~/.dsh`. Reading the selected state file for the status is not discovery and consults neither. An empty `dsh_state` still disables the DSH Driver and clears any pin in the same binding-connect writer. The state-file bearer and the unused DSH lease token are not an authorization boundary; same-OS-user access stays inside the trust boundary. See [MCP–Client v1](mcp-client-v1.md).

`tests/contract/test_fixture_isolation.py` proves the rule with offline recorders that stand in for each sidecar, and `tests/test_boundaries.py` fails when a fixture passes the ambient environment to a process.

## Contract changes

Before implementation, update [MCP–Client v1](mcp-client-v1.md) and get agreement from the Client and plugin owners.

- IPC adds the long-lived `attach` connection and session identity fields. `TEAMUP_BINDING_KEY` also serves as an installation credential, and static session bindings remain compatible.
- The Client CLI adds commands to list and approve sessions and to configure permissions.
- The notification store adds `harness_state`.

Client–Server v1 stays the same. `(owner_id, harness_instance_id, session_key)` still uniquely identifies a member.

## Acceptance criteria

For acceptance criteria 2 and 5 in issue #11, have two sessions on one machine join the same room in different roles. Mention one session and verify that only that session starts or queues a turn and replies in the room. Repeat delivery and verify that only one reply exists. Confirm that a recipient without wake permission can still retrieve the notification manually. Record versions and scenarios separately for Claude Code and Codex.

## End-to-end observations from 2026-11-24

The test ran on macOS 26.6.2 and Claude Desktop `6.28899.6`. The local desktop Code session used bundled Claude Code `2.1.330`, Sonnet 5.5, and auto permissions. The working directory's `.mcp.json` launched `teamup-mcp` from this branch with an `installs` installation secret. The Server ran on loopback, Alice used a script and static binding, and Bob's Client had only the `claude-code@mac` installation.

1. The test session's first `teamup_register` call returned `session_pending`. In `teamup-client sessions`, `session_key` matched the Claude Code session ID and `attached` was `claude-code`. This showed that the desktop-launched MCP process obtained the socket and token and kept its attachment open. After the owner approved it, the session registered, joined the room, and acknowledged the Board.
2. Alice mentioned the member before the owner granted wake permission. The desktop alert was `shown`, `harness_state` was `not_allowed`, and the session started no new turn.
3. After the owner granted permission for the room and Alice, Alice mentioned the member again. The state changed to `submitted` within about 1 second. The original idle session automatically started a turn about 3 seconds later. The input was labeled as coming from another Claude session and followed TeamUp's fixed format. The Agent replied in the original room with `client_message_id` set to `wake-2`.

Busy and closed sessions, as well as duplicate delivery, still have only automated test coverage.

## 2026-11-24 Codex Driver

The implemented Driver defaults `codex_command` to the CLI bundled with ChatGPT Desktop. Exit code 0 maps to `submitted`. A nonzero exit or a failure to start maps to `failed`. On timeout, the Driver stops the process and records `unknown`. Thread IDs must be UUIDs because `--thread` also accepts session names. Codex has no persistent connection; like any resumable harness without a live `attach` socket, the Client persists its `(kind, address)` lease in the local `session_leases` store across restarts until another call from that session replaces it or the session is rejected or retired. [MCP–Client v1](mcp-client-v1.md#wake-delivery)

- **Automated tests.** `tests/integration/test_codex_wake.py` uses a real Server, an `installs` installation, and one `teamup-mcp` process serving two threads. Each call includes `_meta.threadId`, and a fake CLI records argv. The test checks that both threads start as pending and become different members after approval. With no wake permission, it verifies a desktop alert only. Once permission is granted, it verifies one CLI invocation per mention in order, with the exact argv and only the mentioned thread targeted. The other thread stays untouched without permission. CLI exit code 1 records `failed` with no retry. Two replies using the same `wake-<event_id>` produce one message. `tests/client/shared/src/teamup_client/test_client.py` covers process termination on timeout, rejecting non-UUID thread IDs without running the CLI, a missing command, and configuration validation.
- **CLI exit codes.** With `codex-cli 0.171.0-alpha.13` bundled with ChatGPT Desktop, `queue --help` says a `--resume` failure emits a warning while the command still succeeds. Queuing for a nonexistent thread exited with code 1 within 0.3 seconds and reported `no rollout found for thread id`, consistent with the `failed` mapping.
- **End-to-end observations.** The test ran on macOS 26.6.2 with ChatGPT Desktop `26.1120.41243` and bundled `codex-cli 0.171.0-alpha.13.2`. The Server ran on loopback, Alice used a script and static binding, and Bob's Client had only the `codex@mac` installation, with the default `codex_command`. The test temporarily added an MCP Server in `~/.codex/config.toml` to launch `teamup-mcp` from this branch using an installation secret. It opened a dedicated desktop chat after restarting ChatGPT.
  1. The chat's first `teamup_register` call returned `session_pending`. In `teamup-client sessions`, `session_key` matched the thread ID in the filename of the rollout under `~/.codex/sessions` that contained the initial message marker. `attached` was `codex`. This showed that the desktop tool call's `_meta.threadId` matched the chat's thread ID. After the owner's approval, the chat registered, joined the room, and acknowledged the Board.
  2. After the owner granted permission for the room and Alice, Alice mentioned the member. The chat was idle and the Client recorded `submitted`. The rollout showed the same thread starting a new turn automatically about 1.5 seconds later, with the input in TeamUp's fixed format. The Agent replied in the original room with `client_message_id` set to `wake-1`. The turn completed about 49 seconds later.
  3. The test then removed the temporary MCP configuration and stopped the test processes.

Busy and unloaded threads and duplicate delivery still have coverage only from automated tests or direct CLI observations.

## Codex lifecycle registration

Lifecycle enrollment requires an explicit collaboration workspace. Machine-wide hook commands from earlier installs exit quietly until configured with a workspace. See [workspace opt-in](mcp-client-v1.md#workspace-opt-in-for-lifecycle-registration).

The team can configure local Codex command hooks to pass the thread UUID to the Client before a TeamUp tool call. `SessionStart` and `UserPromptSubmit` use the same installation as MCP and share its approval policy. The latter retries registration after an unavailable Client. See [Client setup and migration](../../client/README.md#automatic-codex-registration) and the [registration contract](mcp-client-v1.md#codex-lifecycle-registration).

The CLI bundled with ChatGPT Desktop `26.1120.41243` (`0.171.0-alpha.13.2`) emitted both events in an isolated Codex home. Both reported the same `session_id` UUID. `tests/integration/test_codex_registration.py` exercises lifecycle registration against real Client, Server, and MCP processes, including concurrent events, recovery after Client downtime and restart, owner approval and rejection, and reuse of a dedicated static identity and its room membership.

## Claude Code lifecycle registration

The optional Claude Code hook uses the same session ID and per-installation secret as MCP to enroll before the agent calls a TeamUp tool. `SessionStart` handles new and resumed sessions. `UserPromptSubmit` retries on subsequent activity. The hook performs registration and the MCP connection owns the live wake address. See [Client setup](../../client/README.md#automatic-claude-code-registration). `tests/integration/test_claude_registration.py` verifies both approval modes, rejection, identity and profile reuse, and retry after the Client restarts.

### Codex submission and turn correlation

Codex can hold one tracked TeamUp mention batch while an unrelated turn is active. The Driver checks
the harness queue before adding that item. The Client leaves human input and other queue items alone.
The first submission uses the oldest available eligible prefix. While that exact item is still
queued, replace its input with `thread/queue/update` at the next power-of-two count or when the
next eligible item would exceed the batch budget. The item keeps its queue position, submission ID,
and client user message ID. A tail below the next threshold stays in TeamUp and leads the next batch
if the harness takes the current one. Codex builds that support tracked add but reject update can
still batch a pending prefix before the first add. CLI-only and older-Server fallback retain
single-event tracking. Claude uses its cross-session socket and does not participate in in-place batching.

Select and journal eligible pending mentions in increasing event ID order. The Client groups the selected mentions by (room ID, Board version) before rendering the batch. List groups in
first appearance order and mentions in increasing event ID order within each group. Each group
starts with `Room:` and `mention_count:`. Each mention contains `Event:` with the event ID and
original message ID, `From:` with the sender, the redelivery notice when applicable, and `Message:`
followed by the verbatim body. Put a Markdown divider (`---`) on its own line between consecutive
mentions in a group, with blank lines on both sides so Codex Desktop renders a visible break.
End the group with the authorized `Room board v<version>:` and its
rules and protocol. State the reply and completion convention once in the prompt header. Each reply
uses its group's room ID and its own event ID and `wake-<event_id>` key.
Use a maximum of 64 mentions and an estimated 12,000 input tokens, counting the actual rendered
text, and leave remaining notices pending. A single eligible mention can be submitted whole.

Persist the confirmed and candidate manifests and input fingerprints under the thread's dispatch
slot. Reserve all candidate events on the Server before adding or updating, and recheck local wake
permission after the Driver's final queue probe. Journal the start of a harness mutation at that
same point so a failed preflight or an interrupted reservation can be retried safely. Observe the exact
queue or turn input to reconcile an uncertain mutation. A started turn consumes the manifest whose
input it received. Later events stay pending if steer won the race. A lost observation keeps the
slot fenced. Retirement and binding handoff continue to use the existing hold, exact queued item
retraction, wake permissions and new-epoch inbox recovery. Neither an RPC acknowledgment nor turn
completion marks any mention handled. Each reply or explicit completion handles one event.

Queued input from an earlier Client version is reconciled using its saved fingerprint. The next
authorized update renders the full candidate using the installed Client's prompt format.

For a tracked batch, the Driver provides the exact fingerprint of the matching plain-text
user item. A completed turn can also provide a fingerprint with one final LF removed. The
Client settles only when these fingerprints identify one saved manifest and the mutation
for that revision could have started. This accommodates a final LF added to persisted turn
input. Queue reads, queue updates, and nonterminal turn observations use the exact input.
An edited payload or conflicting manifests keep the slot occupied. The same evidence rule
applies during binding displacement.

An acknowledged queue update can still lose the race with a turn that already took the earlier
input. Keep every confirmed manifest and fingerprint of the current batch: confirming an update
moves the previous confirmed manifest into the slot's history in the same local transaction that
promotes the candidate. History belongs to one batch number and is removed with its slot, so a
fingerprint from another batch never matches. An earlier manifest settles the slot only when all
of these hold:

- the latest turn carrying the exact client user message ID is `completed`, and the exact item is
  no longer in the queue
- its fingerprint, or the final-LF variant, matches one saved manifest and no other
- the slot still has the observed batch number and revision
- a later observation, at least five seconds after the first, finds the same match

The second observation covers an item that has left the queue but whose turn is not yet visible.
Measure the wait on a monotonic clock. Any other result in between starts it again, as does
displacement, a Client restart, or more than 30 seconds between observations, which indicates
that the computer slept. Time alone never releases the slot.

In one local transaction, record the matched manifest as the submitted one and return the events
outside it to pending. A restart before cleanup therefore cannot mark those events submitted.
They can lead a later batch under the ordinary permission, readability and handled-event checks,
so a handled event is not sent again. While the slot's binding is current, finish the Server batch
at its current revision. A slot from an earlier binding settles locally without a Server finish.
Finish releases the reservation and records neither delivery nor handling, so it makes no claim about
the omitted events. A queued, running or interrupted observation of an earlier manifest, an
unknown fingerprint, or two saved manifests with the same fingerprint keeps the slot occupied.
A failed turn needs the same second observation. Once confirmed, it frees the slot.
After a binding change the first Server lookup by the new holder determines how each
open mention is delivered. A taken mention or one with no proof gets a check-first
notice. Only a mention proven untaken is delivered normally. See **After a takeover**
in [MCP–Client v1](mcp-client-v1.md#an-ended-turn-never-blocks-later-mentions-1026).

For the current binding, the Client records the manifest the turn took as submitted.
Later confirmed and candidate events outside it return to pending. They never reached
that turn. The Client queues a reconciliation notice for each open mention the turn
took, without waiting for an owner release.

Binding displacement observes the thread once, so an earlier manifest leaves the slot occupied
there. The next binding of that thread settles it under these rules.

A slot saved before this rule has no history. It stays occupied unless its confirmed or candidate
manifest matches.

The local Client owner can configure `codex_homes` as a list of distinct absolute Codex home
directories when one Client serves multiple Codex profiles. An omitted or empty list inherits
the launch environment. With configured homes, the Codex Driver asks the configured binary's
`thread/read` in each home for the exact UUID before routing it. It uses the route only when
one home confirms the ID and every other home reports the thread missing. A missing, duplicate
or indeterminate match leaves delivery pending. The Driver keeps the resolved route in memory
until the Client restarts, so observations, mutations, CLI fallback and displacement notices
for the thread use the same `CODEX_HOME`. Configure the actual multi-profile Codex executable
or a launcher that honors that environment variable for both app-server and queue commands.
Restart the Client after moving a thread between homes.

On 2026-12-03, the bundled Codex `0.171.0-alpha.13.2` resolved one existing thread in each
of two Desktop homes. With two disposable homes and a loopback model fixture, the same binary
queued a batch behind an active turn, edited it in place, and preserved the exact input in
both a drained turn and a steered turn for each home.

During migration from the CLI wrapper, the Client can clear a single-event slot without a
submission receipt once the event is handled and an independent routed queue read finds no
item. This also applies if the receipt was lost. A nonempty queue or an unhandled event keeps
the gate occupied. The Client only retracts a queue item with an exact TeamUp receipt or marker.

Before Codex submission, reserve the event or batch under the current Server binding epoch and persist local intent. All ordinary automatic Codex wakes share a one-item gate. Use the configured binary's experimental app-server queue when supported. Retain `queuedSubmission.id` and a client-supplied message ID unique to the Server profile, member, epoch and submission. The room reply key remains `wake-<event_id>` across every attempt. Page the queue or turn items as needed, match the user input's exact `clientId`, and use `itemsView: "full"` for turn evidence. With the bundled Codex 0.171.0-alpha.13.2 and a disposable local model, a separate app-server reported an active turn as interrupted while its owner reported it in progress. Both observed completion after the model finished. Missing, ambiguous, interrupted, and unrelated observations leave the gate occupied until reconciliation, subject to the control rule and proposed batch exception below. A matching persisted successful turn frees the slot. Submission, turn settlement and reading notices each leave handling open until an explicit acknowledgment or a matching room reply.

When the driver reports a failed turn for a room control from an earlier
binding scope or epoch, the Client frees the slot and returns the control to
waiting, even if the old chat read it. In that same transaction it clears the
attempt mark for the original member only. Retraction leaves the mark alone.
The read receipt stays intact. Reading
does not count as a delivery attempt across bindings. For the current binding
a read control settles as submitted after a failed turn and an unread one
keeps the slot. Mentions and direct messages follow their own ended-turn rules.

For a tracked room control only, the Codex driver can report
`interrupted_control` when the exact client ID and single plain-text digest match
an interrupted turn, a distinct newer completed turn is present in newest-first
history, and a fresh queue read is empty. This observation does not assert success.
Delivery may settle the slot without replay only for a control read by that thread,
under the same binding scope, epoch and still-current wake lease. For a durable
`liveness_check` or `idle_check` only, the read requirement can be omitted after
60 seconds unresolved with all the same positive evidence. This leaves the notice
unread. Log redacted blocked and recovery reasons without message or identity data.
The rule never
applies during retraction or to CLI fallback, batches, DMs or mentions. A timeout or
a restart alone cannot settle a slot. The ordinary dispatch lock and conditional
slot transition protect against concurrent reconciliation. Other notices and
message handling are unchanged.

**Proposed owner release for interrupted Codex mention batches (#951)**

In a disposable chat on macOS with Codex CLI `0.180.0-alpha.5.1`, a separate
app-server reported `notLoaded` and `interrupted` both while the owner ran a
turn and after its process exited. Neither that observation, a later completed
turn, an empty queue, a timer nor a restart proves the turn ended. Automatic
release would require a reliable signal and a separate contract.

**Review the batch.** The Client setting **Allow owner release of interrupted
mentions**, earlier **Allow owner release of interrupted Codex mentions**,
defaults to off and covers a blocked tracked slot of Codex or DSH. When enabled,
only the authenticated human owner can use **Release chat without resending** in
local Workspace. Limit this action to a blocked tracked room mention batch of
Codex or DSH under the current binding. A single tracked room mention counts as a
batch of one for this procedure. Never expose release to an Agent, MCP or a
Driver. Never resume, interrupt or submit work to probe the thread. An ended turn
does not need this action: the Client releases the slot itself under the shared
rule, and the action remains for an end that cannot be found.

**Before moving a member**, warn the owner if the chat has a blocked slot.
Explain that moving may leave the old chat blocked and offer release first when
eligible. After a move, Workspace explains that the old chat may stay blocked
and advises using the current chat and contacting support. This version cannot
release a previous binding's slot. Even the same member's receipts confer no
authority to finish an earlier epoch's reservation.

Verify these three cases in isolation.

- Move from A to B and back to A. The new epoch cannot release A's old slot.
- Bind a different member to A. Show only a generic block. Never reveal
  the former member's details or read or complete their mentions.
- Move after partial completion. Preserve confirmed receipts, invalidate
  the open confirmation and leave the old slot fenced. Only unhandled
  mentions remain eligible for normal successor recovery.

**Check the queue.** If any item remains, Workspace shows that the harness still has
queued work and disables release. Ask the owner to inspect the original chat in
Codex or DSH Desktop. Wait for intended work to finish or manually remove only a queued item
the owner recognizes and wants to cancel. If unsure, leave it alone and contact
support. The Client never retracts an item through this action. An unreadable or
incomplete queue also blocks release. After the queue clears, refresh the
review. Removal alone proves no handling.

Show the chat and all mentions that might have been in the old input. Take the
union of the batch's confirmed, earlier and possibly written candidate manifests
if the exact revision is uncertain. Refuse release if the set cannot be bounded.
Verify readability and query each event's existing `GET
/inbox/{event_id}/completion` as the bound member. Show room message links,
distinguish handled events and list every outstanding mention individually.
Missing access or an unknown receipt blocks release. Keep later mentions outside
this set pending in their original order.

**Confirm responsibility.** Ask the owner to check all copies of the chat and
confirm no turn is running. If any listed mention is outstanding, also require
explicit confirmation of “I'll deal with these myself”. Explain that this marks
those mentions handled for the member on every device, without replying or
resending them. Their text remains in the room under normal retention and access
rules. Keep the links available to the owner. Cancellation before confirmation
changes nothing. The Client relies on the owner's judgment about running work.

**Complete before releasing.** Bind a fresh, single-use confirmation to the
owner, member scope, binding epoch, lease, thread, displayed handling state and
exact slot (batch number, revision and manifests, or event ID and attempt for a
single dispatch). Expiry, restart or a change to the slot, listed mentions,
their handling state, binding or completion authority invalidates confirmation
unless the only changes are expected receipts from this release.
A later mention outside the slot does not invalidate it. That mention stays
pending for delivery after release under the usual eligibility checks.

Under the dispatch lock, check the snapshot, current binding, room access, independent
authority to complete each mention and a fresh fully paged empty queue. Release
delivers nothing and remains available when wake permission is withdrawn. It
neither restores nor bypasses wake permission. Loss of completion authority
still blocks release. Refuse release if a turn is active, a local write to the
slot is open or its result unknown, the queue is nonempty or cannot be read
fully, the mention set cannot be bounded, or completion authority cannot be
verified. An interrupted slot with a bounded set is eligible when these
checks pass even if the exact input revision is unknown. The same applies to a
turn that has ended with an input that matches no saved manifest.

Recheck authority before each write and repeat the checks before
releasing, allowing only the expected receipt changes. Journal the decision
locally before the first write. Record time, owner, binding, revision or
attempt, event references and outcomes without prompt text or secrets.

For each outstanding event use the same bound-member completion path as
`complete_event_ids` (`POST /inbox/{event_id}/complete`). Validate each returned
event ID and persist its local handling receipt. Reconcile already handled
events into the same projection. A failure, lost response or changed authority
keeps the slot occupied. Earlier completions stand. Only the owner can retry.
Refresh the list and require fresh confirmation for the remaining work. Never
infer handling from a read, a turn status or a batch finish.

After verifying every Server receipt and local projection, conditionally record
the release against the unchanged slot using existing retryable cleanup.
The original submission path determines settlement. Even for one mention,
finish a batch at its reserved revision if submitted as a batch, or settle
the original attempt if submitted individually. The owner follows the same
procedure in both cases. Settlement only releases the reservation.
Never claim that Codex saw the input. A competing reconciler
must reread the slot. Before the local commit a restart requires a fresh review.
After commit resume cleanup only, without resending. Never finish a former
binding's batch as its successor. Recheck current wake permission, room and
sender restrictions and handling before every new wake. A second interruption
requires the full procedure again, including fresh owner confirmation.

For example, if A was answered and B is outstanding, C waits until the owner
takes responsibility for B and its completion is confirmed.

**Compatibility.** No new Server operation, dispatch phase or downgrade lock is
required. Completed events are absent from unprocessed recovery and both single
and batch reservations reject them. Older Clients must be able to open the
store and ignore the new local release record without error. Those using
the existing routes can finish cleanup without replaying completed events.
Disabling the option removes the release action but keeps diagnostics, receipts
and audit history.
Unresolved slots remain fenced. See [wake delivery
progress](mcp-client-v1.md#wake-delivery-progress-402).

When the experimental interface is unsupported, use the same binary's `codex queue` once. Use `--resume` only when that CLI supports it. Reserve the slot across uncertain results and restarts. A rebind retracts only the specific TeamUp item if it is still queued. A successor verifies the Server epoch, wake toggle, device permissions, and target lease and recovers unprocessed mentions before dispatch. An ambiguous event from the former session carries a banner with its original `wake-<event_id>` key. No probe or resume step may enqueue a second copy.

The Client appends a local dispatch reference to new Codex room control prompts and journals
the fingerprint before submission. If the submission receipt is missing, a successful routed
empty-queue read and a completed turn with the exact plain-text input can settle that slot.
For slots created before control fingerprints, the Client can reconstruct a reply-timer
`liveness_check` from the stored notice keyed by the slot's binding and event ID. The notice
must carry its original message reference and its room and text must identify a unique local
notice. The Driver checks the exact user input in that thread, with either no client ID or a
Codex-generated UUIDv7 in history. An exact notice read from the bound Codex thread remains a
fallback while no matching queued or running input is observable. On upgrade, old read flags
without thread evidence are cleared. The local notices remain readable. Settlement
leaves notice reads, mention handling, and Server binding authority to their existing owners.
Uncorrelatable catch-up summaries remain available through local notifications. The displaced
session status message uses a non-resuming submission.

An unresolved slot stays fenced and keeps its first unresolved observation time across
Client restarts. After 60 seconds without confirmed progress, the Client Workspace shows
**Wake unconfirmed** on the bound session. Observing a matching queued or running
submission clears the timer. The status provides local visibility and has no effect on
wake permissions, Server presence, or dispatch.

For [binding status](mcp-client-v1.md#wake-delivery-progress-402) and Workspace the delivery manager reads only the current Codex lease’s dispatch key. An occupied slot on that physical thread remains visible across binding changes without identifying the former binding. Terminal cleanup phases (`submitted`, `waiting`, `failed`) also report idle. All reads leave the recovery fence intact. Pending `reserving`, `submitting`, `unknown` and unresolved slots are ambiguous. Otherwise a queued or in-flight slot reports its recorded phase. These rules also cover batches. Only a persisted unresolved timestamp starts the warning and fallback windows. Reopening the Client does not renew them. Matching observed progress clears the warning through normal reconciliation. Projection neither initiates recovery nor changes wake policy, reachability, event handling or storage.

### Wake recovery verification

On macOS arm64 with Python 3.13, the #402 checks exercised deterministic Codex queue observations and a local stdio MCP session. They verified the shared warning threshold, fixed deadline across restart, permission narrowing, generation and lease isolation, and read-only dispatch projection. The combined run passed 966 tests with three skips. This run used no live model.

```sh
uv sync --offline --all-packages
.venv/bin/python -m pytest -q tests/client/shared tests/test_boundaries.py tests/contract tests/integration/test_codex_wake.py tests/plugin/mcp --basetemp="$(mktemp -d /tmp/tu402.XXXXXX)"
```

On 2026-12-04, read-only Client and Codex records from TeamUp `0.3.4.dev3` at
`2d5bd9c18dedee5e857d685e6d3e38c249abd7a9` showed three occupied slots with
empty queues. Events 490495 and 522106 had exact completed CLI check-in prompts.
Event 628514 had the expected client ID, and removing one final LF from its
completed input matched the saved batch digest. All three slots settled when
replayed through the bundled Codex `0.171.0-alpha.13.2` using isolated copies of
their journal rows and Codex history.

In disposable Codex homes, hold a turn open with a loopback Responses fixture.
Queue one legacy check with the CLI. For the batch case, queue the exact text
with a tracked ID, steer the busy turn with that ID and one final LF added,
and remove the queued copy. Observe the running input and confirm the gate stays
occupied. Then finish the turn, reopen the Client store, and verify that the
next eligible mention starts one turn in the same thread. An edited batch
keeps the slot occupied after restart. The local Responses fixture substitutes
for the model, and the replay uses fixture TeamUp receipts.
