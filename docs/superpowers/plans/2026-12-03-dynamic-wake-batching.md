# Dynamic Codex Wake Batching Implementation Plan

**Goal**

Keep one editable TeamUp item in the Codex queue and deliver ordered mentions with shared Board context.

**Architecture**

Delivery owns membership eligibility, batch membership, and the local dispatch journal. The Codex Driver owns exact physical item correlation and queue mutation. Server Collaboration fences submissions under the binding epoch and recovers unhandled events independently of the harness.

- [x] Land the provider and caller contracts in `docs/modules/client-server-v1.md` and `docs/modules/harness-delivery.md`.
- [x] Verify the Server's batch capability, atomic reserve/finish, contention with legacy writers, and partial completion across binding handoff.
- [x] Verify Codex app-server add, in-place update, exact inspection and retraction, including an input that starts while an update is in flight.
- [x] Render the ordered eligible prefix and size it in one pass. Verify verbatim bodies, interleaved rooms, distinct Board versions, and the count and payload bounds.
- [x] Journal each candidate before sending it, finish using the exact observed input, and recover on restart or rebind. Run the focused race and two-client handoff tests before broad regression suites.
