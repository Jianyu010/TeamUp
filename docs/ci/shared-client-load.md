# Shared Client session load

Nightly and weekly run the model-free `NP-19` benchmark. Each point starts an isolated Server and one Client daemon on the same machine. Distinct sessions maintain IPC attachments and send directed room mentions in both directions while reading their own notification feeds through the public Client interface.

The Client accepts no harness socket on Windows. There the sessions are DSH sessions behind one loopback receiver. They identify themselves on every call instead of holding an attachment. The load, checks and deadlines are the same.

The guard checks that every send receives a unique receipt and that each intended session observes exactly one notice with the correct sender and room. It also checks that both daemons and all IPC attachments remain live. Retryable send failures reuse the original `client_message_id`. Retryable reads reuse the original notification cursor. The verdict requires the complete batch before its deadline.

| Profile | Sessions | Rooms | Total pings | Batch deadline |
| --- | ---: | ---: | ---: | ---: |
| Quick | 2 | 1 | 4 | 60 s |
| Nightly | 5 | 1 | 20 | 60 s |
| Nightly | 5 | 1 | 100 | 60 s |
| Nightly | 10 | 1 | 100 | 60 s |
| Weekly | 50 | 5 | 500 | 300 s |
| Weekly | 50 | 5 | 750 | 300 s |
| Weekly | 50 | 5 | 1,000 | 480 s |

Weekly distributes 50 sessions evenly across five rooms, giving each ping nine Server inbox events. Notification reads poll at 100 ms in quick and nightly and 500 ms in weekly. The report labels metrics with session, ping, and room counts. The metrics record send latency, time until the target can read the notice, time until the full batch settles, and the count of retries with send and read subtotals.

## Reproduction

```sh
uv sync --frozen --all-packages --python 3.12
uv run --no-sync python -m tests.scenarios.perf --quick --only NP-19
uv run --no-sync python -m tests.scenarios.perf --suite nightly --only NP-19
uv run --no-sync python -m tests.scenarios.perf --suite weekly --only NP-19
```

Use `--out PATH` to save distinct results for each run. The default is `$TEAMUP_RESULTS_DIR/<profile>/perf.json`. The [shared CI contract](contract.md) defines verdicts and report fields.

