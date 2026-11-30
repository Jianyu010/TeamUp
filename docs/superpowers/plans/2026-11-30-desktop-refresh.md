# Desktop refresh implementation plan

**Goal**

Keep the open room usable during pilot tunnel stalls and reduce steady-state upstream requests.

**Architecture**

The private Console session owns a time-bounded Workspace inventory and checks the Server account on every poll. The renderer keeps same-scope authorized content visible while refreshing it, and the shared coordinator schedules automatic retries for rejected member credentials.

**Environment**

Use the shared Python Client, its macOS Electron renderer, and the existing pytest and Chromium scenarios.

## Implementation

1. In `test_console_cache.py`, count account checks and inventory calls across full, throttled, due, and revoked workspace reads. Verify the new query through the private listener and verify that a cached pane reports its provenance. Run the tests before implementing the poll in `_console.py`. Keep the original default route and the current offline grant deadline.
2. In `test_ns26_desktop_renderer.py`, hold a recovery read open and verify that the previous task list and roster remain visible with controls disabled. Verify that a cached result cannot finish revalidation and that revocation clears the current views. Cover the roster's handling of temporary failure and definitive denial in `console-members.test.mjs`. Update the refresh flow and pane handlers in the shared Console.
3. In `test_session_reconciliation.py`, expose the automatic watcher's waits to a controlled clock. Verify rejected bindings use longer bounded delays, transport failures retain the short delay, and explicit registration wakes the worker. Update the coordinator without changing explicit authorization or retirement.
4. Run the Client unit tests, shared renderer tests, macOS bridge tests, Chromium outage scenarios, lint, and type checks. Check that the existing LaunchAgent serves both local forwards and record the live timing separately from the client test results.

## Acceptance

- A regular macOS poll checks the Server account even while using the preceding inventory, and due polls and explicit refreshes obtain a fresh inventory.
- An eligible same-scope room view remains visible through brief outages. Current authorization is required for writes, recovery completion, and a change of read scope.
- Automatic rejected-binding traffic backs off without blocking immediate explicit registration.

## Verification

On Apple Silicon macOS, the cache and binding regression suite passed with 38 tests. The macOS bridge and shared renderer suite passed with 86 tests. Chromium NS-26 verified saved-view retention during recovery, denied reads during an outage, disabled stale task controls, and the query-free refresh on window focus. The original long macOS temporary path exceeded the Unix socket path limit in three native Client tests. The full verification run uses an explicit shallow pytest base directory under /tmp.
