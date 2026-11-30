# Warm room views and incremental chat history

This design is ready for maintainer review. It covers switching between joined rooms and scrolling their active transcripts in the desktop Console. The existing [Console](../../modules/client-console.md), [room sync](../../modules/room-sync.md), and [history](../../modules/conversation-history.md) contracts govern the running system.

Today the renderer clears Chats and Members on room entry, including on a return visit. The Client keeps a bounded SQLite projection, but the live transcript read still queries the Server before returning it. Reconnect also blanks previously observed presence badges while the roster waits for revalidation. Chromium with controlled responses reproduced both behaviors on the current renderer. Returning to a previously loaded room while holding both scoped reads showed empty panes under Live. Returning a Connecting Workspace for the same room changed fresh Online badges to Unknown.

## Room entry and background refresh

- Start with the newest 20 messages and a Members snapshot in memory per eligible joined room for the reader the Console will use. Warm those scopes when the Workspace learns about them, including rooms the operator has yet to open. Keep one shared byte budget for warm and expanded views in each process that holds a copy. Under pressure, reclaim inactive older history first and reduce warm message windows before evicting an inactive room snapshot. Keep the existing SQLite recent-message window of up to 100 records available to rehydrate eligible rooms.
- A warm room paints the last authorized Chats and Members on the first render, even with upstream replies held. A room with no eligible memory snapshot can read its validated local projection before fetching missing data. If neither source has eligible data, show the relevant loading state. Distinguish a verified empty room from a room awaiting its first result.
- The shared Client schedules one refresh at a time per room read scope. Coalesce repeated hints, prioritize the open room, and give quiet rooms a bounded periodic recheck. Catch up with the existing room sync cursor and commit changes with their cursor. Coalesce updates before publishing a complete recent window. The renderer receives committed views independently for Chats and Members, so either pane can update while the other waits. Keep previously published data visible during normal same-scope refreshes.
- The Server remains the owner of canonical messages, membership, Board, and presence. Client Room Sync owns the local projection lifecycle through Room Store. The Console owns view selection, scroll state, and a bounded render copy. It receives scoped snapshots and invalidations through the Client interface. A renderer-only cache would speed up revisits but leave unopened rooms cold. Server reads on every click preserve the current dependency on network latency.

### Eligibility and presence

Match the active Server profile and generation, account, confirmed reader binding, room, membership, and Board access when publishing or reusing a snapshot. The Workspace account check and authorized room reads establish eligibility. Revocation, departure, changed identity or membership, new Board acknowledgment requirements, archival, and visibility resets invalidate the affected view as soon as the Client learns of them. Apply local invalidation to RAM, SQLite coverage, and visible data. Check the current scope and store revision before publishing results so a delayed reply cannot repopulate an invalidated view or update a different room. The existing macOS saved-access grant governs what may be shown during an outage, and prewarming does not extend that grant or broaden its saved coverage.

Keep the authorized member roster and temporary presence observations on separate refresh schedules. The existing presence endpoint returns shared-room observations per reader, so the Client can request that set once per reader and reuse it across that reader’s eligible rosters. A burst from one member updates that observation once and fans out to the relevant rooms. When several members change, apply their latest observations together. Keep a still-valid badge during a delayed refresh. Online expires at the original 45-second heartbeat deadline, and a newer authorized Offline or Unknown result applies as received. Expired or out-of-scope observations show Unknown. Presence stays in memory, and member actions continue to require live authorization.

## Older messages

