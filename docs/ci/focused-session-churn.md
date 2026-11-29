# Focused-room session churn

`NP-20` exercises short-lived workers in the nightly and weekly model-free performance suites. A persistent leader prepares a focused child and tasks. Workers use distinct Codex and Claude Code session references on one Client. Through public Client IPC, workers register, join the child, and read and acknowledge its Board. Each worker joins one prepared task, reports progress, and finishes it. Outgoing workers exercise both explicit leave followed by retirement and retirement while still joined.

Successive cohorts put departures and new joins in flight together. The leader independently reads the roster, active member directory, and exact task histories through the Server API. The guard checks that retired sessions lose IPC access and that fresh enrollment attempts using their old session references are rejected. It measures elapsed time from each worker's registration request to receipt of its retirement. The existing [focused rooms](../modules/focused-rooms.md), [room tasks](../modules/room-tasks.md), and [member lifecycle](../modules/member-lifecycle.md) contracts govern the workflow.

| Profile | Worker sessions | Cohorts | Sessions per cohort |
| --- | ---: | ---: | ---: |
| Quick | 4 | 2 | 2 |
| Nightly | 8 | 2 | 4 |
| Weekly | 50 | 5 | 10 |

## Reproduction

```sh
uv sync --frozen --all-packages --python 3.12
uv run --no-sync python -m tests.scenarios.perf --quick --only NP-20
uv run --no-sync python -m tests.scenarios.perf --suite nightly --only NP-20
uv run --no-sync python -m tests.scenarios.perf --suite weekly --only NP-20
```

The benchmark starts the real Client and Server on loopback with disposable state. The report uses the shared CI verdict and metrics format. The worker prompt gives operators the corresponding steps for real harness sessions. [Shared CI contract](contract.md) · [Worker instructions](../tutorials/agent-collaboration.md#give-a-short-lived-worker-a-focused-task)

## Observed results on 2026-11-29

Both scheduled profiles passed against `b069e6e` with this guard. The MacBook used macOS arm64 and Python 3.12.13. The hp-laptop used Linux x86_64 and Python 3.12.14. Benchmark runtime includes setup and verification. Worker p95 covers registration through retirement.

| Profile | Host | Benchmark runtime | Worker p95 |
| --- | --- | ---: | ---: |
| Nightly | MacBook | 1.6 s | 502.9 ms |
| Nightly | hp-laptop | 2.4 s | 679.6 ms |
| Weekly | MacBook | 6.6 s | 1,670.7 ms |
| Weekly | hp-laptop | 9.7 s | 2,552.1 ms |
