# Antigravity Desktop Wake

TeamUp Client submits to the existing Antigravity Desktop conversation identified by the binding's UUID. The Client starts under an explicitly enabled Antigravity sidecar, which provides `agentapi`, the local language-server address, and the CSRF token. The sidecar keeps these credentials in the Client process environment. Google documents the Sidecar launch lifecycle and the `agentapi send-message` command. [Google Sidecars documentation](https://antigravity.google/docs/sidecars#agentapi)

## Delivery and reachability

The Antigravity adapter registers when the Client has a configured or discovered command and the sidecar environment provides both `ANTIGRAVITY_LS_ADDRESS` and `ANTIGRAVITY_CSRF_TOKEN`. A Client started from an ordinary terminal without those fields reports no Antigravity driver. See [MCP–Client v1](mcp-client-v1.md#wake-delivery) for startup, targeting, and outcome semantics.

The shared Wake core checks the room, sender, current binding, membership, and Board before invoking the adapter. The adapter submits one prompt at a time. A successful exit records `submitted`. A timed-out invocation records `unknown`, with no automatic replay of the same unresolved submission. The recipient can still read the notice through MCP. Confirmation of a model turn requires evidence from the Desktop conversation.

## Windows bridge migration

The Windows SSH/MCP bridge can still forward mentions for its separate remote-Client setup. To move a conversation to the shared Wake path, use the [native Windows Client guide](../tutorials/windows-native-client.md#52-antigravity-desktop). Turn off the old bridge rule for that conversation before granting Wake on the native Client. The native Client owns the Wake permission and delivery record once the binding has switched.

## Verification

Run the shared Client and Server acceptance scenario and the adapter tests from the workspace.

```sh
uv run --all-packages pytest -q tests/integration/test_antigravity_wake.py tests/client/shared/harnesses/teamup_harnesses/test_antigravity_driver.py
```

The acceptance scenario enrolls an explicitly chosen conversation with a disposable Server. An unpermitted mention stays in the inbox, and one permitted mention reaches the sidecar command with its exact conversation ID and room context. The automated sidecar executable is a fixture.


### Observed on macOS

On 2026-12-05, macOS 27.2.1 and Antigravity Desktop 2.38.0 ran the acceptance scenario with the real `agentapi` binary inside a temporary, Antigravity-managed sidecar. The Client and Server used disposable local profiles. The Desktop project contained only the test workspace.

1. Start a disposable conversation under the sidecar and wait for the workspace's `Stop` hook to record `fullyIdle: true`.
2. Run `run_antigravity_wake` from the acceptance scenario inside the sidecar. Pass the idle conversation UUID and the discovered `agentapi` binary. The case sends one mention before granting Wake, then one after granting it for the room and sender.
3. Observe `not_allowed` and `submitted` in the Client. In Desktop, only the permitted mention appears in the target conversation. The conversation records it as an agent message and runs a fresh `PreInvocation` hook.

This verified the start of a turn using the default agent-message mode. The model service returned HTTP 400 `FAILED_PRECONDITION` because the host's location was unsupported. The baseline prompt, the permitted mention, and a separate conversation using the `flash_lite` alias all reached this error. At that time, an assistant response remained unverified (subsequently verified in the 2026-12-12 run below). [Google lifecycle hooks](https://antigravity.google/docs/hooks/)

On 2026-12-12, macOS and Antigravity Desktop (`hub-2.40.0`) verified full end-to-end Wake with a live assistant response against a shared TeamUp Server using an isolated `teamup-client` inheriting `ANTIGRAVITY_LS_ADDRESS`, `ANTIGRAVITY_CSRF_TOKEN`, and `ANTIGRAVITY_AGENTAPI_EXE`:

1. Register a disposable Antigravity binding, join a live room, grant Wake for that room, and go idle after pinging a teammate to reply.
2. Observe the `@` mention arrive directly in the idle Desktop conversation via `agentapi send-message`, starting a new model turn and producing an in-room reply (`wake_event_id`).
3. While busy mid-turn, receive two back-to-back `@` mentions (`1s` apart). Antigravity Desktop delivered both mentions together as `<SYSTEM_MESSAGE>` blocks on the next model step (mid-turn steer). TeamUp-side message merge remains unimplemented for the Antigravity adapter.
