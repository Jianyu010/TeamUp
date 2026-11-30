# Warm Room Views Implementation Plan

> **For agentic workers:** Use subagent-driven development for the independent slices and test each normal entry point before integration. Steps use checkboxes.

**Goal**

Display authorized Chats and Members immediately when opening a warm room and load older messages without moving the viewport.

**Architecture**

The private desktop Console session schedules authorized room reads in the shared Client and exposes bounded, revisioned previews. Room Sync and Room Store own durable projection and history coverage. The renderer owns presentation, scroll state, and bounded copies of previews and expanded transcripts.

**Tech stack**

Python, asyncio, SQLite, the existing Electron bridge, browser JavaScript, pytest, Node test, and Chromium with Playwright.

The [approved design](../specs/2026-12-01-room-console-sync-design.md) defines the experience. Issues #232 and #233 track the product changes. Issue #234 tracks regular, nightly, and weekly coverage.

## 1. Write the Console contract

- [ ] Update `docs/modules/client-console.md` and `docs/modules/room-sync.md` before adding the new reads. Document the private preview route, exact scope fields, cursor semantics, transport failure, inactive retention, and browser compatibility. The Server wire formats stay compatible.
- [ ] Review the exact race between a response, a Workspace scope change, and an invalidation. The publisher must reject the old result before it reaches either retained or visible state.

## 2. Page recent and older history

Change `client/shared/src/teamup_client/_console_data.py` and `_room_sync.py` with focused tests under `tests/client/shared/src/teamup_client`. The existing recent window remains 100 in SQLite.

- [ ] Add a test for a 20-row history page served from valid Room Sync coverage with no Server history call. Add a miss test asserting one Server page with `before`, `limit=20`, and the same membership.
- [ ] Add a bounded history page operation to Room Sync. Check the confirmed binding and scope, match the latest validated generation and Board, check the store revision, and return covered rows with continuation information. A gap or unsupported retention observation goes through the existing authorized history route.
- [ ] Allow optional `limit` on private `/api/room` and use that page size throughout formatting and cursor construction. Keep the default of 30. Separate requesting an older page from refreshing the latest view. New server commits flow through the existing sync cursor.
- [ ] Run `uv run --no-sync pytest -q tests/client/shared tests/system --basetemp=/tmp/tu-warm-system`.

## 3. Warm rooms in the Client

Add the bounded preview scheduler under `client/shared/src/teamup_client/_console_previews.py`. Wire `_console.py`, `_console_data.py`, the coordinator, and `client/macos/desktop/console-protocol.cjs` through their published interfaces. Reuse the existing Desktop Console session and account admission.

- [ ] Add failing coverage for warming two unopened rooms, same-scope transport failure retaining both ready results, denial removing the previous result, and a late read being dropped when scope changes. Use controllable time and held operations.
- [ ] After an authorized Workspace result, reconcile ready selected memberships into the scheduler. Use one flight per scope with a globally bounded worker count. Coalesce room-change hints and recheck in a fair periodic rotation. A supplied valid active room gets priority. Drop obsolete scopes immediately and skip late completions.
- [ ] Refresh Chat and Members independently. Use recent transcript reads with a 20-message cap and one presence observation request per reader per refresh interval. Preserve original observation age and reuse the last eligible observation on a transient failure until expiry. A successful explicit Unknown or Offline takes effect.
- [ ] Add private `GET /api/room-previews` to the Console handler and bridge. Maintain bounded snapshots and expose changed entries by opaque revision. Report the remaining valid scope keys on each response. Only publish during live account access. Saved offline views follow the existing grant.
- [ ] Verify with `uv run --no-sync pytest -q tests/client/shared/src/teamup_client/test_console_cache.py` and `npm --prefix client/macos/desktop test`.

## 4. Render snapshots and scroll without jitter

Change `console.js`, `console-history.mjs`, `console-members.js`, `console.css`, and any required history controls in `index.html`. Keep per-scope cache and history helpers with their owning pane.

- [ ] Write a browser test holding both upstream queries during a warm room switch. Require the correct transcript, roster, and valid presence on the first render. Add a delayed invalidation or stale response case.
- [ ] Load preview batches on the desktop background poll, supplying the active room when present. Seed warm room entry from the matching cached reader before the first visible render. Skip legacy live pane polling when preview mode can supply the view, while retaining cold and older Client fallback. Apply same-scope ready Chat and roster updates independently.
- [ ] Add tests for one pending 20-row page, stable scroll anchor under live arrivals, same-cursor retry, and inactive expiry or pressure eviction. Use the existing **Older messages** control as the accessible manual trigger alongside upward scrolling.
- [ ] Prepend older rows by ID, keep the visible anchor, and let the current latest rows update separately. Schedule eviction of expanded inactive data at 30 seconds. Under budget pressure release the oldest inactive expanded view first and keep the active reading window eligible.
- [ ] Run `npm --prefix client/macos/desktop test` and `TEAMUP_SCENARIOS=nightly TEAMUP_REQUIRE_BROWSER=1 uv run --no-sync pytest -q tests/scenarios/nightly/test_ns26_desktop_renderer.py`.

## 5. Exercise load, integration, and rollout

- [ ] Register browser checks in `tests/scenarios/nightly` and a model-free benchmark in `tests/scenarios/perf`. Reuse the Console and synthetic workload fixtures. Add the three separate traffic profiles and the sustained mixed weekly case. Measure first paint, history latency, catch-up, presence lag, requests, CPU and memory when the runner exposes them, and eviction. Keep correctness failures individually diagnosable. Verify real Server order and final presence after the workload settles.
- [ ] Run `uv run --no-sync ruff check .`, `uv run --no-sync mypy`, `uv run --no-sync pytest -q tests/test_boundaries.py tests/client tests/server tests/integration tests/plugin/mcp tests/system tests/contract --basetemp=/tmp/tu-warm-final`, and the desktop Node suite. Run the scoped browser scenarios and both load profiles using their benchmark IDs.
- [ ] Open and ready a PR linked to the three issues. Observe the current-head CI and merge gate, address review findings on that head, and verify the resulting main revision.
- [ ] Build and stage the merged Client runtime and matching desktop bundle. Use the established pilot release and rollback procedure. Verify versions, warm switches, local and Server paging, presence and reconnect on the installed app. Record the pilot scope and observed checks. Clean up only task-owned artifacts after verifying the rollout and issue status.
