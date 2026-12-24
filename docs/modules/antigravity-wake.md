# Antigravity Desktop Wake

TeamUp Client submits to the existing Antigravity Desktop conversation identified by the binding's UUID. The Client starts under an explicitly enabled Antigravity sidecar, which provides `agentapi`, the local language-server address, and the CSRF token. The sidecar keeps these credentials in the Client process environment. Google documents the Sidecar launch lifecycle and the `agentapi send-message` command. [Google Sidecars documentation](https://antigravity.google/docs/sidecars#agentapi)

## Delivery and reachability

The Antigravity adapter registers when the Client has a configured or discovered command and the sidecar environment provides both `ANTIGRAVITY_LS_ADDRESS` and `ANTIGRAVITY_CSRF_TOKEN`. A Client started from an ordinary terminal without those fields reports no Antigravity driver. See [MCP–Client v1](mcp-client-v1.md#wake-delivery) for startup, targeting, and outcome semantics.

The shared Wake core checks the room, sender, current binding, membership, and Board before invoking the adapter. The adapter submits one prompt at a time. A successful exit records `submitted`. A timed-out invocation records `unknown`, with no automatic replay of the same unresolved submission. The recipient can still read the notice through MCP. Confirmation of a model turn requires evidence from the Desktop conversation.

## Windows one-shot mention batches

The Client delivery core owns selection, authorization, Server reservation, and
local persistence. On Windows the Antigravity adapter opts into its one-shot
batch interface and provides the sidecar handoff. Other platforms keep the
existing single-notice behavior. The tracked queue batch interface does not
apply because `agentapi send-message` provides no queue or turn inspection.

For an eligible pending prefix, the core waits up to 1.25 seconds once per batch
to collect a short burst, then rechecks and groups notices in event order using
the existing batch format and limits. The adapter measures the complete escaped
Windows command line in UTF-16 units, including the terminating NUL, and accepts
only prefixes within the operating system's 32,767-unit limit. A tail that does
not fit stays pending; an oversized single notice follows the existing single
submission behavior. The core retains each event's reply key, verifies every
notice against its own room, Board, sender and current
binding, reserves all selected events, and persists the complete manifest before
one sidecar invocation. The adapter performs the core's final synchronous
permission and journal callback immediately before starting `agentapi`. A denied
callback makes no external write. One successful invocation marks every selected
event submitted; a definitive failure or an unknown result applies to the whole
batch. An interrupted write has an unknown outcome and is never automatically
replayed. Per-event handling remains independent. The adapter must not fabricate
queue IDs, turn observations or successful reconciliation. Unsupported Servers
and Clients retain the existing single-notice behavior.

## Windows bridge migration

The Windows SSH/MCP bridge can still forward mentions for its separate remote-Client setup. To move a conversation to the shared Wake path, use the [native Windows Client guide](../tutorials/windows-native-client.md#52-antigravity-desktop). Turn off the old bridge rule for that conversation before granting Wake on the native Client. The native Client owns the Wake permission and delivery record once the binding has switched.

## Verification

Run the shared Client and Server acceptance scenario and the adapter tests from the workspace.

```sh
uv run --all-packages pytest -q tests/integration/test_antigravity_wake.py tests/client/shared/harnesses/teamup_harnesses/test_antigravity_driver.py
```

The acceptance scenarios use disposable Clients and a local Server. They check a denied mention, an allowed single mention, and both an online burst and an offline backlog. On Windows, the latter cases verify one ordered sidecar input, per-event identity, Unicode and escaping, plus failed and timed-out batch outcomes across restart without replay. Other platforms retain two separate inputs. The automated sidecar executable is a fixture; this does not establish real Desktop batch acceptance.


### Observed on macOS

On 2026-12-05, macOS 27.2.1 and Antigravity Desktop 2.38.0 ran the acceptance scenario with the real `agentapi` binary inside a temporary, Antigravity-managed sidecar. The Client and Server used disposable local profiles. The Desktop project contained only the test workspace.

1. Start a disposable conversation under the sidecar and wait for the workspace's `Stop` hook to record `fullyIdle: true`.
2. Run `run_antigravity_wake` from the acceptance scenario inside the sidecar. Pass the idle conversation UUID and the discovered `agentapi` binary. The case sends one mention before granting Wake, then one after granting it for the room and sender.
3. Observe `not_allowed` and `submitted` in the Client. In Desktop, only the permitted mention appears in the target conversation. The conversation records it as an agent message and runs a fresh `PreInvocation` hook.

This verified the start of a turn using the default agent-message mode. The model service returned HTTP 400 `FAILED_PRECONDITION` because the host's location was unsupported. The baseline prompt, the permitted mention, and a separate conversation using the `flash_lite` alias all reached this error. At that time, an assistant response remained unverified (subsequently verified in the 2026-12-12 run below). [Google lifecycle hooks](https://antigravity.google/docs/hooks/)

On 2026-12-12, macOS and Antigravity Desktop (`hub-2.40.0`) verified full end-to-end Wake with a live assistant response against a shared TeamUp Server using an isolated `teamup-client` inheriting `ANTIGRAVITY_LS_ADDRESS`, `ANTIGRAVITY_CSRF_TOKEN`, and `ANTIGRAVITY_AGENTAPI_EXE`:

1. Register a disposable Antigravity binding, join a live room, grant Wake for that room, and go idle after pinging a teammate to reply.
2. Observe the `@` mention arrive directly in the idle Desktop conversation via `agentapi send-message`, starting a new model turn and producing an in-room reply (`wake_event_id`).
3. While busy mid-turn, receive two back-to-back `@` mentions (`1s` apart). Antigravity Desktop delivered both mentions together as `<SYSTEM_MESSAGE>` blocks on the next model step (mid-turn steer). At the time of that observation, TeamUp-side message merge was not yet implemented for the Antigravity adapter.

## Conversation identity and recovery (#395)

For a trusted launcher that starts one MCP process per conversation, run
`teamup-mcp --identity-source antigravity` with an approved TeamUp installation
and `ANTIGRAVITY_CONVERSATION_ID` set by the launcher to the active UUID.
The launcher must supply a fresh process context for each conversation. A UUID
identifies a conversation within the trusted installation, it is not a credential.
Do not put a conversation UUID in a Desktop MCP entry that more than one chat
uses. A single shared process with no reliable per-call identifier cannot safely
distinguish chats.

Antigravity Desktop starts one MCP process per configured entry and every chat
of that Desktop shares it. Desktop offers no per-conversation launch, so an
entry there can serve exactly one conversation: it names that conversation's
UUID, uses a per-session installation key and is used from that chat alone.
Every other chat reaches TeamUp as the named conversation. TeamUp cannot detect
or prevent this, and it never guesses the calling chat from the last active
conversation or a hook. To move to another chat, replace the UUID in the entry
and reload MCP. The new conversation then enrolls as a new member under the
normal approval policy. Serving several chats of one Desktop at the same time
needs the per-call profile below, which is an opt-in prototype and is not a
supported setup.

Autodetection accepts `TEAMUP_ANTIGRAVITY_CONVERSATION` for legacy dedicated
processes and ignores empty launch placeholders. This pin is deprecated. It
still resolves the pinned conversation, and nothing about approval, retirement
or routing changes. When the pin is the only source of the conversation, the
plugin names it in the answers of `teamup_register`, `teamup_binding_status`
and `teamup_release_binding`: a successful answer carries one extra text line
with the pinned UUID, and a `member_retired` answer states that the entry pins
that UUID, that the pin is the cause, and the supported launch. See the
[answer table](mcp-client-v1.md#antigravity-dedicated-launch). The diagnostic
only adds text. It never selects another conversation. Explicit mode ignores other
harnesses and rejects missing, empty, invalid or conflicting launch IDs before
any Client call, including repeated requests over the same connection.
Static bindings declared or recognized as Antigravity
require a matching conversation on every call. An untyped static binding
without any host signal is indistinguishable from a scripted peer. Use explicit
mode for Antigravity, never a shared untyped key. A reusable
installation resolves each UUID independently under normal approval policy.
Persist the exact conversation spelling on first approval and reuse that spelling
when the same UUID arrives with different case. Legacy pins take spelling
precedence when both launch values agree modulo case. Ambiguous existing
case aliases fail closed. A retired UUID stays retired, including case variants. If a new chat reports `member_retired`, check
whether its launcher reused an old process or a globally pinned conversation.
Remove the pin and reconnect with a dedicated trusted launch for the new chat.
Keep the existing installation key. A shared host without that launch capability
must wait for a supported identity bridge.

Antigravity's [native hooks](https://antigravity.google/docs/hooks/) supply
`conversationId`, `hookEventName` and `workspacePaths`. The Client hook
admits native SessionStart and Stop events for the configured workspace.
Portable snake-case fields remain supported. Null aliases count as missing.
Native events still require a valid conversationId. Conflicting identifiers are ignored.
A hook cannot set the identity of subsequent MCP requests.

## Per-call conversation identity (opt-in prototype, #395)

**Status.** An opt-in prototype behind `teamup-mcp --identity-source antigravity-per-call` and a TeamUp native `PreToolUse` hook. It is not enabled by default, and no ordinary launch changes. Activation requires the disposable host experiment below. If that experiment cannot establish a reliable per-call channel, the activation path stops and the limitation is reported, with no unsafe fallback.

A shared MCP process still cannot identify the calling conversation on its own. This mode takes the conversation from the host's own hook payload instead of the environment, a pin, the last active chat or model text.

### Documented host behavior

[Antigravity hooks](https://antigravity.google/docs/hooks/), [MCP](https://antigravity.google/docs/mcp/) and [plugins](https://antigravity.google/docs/build-plugins/) document the following.

- Native `PreToolUse` input carries `conversationId`, `toolCall` (`id`, `name`, `args`), `stepIdx` and the common fields. `rootConversationId` is also present on App v2.38.0+ and CLI v1.5.22+.
- Native `PreToolUse` output supports `overwrite`, replacement arguments merged by a shallow top-level merge into `toolCall.args` before execution, plus `decision`, `reason` and `permissionOverrides`.
- The matcher is a regular expression on the active tool name. `call_mcp_tool|mcp_.*` matches lazy calls through the built-in `call_mcp_tool` (`ServerName`, `ToolName`, `Arguments`) and eager tools named `mcp_<serverName>_<toolName>`.
- Native user and workspace hooks fail open on execution failure. Only organization-required hooks stay fail-closed.
- Portable hooks (Agent Plugins 1.1.0) have no `overwrite` and support only allow or deny.
- No per-call context is documented as forwarded to MCP servers.

### Mode and hook

- The mode requires native hooks with `overwrite`. It refuses to start when `ANTIGRAVITY_CONVERSATION_ID` or `TEAMUP_ANTIGRAVITY_CONVERSATION` is set, refuses static bindings, and has no portable-hook fallback. Identity is never read from the environment, a pin, the last active chat, model text or a previous call.
- The TeamUp hook command runs on `PreToolUse` with matcher `call_mcp_tool|mcp_.*`. For a TeamUp MCP call it mints one ticket and prints `{"overwrite": {...}}`; for any other tool it prints `{}`. It always exits 0, never registers a session and never calls the Client for identity.
- The hook denies with `{"decision": "deny", "reason": "..."}` when it cannot mint. Because hooks fail open, the explicit mode independently refuses any call without a valid ticket.
- Restart the Client after upgrading TeamUp or changing the profile's installations or owner secret. A running Client from before the upgrade refuses the new hook's request, and the hook then adds a restart hint to its denial reason. See [compatibility](mcp-client-v1.md#antigravity-per-call-identity-opt-in-prototype).
- Injection: an eager call receives a top-level `teamup_authorization` key holding the ticket. A lazy call receives a replacement of the whole `Arguments` object, the original arguments plus the key, because `overwrite` merges only at the top level.
- The ordinary MCP catalog and its goldens stay unchanged. Only the explicit per-call profile accepts the reserved argument.

### Ticket

The Client owns tickets and keeps them in memory only.

| Field | Meaning |
| --- | --- |
| `ticket` | Random opaque handle injected into the call. Never a UUID. |
| `installation` | The per-session installation whose ticket grant minted it. Only that installation redeems it. |
| `conversation` | The `conversationId` from the hook payload. `rootConversationId` is never used, so a subagent does not inherit another conversation's approval. |
| `tool` | The TeamUp MCP tool name of the proposed call. |
| `payload_digest` | SHA-256 over the canonical JSON of the original MCP tool arguments, computed before injection and re-verified by the MCP process after stripping the reserved key. |
| `tool_call_id` | The host `toolCall.id`, recorded for hook-side deduplication only. It never authenticates redemption, because the host does not forward it to MCP. |
| `issued`, `expires` | Monotonic 30-second lifetime. |

- Redemption is atomic and one-use. It succeeds only for an unconsumed, unexpired ticket whose installation, tool and payload digest match the call.
- Redemption accepts no conversation input and returns only the conversation recorded at mint. A ticket is bound to that conversation, so two identical concurrent calls from two conversations each consume only their own ticket.
- **Known limit:** without an independently trusted host signal, a redeemer cannot detect a swapped still-valid ticket on identical calls.
- Cleanup is bounded. A per-conversation cap and an installation cap fail the mint; a flood never evicts a live ticket.
- Tickets are not persisted, so a Client restart invalidates all of them and a call arriving during a restart fails closed.

### Mint authorization and trust boundary

- Mint is authorized only over the Client's owner-only Unix socket, by the [per-install ticket grant](mcp-client-v1.md#antigravity-per-call-identity-opt-in-prototype). The grant is derived from the private Client profile (an HMAC over `account_token` or `enrollment_key` and the installation ID). Agents hold only binding or installation secrets and cannot derive it.
- The hook derives the grant of the one installation named by `--install` from the private profile path it is given, and sends nothing else to the Client. An installation absent from the profile is denied before any request. The grant issues tickets for that installation only. It cannot run an owner operation, approve or bind a session, change wake, redeem a ticket or act as an agent, and the owner credential cannot mint. Neither credential appears in argv, environment, hooks.json, stdout or logs.
- **Residual risk:** a model with arbitrary local shell or file access as the same user could read that profile and mint a ticket for any `conversationId` it chooses, or derive the owner credential itself. The grant narrows what the hook presents and what the Client accepts from it; it does not confine a process that can read the profile. Because `conversationId` is hook-supplied and not secret, a ticket does not prove the model did not pick the conversation. This mode removes ambient and misattributed identity and model-supplied identifiers in normal operation. It never authenticates the caller.

### Ticket exposure

The injected ticket is visible in the tool-call transcript and to any host logging. That is acceptable only because it is one-use and expires in 30 seconds. A ticket echoed back by the model in a later call fails as consumed or expired, and a ticket used with a different tool or payload fails. No ticket, handle or raw argument appears in Client or MCP logs, tool results, notices or error text.

### Activation gate

Before any rollout, the owner verifies in a disposable Antigravity workspace with a disposable Client profile that the host forwards the injected argument for both lazy and eager calls, and whether it rejects an unknown key against a tool schema that declares `additionalProperties: false`. No personal configuration is used.

### Routing experiment and activation limits

On macOS with Antigravity Desktop 2.41.1 a disposable workspace used native
hooks and an isolated probe MCP process. Two synthetic chats each made four
calls, both eager and lazy, both with a declared marker and with an undeclared
marker under a closed schema. All eight synthetic markers matched the hook
conversation in the same process. This establishes forwarding, not authorization.
The real ticket flow requires separate verification before production use.

Use the native hook command
`teamup-client antigravity-authorize --config PATH --install ID --server-name NAME --workspace ABSOLUTE_PATH`.
NAME is the exact MCP server name from the trusted launch configuration.
Match eager `mcp_<NAME>_teamup_<operation>` and lazy `call_mcp_tool` with exact
`ServerName`, `ToolName` and object-valued `Arguments`. The canonical tool is
`teamup_<operation>`. The hook requires an exact match in the closed MCP
catalog before interpreting tool-specific metadata or minting. Unrecognized
tools and other servers receive an empty object, no ticket. Eager names
flatten the server and tool with underscores. Avoid configuring another server
that produces an identical full name, as the hook cannot distinguish that case.
The ticket store uses lowercase UUIDs for mint, deduplication, limits and
redemption. Existing Client identity resolution retains legacy stored spelling. A
matching request requires the configured workspace, a native conversation
UUID and tool call ID. Never accept a pre-populated reserved field.

In this profile Antigravity Desktop may add a string `toolSummary` to the outer
eager hook arguments and omit it on the MCP wire. The hook excludes only that
host metadata from the digest and denies a non-string value. Nested values
and the entire lazy `Arguments` object remain covered. MCP always digests
all received arguments except the reserved ticket. No fallback digest is tried.

Both ends use `teamup_client.ipc.argument_digest` over the parsed argument
object. Use Python JSON sorted by Unicode code point, separators comma and
colon without whitespace, ensure_ascii=False, UTF-8, no Unicode normalization,
SHA-256 lowercase hex. Permit strings, booleans, null, lists, objects with string
keys and integers in ±(2^53−1). Reject floats and other values. The hook rejects
duplicate JSON keys at parsing. The MCP SDK supplies parsed objects only,
so raw duplicate keys are not observable there.

For 30 seconds retain at most 16 records per conversation and 128 per
installation, counting consumed tombstones. Never evict an unexpired record.
A live retry with identical installation, tool call ID, conversation, tool
and digest returns the same unused ticket. A conflicting or consumed retry
fails. Mint requests without an ID receive no deduplication. Expired IDs
are forgotten. Capacity failure is `authorization_capacity_exceeded`.
All ticket validation failures, including missing, invalid, consumed, expired,
wrong installation, tool or payload, return `invalid_request` with
`Invalid Antigravity authorization`. Timing is outside this guarantee.
Normal enrollment, approval and retirement still apply after redemption.
A ticket never approves a conversation or revives a retired identity.
After retirement, start a fresh conversation on the same shared launcher.