1. When the operator reaches the top while scrolling up, request up to 20 messages strictly before the oldest loaded message ID. Keep the **Older messages** button available for keyboard access and retry. Allow one older-page request at a time for the displayed transcript.
2. While that page is pending, reserve space at the top with a spinner and keep the existing message at the same viewport offset. Prepend the completed page in Server message order, merge by ID, and restore the anchor by message ID and offset. Use the closest surviving row if the anchored message was removed. Live arrivals continue at the bottom. A failure keeps the current transcript and cursor available for retry. Exhausted history stops loading.
3. Read the page from authorized SQLite coverage when available. If there is a coverage gap, fetch a single page from the existing Server history endpoint with an exclusive `before` cursor and `limit=20`. The Server authorizes that page as a whole. Use the oldest returned ID as the continuation and preserve existing join and retention boundaries. Track disjoint local coverage explicitly and fill gaps through the Server. Room Store may retain fetched history under a bounded disk budget and the same scope rules. Merge or invalidate coverage as changes arrive. Only room sync responses advance the incremental sync cursor.
4. Keep expanded history in RAM for 30 seconds after switching away. Under memory pressure, evict the least recently used inactive expanded view sooner. The active viewport and its anchor take priority. If active history alone exceeds the budget, release offscreen rows and rehydrate by cursor as needed. RAM eviction leaves authorized SQLite history available within its own budget.

The initial design loads older history on demand. The optional second page would add decoding, transfer, browser rendering, and possibly a network read on a local miss. A local cursor page avoids per-message requests, and adding a second page on every switch spends work even when the operator stays at the latest messages. Measure top-of-scroll latency and CPU during the load runs before considering automatic preloading to 40. If the data supports it, evaluate one extra page during idle time, from SQLite only, after the first paint.

## Verification and load coverage

### Regular system tests

- Verify scoped local reads, one-request Server fallback beyond local coverage, cursor ordering, deduplication, history exhaustion, retention gaps, and both history policies. Hold and reorder responses across room changes, new arrivals, Board changes, and revocation. Check that sign-out and access loss invalidate cached data and late replies.
- Verify one older-page request per pending cursor, anchor preservation, retry, expiry of expanded history after 30 seconds, and earlier inactive eviction under a small test budget. Verify that returning to an evicted room still uses its eligible recent snapshot or SQLite coverage.
- Verify that one reader’s presence observation can cover several eligible rooms, that different reader scopes stay isolated, and that a slow refresh does not erase a valid observation. Use a controlled clock to verify genuine expiry and explicit Offline or Unknown updates.

### Nightly scenarios and performance

Use the existing Chromium scenarios for deterministic request barriers. Check first paint of warm Chats and Members with upstream replies held, stable presence during a stall, and scroll anchoring when a 20-message page completes during live arrivals. Check that a delayed result for a room the operator has left has no effect on the visible room.

Run the following scripted workloads as separately reported performance cases. In each case, repeatedly switch rooms and scroll backward while writes are active.

| Workload | Required observations |
| --- | --- |
| Burst of incoming messages in one room | The open room stays responsive, history paging preserves its anchor, and the transcript converges to the authorized Server order without duplicates. |
| Simultaneous incoming messages across many rooms | Warm rooms paint immediately, the active room takes priority, quieter rooms catch up, and history memory stays within its configured budget. |
| Simultaneous presence updates across rooms | Exercise repeated updates to one member shared across rooms and updates to many distinct members. Verify the final authorized badges, reuse by reader, and the absence of a spurious all-Unknown frame. |

### Weekly pressure and recovery

Run the same three workloads at the weekly scale and include a sustained run that combines them, with rapid switching, scroll paging, and memory pressure throughout. Interrupt transport and resume, then compare each exercised room’s transcript and roster with an authorized Server read after the workload settles. Exercise genuine heartbeat expiry, membership changes during in-flight work, and recovery after queued deltas. Use the model-free pressure runner with a browser driving the Console on disposable loopback fixtures.

Report warm switch-to-content time, older-page time for SQLite hits and Server misses, Server-commit-to-display lag, presence-update lag, long browser tasks, Client and renderer CPU and memory, request counts, and cache evictions. Report the room count, concurrent writers, distinct members, and operation rates with the results. Gate correctness and configured resource bounds. Publish timing baselines on the CI runner before choosing numeric latency gates. Use the existing [CI contract](../../ci/contract.md) and report schema.
