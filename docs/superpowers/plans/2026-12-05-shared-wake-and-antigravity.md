# Shared Wake and Antigravity Desktop Implementation Plan

**Goal.** Keep one Client wheel, isolate harness integrations, and verify an Antigravity Desktop turn through the Client's ordinary mention-delivery entry point.

**Architecture.** The Client owns Wake authorization, ordered batching, dispatch journals, and handling. The adapter package provides harness-specific transports and observes external queue state. Client startup constructs the adapter registry, and platform launchers start the installed Client.

1. Record the driver contract and source layout in the existing module and architecture documents. Preserve Client–Server and MCP–Client v1 wire behavior and the persisted Codex dispatch journal format.
2. Add boundary coverage for the adapter package and a delivery test that grants batch support to a second test harness with the same endpoint address as an existing Codex slot. The new harness must submit its own batch while the legacy slot remains intact.
3. Move the transports and command discovery out of the core. Put the two Python packages in one wheel and exercise editable and wheel installs. Run the existing wake, stale-binding, batch update, retry, and queue-correlation tests.
4. Prove Antigravity sidecar submission through the real Client and Server processes. Cover missing prerequisites, exact targeting, permission denial, and indeterminate delivery outcomes. On a disposable Desktop conversation, use the documented sidecar command and distinguish submission from observable turn start. Document the observed versions and scope.