To investigate the single-room case, set `SESSIONS_PER_ROOM` to `50` in a disposable checkout and run the weekly command. This generates 49 inbox events per ping, including 48 ordinary room deliveries. Earlier single-room trials showed SQLite write contention and request timeouts. [Single-room follow-up](https://github.com/Jianyu010/TeamUp/issues/146)

### Single-room verification on 2026-11-29

The Client batches contiguous ordinary acknowledgments for the Server to authorize and commit together. It still sends individual acknowledgments for mentions, DMs, and departures. The Client uses individual acknowledgments on a Server without the batch route. [Inbox API](../modules/client-server-v1.md)

Each rerun used 50 sessions in one room with the original weekly deadlines and 500 ms notice polling. The MacBook used the batch changes at `8621a11`. The hp-laptop used that revision together with the short-request pool and reminder changes at `9a6b9ed`. Both configurations passed the exactly-once and liveness checks at all three volumes. [Client retry fix](https://github.com/Jianyu010/TeamUp/pull/152)

| Total pings | hp-laptop batch | hp-laptop p95 delivery | hp-laptop retries | MacBook batch | MacBook p95 delivery | MacBook retries |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 500 | 65.6 s | 11.6 s | 0 | 115.2 s | 20.6 s | 49 |
| 750 | 97.6 s | 11.7 s | 0 | 174.9 s | 20.9 s | 110 |
| 1,000 | 137.6 s | 13.6 s | 0 | 212.1 s | 20.1 s | 88 |

On the hp-laptop, the `906d413` baseline reached the 300-second deadline at 433 send receipts and 122 notices for 500 pings. The batch changes alone reached the same deadline at 285 receipts and 312 notices during a separate, busier trial. The hp-laptop pass above uses both fixes. [Single-room issue](https://github.com/Jianyu010/TeamUp/issues/146)

## Late notices on 2026-11-30

Weekly runs on `caf893f` and `6a2022a` failed NP-19 with every receipt present and one or two notices missing at the deadline, with zero retries. The 500-ping point of the second run settled in 31.0 seconds, so the batch was not slow. A mention was missing from the reader's feed for good.

Each test room has ten members and no session accepts wake, so the Server sends every room leader a `leadership_at_risk` room notice during the batch. The Client reads room notices and the inbox with separate requests. Under load the inbox drain runs seconds behind, and the room notice was stored and read first. A mention with a lower `event_id` was then stored behind the reader's cursor and never returned. The benchmark exposed a Client defect that any caller keeping a cursor could hit.

The Client now returns such [late notices](../modules/mcp-client-v1.md#late-notices) on the next read. The benchmark continues from the highest `event_id` it has seen and still requires each ping exactly once. A MacBook run of the weekly profile on `9f4b38e`, before the change, passed all three points in 36.7 to 70.5 seconds without losing a notice. A traced MacBook run with the change saw the `leadership_at_risk` notices about 13 seconds into each batch. Across the three points, two mentions and one room notice were stored behind their reader's cursor and returned on the next read, and every point passed in 36.0 to 67.1 seconds with zero retries. [Weekly failure](https://github.com/Jianyu010/TeamUp/issues/192)

## Observed results on 2026-11-29

The MacBook ran macOS arm64 with 12 logical CPUs, 96 GiB RAM, and Python 3.12.13. The hp-laptop ran Linux x86_64 with 16 logical CPUs, 30.3 GiB RAM, and Python 3.12.14. Both ran the real Client and Server on loopback. Times run from the first send until all intended sessions have read their notices.

| Sessions | Total pings | MacBook | hp-laptop | hp-laptop retries |
| ---: | ---: | ---: | ---: | ---: |
| 5 | 20 | 1.2 s | 1.1 s | 0 |
| 5 | 100 | 6.0 s | 4.9 s | 0 |
| 10 | 100 | 9.4 s | 8.3 s | 0 |
| 50 | 500 | 59.0 s | 156.6 s | 176 |
| 50 | 750 | 80.5 s | 112.6 s | 10 |
| 50 | 1,000 | 116.6 s | 226.1 s | 172 |

The MacBook completed all points without a retryable response. The hp-laptop initially reached the 300-second deadline on 1,000 pings with 828 send receipts, 787 notices, and 494 retries. Its successful retest used the weekly 500 ms notice polling and 480-second deadline above. The other recorded trials used 100 ms polling. The 1,000-ping p95 delivery latency was 28.9 seconds on the MacBook and 59.0 seconds on the hp-laptop. Combined Client and Server peak sampled memory was about 138 MiB and 145 MiB respectively. [hp-laptop latency and retries follow-up](https://github.com/Jianyu010/TeamUp/issues/145)

## Request-pool and reminder changes

Under concurrent load, the Client spent time scanning a shared HTTP connection pool and fetching empty reminder pages after chat hints. The Client now partitions ordinary requests by binding credential across eight pools with the same total keep-alive allowance. SSE uses its own pool. Desktop reminder polling combines rapid hints, while ordinary inbox and room-control polling follow their existing schedule.

The hp-laptop rerun compared `906d413` with the Client changes at `9a6b9ed`. Both ran the documented weekly profile with 50 sessions, five rooms, and 500 ms notice polling. The MacBook ran that profile once with the changes. The same liveness and exactly-once checks passed in every reported batch.

| Total pings | hp-laptop baseline batch | hp-laptop fixed batch | hp-laptop baseline p95 delivery | hp-laptop fixed p95 delivery | hp-laptop retries before / after | MacBook fixed batch | MacBook fixed p95 delivery |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 500 | 112.7 s | 55.8 s | 44.3 s | 25.6 s | 91 / 0 | 34.8 s | 14.8 s |
| 750 | 236.3 s | 80.6 s | 54.7 s | 30.7 s | 279 / 0 | 52.0 s | 18.5 s |
| 1,000 | 223.4 s | 103.0 s | 45.7 s | 36.5 s | 166 / 0 | 66.1 s | 20.6 s |

The MacBook reported zero retries at all three points. At 500 pings, the hp-laptop recorded 3,410 reminder reads before the change and 2,315 after it. Both runs recorded 4,500 successful inbox acknowledgments. [Issue #145](https://github.com/Jianyu010/TeamUp/issues/145)
