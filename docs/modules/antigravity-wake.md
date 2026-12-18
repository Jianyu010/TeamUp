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
Do not put a conversation UUID in a shared Desktop MCP configuration. A single
shared process with no reliable per-call identifier cannot safely distinguish chats.

Autodetection accepts `TEAMUP_ANTIGRAVITY_CONVERSATION` for legacy dedicated
processes and ignores empty launch placeholders. Explicit mode ignores other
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
